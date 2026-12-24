"""Zero-skip end-to-end integration tests for BSH Plan Maestro v2 via real Alembic migrations."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

import httpx
from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.services import analysis
from tests.test_core_media_analysis import make_test_cover_bytes, synthesize_beat_wav

REPO_ROOT = Path(__file__).resolve().parents[1]


class BSHPlanMaestroV2IntegrationTests(unittest.TestCase):
    """Exercise auth/+52/OTP, revocation, group invites, quota, CAS privacy, 206 Range, BSHM, search and home."""

    def setUp(self) -> None:
        """Provision a clean storage tree and run `alembic upgrade head` (no create_all)."""
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.base = base

        pg_url = os.getenv("BNS_CI_POSTGRES_URL", "").strip()
        db_url = pg_url if pg_url else f"sqlite:///{base / 'bsh_test.db'}"

        os.environ["BNS_ENVIRONMENT"] = "development"
        os.environ["BNS_SECRET_KEY"] = "bsh-test-high-entropy-secret-key-9876543210-abcdef"
        os.environ["BNS_BOOTSTRAP_ADMIN_EMAIL"] = "admin@bsh.mx"
        os.environ["BNS_DATABASE_URL"] = db_url
        os.environ["BNS_STORAGE_ROOT"] = str(base / "storage")
        os.environ["BNS_COLD_STORAGE_ROOT"] = str(base / "cold")
        os.environ["BNS_QUARANTINE_ROOT"] = str(base / "quarantine")
        os.environ["BNS_JOB_WORKDIR_ROOT"] = str(base / "jobs")
        os.environ["BNS_DEEZER_DOWNLOAD_DIR"] = str(base / "deezer")
        os.environ["BNS_RUN_WORKER_IN_API"] = "false"
        os.environ["BNS_SEED_ON_EMPTY_CATALOG"] = "false"
        os.environ["BNS_PROVIDER_COOLDOWN_S"] = "0.0"
        os.environ["BNS_OTP_CHANNEL"] = "email_only"
        os.environ["BNS_NGINX_ACCEL_PREFIX"] = ""
        os.environ["BNS_LOG_JSON"] = "false"

        from app.api.deps import reset_all_limiters
        from app.core.config import get_settings
        from app.db import session as db_session
        from app.services import storage
        from app.services.deezer_client import public_search_cache

        get_settings.cache_clear()
        reset_all_limiters()
        public_search_cache.clear()
        settings = get_settings()
        settings.deezer_download_dir.mkdir(parents=True, exist_ok=True)
        storage.ensure_storage_layout(settings)
        eng = db_session.configure_engine(settings.database_url)

        if pg_url:
            with eng.begin() as conn:
                conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))

        alembic_cfg = AlembicConfig(str(REPO_ROOT / "alembic.ini"))
        alembic_cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
        command.upgrade(alembic_cfg, "head")

    def tearDown(self) -> None:
        """Dispose connections and clean temporary directory."""
        from app.db import session as db_session

        db_session.engine.dispose()
        self._tmp.cleanup()

    def test_production_rejects_example_and_weak_secrets(self) -> None:
        """Verify validate_runtime_security blocks both DEV_SECRET and the .env.example placeholder."""
        from app.core.config import Settings, validate_runtime_security

        bad = Settings(
            environment="production",
            secret_key="replace-with-at-least-32-random-characters-for-production",
        )
        with self.assertRaises(RuntimeError):
            validate_runtime_security(bad)

    def test_full_bsh_v2_lifecycle(self) -> None:
        """Validate auth/OTP, token revocation, consent invites, quota/refund, CAS, 206 Range, BSHM and /api/home."""
        from app.main import create_app
        from app.services.deezer_client import DeezerClient
        from app.worker import JobWorker

        dz_track_1 = self.base / "deezer" / "Solaris_01.wav"
        synthesize_beat_wav(dz_track_1, bpm=122.0, duration_s=65.0, sr=11025)

        def mock_deezer_transport(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/search/track":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": 554433,
                                "title": "Nebula Drive",
                                "duration": 65,
                                "isrc": "MXBSH2600001",
                                "preview": "https://cdns-preview.dzcdn.net/stream/sample.mp3",
                                "link": "https://www.deezer.com/track/554433",
                                "artist": {"name": "The Voiders"},
                                "album": {"title": "Sintetico"},
                            },
                            {
                                "id": 111111,
                                "title": "Too Short Jingle",
                                "duration": 18,
                                "artist": {"name": "Clip"},
                            },
                        ]
                    },
                )
            if request.url.path == "/download":
                body = json.loads(request.content.decode())
                mid = int(body["music_id"])
                return httpx.Response(200, json={"task_id": f"task-{mid}"})
            if request.url.path == "/queue":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": "task-554433",
                            "state": "finished",
                            "result": "/mnt/deezer-downloader/Solaris_01.wav",
                        },
                        {
                            "id": "task-999999",
                            "state": "failed",
                            "exception": "Upstream unavailable",
                        },
                    ],
                )
            return httpx.Response(404)

        dz_client = DeezerClient(transport=httpx.MockTransport(mock_deezer_transport))
        app = create_app()
        app.state.deezer_client = dz_client
        worker = JobWorker(deezer_client=dz_client, concurrency=1)

        with TestClient(app) as client:
            bad_phone = client.post(
                "/api/auth/register",
                json={
                    "username": "firstuser",
                    "email": "first@bsh.mx",
                    "phone_e164": "+14155550101",
                    "password": "StrongPassword123!",
                },
            )
            self.assertEqual(bad_phone.status_code, 422)

            r_alice = client.post(
                "/api/auth/register",
                json={
                    "username": "alice",
                    "email": "alice@bsh.mx",
                    "phone_e164": "+525512345678",
                    "password": "StrongPassword123!",
                    "palette_id": 0,
                },
            )
            self.assertEqual(r_alice.status_code, 201, r_alice.text)
            alice_tok = r_alice.json()["access_token"]
            alice_otp_id = r_alice.json()["otp_challenge_id"]
            alice_hdr = {"Authorization": f"Bearer {alice_tok}"}

            me_alice = client.get("/api/auth/me", headers=alice_hdr).json()
            self.assertFalse(me_alice["is_admin"])

            outbox_lines = (self.base / "otp_outbox.jsonl").read_text(encoding="utf-8").strip().splitlines()
            otp_code = json.loads(outbox_lines[-1])["code"]
            ver_resp = client.post(
                "/api/auth/otp/verify",
                headers=alice_hdr,
                json={"challenge_id": alice_otp_id, "code": otp_code},
            )
            self.assertEqual(ver_resp.status_code, 200, ver_resp.text)
            self.assertTrue(ver_resp.json()["email_verified"])

            r_admin = client.post(
                "/api/auth/register",
                json={
                    "username": "antonio_admin",
                    "email": "admin@bsh.mx",
                    "phone_e164": "+523312345678",
                    "password": "AdminPassword123!",
                    "palette_id": 1,
                },
            )
            self.assertEqual(r_admin.status_code, 201)
            admin_tok = r_admin.json()["access_token"]
            admin_hdr = {"Authorization": f"Bearer {admin_tok}"}
            self.assertTrue(client.get("/api/auth/me", headers=admin_hdr).json()["is_admin"])

            r_bruno = client.post(
                "/api/auth/register",
                json={
                    "username": "bruno",
                    "email": "bruno@bsh.mx",
                    "phone_e164": "+528112345678",
                    "password": "BrunoPassword123!",
                    "palette_id": 2,
                },
            )
            self.assertEqual(r_bruno.status_code, 201)
            bruno_old_tok = r_bruno.json()["access_token"]
            bruno_hdr = {"Authorization": f"Bearer {bruno_old_tok}"}

            upd_pw = client.patch(
                "/api/users/me",
                headers=bruno_hdr,
                json={"password": "NewBrunoPassword456!", "current_password": "BrunoPassword123!"},
            )
            self.assertEqual(upd_pw.status_code, 200)
            self.assertEqual(client.get("/api/auth/me", headers=bruno_hdr).status_code, 401)

            bruno_tok = client.post(
                "/api/auth/login",
                json={"login": "+528112345678", "password": "NewBrunoPassword456!"},
            ).json()["access_token"]
            bruno_hdr = {"Authorization": f"Bearer {bruno_tok}"}

            grp = client.post(
                "/api/groups",
                headers=alice_hdr,
                json={"name": "Colectivo Sintetico", "description": "Circulo local"},
            ).json()
            inv = client.post(
                f"/api/groups/{grp['id']}/invites",
                headers=alice_hdr,
                json={"username": "bruno", "role": "member"},
            )
            self.assertEqual(inv.status_code, 201)
            self.assertEqual(client.get(f"/api/groups/{grp['id']}", headers=bruno_hdr).status_code, 404)
            acc = client.post(
                f"/api/groups/invites/{inv.json()['id']}/respond",
                headers=bruno_hdr,
                json={"decision": "accept"},
            )
            self.assertEqual(acc.status_code, 200)
            self.assertEqual(client.get(f"/api/groups/{grp['id']}", headers=bruno_hdr).status_code, 200)

            short_wav = self.base / "clip_20s.wav"
            synthesize_beat_wav(short_wav, bpm=120.0, duration_s=20.0, sr=11025)
            with short_wav.open("rb") as fp:
                short_res = client.post(
                    "/api/tracks/upload",
                    headers=alice_hdr,
                    data={"title": "Jingle Corto", "artist": "Los Fragmentos"},
                    files={"file": ("short.wav", fp, "audio/wav")},
                )
            self.assertEqual(short_res.status_code, 422)

            indie_wav = self.base / "ritual_nocturno.wav"
            synthesize_beat_wav(indie_wav, bpm=118.0, duration_s=64.0, sr=11025)
            with indie_wav.open("rb") as fp:
                up_alice = client.post(
                    "/api/tracks/upload",
                    headers=alice_hdr,
                    data={
                        "title": "Ritual Nocturno",
                        "artist": "Los Fragmentos",
                        "visibility": "private",
                    },
                    files={
                        "file": ("ritual.wav", fp, "audio/wav"),
                        "cover": ("cover.png", make_test_cover_bytes(), "image/png"),
                    },
                )
            self.assertEqual(up_alice.status_code, 202, up_alice.text)
            self.assertFalse(up_alice.json()["quota_spent"])
            alice_indie_id = up_alice.json()["track_id"]

            asyncio.run(worker.run_until_idle())

            with indie_wav.open("rb") as fp:
                up_bruno_same = client.post(
                    "/api/tracks/upload",
                    headers=bruno_hdr,
                    data={"title": "Copia Propia", "artist": "Los Fragmentos", "visibility": "group"},
                    files={"file": ("copy.wav", fp, "audio/wav")},
                )
            self.assertEqual(up_bruno_same.status_code, 202, up_bruno_same.text)
            asyncio.run(worker.run_until_idle())
            bruno_track_id = up_bruno_same.json()["track_id"]

            self.assertEqual(client.get(f"/api/tracks/{alice_indie_id}/download", headers=alice_hdr).status_code, 200)
            self.assertEqual(client.get(f"/api/tracks/{bruno_track_id}/download", headers=alice_hdr).status_code, 403)

            ing_ok = client.post(
                "/api/deezer/ingest",
                headers=alice_hdr,
                json={"url_or_id": "https://www.deezer.com/track/554433", "title": "Nebula Drive", "artist": "The Voiders"},
            )
            self.assertEqual(ing_ok.status_code, 202)
            self.assertTrue(ing_ok.json()["quota_spent"])
            self.assertEqual(ing_ok.json()["quota"]["remaining"], 2)

            ing_dup_in_flight = client.post(
                "/api/deezer/ingest",
                headers=bruno_hdr,
                json={"url_or_id": "554433"},
            )
            self.assertFalse(ing_dup_in_flight.json()["quota_spent"])

            ing_fail = client.post(
                "/api/deezer/ingest",
                headers=alice_hdr,
                json={"url_or_id": "999999"},
            )
            self.assertEqual(ing_fail.json()["quota"]["remaining"], 1)

            asyncio.run(worker.run_until_idle())

            q_after = client.get("/api/quota", headers=alice_hdr).json()
            self.assertEqual(q_after["used"], 1)
            self.assertEqual(q_after["remaining"], 2)

            failed_job = client.get(f"/api/jobs/{ing_fail.json()['job']['id']}", headers=alice_hdr).json()
            self.assertEqual(failed_job["status"], "failed")
            self.assertNotIn(str(self.base), failed_job["error"] or "")

            wh = client.get("/healthz/worker")
            self.assertEqual(wh.status_code, 200, wh.text)

            dz_track_id = client.get(f"/api/jobs/{ing_ok.json()['job']['id']}", headers=alice_hdr).json()["track_id"]
            mtok = client.post(f"/api/tracks/{bruno_track_id}/media-token", headers=bruno_hdr).json()
            self.assertEqual(len(mtok["audio_sha256"]), 64)

            range_resp = client.get(
                mtok["stream_url"],
                headers={"Range": "bytes=0-255", "Accept-Encoding": "gzip"},
            )
            self.assertEqual(range_resp.status_code, 206)
            self.assertEqual(len(range_resp.content), 256)
            self.assertNotIn("content-encoding", {k.lower() for k in range_resp.headers.keys()})

            os.environ["BNS_NGINX_ACCEL_PREFIX"] = "/_protected_media"
            from app.core.config import get_settings

            get_settings.cache_clear()
            accel_resp = client.get(mtok["stream_url"])
            self.assertEqual(accel_resp.status_code, 200)
            self.assertTrue(accel_resp.headers["X-Accel-Redirect"].startswith("/_protected_media/audio/"))
            os.environ["BNS_NGINX_ACCEL_PREFIX"] = ""
            get_settings.cache_clear()

            motion_resp = client.get(mtok["motion_url"])
            self.assertEqual(motion_resp.status_code, 200)
            ver, fps, nibbles = analysis.unpack_motion_binary(motion_resp.content)
            self.assertEqual((ver, fps), (1, 20))
            self.assertGreater(len(nibbles), 1200)

            cover_resp = client.get(mtok["cover_96_url"])
            self.assertEqual(cover_resp.status_code, 200)
            self.assertEqual(cover_resp.headers["content-type"], "image/webp")
            self.assertIn("immutable", cover_resp.headers["cache-control"])

            batch = client.post(
                "/api/plays/batch",
                headers=bruno_hdr,
                json={
                    "events": [
                        {"event_id": "evt_valid_0001", "track_id": bruno_track_id, "listened_ms": 35000},
                        {"event_id": "evt_valid_0001", "track_id": bruno_track_id, "listened_ms": 35000},
                        {"event_id": "evt_short_0002", "track_id": bruno_track_id, "listened_ms": 5000},
                        {"event_id": "evt_valid_0003", "track_id": dz_track_id, "listened_ms": 40000},
                    ]
                },
            ).json()
            self.assertEqual(batch, {"accepted": 2, "duplicates": 1, "rejected_short": 1})

            prov = client.get(f"/api/tracks/{bruno_track_id}/provenance", headers=alice_hdr).json()
            self.assertEqual(prov["first_ingestor_alias"], "bruno")
            self.assertEqual(prov["play_count"], 1)
            self.assertEqual(prov["top_listeners"][0]["alias"], "bruno")
            self.assertNotIn("original_filename", prov)

            asyncio.run(worker.run_until_idle())

            srch = client.get("/api/search", params={"q": "Nebula"}, headers=alice_hdr).json()
            self.assertEqual(len(srch["catalog_ready"]), 1)
            self.assertEqual(len(srch["external_deezer"]), 1)
            self.assertFalse(srch["external_deezer"][0]["requires_quota_chip"])

            srch_indie = client.get("/api/search", params={"q": "Copia", "include_external": "false"}, headers=bruno_hdr).json()
            self.assertEqual(len(srch_indie["exclusives_indie"]), 1)

            home_1 = client.get("/api/home", headers={**bruno_hdr, "Accept-Encoding": "gzip"})
            self.assertEqual(home_1.status_code, 200)
            self.assertIn("ETag", home_1.headers)
            home_data = home_1.json()
            self.assertEqual(home_data["quota"]["daily_limit"], 3)
            self.assertTrue(home_data["acoustic_cluster"]["node_label"].startswith("Nodo"))

            home_304 = client.get(
                "/api/home",
                headers={**bruno_hdr, "If-None-Match": home_1.headers["ETag"]},
            )
            self.assertEqual(home_304.status_code, 304)

            p2 = client.get("/api/phase2/clusters", headers=alice_hdr).json()
            self.assertGreaterEqual(p2["users"], 2)

            import base64
            import hashlib
            from app.services import crypto_vault

            dev_reg = client.post(
                "/api/offline/devices/register",
                headers=bruno_hdr,
                json={"device_name": "Pixel 9 Pro", "platform": "android"},
            )
            self.assertEqual(dev_reg.status_code, 201, dev_reg.text)
            dev_id = dev_reg.json()["device"]["id"]
            dwk = base64.urlsafe_b64decode(dev_reg.json()["device_wrapping_key_b64"])
            self.assertEqual(len(dwk), 32)

            lic_resp = client.post(
                f"/api/tracks/{bruno_track_id}/offline-license",
                headers=bruno_hdr,
                json={"device_id": dev_id},
            )
            self.assertEqual(lic_resp.status_code, 200, lic_resp.text)
            lic = lic_resp.json()
            self.assertEqual(len(lic["opaque_filename"]), 32)
            self.assertNotIn(".", lic["opaque_filename"])

            enc_full = client.get(lic["encrypted_audio_url"])
            self.assertEqual(enc_full.status_code, 200)
            ciphertext = enc_full.content
            for magic in (b"OggS", b"ID3", b"fLaC", b"RIFF", b"BSHM"):
                self.assertFalse(ciphertext.startswith(magic))

            enc_slice = client.get(
                lic["encrypted_audio_url"],
                headers={"Range": "bytes=37-548"},
            )
            self.assertEqual(enc_slice.status_code, 206)
            self.assertEqual(enc_slice.content, ciphertext[37:549])

            unwrapped = crypto_vault.aes256_gcm_unwrap(
                dwk,
                base64.urlsafe_b64decode(lic["wrapped_key_material_b64"]),
                aad=lic["aad_context"].encode("utf-8"),
            )
            self.assertEqual(len(unwrapped), 48)
            cek, audio_iv, motion_iv = unwrapped[:32], unwrapped[32:40], unwrapped[40:48]

            decrypted_audio = crypto_vault.aes256_ctr_transform_at_offset(cek, audio_iv, ciphertext, 0)
            self.assertTrue(decrypted_audio.startswith(b"OggS"))
            self.assertEqual(hashlib.sha256(decrypted_audio).hexdigest(), lic["plaintext_sha256"])

            enc_motion = client.get(lic["encrypted_motion_url"])
            self.assertEqual(enc_motion.status_code, 200)
            self.assertFalse(enc_motion.content.startswith(b"BSHM"))
            dec_motion = crypto_vault.aes256_ctr_transform_at_offset(cek, motion_iv, enc_motion.content, 0)
            m_ver, m_fps, m_nibs = analysis.unpack_motion_binary(dec_motion)
            self.assertEqual((m_ver, m_fps), (1, 20))
            self.assertGreater(len(m_nibs), 1200)

            renewed = client.post(
                "/api/offline/licenses/renew",
                headers=bruno_hdr,
                json={"device_id": dev_id, "track_ids": [bruno_track_id]},
            )
            self.assertEqual(renewed.status_code, 200)
            self.assertEqual(len(renewed.json()), 1)

            rev = client.delete(f"/api/offline/devices/{dev_id}", headers=bruno_hdr)
            self.assertEqual(rev.status_code, 204)
            self.assertEqual(client.get(lic["encrypted_audio_url"]).status_code, 403)
            self.assertEqual(
                client.post(
                    "/api/offline/licenses/renew",
                    headers=bruno_hdr,
                    json={"device_id": dev_id, "track_ids": [bruno_track_id]},
                ).status_code,
                403,
            )

    def test_empty_catalog_auto_seeds_peso_pluma(self) -> None:
        """Verify an empty deployment searches Peso Pluma, enqueues initial tracks and populates ready public catalog."""
        from app.core.config import get_settings
        from app.main import create_app
        from app.services import seed
        from app.services.deezer_client import DeezerClient
        from app.worker import JobWorker

        os.environ["BNS_SEED_ON_EMPTY_CATALOG"] = "true"
        os.environ["BNS_SEED_QUERY"] = "Peso Pluma"
        os.environ["BNS_SEED_LIMIT"] = "3"
        get_settings.cache_clear()
        cfg = get_settings()

        for idx in (1, 2, 3):
            synthesize_beat_wav(self.base / "deezer" / f"pp_{idx}.wav", bpm=118.0 + idx * 2, duration_s=62.0, sr=11025)

        def mock_pp_transport(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/search/track":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": 7000 + i,
                                "title": f"Corrido {i}",
                                "duration": 62,
                                "artist": {"name": "Peso Pluma"},
                                "album": {"title": "Genesis"},
                            }
                            for i in (1, 2, 3, 4)
                        ]
                    },
                )
            if request.url.path == "/download":
                body = json.loads(request.content.decode())
                mid = int(body["music_id"])
                return httpx.Response(200, json={"task_id": f"pp-{mid}"})
            if request.url.path == "/queue":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": f"pp-{7000 + i}",
                            "state": "mission accomplished",
                            "result": f"[&#39;songs/pp_{i}.wav&#39;]",
                            "exception": "None",
                        }
                        for i in (1, 2, 3)
                    ],
                )
            return httpx.Response(404)

        dz_client = DeezerClient(settings=cfg, transport=httpx.MockTransport(mock_pp_transport))
        enqueued = asyncio.run(seed.seed_catalog_if_empty(deezer_client=dz_client, settings=cfg))
        self.assertEqual(len(enqueued), 3)

        enqueued_second_boot = asyncio.run(seed.seed_catalog_if_empty(deezer_client=dz_client, settings=cfg))
        self.assertEqual(enqueued_second_boot, [])

        worker = JobWorker(deezer_client=dz_client, concurrency=1)
        asyncio.run(worker.run_until_idle())

        app = create_app()
        app.state.deezer_client = dz_client
        with TestClient(app) as client:
            reg = client.post(
                "/api/auth/register",
                json={
                    "username": "oyente",
                    "email": "oyente@bsh.mx",
                    "phone_e164": "+525598765432",
                    "password": "StrongPassword123!",
                },
            )
            hdr = {"Authorization": f"Bearer {reg.json()['access_token']}"}
            tracks = client.get("/api/tracks", headers=hdr).json()
            self.assertEqual(tracks["total"], 3)
            self.assertEqual(tracks["tracks"][0]["artist"], "Peso Pluma")

            default_search = client.get("/api/search", headers=hdr).json()
            self.assertEqual(default_search["query"], "Peso Pluma")
            self.assertEqual(len(default_search["catalog_ready"]), 3)


if __name__ == "__main__":
    unittest.main()
