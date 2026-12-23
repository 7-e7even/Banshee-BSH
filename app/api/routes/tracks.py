"""Indie upload, catalog CRUD, HTTP 206 Range / X-Accel audio delivery, 4-bit motion binary and safe provenance."""

from __future__ import annotations

import shutil
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from app.api.deps import (
    get_current_user,
    get_media_viewer,
    get_visible_entry,
    rate_limit_user,
     serialize_track_card,
    serve_stored_file,
    upload_limiter,
)
from app.api.routes.auth import default_group
from app.api.routes.deezer import serialize_job
from app.core.config import get_settings
from app.core.security import create_media_token
from app.core.utils import sanitize_text, sanitize_token
from app.db.session import get_db
from app.models import (
    PROVIDER_INDIE,
    STATUS_PROCESSING,
    STATUS_QUEUED,
    STATUS_READY,
    AudioBlob,
    CatalogEntry,
    IngestJob,
    User,
    UserTrackStat,
)
from app.schemas import (
    IngestResponse,
    MediaTokenResponse,
    ProvenanceOut,
    TopListenerOut,
    TrackCardOut,
    TrackListOut,
    TrackUpdate,
    Visibility,
    format_play_count,
)
from app.services import clustering, media, pipeline, quota, storage
from app.services.access import can_download_cold_master, can_edit_entry, membership, visible_entries_filter

router = APIRouter(prefix="/api/tracks", tags=["tracks"])


