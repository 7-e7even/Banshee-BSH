"""Unified GET /api/search, single-roundtrip GET /api/home, batched plays and immutable WebP cover endpoints."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import or_, select, text, update
from sqlalchemy.orm import Session, joinedload

from app.api.deps import (
    get_current_user,
    rate_limit_user,
    search_limiter,
    serialize_track_card,
    serve_stored_file,
)
from app.core.config import get_settings
from app.core.utils import utcnow
from app.db.session import get_db
from app.models import (
    PROVIDER_DEEZER,
    STATUS_PROCESSING,
    STATUS_QUEUED,
    STATUS_READY,
    CatalogEntry,
    IngestJob,
    PlayEvent,
    User,
    UserTrackStat,
)
from app.schemas import (
    AcousticClusterCardOut,
    ExternalSearchItemOut,
    HomeResponse,
    PlayBatchRequest,
    PlayBatchResponse,
    TrackCardOut,
    UnifiedSearchResponse,
    UserPublic,
)
from app.services import clustering, quota, storage
from app.services.access import can_view_entry, visible_entries_filter
from app.services.deezer_client import DeezerClient, DeezerError

api_router = APIRouter(prefix="/api", tags=["discovery"])

_COVER_HASH_RE = re.compile(r"^[0-9a-f]{16,32}$")
_FTS_TOKEN_RE = re.compile(r"[a-zA-Z0-9\u00C0-\u017F]+")


def _escape_like(term: str) -> str:
    """Escape % and _ wildcards for safe SQL LIKE/ILIKE queries."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _build_fts5_match_query(raw_query: str) -> str:
    """Turn user search input into a safe prefix-matching SQLite FTS5 query expression."""
    tokens = _FTS_TOKEN_RE.findall(raw_query)[:8]
    if not tokens:
        return ""
    return " AND ".join(f'"{tok}"*' for tok in tokens)


def _search_local_catalog(
    db: Session,
    *,
    user: User,
    query: str,
    min_s: int,
    max_s: int,
    limit: int = 30,
) -> tuple[list[TrackCardOut], list[TrackCardOut]]:
    """Query ready BSH catalog via FTS5 (SQLite) or pg_trgm ILIKE (PostgreSQL), separating indie exclusives."""
    dialect = db.get_bind().dialect.name
    min_ms = min_s * 1000
    max_ms = max_s * 1000

    base_stmt = visible_entries_filter(
        db,
        user,
        select(CatalogEntry)
        .options(joinedload(CatalogEntry.blob))
        .where(
            CatalogEntry.status == STATUS_READY,
            or_(
                CatalogEntry.long_form_approved.is_(True),
                CatalogEntry.duration_ms.between(min_ms, max_ms),
            ),
        ),
    )

    fts_expr = _build_fts5_match_query(query)
    matched_ids: list[str] | None = None
    if dialect == "sqlite" and fts_expr:
        rows = db.execute(
            text("SELECT entry_id FROM catalog_fts WHERE catalog_fts MATCH :q LIMIT :lim"),
            {"q": fts_expr, "lim": limit * 2},
        ).all()
        matched_ids = [str(r[0]) for r in rows]

    if matched_ids is not None:
        if not matched_ids:
            return [], []
        stmt = base_stmt.where(CatalogEntry.id.in_(matched_ids))
    else:
        escaped = f"%{_escape_like(query.strip())}%"
        stmt = base_stmt.where(
            or_(
                CatalogEntry.title.ilike(escaped, escape="\\"),
                CatalogEntry.artist.ilike(escaped, escape="\\"),
                CatalogEntry.album.ilike(escaped, escape="\\"),
            )
        )

    entries = list(
        db.scalars(
            stmt.order_by(
                CatalogEntry.is_indie.desc(),
                CatalogEntry.play_count.desc(),
                CatalogEntry.created_at.desc(),
            ).limit(limit)
        )
    )
    exclusives = [serialize_track_card(e, e.blob) for e in entries if e.is_indie]
    catalog_ready = [serialize_track_card(e, e.blob) for e in entries if not e.is_indie]
    return exclusives, catalog_ready


