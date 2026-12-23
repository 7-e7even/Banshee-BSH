"""Structured JSON logging, X-Request-ID correlation and public error sanitization."""

from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
from datetime import datetime, timezone

request_id_ctx: contextvars.ContextVar[str] = contextvars.ContextVar("bsh_request_id", default="-")

_REQUEST_ID_SAFE = re.compile(r"^[a-zA-Z0-9._-]{4,64}$")
_INTERNAL_PATH_PATTERN = re.compile(r"(/var/lib/[^\s:;\"']+|/tmp/[^\s:;\"']+|/home/[^\s:;\"']+|[A-Za-z]:\\[^\s:;\"']+)")


class JsonLogFormatter(logging.Formatter):
    """Emit structured single-line JSON log records correlated with X-Request-ID."""

    def format(self, record: logging.LogRecord) -> str:
        """Serialize a LogRecord to compact UTF-8 JSON."""
        payload: dict[str, object] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "request_id": request_id_ctx.get(),
            "msg": record.getMessage(),
        }
        for extra_key in ("method", "path", "status_code", "duration_ms", "job_id", "worker_id"):
            value = getattr(record, extra_key, None)
            if value is not None:
                payload[extra_key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(json_output: bool = True, level: int = logging.INFO) -> None:
    """Configure root logger once with either structured JSON or plain formatting."""
    root = logging.getLogger()
    root.setLevel(level)
    handler = logging.StreamHandler(sys.stdout)
    if json_output:
        handler.setFormatter(JsonLogFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
    root.handlers = [handler]


def normalize_request_id(header_value: str | None, fallback: str) -> str:
    """Accept a safe incoming X-Request-ID or use a server-generated identifier."""
    if header_value and _REQUEST_ID_SAFE.match(header_value.strip()):
        return header_value.strip()
    return fallback


def sanitize_public_error(raw_message: str | None, fallback: str = "Processing failed") -> str:
    """Scrub filesystem paths and low-level trace details before storing user-visible job errors."""
    if not raw_message:
        return fallback
    scrubbed = _INTERNAL_PATH_PATTERN.sub("[redacted-path]", str(raw_message))
    scrubbed = re.sub(r"\s+", " ", scrubbed).strip()
    return scrubbed[:240] or fallback
