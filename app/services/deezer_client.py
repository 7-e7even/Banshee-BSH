"""Public Deezer search client (with short TTL cache and duration filter) plus deezer-downloader RPC."""

from __future__ import annotations

import asyncio
import re
import shutil
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

import httpx

from app.core.config import Settings, get_settings

_TRACK_URL = re.compile(r"deezer\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?track/(\d+)", re.IGNORECASE)


class DeezerError(Exception):
    """Raised when public Deezer metadata search or deezer-downloader fails."""

    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


def parse_track_id(value: str) -> str:
    """Extract a canonical numeric Deezer track ID from a number or deezer.com track URL."""
    cleaned = value.strip()
    if cleaned.isdigit() and len(cleaned) <= 20:
        return cleaned
    match = _TRACK_URL.search(cleaned)
    if match:
        return match.group(1)
    raise DeezerError("Provide a valid numeric Deezer track ID or deezer.com/track/<id> URL", status_code=400)


class ShortSearchCache:
    """Bounded in-memory TTL cache for external Deezer search queries (never persists expiring preview files)."""

    def __init__(self, max_entries: int = 256) -> None:
        """Initialize an LRU-ordered cache protected by a lock."""
        self.max_entries = max_entries
        self._store: OrderedDict[str, tuple[float, list[dict[str, Any]]]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> list[dict[str, Any]] | None:
        """Return cached list if unexpired."""
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            expires_at, data = entry
            if now >= expires_at:
                self._store.pop(key, None)
                return None
            self._store.move_to_end(key)
            return [dict(item) for item in data]

    def set(self, key: str, value: list[dict[str, Any]], ttl_s: int) -> None:
        """Store query result for ttl_s seconds."""
        if ttl_s <= 0:
            return
        expires_at = time.monotonic() + ttl_s
        with self._lock:
            self._store[key] = (expires_at, [dict(item) for item in value])
            self._store.move_to_end(key)
            while len(self._store) > self.max_entries:
                self._store.popitem(last=False)

    def clear(self) -> None:
        """Flush all cached queries."""
        with self._lock:
            self._store.clear()


public_search_cache = ShortSearchCache()


class DeezerClient:
    """Client for public Deezer metadata search and serialized deezer-downloader track downloads."""

    def __init__(
        self,
        settings: Settings | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Initialize client with optional custom httpx transport for offline testing."""
        self.settings = settings or get_settings()
        self.downloader_url = self.settings.deezer_downloader_url.rstrip("/")
        self.public_api_url = self.settings.deezer_public_api_url.rstrip("/")
        self.transport = transport

    async def search_public_tracks(self, query: str, min_s: int, max_s: int) -> list[dict[str, Any]]:
        """Query Deezer's public metadata API, filter by [min_s, max_s] and strip raw upstream fields."""
        cache_key = f"{query.strip().lower()}:{min_s}:{max_s}"
        cached = public_search_cache.get(cache_key)
        if cached is not None:
            return cached

        try:
            async with httpx.AsyncClient(
                base_url=self.public_api_url,
                timeout=self.settings.deezer_timeout_s,
                transport=self.transport,
            ) as client:
                resp = await client.get("/search/track", params={"q": query.strip(), "limit": 25})
        except httpx.HTTPError as exc:
            raise DeezerError("Public Deezer search API unreachable", status_code=503) from exc

        if resp.status_code >= 400:
            raise DeezerError(f"Public Deezer search returned HTTP {resp.status_code}", status_code=502)
        try:
            payload = resp.json()
        except ValueError as exc:
            raise DeezerError("Public Deezer search returned invalid JSON", status_code=502) from exc

        raw_items = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(raw_items, list):
            raw_items = []

        sanitized: list[dict[str, Any]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            duration = item.get("duration")
            if raw_id is None or not isinstance(duration, (int, float)):
                continue
            duration_s = int(duration)
            if duration_s < min_s or duration_s > max_s:
                continue
            ext_id = str(raw_id)
            artist_obj = item.get("artist")
            album_obj = item.get("album")
            artist_name = artist_obj.get("name") if isinstance(artist_obj, dict) else item.get("artist")
            album_title = album_obj.get("title") if isinstance(album_obj, dict) else item.get("album")
            sanitized.append(
                {
                    "external_id": ext_id,
                    "title": str(item.get("title") or "Unknown Track")[:200],
                    "artist": str(artist_name or "Unknown Artist")[:200],
                    "album": str(album_title)[:200] if album_title else None,
                    "duration_s": duration_s,
                    "isrc": str(item["isrc"])[:32] if item.get("isrc") else None,
                    "preview_url": str(item["preview"]) if item.get("preview") else None,
                    "deezer_link": str(item.get("link") or f"https://www.deezer.com/track/{ext_id}"),
                }
            )

        public_search_cache.set(cache_key, sanitized, ttl_s=self.settings.search_cache_ttl_s)
        return sanitized

    async def download_to_workdir(self, music_id: str, workdir: Path) -> Path:
        """Request download from deezer-downloader, copy exact result path into job workdir and clean upstream."""
        async with httpx.AsyncClient(
            base_url=self.downloader_url,
            timeout=self.settings.deezer_timeout_s,
            transport=self.transport,
        ) as client:
            try:
                enq = await client.post(
                    "/download",
                    json={"type": "track", "music_id": int(music_id), "add_to_playlist": False, "create_zip": False},
                )
            except httpx.HTTPError as exc:
                raise DeezerError("deezer-downloader service unreachable", status_code=503) from exc
            if enq.status_code >= 400:
                raise DeezerError(f"deezer-downloader rejected download (HTTP {enq.status_code})", status_code=502)
            data = enq.json()
            task_id = str(data.get("task_id") or "")
            if not task_id:
                raise DeezerError("deezer-downloader returned no task_id")

            deadline = time.monotonic() + self.settings.deezer_task_timeout_s
            finished_task: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                q_resp = await client.get("/queue")
                if q_resp.status_code >= 400:
                    raise DeezerError("Failed reading deezer-downloader queue", status_code=502)
                q_data = q_resp.json()
                tasks = q_data if isinstance(q_data, list) else q_data.get("queue", [])
                for entry in tasks:
                    if str(entry.get("id")) != task_id:
                        continue
                    state = str(entry.get("state", "")).lower()
                    if state == "failed" or entry.get("exception"):
                        raise DeezerError("Upstream Deezer track download failed", status_code=502)
                    if state in {"finished", "done", "mpd_update"} and entry.get("result"):
                        finished_task = entry
                        break
                if finished_task is not None:
                    break
                await asyncio.sleep(self.settings.deezer_poll_interval_s)

        if finished_task is None:
            raise DeezerError("Timed out waiting for deezer-downloader", status_code=504)

        resolved_src = self._resolve_exact_result_path(finished_task.get("result"))
        dest = workdir / f"deezer_{music_id}{resolved_src.suffix.lower()}"
        await asyncio.to_thread(shutil.copyfile, resolved_src, dest)
        try:
            resolved_src.unlink(missing_ok=True)
        except OSError:
            pass
        return dest

    def _resolve_exact_result_path(self, result: Any) -> Path:
        """Map an explicit result filename returned by deezer-downloader without mtime directory guessing."""
        base = self.settings.deezer_download_dir.resolve()
        raw: str | None = None
        if isinstance(result, str) and result.strip():
            raw = result.strip()
        elif isinstance(result, list) and result and isinstance(result[0], str):
            raw = result[0].strip()
        if not raw:
            raise DeezerError("deezer-downloader did not report an explicit output path")

        remote = self.settings.deezer_remote_dir.rstrip("/")
        candidates: list[Path] = []
        if remote and raw.startswith(remote + "/"):
            candidates.append(base / raw[len(remote) + 1:])
        if self.settings.deezer_music_root and not raw.startswith("/"):
            joined = f"{self.settings.deezer_music_root.rstrip('/')}/{raw}"
            if remote and joined.startswith(remote + "/"):
                candidates.append(base / joined[len(remote) + 1:])
        if not raw.startswith("/"):
            candidates.append(base / raw)

        for candidate in candidates:
            resolved = candidate.resolve()
            if base in resolved.parents and resolved.is_file() and not resolved.is_symlink():
                return resolved
        raise DeezerError("Reported download file not present inside shared Deezer volume")