def _escape_like(term: str) -> str:
    """Escape SQL LIKE wildcards (% and _) before substring filtering."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@router.post(
    "/upload",
    response_model=IngestResponse,
    status_code=202,
    dependencies=[Depends(rate_limit_user(upload_limiter))],
)
def upload_indie_track(
    request: Request,
    file: UploadFile = File(...),
    cover: UploadFile | None = File(default=None),
    title: str | None = Form(default=None),
    artist: str | None = Form(default=None),
    album: str | None = Form(default=None),
    isrc: str | None = Form(default=None),
    group_id: str | None = Form(default=None),
    visibility: Visibility = Form(default="group"),
    long_form_approved: bool = Form(default=False),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> IngestResponse:
    """Stage an indie_upload in quarantine on a threadpool thread (quota-free, zero event-loop blocking)."""
    settings = get_settings()
    allow_long = bool(long_form_approved and user.is_admin)

    target_group_id = group_id
    if target_group_id is None and visibility == "group":
        dgrp = default_group(db)
        target_group_id = dgrp.id if dgrp else None
    if target_group_id is not None:
        if not user.is_admin and membership(db, target_group_id, user.id) is None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="No perteneces al grupo seleccionado")

    original_name = file.filename or "indie.bin"
    ext = Path(sanitize_token(original_name)).suffix.lower()
    if ext not in storage.ALLOWED_AUDIO_EXTENSIONS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Extension de archivo de audio no permitida")

    staged_audio = storage.new_quarantine_path(ext, settings)
    staged_cover: Path | None = None
    handed_to_worker = False
    try:
        bytes_written = 0
        with staged_audio.open("wb") as out_handle:
            while True:
                chunk = file.file.read(64 * 1024)
                if not chunk:
                    break
                bytes_written += len(chunk)
                if bytes_written > settings.max_upload_bytes:
                    raise HTTPException(
                        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail="El archivo supera el tamano maximo permitido",
                    )
                out_handle.write(chunk)

        if bytes_written < 32:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Archivo vacio o truncado")

        try:
            storage.validate_audio_signature(staged_audio, ext)
            storage.scan_for_malware(staged_audio, settings)
            probe = media.probe_audio(staged_audio)
            pipeline.enforce_duration_bounds(
                probe.duration_ms,
                is_indie=True,
                long_form_approved=allow_long,
                settings=settings,
            )
        except storage.StorageError as exc:
            raise HTTPException(exc.status_code, detail=str(exc)) from exc
        except (media.MediaError, pipeline.PipelineValidationError) as exc:
            raise HTTPException(422, detail=str(exc)) from exc

        if cover is not None:
            cover_bytes = cover.file.read(settings.max_cover_bytes + 1)
            if len(cover_bytes) > settings.max_cover_bytes:
                raise HTTPException(
                    status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail="La portada supera el tamano maximo permitido",
                )
            if cover_bytes:
                staged_cover = storage.new_quarantine_path(".img", settings)
                staged_cover.write_bytes(cover_bytes)

        clean_title = sanitize_text(title or probe.tags.get("title")) or "Pista Independiente"
        clean_artist = (
            sanitize_text(artist or probe.tags.get("artist") or user.username) or user.username
        )
        clean_album = sanitize_text(album or probe.tags.get("album"))
        clean_isrc = sanitize_text(isrc or probe.tags.get("isrc"), 32)

        entry = CatalogEntry(
            blob_id=None,
            provider=PROVIDER_INDIE,
            external_id=None,
            isrc=clean_isrc,
            title=clean_title,
            artist=clean_artist,
            album=clean_album,
            duration_ms=probe.duration_ms,
            is_indie=True,
            long_form_approved=allow_long,
            owner_user_id=user.id,
            group_id=target_group_id,
            visibility=visibility,
            palette_id=user.palette_id,
            visual_genome=0,
            status=STATUS_PROCESSING,
        )
        db.add(entry)
        db.flush()

        job = IngestJob(
            provider=PROVIDER_INDIE,
            user_id=user.id,
            group_id=target_group_id,
            visibility=visibility,
            hint_title=clean_title,
            hint_artist=clean_artist,
            hint_album=clean_album,
            hint_isrc=clean_isrc,
            staged_upload_path=staged_audio.name,
            staged_cover_path=staged_cover.name if staged_cover else None,
            long_form_approved=allow_long,
            catalog_entry_id=entry.id,
            status=STATUS_QUEUED,
            progress=0,
            stage="En cola",
        )
        db.add(job)
        db.commit()
        db.refresh(job)
        handed_to_worker = True

        worker = getattr(request.app.state, "worker", None)
        if worker is not None:
            worker.wake()

        return IngestResponse(
            status="queued",
            quota_spent=False,
            track_id=entry.id,
            job=serialize_job(job),
            quota=quota.get_quota_status(db, user.id),
        )
    finally:
        file.file.close()
        if cover is not None:
            cover.file.close()
        if not handed_to_worker:
            staged_audio.unlink(missing_ok=True)
            if staged_cover is not None:
                staged_cover.unlink(missing_ok=True)


@router.get("", response_model=TrackListOut)
def list_tracks(
    group_id: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=120),
    provider: str | None = Query(default=None),
    is_indie: bool | None = Query(default=None),
    status_filter: str = Query(default=STATUS_READY, alias="status"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TrackListOut:
    """List visible catalog entries (defaults to ready tracks, prioritizing indie exclusives)."""
    stmt = visible_entries_filter(db, user, select(CatalogEntry))
    if status_filter != "all":
        stmt = stmt.where(CatalogEntry.status == status_filter)
    if group_id:
        stmt = stmt.where(CatalogEntry.group_id == group_id)
    if provider:
        stmt = stmt.where(CatalogEntry.provider == provider)
    if is_indie is not None:
        stmt = stmt.where(CatalogEntry.is_indie.is_(is_indie))
    if q:
        escaped = f"%{_escape_like(q.strip().lower())}%"
        stmt = stmt.where(
            or_(
                func.lower(CatalogEntry.title).like(escaped, escape="\\"),
                func.lower(CatalogEntry.artist).like(escaped, escape="\\"),
                func.lower(func.coalesce(CatalogEntry.album, "")).like(escaped, escape="\\"),
            )
        )

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = list(
        db.scalars(
            stmt.options(joinedload(CatalogEntry.blob))
            .order_by(CatalogEntry.is_indie.desc(), CatalogEntry.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    return TrackListOut(
        count=len(rows),
        total=int(total),
        offset=offset,
        limit=limit,
        tracks=[serialize_track_card(row, row.blob) for row in rows],
    )


@router.get("/{track_id}", response_model=TrackCardOut)
def get_track(entry: CatalogEntry = Depends(get_visible_entry)) -> TrackCardOut:
    """Return catalog entry metadata, genome, palette_id and OPFS audio_sha256 key."""
    return serialize_track_card(entry, entry.blob)


@router.patch("/{track_id}", response_model=TrackCardOut)
def update_track(
    payload: TrackUpdate,
    entry: CatalogEntry = Depends(get_visible_entry),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TrackCardOut:
    """Update track metadata or visibility (owner/admin); long_form_approved restricted to global admins."""
    if not can_edit_entry(entry, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Solo el creador o un administrador puede editar")
    if payload.group_id is not None:
        if not user.is_admin and membership(db, payload.group_id, user.id) is None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="No perteneces al grupo destino")
        entry.group_id = payload.group_id
    if payload.visibility is not None:
        entry.visibility = payload.visibility
    if payload.palette_id is not None:
        entry.palette_id = payload.palette_id
    if payload.title is not None:
        cleaned = sanitize_text(payload.title)
        if cleaned:
            entry.title = cleaned
    if payload.artist is not None:
        cleaned = sanitize_text(payload.artist)
        if cleaned:
            entry.artist = cleaned
    if payload.album is not None:
        entry.album = sanitize_text(payload.album)
    if payload.long_form_approved is not None:
        if not user.is_admin:
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Solo un admin puede aprobar piezas largas")
        entry.long_form_approved = payload.long_form_approved
    db.commit()
    return serialize_track_card(entry, entry.blob)


@router.delete("/{track_id}", status_code=204)
def delete_track(
    entry: CatalogEntry = Depends(get_visible_entry),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Delete a CatalogEntry; unreferenced AudioBlob files are garbage-collected only when refcount reaches 0."""
    if not can_edit_entry(entry, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Solo el creador o un administrador puede eliminar")
    blob_id = entry.blob_id
    db.delete(entry)
    db.flush()

    rels_to_delete: list[str | None] = []
    cold_to_delete: str | None = None
    if blob_id:
        remaining_refs = db.scalar(
            select(func.count()).select_from(CatalogEntry).where(CatalogEntry.blob_id == blob_id)
        ) or 0
        if int(remaining_refs) == 0:
            blob = db.get(AudioBlob, blob_id)
            if blob is not None:
                rels_to_delete = [
                    blob.delivery_rel_path,
                    blob.legacy_aac_rel_path,
                    blob.motion_rel_path,
                ]
                cold_to_delete = blob.cold_master_rel_path
                db.delete(blob)
    db.commit()

    for rel in rels_to_delete:
        storage.delete_stored(rel)
    if cold_to_delete:
        try:
            storage.cold_storage_path(cold_to_delete).unlink(missing_ok=True)
        except storage.StorageError:
            pass
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _compute_next_recommended(db: Session, user: User, exclude_id: str, limit: int = 3) -> list[TrackCardOut]:
    """Resolve up to 3 ready tracks for ahead-of-time intelligent phone prefetching."""
    snap = clustering.read_clusters_snapshot(db)
    rec_items = (snap.get("recommendations") or {}).get(user.id) or []
    candidate_ids = [r["track_id"] for r in rec_items if r.get("track_id") and r["track_id"] != exclude_id]

    cards: list[TrackCardOut] = []
    seen = {exclude_id}
    if candidate_ids:
        stmt = visible_entries_filter(
            db,
            user,
            select(CatalogEntry)
            .options(joinedload(CatalogEntry.blob))
            .where(CatalogEntry.id.in_(candidate_ids), CatalogEntry.status == STATUS_READY),
        )
        by_id = {e.id: e for e in db.scalars(stmt)}
        for cid in candidate_ids:
            if cid in by_id and cid not in seen:
                cards.append(serialize_track_card(by_id[cid], by_id[cid].blob))
                seen.add(cid)
                if len(cards) >= limit:
                    return cards

    fallback_stmt = visible_entries_filter(
        db,
        user,
        select(CatalogEntry)
        .options(joinedload(CatalogEntry.blob))
        .where(CatalogEntry.status == STATUS_READY, CatalogEntry.id.not_in(seen)),
    ).order_by(CatalogEntry.is_indie.desc(), CatalogEntry.play_count.desc(), CatalogEntry.created_at.desc()).limit(limit - len(cards))

    for row in db.scalars(fallback_stmt):
        cards.append(serialize_track_card(row, row.blob))
    return cards


@router.post("/{track_id}/media-token", response_model=MediaTokenResponse)
def issue_media_token(
    entry: CatalogEntry = Depends(get_visible_entry),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MediaTokenResponse:
    """Issue a renewable 20-minute media token with OPFS audio_sha256 key and next_recommended prefetch list."""
    if entry.status != STATUS_READY or entry.blob is None:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="La pista aun se esta preparando")
    settings = get_settings()
    blob = entry.blob
    tok = create_media_token(user.id, entry.id, user.token_version)
    cover_hash = entry.cover_hash or blob.cover_hash
    legacy_url = (
        f"/api/tracks/{entry.id}/stream?t={tok}&legacy_aac=true"
        if blob.legacy_aac_rel_path
        else None
    )
    return MediaTokenResponse(
        token=tok,
        expires_in=settings.media_token_ttl_minutes * 60,
        audio_sha256=blob.delivery_sha256,
        audio_mime=blob.delivery_mime,
        stream_url=f"/api/tracks/{entry.id}/stream?t={tok}",
        legacy_aac_stream_url=legacy_url,
        motion_url=f"/api/tracks/{entry.id}/motion?t={tok}",
        cover_96_url=f"/api/covers/{cover_hash}/96.webp" if cover_hash else None,
        cover_512_url=f"/api/covers/{cover_hash}/512.webp" if cover_hash else None,
        next_recommended=_compute_next_recommended(db, user, exclude_id=entry.id, limit=3),
    )


@router.get("/{track_id}/stream")
def stream_track(
    legacy_aac: bool = Query(default=False),
    viewer: tuple[User, CatalogEntry] = Depends(get_media_viewer),
) -> Response:
    """Deliver pre-prepared single-version audio via Nginx X-Accel-Redirect or HTTP 206 Partial Content."""
    _user, entry = viewer
    blob = entry.blob
    if entry.status != STATUS_READY or blob is None:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="La pista aun no esta lista para reproduccion")

    if legacy_aac and blob.legacy_aac_rel_path:
        rel_path = blob.legacy_aac_rel_path
        mime = "audio/mp4"
    else:
        rel_path = blob.delivery_rel_path
        mime = blob.delivery_mime

    abs_path = storage.storage_path(rel_path)
    if not abs_path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Archivo de audio no encontrado")

    return serve_stored_file(
        abs_path=abs_path,
        rel_path=rel_path,
        media_type=mime,
        cache_control="private, max-age=86400",
    )


