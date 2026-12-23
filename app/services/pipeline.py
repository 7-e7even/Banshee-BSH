"""Single-pass worker media pipeline separating CAS AudioBlobs from user/group CatalogEntries."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.utils import new_id, sanitize_text
from app.models import (
    PROVIDER_INDIE,
    STATUS_FAILED,
    STATUS_READY,
    AudioBlob,
    CatalogEntry,
    IngestJob,
)
from app.services import analysis, media, storage
from app.services.providers import AcquiredMedia

log = logging.getLogger("bsh.pipeline")


class PipelineValidationError(Exception):
    """Raised when an audio file violates signature, malware or server-measured duration rules."""


def enforce_duration_bounds(
    duration_ms: int,
    *,
    is_indie: bool,
    long_form_approved: bool,
    settings: Settings,
) -> None:
    """Enforce server-measured [60s, 600s] duration filter with admin exception for long indie works."""
    duration_s = duration_ms / 1000.0
    if duration_s < settings.min_duration_s:
        raise PipelineValidationError(
            f"La pista dura {int(duration_s)}s; el minimo permitido es {settings.min_duration_s}s"
        )
    max_allowed = (
        settings.max_indie_approved_duration_s
        if (is_indie and long_form_approved)
        else settings.max_duration_s
    )
    if duration_s > max_allowed:
        raise PipelineValidationError(
            f"La pista dura {int(duration_s)}s; el maximo permitido es {max_allowed}s"
        )


def process_acquired_media(
    db: Session,
    *,
    job: IngestJob,
    acquired: AcquiredMedia,
    workdir: Path,
    progress_cb: Callable[[int, str], None] | None = None,
    settings: Settings | None = None,
) -> CatalogEntry:
    """Validate, deduplicate or encode once into AudioBlob, then link and activate the CatalogEntry."""
    cfg = settings or get_settings()
    report = progress_cb or (lambda _pct, _stage: None)
    is_indie = job.provider == PROVIDER_INDIE

    report(25, "Verificando integridad")
    ext = acquired.audio_path.suffix.lower()
    try:
        storage.validate_audio_signature(acquired.audio_path, ext)
        storage.scan_for_malware(acquired.audio_path, cfg)
        probe = media.probe_audio(acquired.audio_path)
    except (storage.StorageError, media.MediaError) as exc:
        raise PipelineValidationError(str(exc)) from exc

    enforce_duration_bounds(
        probe.duration_ms,
        is_indie=is_indie,
        long_form_approved=job.long_form_approved,
        settings=cfg,
    )

    source_sha256 = storage.compute_sha256(acquired.audio_path)
    blob = db.scalar(select(AudioBlob).where(AudioBlob.sha256_hash == source_sha256))

    if blob is None:
        blob = _build_new_audio_blob(
            db=db,
            acquired=acquired,
            probe=probe,
            source_sha256=source_sha256,
            workdir=workdir,
            report=report,
            cfg=cfg,
        )
    else:
        report(85, "Reutilizando bloque verificado")
        if acquired.keep_cold_master and not blob.cold_master_rel_path:
            blob.cold_master_rel_path = storage.archive_cold_master(
                acquired.audio_path, source_sha256, ext, settings=cfg
            )

    entry = db.get(CatalogEntry, job.catalog_entry_id) if job.catalog_entry_id else None
    title = sanitize_text(job.hint_title or probe.tags.get("title")) or "Pista Sin Titulo"
    artist = (
        sanitize_text(job.hint_artist or probe.tags.get("artist") or probe.tags.get("album_artist"))
        or "Artista Desconocido"
    )
    album = sanitize_text(job.hint_album or probe.tags.get("album"))
    isrc = sanitize_text(job.hint_isrc or probe.tags.get("isrc"), 32)

    if entry is None:
        entry = CatalogEntry(
            blob_id=blob.id,
            provider=job.provider,
            external_id=job.external_id,
            isrc=isrc,
            title=title,
            artist=artist,
            album=album,
            duration_ms=blob.duration_ms,
            is_indie=is_indie,
            long_form_approved=job.long_form_approved,
            owner_user_id=job.user_id,
            group_id=job.group_id,
            visibility=job.visibility,
            palette_id=blob.palette_id,
            visual_genome=blob.visual_genome,
            cover_hash=blob.cover_hash,
            status=STATUS_READY,
        )
        db.add(entry)
    else:
        entry.blob_id = blob.id
        entry.title = title
        entry.artist = artist
        entry.album = album
        entry.isrc = isrc or entry.isrc
        entry.duration_ms = blob.duration_ms
        entry.palette_id = blob.palette_id
        entry.visual_genome = blob.visual_genome
        entry.cover_hash = blob.cover_hash
        entry.status = STATUS_READY

    db.commit()
    db.refresh(entry)
    return entry


def _build_new_audio_blob(
    *,
    db: Session,
    acquired: AcquiredMedia,
    probe: media.AudioProbe,
    source_sha256: str,
    workdir: Path,
    report: Callable[[int, str], None],
    cfg: Settings,
) -> AudioBlob:
    """Create a fresh AudioBlob: single delivery file, optional legacy AAC, WebP covers, 4-bit motion and genome."""
    blob_id = new_id("blb")
    promoted_rels: list[str] = []
    try:
        report(45, "Preparando audio")
        prepared = media.prepare_single_delivery_audio(acquired.audio_path, workdir, blob_id, probe)
        delivery_sha256 = storage.compute_sha256(prepared.path)
        delivery_size = prepared.path.stat().st_size
        delivery_rel = f"audio/{blob_id[4:6]}/{blob_id}{prepared.extension}"
        storage.promote_file(prepared.path, delivery_rel, copy=False, settings=cfg)
        promoted_rels.append(delivery_rel)

        legacy_aac_rel: str | None = None
        if cfg.ios_legacy_aac and prepared.codec != "aac":
            aac_stage = workdir / f"{blob_id}_legacy.m4a"
            media.build_legacy_aac_m4a(acquired.audio_path, aac_stage)
            legacy_aac_rel = f"legacy_aac/{blob_id[4:6]}/{blob_id}.m4a"
            storage.promote_file(aac_stage, legacy_aac_rel, copy=False, settings=cfg)
            promoted_rels.append(legacy_aac_rel)

        report(65, "Procesando portada WebP")
        raw_cover_bytes = acquired.cover_bytes
        if raw_cover_bytes is None and probe.has_cover:
            extracted_png = workdir / "embedded_cover.png"
            if media.extract_embedded_cover(acquired.audio_path, extracted_png):
                raw_cover_bytes = extracted_png.read_bytes()

        cover_hash: str | None = None
        cover_96_rel: str | None = None
        cover_512_rel: str | None = None
        matched_palette: int | None = None

        if raw_cover_bytes:
            try:
                cover_hash, webp_96, webp_512, matched_palette = analysis.render_webp_covers(raw_cover_bytes)
                cover_96_rel = f"covers/{cover_hash}_96.webp"
                cover_512_rel = f"covers/{cover_hash}_512.webp"
                storage.write_bytes_atomic(cover_96_rel, webp_96, settings=cfg)
                storage.write_bytes_atomic(cover_512_rel, webp_512, settings=cfg)
                promoted_rels.extend([cover_96_rel, cover_512_rel])
            except Exception as exc:
                log.warning("Cover sanitization skipped for %s: %s", blob_id, exc)
                cover_hash = None
                cover_96_rel = None
                cover_512_rel = None

        report(80, "Calculando movimiento 4-bit y genoma")
        samples = media.decode_pcm_mono(
            acquired.audio_path,
            sample_rate=cfg.analysis_sample_rate,
            max_seconds=cfg.max_indie_approved_duration_s,
        )
        motion_bytes, motion_frames, traits = analysis.compute_motion_binary(
            samples,
            sample_rate=cfg.analysis_sample_rate,
            fps=cfg.motion_fps,
        )
        motion_rel = f"motion/{blob_id[4:6]}/{blob_id}.bshm"
        storage.write_bytes_atomic(motion_rel, motion_bytes, settings=cfg)
        promoted_rels.append(motion_rel)

        genome, palette_id = analysis.compute_visual_genome(
            source_sha256,
            traits,
            preferred_palette_id=matched_palette,
        )

        cold_master_rel: str | None = None
        if acquired.keep_cold_master:
            cold_master_rel = storage.archive_cold_master(
                acquired.audio_path,
                source_sha256,
                acquired.audio_path.suffix.lower(),
                settings=cfg,
            )

        blob = AudioBlob(
            id=blob_id,
            sha256_hash=source_sha256,
            delivery_sha256=delivery_sha256,
            delivery_rel_path=delivery_rel,
            delivery_mime=prepared.mime_type,
            delivery_codec=prepared.codec,
            delivery_bitrate_kbps=prepared.bitrate_kbps,
            delivery_size_bytes=delivery_size,
            legacy_aac_rel_path=legacy_aac_rel,
            cold_master_rel_path=cold_master_rel,
            duration_ms=probe.duration_ms,
            bpm=traits.get("bpm"),
            visual_genome=genome,
            palette_id=palette_id,
            motion_rel_path=motion_rel,
            motion_frames=motion_frames,
            cover_hash=cover_hash,
            cover_96_rel_path=cover_96_rel,
            cover_512_rel_path=cover_512_rel,
        )
        db.add(blob)
        db.flush()
        return blob
    except Exception:
        for rel in promoted_rels:
            storage.delete_stored(rel, settings=cfg)
        raise


def purge_failed_job_artifacts(db: Session, job: IngestJob, settings: Settings | None = None) -> None:
    """Remove staged quarantine files and mark or clean failed catalog entries without leaving orphan bytes."""
    cfg = settings or get_settings()
    for rel_attr in (job.staged_upload_path, job.staged_cover_path):
        if rel_attr:
            try:
                storage.resolve_safe_path(cfg.quarantine_root, rel_attr).unlink(missing_ok=True)
            except storage.StorageError:
                pass
    if job.catalog_entry_id:
        entry = db.get(CatalogEntry, job.catalog_entry_id)
        if entry is not None and entry.blob_id is None:
            entry.status = STATUS_FAILED
            db.commit()
