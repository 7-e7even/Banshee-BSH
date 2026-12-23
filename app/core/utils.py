"""Small shared helpers: identifiers, timestamps, text sanitizing."""

from __future__ import annotations

import re
import unicodedata
import uuid
from datetime import datetime, timezone

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")
_TOKEN_CHARS = re.compile(r"[^a-zA-Z0-9._-]")


def utcnow() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    """Generate a prefixed random identifier such as trk_1a2b3c4d5e6f."""
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def sanitize_token(value: str, max_len: int = 80) -> str:
    """Reduce a string to a filesystem-safe token without separators or traversal."""
    normalized = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode()
    cleaned = _TOKEN_CHARS.sub("_", normalized.strip()).strip("._")
    return cleaned[:max_len] or "item"


def sanitize_text(value: str | None, max_len: int = 200) -> str | None:
    """Strip control and bidi-override characters and clamp length of free text metadata."""
    if value is None:
        return None
    text = unicodedata.normalize("NFC", str(value))
    text = _CONTROL_CHARS.sub("", text).strip()
    text = re.sub(r"\s+", " ", text)
    return text[:max_len] or None
