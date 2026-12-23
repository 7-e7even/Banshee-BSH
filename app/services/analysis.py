"""BSH Illusion Engine: 4-bit/frame binary motion (.bshm), 32-bit visual genome and 96/512px WebP covers."""

from __future__ import annotations

import hashlib
import io
import struct
from typing import Any

import numpy as np
from PIL import Image

from app.core.palettes import PALETTES, _hex_to_rgb

MOTION_MAGIC = b"BSHM"
MOTION_VERSION = 1
MOTION_HEADER_STRUCT = struct.Struct("<4sBBHI")

MARKER_SECTION_START = 0b0100
MARKER_CLIMAX = 0b1100

MIN_BPM = 60.0
MAX_BPM = 200.0
PREFERRED_BPM = 120.0

SHAPES = ("anillo", "estrella_4", "onda", "reticula")
SYMMETRIES = (1, 2, 4, 8)
TEXTURES = ("lisa", "grano", "lineas", "puntos")
MOTIONS = ("respira", "gira", "pulsa", "fluye")


def render_webp_covers(image_bytes: bytes) -> tuple[str, bytes, bytes, int]:
    """Sanitize untrusted cover art, encode immutable 96px and 512px WebP files and match nearest palette_id."""
    Image.MAX_IMAGE_PIXELS = 40_000_000
    with Image.open(io.BytesIO(image_bytes)) as probe:
        probe.verify()
    with Image.open(io.BytesIO(image_bytes)) as raw:
        if raw.format not in {"JPEG", "PNG", "WEBP"}:
            raise ValueError("Unsupported cover image format")
        rgb = raw.convert("RGB")

    width, height = rgb.size
    side = min(width, height)
    left = (width - side) // 2
    top = (height - side) // 2
    square = rgb.crop((left, top, left + side, top + side))

    img_512 = square.resize((512, 512), Image.Resampling.LANCZOS)
    img_96 = square.resize((96, 96), Image.Resampling.LANCZOS)

    buf_512 = io.BytesIO()
    img_512.save(buf_512, format="WEBP", quality=84, method=4)
    webp_512 = buf_512.getvalue()

    buf_96 = io.BytesIO()
    img_96.save(buf_96, format="WEBP", quality=80, method=4)
    webp_96 = buf_96.getvalue()

    cover_hash = hashlib.sha256(webp_512).hexdigest()[:20]
    matched_palette = match_palette_from_image(img_96)
    return cover_hash, webp_96, webp_512, matched_palette


def match_palette_from_image(small_rgb: Image.Image) -> int:
    """Select the BSH palette_id (0..63) whose primary/accent colors best harmonize with vibrant cover pixels."""
    arr = np.asarray(small_rgb, dtype=np.float32).reshape(-1, 3)
    max_c = arr.max(axis=1)
    min_c = arr.min(axis=1)
    sat = np.where(max_c > 0, (max_c - min_c) / np.maximum(max_c, 1.0), 0.0)
    mask = (max_c > 48.0) & (sat > 0.2)
    target_rgb = arr[mask].mean(axis=0) if np.any(mask) else arr.mean(axis=0)

    best_id = 0
    best_dist = float("inf")
    for entry in PALETTES:
        prim = np.asarray(_hex_to_rgb(entry["primary"]), dtype=np.float32)
        acc = np.asarray(_hex_to_rgb(entry["accent"]), dtype=np.float32)
        dist = min(float(np.sum((target_rgb - prim) ** 2)), float(np.sum((target_rgb - acc) ** 2)) * 1.15)
        if dist < best_dist:
            best_dist = dist
            best_id = entry["id"]
    return best_id


