"""Hardened POSIX filesystem layout, cold master archive, isolated job directories and binary checks."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import uuid
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.core.config import Settings

STORAGE_DIRS = ("audio", "covers", "motion", "legacy_aac")
ALLOWED_AUDIO_EXTENSIONS = {".mp3", ".flac", ".ogg", ".opus", ".wav", ".m4a", ".aac", ".webm", ".mka"}
FILE_MODE = 0o640
DIR_MODE = 0o750


def _resolve_settings(settings: Settings | None = None) -> Settings:
    """Return explicitly supplied settings or load the singleton lazily."""
    if settings is not None:
        return settings
    from app.core.config import get_settings

    return get_settings()


class StorageError(Exception):
    """Raised when a path escapes containment or a file fails binary validation."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def _chmod_quiet(path: Path, mode: int) -> None:
    """Set POSIX permissions while tolerating filesystems without chmod support."""
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def ensure_storage_layout(settings: Settings | None = None) -> None:
    """Create hot storage subdirectories, cold master archive, quarantine and job workdirs."""
    cfg = _resolve_settings(settings)
    for name in STORAGE_DIRS:
        sub = cfg.storage_root / name
        sub.mkdir(parents=True, exist_ok=True)
        _chmod_quiet(sub, DIR_MODE)
    cfg.cold_storage_root.mkdir(parents=True, exist_ok=True)
    _chmod_quiet(cfg.cold_storage_root, 0o700)
    cfg.quarantine_root.mkdir(parents=True, exist_ok=True)
    _chmod_quiet(cfg.quarantine_root, 0o700)
    cfg.job_workdir_root.mkdir(parents=True, exist_ok=True)
    _chmod_quiet(cfg.job_workdir_root, 0o700)


def resolve_safe_path(base_dir: Path, relative_path: str) -> Path:
    """Resolve relative_path and enforce strict containment inside base_dir (blocking symlinks and ..)."""
    if not relative_path or "\x00" in relative_path or Path(relative_path).is_absolute():
        raise StorageError("Invalid storage path")
    safe_base = base_dir.resolve()
    target = (safe_base / relative_path).resolve()
    if target == safe_base or safe_base not in target.parents:
        raise StorageError("Path traversal attempt blocked")
    return target


def create_job_workdir(job_id: str, settings: Settings | None = None) -> Path:
    """Create an isolated /tmp/bns_jobs/{job_id} workspace for a single worker execution."""
    cfg = _resolve_settings(settings)
    safe_dir = resolve_safe_path(cfg.job_workdir_root, job_id)
    safe_dir.mkdir(parents=True, exist_ok=True)
    _chmod_quiet(safe_dir, 0o700)
    return safe_dir


def cleanup_job_workdir(workdir: Path | None) -> None:
    """Remove an isolated job workspace and any temporary files inside it."""
    if workdir is not None and workdir.exists():
        shutil.rmtree(workdir, ignore_errors=True)


def new_quarantine_path(suffix: str = "", settings: Settings | None = None) -> Path:
    """Allocate a random filename inside quarantine_root."""
    cfg = _resolve_settings(settings)
    allowed_suffixes = ALLOWED_AUDIO_EXTENSIONS | {".jpg", ".jpeg", ".png", ".webp"}
    safe_suffix = suffix if suffix in allowed_suffixes else ""
    return resolve_safe_path(cfg.quarantine_root, f"{uuid.uuid4().hex}{safe_suffix}")


def detect_audio_signature(header: bytes) -> str | None:
    """Identify audio container family from magic bytes regardless of filename or MIME header."""
    if len(header) < 12:
        return None
    if header.startswith(b"ID3"):
        return "mp3"
    if header[0] == 0xFF and (header[1] & 0xE0) == 0xE0:
        layer_bits = (header[1] >> 1) & 0x03
        return "aac" if layer_bits == 0 else "mp3"
    if header.startswith(b"fLaC"):
        return "flac"
    if header.startswith(b"OggS"):
        return "ogg"
    if header.startswith(b"RIFF") and header[8:12] == b"WAVE":
        return "wav"
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm"
    if header[4:8] == b"ftyp":
        brand = header[8:12]
        if brand in {b"M4A ", b"M4B ", b"mp42", b"isom", b"mp41", b"dash", b"iso2", b"iso5", b"M4P "}:
            return "m4a"
    return None


EXTENSION_FAMILIES = {
    ".mp3": {"mp3"},
    ".flac": {"flac"},
    ".ogg": {"ogg"},
    ".opus": {"ogg", "webm"},
    ".wav": {"wav"},
    ".m4a": {"m4a"},
    ".aac": {"aac", "m4a"},
    ".webm": {"webm"},
    ".mka": {"webm"},
}


