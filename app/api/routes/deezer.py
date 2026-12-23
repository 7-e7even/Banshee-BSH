"""External ingest endpoints (/api/deezer/ingest, /api/youtube/ingest) and daily chip quota status."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, ingest_limiter, rate_limit_user
from app.api.routes.auth import default_group
from app.core.utils import sanitize_text
from app.db.session import get_db
from app.models import (
    PROVIDER_DEEZER,
    PROVIDER_YOUTUBE,
    STATUS_PROCESSING,
    STATUS_QUEUED,
    STATUS_READY,
    CatalogEntry,
    IngestJob,
    User,
)
from app.schemas import ExternalIngestRequest, IngestResponse, JobOut, QuotaStatusOut
from app.services import quota
from app.services.access import can_view_entry, membership
from app.services.deezer_client import DeezerError, parse_track_id
from app.services.providers import ProviderError, parse_youtube_id

deezer_router = APIRouter(prefix="/api/deezer", tags=["ingest"])
youtube_router = APIRouter(prefix="/api/youtube", tags=["ingest"])
quota_router = APIRouter(prefix="/api/quota", tags=["ingest"])


def serialize_job(job: IngestJob) -> JobOut:
    """Serialize an IngestJob with sanitized public error and 0-100 progress."""
    return JobOut(
        id=job.id,
        provider=job.provider,
        status=job.status,
        progress=int(job.progress or 0),
        stage=job.stage,
        track_id=job.catalog_entry_id,
        error=job.public_error,
        created_at=job.created_at,
        updated_at=job.updated_at,
    )


def _wake_worker(request: Request) -> None:
    """Signal the embedded worker if enabled in single-process local mode."""
    worker = getattr(request.app.state, "worker", None)
    if worker is not None:
        worker.wake()


def _enqueue_external_ingest(
    *,
    provider: str,
    external_id: str,
    payload: ExternalIngestRequest,
    request: Request,
    user: User,
    db: Session,
) -> IngestResponse:
    """Deduplicate by (provider, external_id) without spending a chip, or reserve 1 chip atomically and queue."""
    target_group_id = payload.group_id
    if target_group_id is None and payload.visibility == "group":
        dgrp = default_group(db)
        target_group_id = dgrp.id if dgrp else None
    if target_group_id is not None:
        if not user.is_admin and membership(db, target_group_id, user.id) is None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="No perteneces al grupo seleccionado")

    existing_entries = list(
        db.scalars(
            select(CatalogEntry).where(
                CatalogEntry.provider == provider,
                CatalogEntry.external_id == external_id,
                CatalogEntry.status == STATUS_READY,
                CatalogEntry.blob_id.is_not(None),
            )
        )
    )
    for entry in existing_entries:
        if can_view_entry(db, entry, user):
            return IngestResponse(
                status="exists",
                quota_spent=False,
                track_id=entry.id,
                job=None,
                quota=quota.get_quota_status(db, user.id),
            )

    if existing_entries:
        donor = existing_entries[0]
        cloned = CatalogEntry(
            blob_id=donor.blob_id,
            provider=provider,
            external_id=external_id,
            isrc=donor.isrc or sanitize_text(payload.isrc, 32),
            title=sanitize_text(payload.title) or donor.title,
            artist=sanitize_text(payload.artist) or donor.artist,
            album=sanitize_text(payload.album) or donor.album,
            duration_ms=donor.duration_ms,
            is_indie=False,
            owner_user_id=user.id,
            group_id=target_group_id,
            visibility=payload.visibility,
            palette_id=donor.palette_id,
            visual_genome=donor.visual_genome,
            cover_hash=donor.cover_hash,
            status=STATUS_READY,
        )
        db.add(cloned)
        db.commit()
        return IngestResponse(
            status="exists",
            quota_spent=False,
            track_id=cloned.id,
            job=None,
            quota=quota.get_quota_status(db, user.id),
        )

    active_job = db.scalar(
        select(IngestJob).where(
            IngestJob.provider == provider,
            IngestJob.external_id == external_id,
            IngestJob.status.in_([STATUS_QUEUED, STATUS_PROCESSING]),
        )
    )
    if active_job is not None:
        return IngestResponse(
            status="in_progress",
            quota_spent=False,
            track_id=active_job.catalog_entry_id,
            job=serialize_job(active_job),
            quota=quota.get_quota_status(db, user.id),
        )

    job = IngestJob(
        provider=provider,
        user_id=user.id,
        group_id=target_group_id,
        visibility=payload.visibility,
        external_id=external_id,
        hint_title=sanitize_text(payload.title),
        hint_artist=sanitize_text(payload.artist),
        hint_album=sanitize_text(payload.album),
        hint_isrc=sanitize_text(payload.isrc, 32),
        status=STATUS_QUEUED,
        progress=0,
        stage="En cola",
    )
    db.add(job)
    db.flush()

    try:
        _reservation, quota_after = quota.reserve_chip_for_job(
            db,
            user_id=user.id,
            provider=provider,
            job_id=job.id,
        )
    except quota.QuotaExhaustedError as exc:
        db.rollback()
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "message": "Agotaste tus 3 fichas diarias de ingesta externa",
                "resets_at": exc.quota.resets_at.isoformat(),
            },
        ) from exc

    db.commit()
    db.refresh(job)
    _wake_worker(request)
    return IngestResponse(
        status="queued",
        quota_spent=True,
        track_id=None,
        job=serialize_job(job),
        quota=quota_after,
    )


@quota_router.get("", response_model=QuotaStatusOut)
def get_my_quota(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> QuotaStatusOut:
    """Return remaining daily external chips and exact resets_at timestamp for phone countdown."""
    return quota.get_quota_status(db, user.id)


@deezer_router.post(
    "/ingest",
    response_model=IngestResponse,
    status_code=202,
    dependencies=[Depends(rate_limit_user(ingest_limiter))],
)
def ingest_deezer_track(
    payload: ExternalIngestRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> IngestResponse:
    """Enqueue a Deezer track download, reusing ready/active items free of quota cost."""
    try:
        music_id = parse_track_id(payload.url_or_id)
    except DeezerError as exc:
        raise HTTPException(exc.status_code, detail=str(exc)) from exc
    return _enqueue_external_ingest(
        provider=PROVIDER_DEEZER,
        external_id=music_id,
        payload=payload,
        request=request,
        user=user,
        db=db,
    )


@youtube_router.post(
    "/ingest",
    response_model=IngestResponse,
    status_code=202,
    dependencies=[Depends(rate_limit_user(ingest_limiter))],
)
def ingest_youtube_audio(
    payload: ExternalIngestRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> IngestResponse:
    """Enqueue an isolated yt-dlp YouTube audio ingest, reusing ready/active items free of quota cost."""
    try:
        video_id = parse_youtube_id(payload.url_or_id)
    except ProviderError as exc:
        raise HTTPException(exc.status_code, detail=str(exc)) from exc
    return _enqueue_external_ingest(
        provider=PROVIDER_YOUTUBE,
        external_id=video_id,
        payload=payload,
        request=request,
        user=user,
        db=db,
    )
