"""Single-version audio preparation, ffprobe inspection and PCM mono decode (zero on-the-fly transcoding)."""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

ALLOWED_FORMATS = {
    "mp3",
    "flac",
    "ogg",
    "wav",
    "mov,mp4,m4a,3gp,3g2,mj2",
    "aac",
    "opus",
    "matroska,webm",
}
ALLOWED_CODECS = {
    "mp3",
    "flac",
    "vorbis",
    "opus",
    "aac",
    "alac",
    "pcm_s16le",
    "pcm_s24le",
    "pcm_s32le",
    "pcm_f32le",
    "pcm_u8",
}
LOSSLESS_CODECS = {"flac", "alac", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le", "pcm_u8"}


class MediaError(Exception):
    """Raised when audio probing, remuxing or encoding fails."""


@dataclass
class AudioProbe:
    """Verified audio stream properties measured directly on the server with ffprobe."""

    format_name: str
    codec: str
    duration_ms: int
    sample_rate: int | None
    channels: int | None
    bitrate_kbps: int
    tags: dict[str, str] = field(default_factory=dict)
    has_cover: bool = False


@dataclass
class PreparedAudio:
    """Single canonical delivery file prepared by the worker for HTTP 206 Range streaming."""

    path: Path
    extension: str
    mime_type: str
    codec: str
    bitrate_kbps: int
    action: str


def _run(args: list[str], timeout: int) -> subprocess.CompletedProcess:
    """Invoke a binary subprocess directly without shell interpolation."""
    try:
        return subprocess.run(args, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"{args[0]} timed out") from exc
    except FileNotFoundError as exc:
        raise MediaError(f"{args[0]} is not installed") from exc


def probe_audio(path: Path) -> AudioProbe:
    """Inspect a candidate audio file with ffprobe and compute authoritative duration and bitrate."""
    proc = _run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", "--", str(path)],
        timeout=60,
    )
    if proc.returncode != 0:
        raise MediaError("File is not decodable audio")
    try:
        data = json.loads(proc.stdout or b"{}")
    except json.JSONDecodeError as exc:
        raise MediaError("Invalid ffprobe output") from exc

    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if audio is None:
        raise MediaError("No audio stream found")

    format_name = str(fmt.get("format_name", ""))
    codec = str(audio.get("codec_name", ""))
    if format_name not in ALLOWED_FORMATS or codec not in ALLOWED_CODECS:
        raise MediaError(f"Unsupported audio container or codec: {format_name}/{codec}")

    raw_duration = audio.get("duration") or fmt.get("duration")
    duration_s = float(raw_duration) if raw_duration is not None else 0.0
    if duration_s <= 0:
        raise MediaError("Could not determine audio duration")
    duration_ms = int(round(duration_s * 1000))

    raw_bitrate = audio.get("bit_rate") or fmt.get("bit_rate")
    if raw_bitrate and str(raw_bitrate).isdigit() and int(raw_bitrate) > 0:
        bitrate_kbps = int(round(int(raw_bitrate) / 1000.0))
    else:
        size_bytes = path.stat().st_size
        bitrate_kbps = max(32, int(round((size_bytes * 8.0) / duration_s / 1000.0)))

    has_cover = any(
        s.get("codec_type") == "video"
        and ((s.get("disposition") or {}).get("attached_pic") or s.get("codec_name") in {"mjpeg", "png", "webp"})
        for s in streams
    )

    tags: dict[str, str] = {}
    for source in (fmt.get("tags") or {}, audio.get("tags") or {}):
        for key, value in source.items():
            tags.setdefault(str(key).lower(), str(value))

    return AudioProbe(
        format_name=format_name,
        codec=codec,
        duration_ms=duration_ms,
        sample_rate=int(audio["sample_rate"]) if audio.get("sample_rate") else None,
        channels=int(audio["channels"]) if audio.get("channels") else None,
        bitrate_kbps=bitrate_kbps,
        tags=tags,
        has_cover=has_cover,
    )


