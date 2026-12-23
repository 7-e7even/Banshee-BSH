"""FastAPI dependencies: versioned JWT verification, self-pruning rate limiters, X-Accel offload and card serializers."""

from __future__ import annotations

import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, Response
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import TOKEN_SCOPE_ACCESS, TOKEN_SCOPE_MEDIA, TokenError, decode_token
from app.db.session import get_db
from app.models import AudioBlob, CatalogEntry, User
from app.schemas import TrackCardOut, format_play_count
from app.services.access import can_view_entry

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/token", auto_error=False)


def _unauthorized(detail: str = "Not authenticated") -> HTTPException:
    """Construct a standard 401 Bearer challenge error."""
    return HTTPException(status.HTTP_401_UNAUTHORIZED, detail=detail, headers={"WWW-Authenticate": "Bearer"})


def _load_verified_token_user(db: Session, user_id: str, token_version: int) -> User:
    """Load user and ensure account is active and token_version matches (instant JWT revocation)."""
    user = db.get(User, user_id)
    if user is None or not user.is_active:
        raise _unauthorized("Account not found or disabled")
    if int(token_version) != int(user.token_version):
        raise _unauthorized("Session has been revoked")
    return user


def get_current_user(token: str | None = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> User:
    """Authenticate an API caller via Bearer access token."""
    if not token:
        raise _unauthorized()
    try:
        claims = decode_token(token, TOKEN_SCOPE_ACCESS)
    except TokenError as exc:
        raise _unauthorized("Invalid or expired token") from exc
    return _load_verified_token_user(db, str(claims["sub"]), int(claims["ver"]))


def require_admin(user: User = Depends(get_current_user)) -> User:
    """Require global administrator privileges."""
    if not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Administrator privileges required")
    return user


def get_visible_entry(
    track_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CatalogEntry:
    """Load a CatalogEntry visible to the caller or return 404."""
    entry = db.get(CatalogEntry, track_id)
    if entry is None or not can_view_entry(db, entry, user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Track not found")
    return entry


def get_media_viewer(
    track_id: str,
    t: str | None = Query(default=None, description="Short-lived track-bound media token"),
    token: str | None = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> tuple[User, CatalogEntry]:
    """Authorize audio or motion binary reads via Bearer token or renewable ?t= media token."""
    if token:
        try:
            claims = decode_token(token, TOKEN_SCOPE_ACCESS)
        except TokenError as exc:
            raise _unauthorized("Invalid or expired token") from exc
        user = _load_verified_token_user(db, str(claims["sub"]), int(claims["ver"]))
    elif t:
        try:
            claims = decode_token(t, TOKEN_SCOPE_MEDIA)
        except TokenError as exc:
            raise _unauthorized("Invalid or expired media token") from exc
        if claims.get("trk") != track_id:
            raise _unauthorized("Media token is bound to another track")
        user = _load_verified_token_user(db, str(claims["sub"]), int(claims["ver"]))
    else:
        raise _unauthorized()

    entry = db.get(CatalogEntry, track_id)
    if entry is None or not can_view_entry(db, entry, user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Track not found")
    return user, entry


def client_ip(request: Request) -> str:
    """Extract client IP, honoring X-Forwarded-For only when immediate peer is in trusted_proxy_ips."""
    peer = request.client.host if request.client else "unknown"
    trusted = {ip.strip() for ip in get_settings().trusted_proxy_ips.split(",") if ip.strip()}
    if "*" in trusted or peer in trusted:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            first_hop = forwarded.split(",")[0].strip()
            if first_hop:
                return first_hop
    return peer


class SlidingWindowLimiter:
    """Thread-safe sliding-window rate limiter with periodic garbage collection of expired keys."""

    def __init__(self, name: str, max_requests: int, window_seconds: int = 60) -> None:
        """Configure limiter window and request budget."""
        self.name = name
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._last_gc = time.monotonic()

    def check(self, subject_key: str) -> None:
        """Record a hit for subject_key or raise HTTP 429 if budget is exhausted."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        full_key = f"{self.name}:{subject_key}"
        with self._lock:
            if now - self._last_gc >= self.window_seconds:
                self._prune_expired_locked(cutoff)
                self._last_gc = now
            bucket = self._hits.get(full_key)
            if bucket is None:
                bucket = deque()
                self._hits[full_key] = bucket
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_requests:
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Limite de peticiones excedido; intenta en unos segundos",
                )
            bucket.append(now)

    def _prune_expired_locked(self, cutoff: float) -> None:
        """Delete empty or expired subject keys to bound memory growth."""
        stale_keys = []
        for key, bucket in self._hits.items():
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                stale_keys.append(key)
        for key in stale_keys:
            self._hits.pop(key, None)

    def reset(self) -> None:
        """Clear all state (used in tests)."""
        with self._lock:
            self._hits.clear()


auth_limiter = SlidingWindowLimiter("auth", max_requests=20, window_seconds=60)
otp_limiter = SlidingWindowLimiter("otp", max_requests=8, window_seconds=60)
ingest_limiter = SlidingWindowLimiter("ingest", max_requests=15, window_seconds=60)
upload_limiter = SlidingWindowLimiter("upload", max_requests=10, window_seconds=60)
search_limiter = SlidingWindowLimiter("search", max_requests=40, window_seconds=60)
phase2_limiter = SlidingWindowLimiter("phase2", max_requests=30, window_seconds=60)

ALL_LIMITERS = (auth_limiter, otp_limiter, ingest_limiter, upload_limiter, search_limiter, phase2_limiter)


def reset_all_limiters() -> None:
    """Reset every active rate limiter (used in test suites)."""
    for lim in ALL_LIMITERS:
        lim.reset()


def rate_limit_ip(limiter: SlidingWindowLimiter):
    """Build a FastAPI dependency throttling by client IP."""
    def _dep(request: Request) -> None:
        limiter.check(client_ip(request))

    return _dep


def rate_limit_user(limiter: SlidingWindowLimiter):
    """Build a FastAPI dependency throttling by authenticated user ID."""
    def _dep(user: User = Depends(get_current_user)) -> None:
        limiter.check(user.id)

    return _dep


def serve_stored_file(
    *,
    abs_path: Path,
    rel_path: str,
    media_type: str,
    cache_control: str,
    download_filename: str | None = None,
) -> Response:
    """Offload static file delivery to Nginx X-Accel-Redirect when configured, or serve with HTTP 206 Range."""
    settings = get_settings()
    headers = {
        "Cache-Control": cache_control,
        "X-Content-Type-Options": "nosniff",
        "Accept-Ranges": "bytes",
    }
    if download_filename:
        headers["Content-Disposition"] = f'attachment; filename="{download_filename}"'

    accel_prefix = settings.nginx_accel_prefix.strip().rstrip("/")
    if accel_prefix:
        encoded_rel = "/".join(quote(part) for part in rel_path.lstrip("/").split("/"))
        headers["X-Accel-Redirect"] = f"{accel_prefix}/{encoded_rel}"
        headers["Content-Type"] = media_type
        return Response(status_code=status.HTTP_200_OK, headers=headers)

    return FileResponse(
        path=str(abs_path),
        media_type=media_type,
        filename=download_filename,
        headers=headers,
    )


def serialize_track_card(entry: CatalogEntry, blob: AudioBlob | None = None) -> TrackCardOut:
    """Convert a CatalogEntry and optional AudioBlob into a compact TrackCardOut."""
    resolved_blob = blob if blob is not None else entry.blob
    cover_hash = entry.cover_hash or (resolved_blob.cover_hash if resolved_blob else None)
    return TrackCardOut(
        id=entry.id,
        provider=entry.provider,
        external_id=entry.external_id,
        isrc=entry.isrc,
        title=entry.title,
        artist=entry.artist,
        album=entry.album,
        duration_ms=entry.duration_ms or (resolved_blob.duration_ms if resolved_blob else None),
        is_indie=bool(entry.is_indie),
        long_form_approved=bool(entry.long_form_approved),
        owner_user_id=entry.owner_user_id,
        group_id=entry.group_id,
        visibility=entry.visibility,
        palette_id=int(entry.palette_id or 0) % 64,
        visual_genome=int(entry.visual_genome or 0),
        audio_sha256=resolved_blob.delivery_sha256 if resolved_blob else None,
        audio_mime=resolved_blob.delivery_mime if resolved_blob else None,
        audio_size_bytes=resolved_blob.delivery_size_bytes if resolved_blob else None,
        cover_96_url=f"/api/covers/{cover_hash}/96.webp" if cover_hash else None,
        cover_512_url=f"/api/covers/{cover_hash}/512.webp" if cover_hash else None,
        play_count=int(entry.play_count or 0),
        play_count_display=format_play_count(int(entry.play_count or 0)),
        status=entry.status,
        created_at=entry.created_at,
    )
