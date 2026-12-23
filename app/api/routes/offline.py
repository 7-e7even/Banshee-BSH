"""Encrypted offline vault endpoints: device binding, GCM-wrapped licenses and seekable HTTP 206 CTR packages."""

from __future__ import annotations

import base64
import re
import secrets
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from app.api.deps import get_current_user, get_visible_entry
from app.core.config import get_settings
from app.core.security import TOKEN_SCOPE_OFFLINE, TokenError, create_offline_package_token, decode_token
from app.core.utils import sanitize_text, utcnow
from app.db.session import get_db
from app.models import STATUS_READY, AudioBlob, CatalogEntry, User, UserDevice
from app.schemas import (
    DeviceOut,
    DeviceRegisterRequest,
    DeviceRegisterResponse,
    OfflineLicenseBatchRenewRequest,
    OfflineLicenseRequest,
    OfflineLicenseResponse,
)
from app.services import crypto_vault, storage
from app.services.access import can_view_entry

offline_router = APIRouter(prefix="/api/offline", tags=["offline-vault"])
track_offline_router = APIRouter(prefix="/api/tracks", tags=["offline-vault"])

_RANGE_HEADER_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _parse_byte_range(range_header: str | None, total_size: int) -> tuple[int, int, bool]:
    """Parse an HTTP Range header against total_size; return (start, end, is_partial)."""
    if total_size <= 0:
        raise HTTPException(status.HTTP_416_REQUEST_RANGE_NOT_SATISFIABLE, detail="Empty asset")
    if not range_header:
        return 0, total_size - 1, False
    match = _RANGE_HEADER_RE.match(range_header.strip())
    if not match:
        raise HTTPException(status.HTTP_416_REQUEST_RANGE_NOT_SATISFIABLE, detail="Malformed Range header")
    start_s, end_s = match.groups()
    if not start_s and not end_s:
        raise HTTPException(status.HTTP_416_REQUEST_RANGE_NOT_SATISFIABLE, detail="Empty Range bounds")

    if not start_s:
        suffix_len = int(end_s)
        if suffix_len <= 0:
            raise HTTPException(status.HTTP_416_REQUEST_RANGE_NOT_SATISFIABLE, detail="Invalid suffix Range")
        start = max(0, total_size - suffix_len)
        end = total_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else (total_size - 1)

    if start >= total_size or end < start:
        raise HTTPException(
            status.HTTP_416_REQUEST_RANGE_NOT_SATISFIABLE,
            detail="Requested Range Not Satisfiable",
            headers={"Content-Range": f"bytes */{total_size}"},
        )
    return start, min(end, total_size - 1), True


def _derive_motion_iv_prefix(master_secret: str, delivery_sha256: str) -> bytes:
    """Derive a domain-separated 8-byte CTR IV prefix for encrypting the track's .bshm motion binary."""
    return crypto_vault.hkdf_sha256(
        master_secret.encode("utf-8"),
        bytes.fromhex(delivery_sha256),
        b"bsh-vault-motion-iv-v1",
        length=8,
    )


def _mint_license_for_entry(
    *,
    user: User,
    device: UserDevice,
    entry: CatalogEntry,
    blob: AudioBlob,
) -> OfflineLicenseResponse:
    """Build a device-bound AES-256-GCM wrapped offline license and opaque download URLs."""
    settings = get_settings()
    dwk = crypto_vault.derive_device_wrapping_key(
        settings.secret_key,
        device.id,
        device.key_salt_hex,
        user.id,
    )
    cek, audio_iv = crypto_vault.derive_blob_cek_and_iv_prefix(settings.secret_key, blob.delivery_sha256)
    motion_iv = _derive_motion_iv_prefix(settings.secret_key, blob.delivery_sha256)

    aad_str = f"{user.id}:{device.id}:{entry.id}:{blob.delivery_sha256}"
    wrapped_bytes = crypto_vault.aes256_gcm_wrap(
        dwk,
        cek + audio_iv + motion_iv,
        aad=aad_str.encode("utf-8"),
    )
    wrapped_b64 = base64.urlsafe_b64encode(wrapped_bytes).decode("ascii")

    opaque_audio = crypto_vault.compute_opaque_vault_filename(dwk, blob.delivery_sha256)
    opaque_motion = crypto_vault.compute_opaque_vault_filename(dwk, f"motion:{blob.delivery_sha256}")

    pkg_token = create_offline_package_token(user.id, entry.id, device.id, user.token_version)
    expires_at = utcnow() + timedelta(days=settings.offline_license_ttl_days)

    return OfflineLicenseResponse(
        track_id=entry.id,
        device_id=device.id,
        opaque_filename=opaque_audio,
        opaque_motion_filename=opaque_motion,
        wrapped_key_material_b64=wrapped_b64,
        aad_context=aad_str,
        audio_mime=blob.delivery_mime,
        plaintext_sha256=blob.delivery_sha256,
        plaintext_size_bytes=int(blob.delivery_size_bytes),
        encrypted_audio_url=f"/api/tracks/{entry.id}/offline-package?t={pkg_token}&asset=audio",
        encrypted_motion_url=f"/api/tracks/{entry.id}/offline-package?t={pkg_token}&asset=motion",
        license_expires_at=expires_at,
    )


