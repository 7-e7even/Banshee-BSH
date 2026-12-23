"""Argon2id password hashing, revocable versioned JWTs and HMAC-SHA256 OTP digests."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.config import get_settings

_hasher = PasswordHasher()

TOKEN_SCOPE_ACCESS = "access"
TOKEN_SCOPE_MEDIA = "media"
TOKEN_SCOPE_OFFLINE = "offline"


class TokenError(Exception):
    """Raised when a JWT is malformed, expired, wrong-scoped or revoked."""


def hash_password(password: str) -> str:
    """Hash a user password with Argon2id."""
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    """Verify a user password against an Argon2id hash without raising."""
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    """Return True when Argon2 parameters have changed and the hash should be upgraded."""
    try:
        return _hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


def _encode(payload: dict[str, Any], ttl: timedelta) -> str:
    """Sign a JWT with iat and exp claims."""
    settings = get_settings()
    now = datetime.now(timezone.utc)
    claims = {**payload, "iat": int(now.timestamp()), "exp": int((now + ttl).timestamp())}
    return jwt.encode(claims, settings.secret_key, algorithm=settings.jwt_algorithm)


def create_access_token(user_id: str, token_version: int) -> str:
    """Create a revocable bearer access token bound to the user's current token_version."""
    ttl = timedelta(minutes=get_settings().access_token_ttl_minutes)
    return _encode({"sub": user_id, "scope": TOKEN_SCOPE_ACCESS, "ver": int(token_version)}, ttl)


def create_media_token(user_id: str, track_id: str, token_version: int) -> str:
    """Create a short-lived (15-30 min) media token bound to a single catalog entry and token_version."""
    ttl = timedelta(minutes=get_settings().media_token_ttl_minutes)
    return _encode(
        {"sub": user_id, "scope": TOKEN_SCOPE_MEDIA, "trk": track_id, "ver": int(token_version)},
        ttl,
    )


def create_offline_package_token(user_id: str, track_id: str, device_id: str, token_version: int) -> str:
    """Create a short-lived token authorizing encrypted offline blob download for one registered device."""
    ttl = timedelta(minutes=get_settings().media_token_ttl_minutes)
    return _encode(
        {
            "sub": user_id,
            "scope": TOKEN_SCOPE_OFFLINE,
            "trk": track_id,
            "dev": device_id,
            "ver": int(token_version),
        },
        ttl,
    )


def decode_token(token: str, expected_scope: str) -> dict[str, Any]:
    """Decode and validate a JWT and enforce its expected scope."""
    settings = get_settings()
    try:
        claims = jwt.decode(
            token,
            settings.secret_key,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["exp", "iat", "sub", "ver"]},
        )
    except jwt.PyJWTError as exc:
        raise TokenError(str(exc)) from exc
    if claims.get("scope") != expected_scope:
        raise TokenError("Invalid token scope")
    return claims


def generate_otp_code() -> str:
    """Generate a cryptographically random 6-digit numeric OTP code."""
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp_code(challenge_id: str, code: str) -> str:
    """Compute HMAC-SHA256 of an OTP code bound to its challenge identifier."""
    key = get_settings().secret_key.encode("utf-8")
    msg = f"{challenge_id}:{code.strip()}".encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def verify_otp_code(challenge_id: str, candidate_code: str, expected_hmac: str) -> bool:
    """Constant-time verification of a submitted OTP code against stored HMAC-SHA256."""
    computed = hash_otp_code(challenge_id, candidate_code)
    return hmac.compare_digest(computed, expected_hmac)