def compute_motion_binary(
    samples: np.ndarray,
    sample_rate: int = 11025,
    fps: int = 20,
) -> tuple[bytes, int, dict[str, Any]]:
    """Encode 20 fps 4-bit motion nibbles with per-band P95 normalization, structural markers and BPM estimate."""
    n_fft = 1024
    n_frames = int(len(samples) * fps / sample_rate)
    if n_frames <= 0:
        header = MOTION_HEADER_STRUCT.pack(MOTION_MAGIC, MOTION_VERSION, fps, 0, 0)
        return header, 0, {"bpm": None, "bass_share": 0.34, "mid_share": 0.33, "high_share": 0.33, "beat_density": 0.0}

    hann = np.hanning(n_fft).astype(np.float32)
    padded = np.pad(samples, (0, n_fft), mode="constant")
    starts = np.round(np.arange(n_frames, dtype=np.float64) * (sample_rate / float(fps))).astype(np.int64)
    idx = starts[:, None] + np.arange(n_fft, dtype=np.int64)[None, :]
    windows = padded[idx] * hann[None, :]

    mag = np.abs(np.fft.rfft(windows, axis=1)).astype(np.float32)
    power = mag * mag
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sample_rate)

    bass_mask = (freqs >= 20.0) & (freqs < 250.0)
    mid_mask = (freqs >= 250.0) & (freqs < 2000.0)
    high_mask = (freqs >= 2000.0) & (freqs <= 5500.0)

    bass_e = np.sqrt(power[:, bass_mask].mean(axis=1) + 1e-12)
    mid_e = np.sqrt(power[:, mid_mask].mean(axis=1) + 1e-12)
    high_e = np.sqrt(power[:, high_mask].mean(axis=1) + 1e-12)
    rms = np.sqrt(np.mean(windows * windows, axis=1) + 1e-12)

    def _norm_p95(vec: np.ndarray) -> np.ndarray:
        ref = float(np.percentile(vec, 95))
        return vec / ref if ref > 1e-9 else np.zeros_like(vec)

    rms_n = _norm_p95(rms)
    bass_n = _norm_p95(bass_e)
    mid_n = _norm_p95(mid_e)
    high_n = _norm_p95(high_e)

    band_stack = np.stack([bass_n, mid_n, high_n], axis=1)
    dominant = np.argmax(band_stack, axis=1).astype(np.uint8) + 1
    band_bits = np.where(rms_n < 0.12, 0, dominant).astype(np.uint8)
    high_energy_bit = ((rms_n >= 0.55) & (band_bits != 0)).astype(np.uint8)

    bass_mag = mag[:, bass_mask]
    flux = np.maximum(0.0, np.diff(bass_mag, axis=0, prepend=bass_mag[:1])).mean(axis=1)
    flux_n = _norm_p95(flux)
    local_win = max(3, int(fps * 0.6))
    local_avg = np.convolve(flux_n, np.ones(local_win, dtype=np.float32) / local_win, mode="same")
    flux_std = float(np.std(flux_n))
    threshold = local_avg + max(0.18, 0.45 * flux_std)

    beat_bit = np.zeros(n_frames, dtype=np.uint8)
    refractory = max(1, int(round(fps * 0.15)))
    last_hit = -refractory
    for k in range(n_frames):
        if band_bits[k] != 0 and flux_n[k] > threshold[k] and (k - last_hit) >= refractory:
            beat_bit[k] = 1
            last_hit = k

    nibbles = ((beat_bit << 3) | (high_energy_bit << 2) | band_bits).astype(np.uint8)

    climax_frame: int | None = None
    if n_frames >= fps * 8:
        macro_win = max(3, fps * 2)
        macro_rms = np.convolve(rms_n, np.ones(macro_win, dtype=np.float32) / macro_win, mode="same")
        search_start = int(n_frames * 0.15)
        climax_frame = search_start + int(np.argmax(macro_rms[search_start:]))
        nibbles[climax_frame] = MARKER_CLIMAX

        novelty = np.abs(np.diff(macro_rms, prepend=macro_rms[0]))
        nov_thresh = float(np.percentile(novelty, 92))
        min_gap = fps * 12
        last_sec = 0
        for k in range(fps * 6, n_frames - fps * 4):
            if k == climax_frame:
                continue
            if novelty[k] >= nov_thresh and nov_thresh > 0 and (k - last_sec) >= min_gap:
                nibbles[k] = MARKER_SECTION_START
                last_sec = k

    packed_len = (n_frames + 1) // 2
    padded_nibbles = np.zeros(packed_len * 2, dtype=np.uint8)
    padded_nibbles[:n_frames] = nibbles
    packed_bytes = ((padded_nibbles[0::2] << 4) | padded_nibbles[1::2]).tobytes()

    header = MOTION_HEADER_STRUCT.pack(MOTION_MAGIC, MOTION_VERSION, fps, 0, n_frames)
    bpm = estimate_bpm_from_samples(samples, sample_rate)

    band_totals = float(bass_e.sum() + mid_e.sum() + high_e.sum()) or 1.0
    traits = {
        "bpm": bpm,
        "bass_share": round(float(bass_e.sum()) / band_totals, 4),
        "mid_share": round(float(mid_e.sum()) / band_totals, 4),
        "high_share": round(float(high_e.sum()) / band_totals, 4),
        "beat_density": round(float(beat_bit.sum()) / max(1.0, n_frames / float(fps)), 3),
    }
    return header + packed_bytes, n_frames, traits


def unpack_motion_binary(blob: bytes) -> tuple[int, int, list[int]]:
    """Unpack a BSHM binary payload into (version, fps, list_of_4bit_nibbles)."""
    if len(blob) < MOTION_HEADER_STRUCT.size:
        raise ValueError("Truncated BSHM header")
    magic, version, fps, _flags, frame_count = MOTION_HEADER_STRUCT.unpack_from(blob, 0)
    if magic != MOTION_MAGIC:
        raise ValueError("Invalid BSHM magic bytes")
    payload = blob[MOTION_HEADER_STRUCT.size:]
    expected_bytes = (frame_count + 1) // 2
    if len(payload) < expected_bytes:
        raise ValueError("Truncated BSHM frame payload")
    nibbles: list[int] = []
    for byte in payload[:expected_bytes]:
        nibbles.append((byte >> 4) & 0x0F)
        if len(nibbles) < frame_count:
            nibbles.append(byte & 0x0F)
    return version, fps, nibbles