def prepare_single_delivery_audio(src: Path, out_dir: Path, stem: str, probe: AudioProbe) -> PreparedAudio:
    """Apply Plan Maestro v2 Section 2 rules: copy lossy <=192k or Opus as-is; encode lossless to 96k, >192k to 128k."""
    out_dir.mkdir(parents=True, exist_ok=True)

    if probe.codec == "opus":
        dest = out_dir / f"{stem}.opus"
        _ffmpeg_atomic(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-vn", "-map_metadata", "-1",
             "-c:a", "copy", "-f", "ogg"],
            dest,
        )
        return PreparedAudio(dest, ".opus", "audio/ogg; codecs=opus", "opus", probe.bitrate_kbps, "remux_opus")

    if probe.codec == "mp3" and probe.bitrate_kbps <= 192:
        dest = out_dir / f"{stem}.mp3"
        _ffmpeg_atomic(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-vn", "-map_metadata", "-1",
             "-c:a", "copy", "-f", "mp3"],
            dest,
        )
        return PreparedAudio(dest, ".mp3", "audio/mpeg", "mp3", probe.bitrate_kbps, "copy_mp3")

    if probe.codec == "aac" and probe.bitrate_kbps <= 192:
        dest = out_dir / f"{stem}.m4a"
        _ffmpeg_atomic(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-vn", "-map_metadata", "-1",
             "-c:a", "copy", "-movflags", "+faststart", "-f", "ipod"],
            dest,
        )
        return PreparedAudio(dest, ".m4a", "audio/mp4", "aac", probe.bitrate_kbps, "remux_m4a_faststart")

    target_kbps = 96 if probe.codec in LOSSLESS_CODECS else 128
    dest = out_dir / f"{stem}.opus"
    _ffmpeg_atomic(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-vn", "-map_metadata", "-1",
         "-c:a", "libopus", "-b:a", f"{target_kbps}k", "-vbr", "on", "-compression_level", "10",
         "-application", "audio", "-f", "ogg"],
        dest,
    )
    return PreparedAudio(dest, ".opus", "audio/ogg; codecs=opus", "opus", target_kbps, f"encode_opus_{target_kbps}k")


def build_legacy_aac_m4a(src: Path, dest: Path) -> Path:
    """Encode an optional AAC-LC 160 kbps M4A (+faststart) fallback for pre-18.4 iOS clients."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    _ffmpeg_atomic(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-vn", "-map_metadata", "-1",
         "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", "-f", "ipod"],
        dest,
    )
    return dest


def _ffmpeg_atomic(cmd_prefix: list[str], dest: Path) -> None:
    """Execute an ffmpeg command writing to a temporary sibling file before atomic rename."""
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.tmp")
    proc = _run([*cmd_prefix, str(tmp)], timeout=600)
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise MediaError("Audio preparation failed")
    os.chmod(tmp, 0o640)
    os.replace(tmp, dest)


def extract_embedded_cover(src: Path, dest: Path) -> bool:
    """Extract embedded cover artwork from an audio container as a temporary PNG."""
    tmp = dest.with_name(f".{uuid.uuid4().hex[:8]}.png")
    proc = _run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-an", "-map", "0:v:0",
         "-frames:v", "1", "-vf", "scale='min(1024,iw)':-2", str(tmp)],
        timeout=60,
    )
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        return False
    os.replace(tmp, dest)
    return True


def decode_pcm_mono(src: Path, sample_rate: int = 11025, max_seconds: int = 3600) -> np.ndarray:
    """Decode audio to mono float32 PCM at 11,025 Hz for FFT 4-bit motion and BPM analysis."""
    proc = _run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(src), "-vn", "-ac", "1", "-ar",
         str(sample_rate), "-t", str(max_seconds), "-f", "f32le", "pipe:1"],
        timeout=300,
    )
    if proc.returncode != 0:
        raise MediaError("PCM decode failed")
    samples = np.frombuffer(proc.stdout, dtype="<f4").astype(np.float32, copy=True)
    np.nan_to_num(samples, copy=False)
    return samples