@router.get("/{track_id}/motion")
def get_track_motion_binary(
    viewer: tuple[User, CatalogEntry] = Depends(get_media_viewer),
) -> Response:
    """Deliver the compact 4-bit/frame 20 fps BSHM binary motion file with immutable caching."""
    _user, entry = viewer
    blob = entry.blob
    if entry.status != STATUS_READY or blob is None:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Movimiento aun en calculo")

    abs_path = storage.storage_path(blob.motion_rel_path)
    if not abs_path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Archivo BSHM no disponible")

    return serve_stored_file(
        abs_path=abs_path,
        rel_path=blob.motion_rel_path,
        media_type="application/octet-stream",
        cache_control="public, max-age=31536000, immutable",
    )


@router.get("/{track_id}/download")
def download_cold_master(
    entry: CatalogEntry = Depends(get_visible_entry),
    user: User = Depends(get_current_user),
) -> Response:
    """Restricted cold master download available strictly to global admins or the indie_upload owner."""
    if not can_download_cold_master(entry, user):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="La descarga del master original esta restringida al artista creador o administradores",
        )
    blob = entry.blob
    if blob is None or not blob.cold_master_rel_path:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Esta pista no conserva master en archivo frio")

    master_path = storage.cold_storage_path(blob.cold_master_rel_path)
    if not master_path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Master en almacenamiento frio no disponible")

    safe_name = f"{sanitize_token(entry.artist)}_-_{sanitize_token(entry.title)}{master_path.suffix}"
    from fastapi.responses import FileResponse

    return FileResponse(
        path=str(master_path),
        filename=safe_name,
        media_type="application/octet-stream",
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
    )