def validate_audio_signature(path: Path, extension: str | None = None) -> str:
    """Verify magic bytes of an audio file and ensure extension consistency."""
    with path.open("rb") as handle:
        header = handle.read(64)
    family = detect_audio_signature(header)
    if family is None:
        raise StorageError("Unsupported or spoofed audio file signature")
    if extension and family not in EXTENSION_FAMILIES.get(extension.lower(), set()):
        raise StorageError("File extension does not match binary audio container")
    return family


def scan_for_malware(path: Path, settings: Settings | None = None) -> None:
    """Scan a staged file with ClamAV when enabled in settings."""
    cfg = _resolve_settings(settings)
    mode = cfg.clamav_mode.lower()
    if mode == "off":
        return
    binary = "clamdscan" if mode == "clamdscan" else "clamscan"
    if shutil.which(binary) is None:
        if cfg.clamav_required:
            raise StorageError("Malware scanner unavailable", status_code=503)
        return
    args = [binary, "--no-summary"]
    if binary == "clamdscan":
        args.append("--fdpass")
    args.append(str(path))
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=180, check=False)
    except subprocess.TimeoutExpired as exc:
        raise StorageError("Malware scan timed out", status_code=503) from exc
    if proc.returncode == 1:
        raise StorageError("File rejected by malware scanner", status_code=422)
    if proc.returncode != 0 and cfg.clamav_required:
        raise StorageError("Malware scanner error", status_code=503)


def compute_sha256(path: Path) -> str:
    """Compute streaming SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def promote_file(src: Path, rel_dest: str, *, copy: bool = False, settings: Settings | None = None) -> Path:
    """Atomically promote a validated file into hot storage with 0640 permissions."""
    cfg = _resolve_settings(settings)
    dest = resolve_safe_path(cfg.storage_root, rel_dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.part")
    if copy:
        shutil.copyfile(src, tmp)
    else:
        try:
            os.replace(src, tmp)
        except OSError:
            shutil.copyfile(src, tmp)
            src.unlink(missing_ok=True)
    _chmod_quiet(tmp, FILE_MODE)
    os.replace(tmp, dest)
    return dest


def archive_cold_master(src: Path, sha256_hash: str, suffix: str, settings: Settings | None = None) -> str:
    """Move an indie_upload master file into cold storage outside the hot streaming directory."""
    cfg = _resolve_settings(settings)
    safe_ext = suffix if suffix in ALLOWED_AUDIO_EXTENSIONS else ".bin"
    rel_dest = f"{sha256_hash[:2]}/{sha256_hash}{safe_ext}"
    dest = resolve_safe_path(cfg.cold_storage_root, rel_dest)
    if dest.is_file():
        src.unlink(missing_ok=True)
        return rel_dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.part")
    try:
        os.replace(src, tmp)
    except OSError:
        shutil.copyfile(src, tmp)
        src.unlink(missing_ok=True)
    _chmod_quiet(tmp, 0o600)
    os.replace(tmp, dest)
    return rel_dest


def cold_storage_path(rel_path: str, settings: Settings | None = None) -> Path:
    """Resolve a cold master relative path inside cold_storage_root."""
    return resolve_safe_path(_resolve_settings(settings).cold_storage_root, rel_path)


def write_bytes_atomic(rel_dest: str, data: bytes, settings: Settings | None = None) -> Path:
    """Atomically write binary data into hot storage with 0640 permissions."""
    cfg = _resolve_settings(settings)
    dest = resolve_safe_path(cfg.storage_root, rel_dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.part")
    tmp.write_bytes(data)
    _chmod_quiet(tmp, FILE_MODE)
    os.replace(tmp, dest)
    return dest


def storage_path(rel_path: str, settings: Settings | None = None) -> Path:
    """Resolve a relative hot storage path inside storage_root."""
    return resolve_safe_path(_resolve_settings(settings).storage_root, rel_path)


def delete_stored(rel_path: str | None, settings: Settings | None = None) -> None:
    """Delete a file from hot storage if present."""
    if not rel_path:
        return
    try:
        storage_path(rel_path, settings).unlink(missing_ok=True)
    except StorageError:
        pass


def safe_extract_zip(zip_path: Path, dest_dir: Path, max_total_bytes: int = 2 * 1024**3) -> list[Path]:
    """Extract a zip archive while blocking Zip Slip, symlinks and decompression bombs."""
    dest = dest_dir.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []
    total = 0
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            name = info.filename
            if name.startswith(("/", "\\")) or ".." in Path(name).parts or ":" in name:
                raise StorageError(f"Unsafe zip entry: {name}")
            if stat.S_ISLNK(info.external_attr >> 16):
                raise StorageError(f"Symlink in zip rejected: {name}")
            total += info.file_size
            if total > max_total_bytes:
                raise StorageError("Zip archive exceeds extraction limit")
            if info.is_dir():
                continue
            target = (dest / name).resolve()
            if dest not in target.parents:
                raise StorageError(f"Zip entry escapes destination: {name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out, 1024 * 1024)
            _chmod_quiet(target, FILE_MODE)
            extracted.append(target)
    return extracted
