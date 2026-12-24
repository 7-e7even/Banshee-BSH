"""Automatic empty-catalog bootstrap seeding from public search metadata into background ingest jobs."""

from __future__ import annotations

import hashlib
import logging
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings, get_settings
from app.core.utils import sanitize_text, utcnow
from app.db.session import SessionLocal
from app.models import (
    PROVIDER_DEEZER,
    STATUS_QUEUED,
    VISIBILITY_PUBLIC,
    CatalogEntry,
    IngestJob,
    SystemSnapshot,
)
from app.services.deezer_client import DeezerClient, DeezerError

log = logging.getLogger("bsh.seed")

SEED_LOCK_SNAPSHOT_KEY = "bootstrap_seed_v1"


def _claim_seed_once(query: str, limit: int) -> bool:
    """Atomically verify the catalog and job queue are empty and claim the one-time bootstrap lock."""
    with SessionLocal() as db:
        entry_count = db.scalar(select(func.count()).select_from(CatalogEntry)) or 0
        job_count = db.scalar(select(func.count()).select_from(IngestJob)) or 0
        if int(entry_count) > 0 or int(job_count) > 0:
            return False
        existing_lock = db.get(SystemSnapshot, SEED_LOCK_SNAPSHOT_KEY)
        if existing_lock is not None:
            return False
        payload = {"status": "claiming", "query": query, "limit": limit, "ts": utcnow().isoformat()}
        etag = hashlib.sha256(f"seed:{query}:{limit}".encode("utf-8")).hexdigest()[:24]
        db.add(SystemSnapshot(key=SEED_LOCK_SNAPSHOT_KEY, payload_json=payload, etag=etag, updated_at=utcnow()))
        try:
            db.commit()
            return True
        except IntegrityError:
            db.rollback()
            return False


def _release_seed_lock_on_empty_failure() -> None:
    """Remove the bootstrap claim if search failed before enqueueing any job so next boot can retry."""
    with SessionLocal() as db:
        job_count = db.scalar(select(func.count()).select_from(IngestJob)) or 0
        if int(job_count) == 0:
            snap = db.get(SystemSnapshot, SEED_LOCK_SNAPSHOT_KEY)
            if snap is not None:
                db.delete(snap)
                db.commit()


def _deduplicate_seed_tracks(items: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Select up to limit distinct tracks avoiding duplicate external IDs or identical normalized titles."""
    chosen: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_titles: set[str] = set()
    for item in items:
        ext_id = str(item.get("external_id") or "").strip()
        title = str(item.get("title") or "").strip()
        artist = str(item.get("artist") or "").strip()
        if not ext_id or ext_id in seen_ids:
            continue
        norm_key = f"{artist.lower()}::{title.lower()}"
        if norm_key in seen_titles:
            continue
        seen_ids.add(ext_id)
        seen_titles.add(norm_key)
        chosen.append(item)
        if len(chosen) >= limit:
            break
    return chosen


def _persist_seed_jobs(tracks: list[dict[str, Any]], query: str) -> list[str]:
    """Insert quota-free public IngestJob rows for the selected seed tracks."""
    enqueued_ids: list[str] = []
    with SessionLocal() as db:
        for item in tracks:
            job = IngestJob(
                provider=PROVIDER_DEEZER,
                user_id=None,
                group_id=None,
                visibility=VISIBILITY_PUBLIC,
                external_id=str(item["external_id"]),
                hint_title=sanitize_text(item.get("title")),
                hint_artist=sanitize_text(item.get("artist")),
                hint_album=sanitize_text(item.get("album")),
                hint_isrc=sanitize_text(item.get("isrc"), 32),
                status=STATUS_QUEUED,
                progress=0,
                stage="Semilla inicial en cola",
            )
            db.add(job)
            db.flush()
            enqueued_ids.append(job.id)

        snap = db.get(SystemSnapshot, SEED_LOCK_SNAPSHOT_KEY)
        payload = {
            "status": "enqueued",
            "query": query,
            "count": len(enqueued_ids),
            "job_ids": enqueued_ids,
            "ts": utcnow().isoformat(),
        }
        etag = hashlib.sha256(f"seeded:{query}:{len(enqueued_ids)}".encode("utf-8")).hexdigest()[:24]
        if snap is None:
            db.add(SystemSnapshot(key=SEED_LOCK_SNAPSHOT_KEY, payload_json=payload, etag=etag, updated_at=utcnow()))
        else:
            snap.payload_json = payload
            snap.etag = etag
            snap.updated_at = utcnow()
        db.commit()
    return enqueued_ids


async def seed_catalog_if_empty(
    deezer_client: DeezerClient | None = None,
    settings: Settings | None = None,
    *,
    force: bool = False,
    override_query: str | None = None,
    override_limit: int | None = None,
) -> list[str]:
    """Search public catalog when BSH starts empty and enqueue the initial 10-20 tracks automatically."""
    cfg = settings or get_settings()
    if not force and not cfg.seed_on_empty_catalog:
        return []

    query = (override_query or cfg.seed_query).strip()
    limit = max(1, min(25, int(override_limit if override_limit is not None else cfg.seed_limit)))
    if not query:
        return []

    if not force:
        claimed = _claim_seed_once(query, limit)
        if not claimed:
            return []

    client = deezer_client or DeezerClient(cfg)
    try:
        candidates = await client.search_public_tracks(
            query,
            min_s=cfg.min_duration_s,
            max_s=cfg.max_duration_s,
        )
    except DeezerError as exc:
        log.warning("Initial catalog seed search failed for '%s': %s", query, exc)
        if not force:
            _release_seed_lock_on_empty_failure()
        return []

    selected = _deduplicate_seed_tracks(candidates, limit=limit)
    if not selected:
        if not force:
            _release_seed_lock_on_empty_failure()
        return []

    job_ids = _persist_seed_jobs(selected, query=query)
    log.info("Enqueued %d initial seed tracks for query '%s'", len(job_ids), query)
    return job_ids