@api_router.get(
    "/search",
    response_model=UnifiedSearchResponse,
    dependencies=[Depends(rate_limit_user(search_limiter))],
)
async def unified_search(
    request: Request,
    q: str = Query(default="", max_length=120),
    min_s: int = Query(default=60, ge=15, le=3600),
    max_s: int = Query(default=600, ge=30, le=3600),
    include_external: bool = Query(default=True),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UnifiedSearchResponse:
    """Return BSH indie exclusives first, ready catalog second and filtered public Deezer metadata last."""
    import asyncio

    if max_s < min_s:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="max_s debe ser mayor o igual a min_s")

    effective_q = q.strip() or get_settings().seed_query

    def _local_phase() -> tuple[list[TrackCardOut], list[TrackCardOut]]:
        return _search_local_catalog(db, user=user, query=effective_q, min_s=min_s, max_s=max_s)

    exclusives, catalog_ready = await asyncio.to_thread(_local_phase)

    external_out: list[ExternalSearchItemOut] = []
    if include_external:
        dz_client: DeezerClient = getattr(request.app.state, "deezer_client", None) or DeezerClient()
        try:
            ext_items = await dz_client.search_public_tracks(effective_q, min_s=min_s, max_s=max_s)
        except DeezerError:
            ext_items = []

        if ext_items:
            ext_ids = [item["external_id"] for item in ext_items]

            def _annotate_external() -> list[ExternalSearchItemOut]:
                existing_ready = {
                    e.external_id: e.id
                    for e in db.scalars(
                        select(CatalogEntry).where(
                            CatalogEntry.provider == PROVIDER_DEEZER,
                            CatalogEntry.external_id.in_(ext_ids),
                            CatalogEntry.status == STATUS_READY,
                        )
                    )
                    if e.external_id
                }
                active_jobs = {
                    j.external_id: j.id
                    for j in db.scalars(
                        select(IngestJob).where(
                            IngestJob.provider == PROVIDER_DEEZER,
                            IngestJob.external_id.in_(ext_ids),
                            IngestJob.status.in_([STATUS_QUEUED, STATUS_PROCESSING]),
                        )
                    )
                    if j.external_id
                }
                annotated: list[ExternalSearchItemOut] = []
                for item in ext_items:
                    eid = item["external_id"]
                    in_cat = existing_ready.get(eid)
                    in_job = active_jobs.get(eid)
                    needs_chip = in_cat is None and in_job is None
                    annotated.append(
                        ExternalSearchItemOut(
                            **item,
                            in_catalog_track_id=in_cat,
                            in_progress_job_id=in_job,
                            requires_quota_chip=needs_chip,
                            quota_notice="Disponible sin gastar ficha" if not needs_chip else "Requiere 1/3 ficha diaria",
                        )
                    )
                return annotated

            external_out = await asyncio.to_thread(_annotate_external)

    return UnifiedSearchResponse(
        query=effective_q,
        min_s=min_s,
        max_s=max_s,
        exclusives_indie=exclusives,
        catalog_ready=catalog_ready,
        external_deezer=external_out,
    )


