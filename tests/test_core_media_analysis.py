"""Unit tests for BSH v2 storage hardening, single-version audio rules, 4-bit motion, genome, palettes and K-Means."""

from __future__ import annotations

import io
import math
import subprocess
import tempfile
import unittest
import wave
import zipfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image

from app.core.palettes import PALETTES, PALETTES_BINARY_768, contrast_ratio
from app.core.utils import new_id, sanitize_text, sanitize_token, utcnow
from app.services import analysis, clustering, media, storage


def synthesize_beat_wav(path: Path, bpm: float = 120.0, duration_s: float = 10.0, sr: int = 22050) -> None:
    """Synthesize a mono 16-bit WAV file with percussive pulses and multi-band harmonics at a known BPM."""
    total = int(duration_s * sr)
    t = np.arange(total, dtype=np.float64) / sr
    period = 60.0 / bpm
    phase = np.mod(t, period)
    env = np.exp(-phase * 32.0)
    bass = np.sin(2.0 * math.pi * 95.0 * t)
    mids = 0.45 * np.sin(2.0 * math.pi * 660.0 * t)
    highs = 0.25 * np.sin(2.0 * math.pi * 3200.0 * t) * np.exp(-phase * 55.0)
    signal = np.clip(0.85 * env * (bass + mids + highs), -1.0, 1.0)
    pcm16 = (signal * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wav_out:
        wav_out.setnchannels(1)
        wav_out.setsampwidth(2)
        wav_out.setframerate(sr)
        wav_out.writeframes(pcm16.tobytes())


def make_test_cover_bytes() -> bytes:
    """Generate an in-memory RGB PNG cover artwork with vibrant Acid/Violet quadrants."""
    img = Image.new("RGB", (600, 600), (10, 12, 18))
    for x in range(300, 600):
        for y in range(0, 300):
            img.putpixel((x, y), (182, 245, 66))
    for x in range(0, 300):
        for y in range(300, 600):
            img.putpixel((x, y), (108, 44, 243))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class PalettesAndStorageTests(unittest.TestCase):
    """Verify the 64 dark-OLED palettes, path traversal defenses, cold storage and Zip Slip blocks."""

    def test_64_palettes_binary_size_and_wcag_contrast(self) -> None:
        """Ensure 64 palettes pack into exactly 768 bytes and maintain high primary/text contrast."""
        self.assertEqual(len(PALETTES), 64)
        self.assertEqual(len(PALETTES_BINARY_768), 768)
        for entry in PALETTES:
            self.assertGreaterEqual(
                contrast_ratio("#F5F7FA", entry["background"]),
                12.0,
                f"Low text contrast on palette {entry['id']} ({entry['name']})",
            )
            self.assertGreaterEqual(
                contrast_ratio(entry["primary"], entry["background"]),
                4.5,
                f"Low primary contrast on palette {entry['id']} ({entry['name']})",
            )

    def test_path_containment_cold_archive_and_zip_slip(self) -> None:
        """Block ../, symlinks, null bytes and Zip Slip while allowing isolated job workdirs and cold archive."""
        self.assertTrue(new_id("trk").startswith("trk_"))
        self.assertIsNotNone(utcnow().tzinfo)
        self.assertEqual(sanitize_token("../../etc/passwd"), "etc_passwd")
        self.assertEqual(sanitize_text("Ritual\u202e\x00  Nocturno"), "Ritual Nocturno")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = SimpleNamespace(
                storage_root=root / "storage",
                cold_storage_root=root / "cold",
                quarantine_root=root / "quarantine",
                job_workdir_root=root / "jobs",
                clamav_mode="off",
                clamav_required=False,
            )
            storage.ensure_storage_layout(cfg)

            for unsafe in ("../escape", "/etc/passwd", "", "audio/\x00bad.opus", "."):
                with self.assertRaises(storage.StorageError):
                    storage.resolve_safe_path(cfg.storage_root, unsafe)

            outside = root / "secret.txt"
            outside.write_text("top-secret")
            (cfg.storage_root / "link").symlink_to(outside)
            with self.assertRaises(storage.StorageError):
                storage.resolve_safe_path(cfg.storage_root, "link")

            workdir = storage.create_job_workdir("job_1234", cfg)
            sample = workdir / "master.wav"
            synthesize_beat_wav(sample, duration_s=2.0)
            self.assertEqual(storage.validate_audio_signature(sample, ".wav"), "wav")
            sha = storage.compute_sha256(sample)
            cold_rel = storage.archive_cold_master(sample, sha, ".wav", cfg)
            self.assertTrue(storage.cold_storage_path(cold_rel, cfg).is_file())
            storage.cleanup_job_workdir(workdir)
            self.assertFalse(workdir.exists())

            evil_zip = root / "evil.zip"
            with zipfile.ZipFile(evil_zip, "w") as zf:
                zf.writestr("../../pwned.txt", "bad")
            with self.assertRaises(storage.StorageError):
                storage.safe_extract_zip(evil_zip, root / "uz")


class SingleVersionAudioAndIllusionTests(unittest.TestCase):
    """Verify Section 2 no-recompression audio rules, Section 4 4-bit BSHM motion, 32-bit genome and WebP covers."""

    def test_single_version_audio_matrix(self) -> None:
        """Verify lossless->Opus 96k, Opus WebM->Ogg copy and AAC <=192k->M4A +faststart copy."""
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            wav_src = tdir / "lossless.wav"
            synthesize_beat_wav(wav_src, bpm=120.0, duration_s=4.0)
            wav_probe = media.probe_audio(wav_src)
            prep_lossless = media.prepare_single_delivery_audio(wav_src, tdir, "b1", wav_probe)
            self.assertEqual(prep_lossless.action, "encode_opus_96k")
            self.assertEqual(prep_lossless.extension, ".opus")

            webm_opus = tdir / "yt.webm"
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(wav_src),
                 "-c:a", "libopus", "-b:a", "96k", str(webm_opus)],
                check=True,
            )
            self.assertEqual(storage.validate_audio_signature(webm_opus, ".webm"), "webm")
            webm_probe = media.probe_audio(webm_opus)
            prep_opus = media.prepare_single_delivery_audio(webm_opus, tdir, "b2", webm_probe)
            self.assertEqual(prep_opus.action, "remux_opus")
            self.assertEqual(media.probe_audio(prep_opus.path).codec, "opus")

            aac_low = tdir / "low.m4a"
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(wav_src),
                 "-c:a", "aac", "-b:a", "128k", str(aac_low)],
                check=True,
            )
            aac_probe = media.probe_audio(aac_low)
            prep_aac = media.prepare_single_delivery_audio(aac_low, tdir, "b3", aac_probe)
            self.assertEqual(prep_aac.action, "remux_m4a_faststart")
            self.assertEqual(prep_aac.mime_type, "audio/mp4")

    def test_4bit_motion_binary_32bit_genome_and_webp_covers(self) -> None:
        """Verify BSHM 4-bit packing (~1.8 KB/3m), structural markers, genome bitfields and 96/512 WebP covers."""
        cover_hash, webp_96, webp_512, pal_id = analysis.render_webp_covers(make_test_cover_bytes())
        self.assertEqual(len(cover_hash), 20)
        self.assertTrue(0 <= pal_id < 64)
        with Image.open(io.BytesIO(webp_96)) as im96, Image.open(io.BytesIO(webp_512)) as im512:
            self.assertEqual(im96.format, "WEBP")
            self.assertEqual(im96.size, (96, 96))
            self.assertEqual(im512.format, "WEBP")
            self.assertEqual(im512.size, (512, 512))

        with tempfile.TemporaryDirectory() as tmp:
            wav_path = Path(tmp) / "track.wav"
            synthesize_beat_wav(wav_path, bpm=124.0, duration_s=16.0)
            samples = media.decode_pcm_mono(wav_path, sample_rate=11025)
            blob, n_frames, traits = analysis.compute_motion_binary(samples, sample_rate=11025, fps=20)

            self.assertEqual(n_frames, 320)
            self.assertEqual(len(blob), 12 + 160)
            version, fps, nibbles = analysis.unpack_motion_binary(blob)
            self.assertEqual(version, 1)
            self.assertEqual(fps, 20)
            self.assertEqual(len(nibbles), 320)
            self.assertIn(analysis.MARKER_CLIMAX, nibbles)
            self.assertAlmostEqual(traits["bpm"], 124.0, delta=3.5)

            genome, chosen_pal = analysis.compute_visual_genome("f" * 64, traits, preferred_palette_id=pal_id)
            self.assertTrue(0 <= genome < 2**32)
            self.assertEqual(chosen_pal, pal_id)
            decoded = analysis.unpack_visual_genome(genome)
            self.assertEqual(decoded["palette_id"], pal_id)
            self.assertIn(decoded["shape"], analysis.SHAPES)

    def test_float32_kmeans_and_sampled_blocked_silhouette(self) -> None:
        """Verify memory-safe float32 K-Means++ and blocked silhouette separation."""
        rng = np.random.default_rng(19)
        c1 = rng.normal(loc=[1.0, 0.0, 0.9, 0.1], scale=0.05, size=(20, 4)).astype(np.float32)
        c2 = rng.normal(loc=[0.0, 1.0, 0.1, 0.9], scale=0.05, size=(20, 4)).astype(np.float32)
        mat = np.vstack([c1, c2])
        labels, centroids, inertia = clustering.kmeans(mat, k=2)
        self.assertEqual(centroids.dtype, np.float32)
        self.assertLess(inertia, 2.0)
        score = clustering.silhouette(mat, labels, max_sample=30, block_size=8)
        self.assertIsNotNone(score)
        self.assertGreater(score, 0.85)


if __name__ == "__main__":
    unittest.main()
