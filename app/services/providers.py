"""IngestProvider implementations for deezer, youtube_audio (isolated yt-dlp) and indie_upload."""

from __future__ import annotations

import asyncio
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app.core.config import Settings, get_settings
from app.models import PROVIDER_DEEZER, PROVIDER_INDIE, PROVIDER_YOUTUBE, IngestJob
from app.services import storage
from app.services.deezer_client import DeezerClient, DeezerError, parse_track_id

_YOUTUBE_ID = re.compile(r"^[a-zA-Z0-9_-]{11}$")
_YOUTUBE_URL = re.compile(
    r"(?:youtube\.com/(?:watch\?.*?v=|shorts/|embed/)|youtu\.be/)([a-zA-Z0-9_-]{11})",
    re.IGNORECASE,
)


class ProviderError(Exception):
    """Raised when an ingest provider fails to validate input or acquire media."""

    def __init__(self, message: str, status_code: int = 400, retryable: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


@dataclass
class AcquiredMedia:
    """Media staged inside an isolated /tmp/bns_jobs/{job_id} workspace ready for single-pass processing."""

    audio_path: Path
    cover_bytes: bytes | None = None
    keep_cold_master: bool = False


class IngestProvider(Protocol):
    """Unified provider contract for acquiring audio into a job's isolated workdir."""

    name: str

    def normalize_external_id(self, url_or_id: str) -> str:
        """Validate and extract canonical external identifier."""

    async def acquire(self, job: IngestJob, workdir: Path) -> AcquiredMedia:
        """Fetch or move raw media into workdir."""


def parse_youtube_id(url_or_id: str) -> str:
    """Extract a strict 11-character YouTube video ID from an ID or watch/youtu.be URL."""
    cleaned = url_or_id.strip()
    if _YOUTUBE_ID.match(cleaned):
        return cleaned
    match = _YOUTUBE_URL.search(cleaned)
    if match:
        return match.group(1)
    raise ProviderError("Provide a valid 11-character YouTube video ID or YouTube track URL", status_code=400)


class DeezerIngestProvider:
    """Serialized Deezer provider enforcing 1 active download per credential and inter-track cooldown."""

    name = PROVIDER_DEEZER

    def __init__(self, client: DeezerClient | None = None, settings: Settings | None = None) -> None:
        """Initialize Deezer provider with dedicated concurrency-1 semaphore."""
        self.settings = settings or get_settings()
        self.client = client or DeezerClient(self.settings)
        self._sem = asyncio.Semaphore(1)

    def normalize_external_id(self, url_or_id: str) -> str:
        """Normalize Deezer track ID."""
        try:
            return parse_track_id(url_or_id)
        except DeezerError as exc:
            raise ProviderError(str(exc), status_code=exc.status_code) from exc

    async def acquire(self, job: IngestJob, workdir: Path) -> AcquiredMedia:
        """Download track sequentially into workdir and pause before releasing credential lock."""
        if not job.external_id:
            raise ProviderError("Missing Deezer track ID")
        async with self._sem:
            try:
                audio_path = await self.client.download_to_workdir(job.external_id, workdir)
            except DeezerError as exc:
                retryable = exc.status_code in {502, 503, 504}
                raise ProviderError(str(exc), status_code=exc.status_code, retryable=retryable) from exc
            if self.settings.provider_cooldown_s > 0:
                await asyncio.sleep(self.settings.provider_cooldown_s)
        return AcquiredMedia(audio_path=audio_path)


class YouTubeAudioIngestProvider:
    """Isolated yt-dlp audio provider constrained by semaphore, size cap and server-side duration bounds."""

    name = PROVIDER_YOUTUBE

    def __init__(self, settings: Settings | None = None) -> None:
        """Initialize YouTube provider with bounded semaphore."""
        self.settings = settings or get_settings()
        self._sem = asyncio.Semaphore(max(1, self.settings.youtube_concurrency))

    def normalize_external_id(self, url_or_id: str) -> str:
        """Extract canonical 11-char YouTube ID."""
        return parse_youtube_id(url_or_id)

    async def acquire(self, job: IngestJob, workdir: Path) -> AcquiredMedia:
        """Invoke yt-dlp inside workdir without playlists or post-execution hooks."""
        if not job.external_id:
            raise ProviderError("Missing YouTube video ID")
        video_id = parse_youtube_id(job.external_id)
        binary = shutil.which(self.settings.ytdlp_binary)
        if binary is None:
            raise ProviderError("yt-dlp is not installed on this node", status_code=503)

        canonical_url = f"https://www.youtube.com/watch?v={video_id}"
        output_tpl = str(workdir / "yt_%(id)s.%(ext)s")
        max_bytes = str(self.settings.max_upload_bytes)
        min_s = self.settings.min_duration_s
        max_s = self.settings.max_duration_s

        cmd = [
            binary,
            "--no-playlist",
            "--no-warnings",
            "--no-progress",
            "--restrict-filenames",
            "--max-filesize",
            max_bytes,
            "--match-filter",
            f"duration >= {min_s} & duration <= {max_s} & !is_live",
            "-f",
            "bestaudio[acodec=opus]/bestaudio/best",
            "-o",
            output_tpl,
            "--",
            canonical_url,
        ]

        async with self._sem:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(workdir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout_b, _stderr_b = await asyncio.wait_for(
                    proc.communicate(),
                    timeout=self.settings.youtube_task_timeout_s,
                )
            except asyncio.TimeoutError as exc:
                proc.kill()
                await proc.wait()
                raise ProviderError("YouTube audio download timed out", status_code=504, retryable=True) from exc

            if self.settings.provider_cooldown_s > 0:
                await asyncio.sleep(self.settings.provider_cooldown_s)

        if proc.returncode != 0:
            raise ProviderError("YouTube audio download failed or violated duration limits", status_code=422)

        stdout_txt = stdout_b.decode("utf-8", errors="ignore")
        if "does not pass filter" in stdout_txt:
            raise ProviderError(
                f"Track duration must be between {min_s}s and {max_s}s",
                status_code=422,
            )

        candidates = [
            p for p in workdir.iterdir()
            if p.is_file() and not p.is_symlink() and p.suffix.lower() in storage.ALLOWED_AUDIO_EXTENSIONS
        ]
        if not candidates:
            raise ProviderError("Track filtered out by duration bounds or returned no audio stream", status_code=422)
        return AcquiredMedia(audio_path=candidates[0])


class IndieUploadIngestProvider:
    """Indie artist upload provider moving staged quarantine files into workdir and archiving cold master."""

    name = PROVIDER_INDIE

    def __init__(self, settings: Settings | None = None) -> None:
        """Initialize indie upload provider."""
        self.settings = settings or get_settings()

    def normalize_external_id(self, url_or_id: str) -> str:
        """Indie uploads do not use external provider IDs."""
        return url_or_id.strip()

    async def acquire(self, job: IngestJob, workdir: Path) -> AcquiredMedia:
        """Move staged quarantine upload and optional cover into the isolated job directory."""
        if not job.staged_upload_path:
            raise ProviderError("Missing staged indie upload file")
        staged_audio = storage.resolve_safe_path(self.settings.quarantine_root, job.staged_upload_path)
        if not staged_audio.is_file():
            raise ProviderError("Staged upload file no longer exists")
        dest_audio = workdir / f"indie_master{staged_audio.suffix.lower()}"
        await asyncio.to_thread(shutil.move, str(staged_audio), str(dest_audio))

        cover_bytes: bytes | None = None
        if job.staged_cover_path:
            staged_cover = storage.resolve_safe_path(self.settings.quarantine_root, job.staged_cover_path)
            if staged_cover.is_file():
                cover_bytes = await asyncio.to_thread(staged_cover.read_bytes)
                staged_cover.unlink(missing_ok=True)
        return AcquiredMedia(audio_path=dest_audio, cover_bytes=cover_bytes, keep_cold_master=True)