@offline_router.post("/devices/register", response_model=DeviceRegisterResponse, status_code=201)
def register_offline_device(
    payload: DeviceRegisterRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> DeviceRegisterResponse:
    """Register a mobile device and deliver its 32-byte DWK once for hardware sealing in Android Keystore."""
    settings = get_settings()
    active_count = db.scalar(
        select(func.count())
        .select_from(UserDevice)
        .where(UserDevice.user_id == user.id, UserDevice.is_active.is_(True))
    ) or 0
    if int(active_count) >= settings.max_devices_per_user:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"Alcanzaste el maximo de {settings.max_devices_per_user} dispositivos offline activos",
        )

    clean_name = sanitize_text(payload.device_name, 80) or "Android BSH"
    salt_hex = secrets.token_hex(32)
    device = UserDevice(
        user_id=user.id,
        device_name=clean_name,
        platform=payload.platform,
        key_salt_hex=salt_hex,
        is_active=True,
    )
    db.add(device)
    db.commit()
    db.refresh(device)

    dwk = crypto_vault.derive_device_wrapping_key(settings.secret_key, device.id, salt_hex, user.id)
    dwk_b64 = base64.urlsafe_b64encode(dwk).decode("ascii")
    return DeviceRegisterResponse(
        device=DeviceOut.model_validate(device),
        device_wrapping_key_b64=dwk_b64,
    )


@offline_router.get("/devices", response_model=list[DeviceOut])
def list_my_offline_devices(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[UserDevice]:
    """List active and revoked offline devices belonging to the authenticated user."""
    return list(
        db.scalars(select(UserDevice).where(UserDevice.user_id == user.id).order_by(UserDevice.created_at.desc()))
    )


@offline_router.delete("/devices/{device_id}", status_code=204)
def revoke_offline_device(
    device_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Revoke a registered device so it can no longer download encrypted packages or renew licenses."""
    device = db.get(UserDevice, device_id)
    if device is None or device.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Dispositivo no encontrado")
    device.is_active = False
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@track_offline_router.post("/{track_id}/offline-license", response_model=OfflineLicenseResponse)
def issue_offline_track_license(
    payload: OfflineLicenseRequest,
    entry: CatalogEntry = Depends(get_visible_entry),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OfflineLicenseResponse:
    """Issue a device-bound AES-256-GCM wrapped CEK license and opaque encrypted download URLs."""
    if entry.status != STATUS_READY or entry.blob is None:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="La pista aun no esta lista para guardado offline")

    device = db.get(UserDevice, payload.device_id)
    if device is None or device.user_id != user.id or not device.is_active:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Dispositivo offline invalido o revocado")

    device.last_used_at = utcnow()
    db.commit()
    return _mint_license_for_entry(user=user, device=device, entry=entry, blob=entry.blob)


@offline_router.post("/licenses/renew", response_model=list[OfflineLicenseResponse])
def renew_offline_licenses_batch(
    payload: OfflineLicenseBatchRenewRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[OfflineLicenseResponse]:
    """Batch-renew offline licenses for an active device in a single request upon reconnecting."""
    device = db.get(UserDevice, payload.device_id)
    if device is None or device.user_id != user.id or not device.is_active:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Dispositivo offline invalido o revocado")

    entries = list(
        db.scalars(
            select(CatalogEntry)
            .options(joinedload(CatalogEntry.blob))
            .where(CatalogEntry.id.in_(payload.track_ids), CatalogEntry.status == STATUS_READY)
        )
    )
    renewed: list[OfflineLicenseResponse] = []
    for entry in entries:
        if entry.blob is not None and can_view_entry(db, entry, user):
            renewed.append(_mint_license_for_entry(user=user, device=device, entry=entry, blob=entry.blob))

    device.last_used_at = utcnow()
    db.commit()
    return renewed


@track_offline_router.get("/{track_id}/offline-package")
def stream_encrypted_offline_package(
    track_id: str,
    request: Request,
    t: str = Query(..., description="Device-bound offline package token"),
    asset: Literal["audio", "motion"] = Query(default="audio"),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Stream headerless AES-256-CTR ciphertext with HTTP 206 Range support for opaque mobile storage."""
    try:
        claims = decode_token(t, TOKEN_SCOPE_OFFLINE)
    except TokenError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Token offline invalido o expirado") from exc

    if claims.get("trk") != track_id:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Token offline no corresponde a esta pista")

    user = db.get(User, str(claims["sub"]))
    if user is None or not user.is_active or int(claims["ver"]) != int(user.token_version):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Sesion revocada")

    device = db.get(UserDevice, str(claims.get("dev") or ""))
    if device is None or device.user_id != user.id or not device.is_active:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Dispositivo revocado")

    entry = db.get(CatalogEntry, track_id)
    if entry is None or entry.status != STATUS_READY or entry.blob is None or not can_view_entry(db, entry, user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Pista no disponible")

    blob = entry.blob
    settings = get_settings()
    cek, audio_iv = crypto_vault.derive_blob_cek_and_iv_prefix(settings.secret_key, blob.delivery_sha256)

    if asset == "motion":
        source_path = storage.storage_path(blob.motion_rel_path, settings)
        iv_prefix = _derive_motion_iv_prefix(settings.secret_key, blob.delivery_sha256)
    else:
        source_path = storage.storage_path(blob.delivery_rel_path, settings)
        iv_prefix = audio_iv

    if not source_path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Recurso no disponible en almacenamiento")

    total_size = source_path.stat().st_size
    start_byte, end_byte, is_partial = _parse_byte_range(request.headers.get("range"), total_size)
    content_length = end_byte - start_byte + 1

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if is_partial:
        headers["Content-Range"] = f"bytes {start_byte}-{end_byte}/{total_size}"

    return StreamingResponse(
        crypto_vault.stream_encrypted_file_range(
            source_path,
            key_32=cek,
            iv_prefix_8=iv_prefix,
            start_byte=start_byte,
            end_byte=end_byte,
        ),
        status_code=status.HTTP_206_PARTIAL_CONTENT if is_partial else status.HTTP_200_OK,
        media_type="application/octet-stream",
        headers=headers,
    )