@api_router.get("/home")
def get_home_screen(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Single-roundtrip Home payload (quota, exclusives, cluster card, node trending, next_recommended) with ETag."""
    quota_state = quota.get_quota_status(db, user.id)

    exclusives_stmt = visible_entries_filter(
        db,
        user,
        select(CatalogEntry)
        .options(joinedload(CatalogEntry.blob))
        .where(CatalogEntry.status == STATUS_READY, CatalogEntry.is_indie.is_(True)),
    ).order_by(CatalogEntry.play_count.desc(), CatalogEntry.created_at.desc()).limit(6)
    exclusives = [serialize_track_card(e, e.blob) for e in db.scalars(exclusives_stmt)]

    snap = clustering.read_clusters_snapshot(db)
    clusters_list = snap.get("clusters") or []
    my_cid = user.cluster_id if user.cluster_id is not None else 0
    matched_cluster = next((c for c in clusters_list if c.get("cluster_id") == my_cid), None)
    if matched_cluster is None:
        matched_cluster = clustering.default_cluster_card(user.palette_id, my_cid)

    cluster_card = AcousticClusterCardOut(
        cluster_id=int(matched_cluster["cluster_id"]),
        node_label=str(matched_cluster["node_label"]),
        archetype=str(matched_cluster["archetype"]),
        subtitle=str(matched_cluster["subtitle"]),
        accent_palette_ids=list(matched_cluster["accent_palette_ids"])[:3],
        cluster_genome=int(matched_cluster["cluster_genome"]),
        summary=str(matched_cluster["summary"]),
        member_count=int(matched_cluster.get("member_count", 1)),
    )

    trending_stmt = visible_entries_filter(
        db,
        user,
        select(CatalogEntry)
        .options(joinedload(CatalogEntry.blob))
        .where(CatalogEntry.status == STATUS_READY),
    ).order_by(CatalogEntry.play_count.desc(), CatalogEntry.created_at.desc()).limit(10)
    node_trending = [serialize_track_card(e, e.blob) for e in db.scalars(trending_stmt)]

    from app.api.routes.tracks import _compute_next_recommended

    next_rec = _compute_next_recommended(db, user, exclude_id="", limit=3)

    home_model = HomeResponse(
        user=UserPublic.model_validate(user),
        quota=quota_state,
        exclusives_indie=exclusives,
        acoustic_cluster=cluster_card,
        node_trending=node_trending,
        next_recommended=next_rec,
    )
    body_bytes = home_model.model_dump_json().encode("utf-8")
    etag = f'W/"{hashlib.sha256(body_bytes).hexdigest()[:24]}"'

    inm = request.headers.get("if-none-match", "")
    if inm and etag in {tag.strip() for tag in inm.split(",")}:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers={"ETag": etag})

    return Response(
        content=body_bytes,
        media_type="application/json",
        headers={"ETag": etag, "Cache-Control": "private, no-cache"},
    )


@api_router.post("/plays/batch", response_model=PlayBatchResponse)
def report_plays_batch(
    payload: PlayBatchRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PlayBatchResponse:
    """Ingest batched offline/online listen reports (>=30s or >=50% track duration) with event_id idempotency."""
    event_ids = [ev.event_id for ev in payload.events]
    existing_ids = set(db.scalars(select(PlayEvent.event_id).where(PlayEvent.event_id.in_(event_ids))))

    track_ids = list({ev.track_id for ev in payload.events})
    entries_by_id = {
        e.id: e
        for e in db.scalars(select(CatalogEntry).where(CatalogEntry.id.in_(track_ids), CatalogEntry.status == STATUS_READY))
    }

    accepted = 0
    duplicates = 0
    rejected_short = 0
    seen_in_batch: set[str] = set()
    now = utcnow()

    for item in payload.events:
        if item.event_id in existing_ids or item.event_id in seen_in_batch:
            duplicates += 1
            continue
        seen_in_batch.add(item.event_id)

        entry = entries_by_id.get(item.track_id)
        if entry is None or not can_view_entry(db, entry, user):
            rejected_short += 1
            continue

        dur_ms = int(entry.duration_ms or 180_000)
        min_qualifying_ms = min(30_000, max(1_000, dur_ms // 2))
        if item.listened_ms < 30_000 and item.listened_ms < (dur_ms // 2):
            if item.listened_ms < min_qualifying_ms:
                rejected_short += 1
                continue

        completed = item.completed_at or now
        db.add(
            PlayEvent(
                event_id=item.event_id,
                catalog_entry_id=entry.id,
                user_id=user.id,
                listened_ms=item.listened_ms,
                completed_at=completed,
            )
        )
        db.execute(
            update(CatalogEntry)
            .where(CatalogEntry.id == entry.id)
            .values(play_count=CatalogEntry.play_count + 1)
        )

        stat = db.get(UserTrackStat, {"catalog_entry_id": entry.id, "user_id": user.id})
        if stat is None:
            db.add(UserTrackStat(catalog_entry_id=entry.id, user_id=user.id, plays=1, last_played_at=completed))
        else:
            stat.plays += 1
            stat.last_played_at = completed
        accepted += 1

    db.commit()
    return PlayBatchResponse(accepted=accepted, duplicates=duplicates, rejected_short=rejected_short)


@api_router.get("/covers/{cover_hash}/{size}.webp")
def get_immutable_webp_cover(cover_hash: str, size: int) -> Response:
    """Serve content-addressed 96px or 512px WebP cover artwork with 1-year immutable cache headers."""
    if size not in {96, 512} or not _COVER_HASH_RE.match(cover_hash):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Portada no encontrada")
    rel_path = f"covers/{cover_hash}_{size}.webp"
    abs_path = storage.storage_path(rel_path)
    if not abs_path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Portada no encontrada")
    return serve_stored_file(
        abs_path=abs_path,
        rel_path=rel_path,
        media_type="image/webp",
        cache_control="public, max-age=31536000, immutable",
    )