def estimate_bpm_from_samples(samples: np.ndarray, sample_rate: int = 11025) -> float | None:
    """Estimate perceptual BPM in [60, 200] using smoothed log-energy novelty autocorrelation."""
    hop = 256
    n_frames = len(samples) // hop
    if n_frames < 64:
        return None
    frames = samples[: n_frames * hop].reshape(n_frames, hop)
    energy = np.mean(frames.astype(np.float64) ** 2, axis=1)
    fps = sample_rate / float(hop)

    log_e = np.log1p(1000.0 * energy)
    onset = np.maximum(0.0, np.diff(log_e, prepend=log_e[0]))
    win = max(1, int(fps * 0.5))
    onset = np.maximum(0.0, onset - np.convolve(onset, np.ones(win) / win, mode="same"))
    onset = np.convolve(onset, np.array([0.25, 0.5, 0.25]), mode="same")

    centered = onset - onset.mean()
    if not np.any(centered):
        return None
    size = 1 << int(np.ceil(np.log2(2 * len(centered))))
    spec = np.fft.rfft(centered, size)
    ac = np.fft.irfft(spec * np.conj(spec), size)[: len(centered)]
    min_lag = int(np.floor(60.0 * fps / MAX_BPM))
    max_lag = min(int(np.ceil(60.0 * fps / MIN_BPM)), len(ac) - 2)
    if max_lag <= min_lag + 2 or ac[0] <= 0:
        return None

    lags = np.arange(min_lag, max_lag + 1)
    lag_bpm = 60.0 * fps / lags
    prior = np.exp(-0.5 * (np.log2(lag_bpm / PREFERRED_BPM) / 0.45) ** 2)
    double_lags = 2 * lags
    harmonic = np.where(double_lags < len(ac), ac[np.minimum(double_lags, len(ac) - 1)], 0.0)
    scores = (ac[lags] + 0.5 * harmonic) * prior
    best = int(lags[int(np.argmax(scores))])
    if 1 <= best < len(ac) - 1:
        a, b, c = ac[best - 1], ac[best], ac[best + 1]
        denom = a - 2 * b + c
        shift = 0.5 * (a - c) / denom if denom != 0 else 0.0
        refined = best + float(np.clip(shift, -0.5, 0.5))
    else:
        refined = float(best)
    return round(60.0 * fps / refined, 1)


def compute_visual_genome(
    sha256_hash: str,
    traits: dict[str, Any],
    preferred_palette_id: int | None = None,
) -> tuple[int, int]:
    """Pack a deterministic 32-bit unsigned visual genome (shape, symmetry, texture, motion, palette, 18-bit seed)."""
    digest = hashlib.sha256(f"bsh-genome:{sha256_hash}".encode("utf-8")).digest()
    bpm = float(traits.get("bpm") or 110.0)
    beat_density = float(traits.get("beat_density") or 1.0)
    bass_share = float(traits.get("bass_share") or 0.34)
    high_share = float(traits.get("high_share") or 0.33)

    if beat_density >= 2.2:
        shape = 1
    elif bass_share >= 0.52:
        shape = 0
    elif high_share >= 0.35:
        shape = 3
    else:
        shape = (digest[0] % 2) * 2

    symmetry = int((digest[1] + (1 if bpm >= 128 else 0)) % 4)
    texture = int(digest[2] % 4)

    if bpm >= 132:
        motion_mode = 2
    elif bpm < 92:
        motion_mode = 0
    elif beat_density < 1.0:
        motion_mode = 3
    else:
        motion_mode = int(digest[3] % 4)

    if preferred_palette_id is not None:
        palette_id = int(preferred_palette_id) % 64
    else:
        palette_id = int(digest[4] % 64)

    seed_18 = int.from_bytes(digest[5:8], "little") & 0x3FFFF

    genome = (
        (shape & 0x03)
        | ((symmetry & 0x03) << 2)
        | ((texture & 0x03) << 4)
        | ((motion_mode & 0x03) << 6)
        | ((palette_id & 0x3F) << 8)
        | ((seed_18 & 0x3FFFF) << 14)
    )
    return int(genome), palette_id


def unpack_visual_genome(genome: int) -> dict[str, Any]:
    """Decode a 32-bit BSH visual genome integer into its named visual parameters."""
    val = int(genome) & 0xFFFFFFFF
    return {
        "shape": SHAPES[val & 0x03],
        "symmetry_axes": SYMMETRIES[(val >> 2) & 0x03],
        "texture": TEXTURES[(val >> 4) & 0x03],
        "motion": MOTIONS[(val >> 6) & 0x03],
        "palette_id": (val >> 8) & 0x3F,
        "seed": (val >> 14) & 0x3FFFF,
    }