@router.get("/{track_id}/provenance", response_model=ProvenanceOut)
def get_track_provenance(
    entry: CatalogEntry = Depends(get_visible_entry),
    db: Session = Depends(get_db),
) -> ProvenanceOut:
    """Privacy-preserving provenance: first ingestor alias and Top 5 aggregated listeners (no filenames or logs)."""
    owner = db.get(User, entry.owner_user_id) if entry.owner_user_id else None
    top_rows = db.execute(
        select(User.username, User.palette_id, UserTrackStat.plays)
        .join(User, User.id == UserTrackStat.user_id)
        .where(UserTrackStat.catalog_entry_id == entry.id, User.is_active.is_(True))
        .order_by(UserTrackStat.plays.desc(), UserTrackStat.last_played_at.desc())
        .limit(5)
    ).all()

    plays_total = int(entry.play_count or 0)
    return ProvenanceOut(
        track_id=entry.id,
        provider=entry.provider,
        is_indie=bool(entry.is_indie),
        first_ingestor_alias=owner.username if owner else None,
        first_ingestor_palette_id=(int(owner.palette_id or 0) % 64) if owner else None,
        play_count=plays_total,
        play_count_display=format_play_count(plays_total),
        created_at=entry.created_at,
        top_listeners=[
            TopListenerOut(alias=uname, palette_id=int(pal or 0) % 64, plays=int(pcount))
            for uname, pal, pcount in top_rows
        ],
    )
