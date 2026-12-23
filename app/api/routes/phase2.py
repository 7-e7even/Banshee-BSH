"""Snapshot-only (<10ms) community clustering, affinity and recommendation endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.api.deps import get_current_user, phase2_limiter, rate_limit_user, serialize_track_card
from app.db.session import get_db
from app.models import STATUS_READY, CatalogEntry, Group, GroupMember, User
from app.services import clustering
from app.services.access import membership, visible_entries_filter

router = APIRouter(
    prefix="/api/phase2",
    tags=["community"],
    dependencies=[Depends(rate_limit_user(phase2_limiter))],
)


@router.get("/clusters")
def get_clusters_snapshot(
    _: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Return precomputed daily community clusters snapshot in O(1) without executing K-Means on request."""
    snap = clustering.read_clusters_snapshot(db)
    return {
        "algorithm": snap.get("algorithm", "kmeans++_float32"),
        "computed_at": snap.get("computed_at"),
        "k": snap.get("k", 0),
        "users": snap.get("users", 0),
        "silhouette": snap.get("silhouette"),
        "clusters": snap.get("clusters", []),
    }


@router.get("/affinity/me")
def get_my_affinity_snapshot(
    group_id: str | None = Query(default=None),
    limit: int = Query(10, ge=1, le=50),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Read precomputed taste neighbors for the caller, optionally filtered to a group."""
    snap = clustering.read_clusters_snapshot(db)
    neighbors = list((snap.get("neighbors") or {}).get(user.id) or [])

    if group_id is not None:
        group = db.get(Group, group_id)
        if group is None or (not user.is_admin and membership(db, group_id, user.id) is None):
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Grupo no encontrado")
        allowed_ids = set(db.scalars(select(GroupMember.user_id).where(GroupMember.group_id == group_id)))
        neighbors = [n for n in neighbors if n.get("user_id") in allowed_ids]

    return {"user_id": user.id, "group_id": group_id, "neighbors": neighbors[:limit]}


@router.get("/recommendations/me")
def get_my_recommendations_snapshot(
    limit: int = Query(20, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Read precomputed collaborative track recommendations filtered by current visibility."""
    snap = clustering.read_clusters_snapshot(db)
    scored = list((snap.get("recommendations") or {}).get(user.id) or [])
    candidate_ids = [item["track_id"] for item in scored if item.get("track_id")]
    if not candidate_ids:
        return {"user_id": user.id, "count": 0, "recommendations": []}

    stmt = visible_entries_filter(
        db,
        user,
        select(CatalogEntry)
        .options(joinedload(CatalogEntry.blob))
        .where(CatalogEntry.id.in_(candidate_ids), CatalogEntry.status == STATUS_READY),
    )
    entries_map = {e.id: e for e in db.scalars(stmt)}

    items = []
    for rec in scored:
        tid = rec["track_id"]
        if tid in entries_map:
            card = serialize_track_card(entries_map[tid], entries_map[tid].blob)
            items.append({"score": rec["score"], "track": card})
            if len(items) >= limit:
                break
    return {"user_id": user.id, "count": len(items), "recommendations": items}
