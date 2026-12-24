"""Isolated BSH v2 job worker: /tmp/bns_jobs/{job_id}, quota settlement, snapshots, heartbeat and 10m stall alert."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
import uuid
from datetime import timedelta

from sqlalchemy import func, select, update

from app.core.config import get_settings, validate_runtime_security
from app.core.logging_obs import configure_logging, sanitize_public_error
from app.core.utils import utcnow
from app.db.session import SessionLocal
from app.models import (
    EXTERNAL_PROVIDERS,
    PROVIDER_DEEZER,
    PROVIDER_INDIE,
    PROVIDER_YOUTUBE,
    STATUS_FAILED,
    STATUS_PROCESSING,
    STATUS_QUEUED,
    STATUS_READY,
    IngestJob,
    WorkerHeartbeat,
)
from app.services import clustering, pipeline, quota, seed, storage
from app.services.deezer_client import DeezerClient
from app.services.otp_dispatcher import OTPDispatcher
from app.services.providers import (
    DeezerIngestProvider,
    IndieUploadIngestProvider,
    IngestProvider,
    ProviderError,
    YouTubeAudioIngestProvider,
)

log = logging.getLogger("bsh.worker")


def _update_job(job_id: str, **fields) -> None:
    """Persist progress, stage or status updates for a job."""
    with SessionLocal() as db:
        db.execute(update(IngestJob).where(IngestJob.id == job_id).values(updated_at=utcnow(), **fields))
        db.commit()


class JobWorker:
    """Concurrent multi-process worker claiming ingest_jobs, refreshing snapshots and emitting health telemetry."""

    def __init__(
        self,
        deezer_client: DeezerClient | None = None,
        providers: dict[str, IngestProvider] | None = None,
        concurrency: int | None = None,
    ) -> None:
        """Configure worker providers, concurrency and unique node identity."""
        self.settings = get_settings()
        dz_client = deezer_client or DeezerClient(self.settings)
        self.deezer_client = dz_client
        self.providers: dict[str, IngestProvider] = providers or {
            PROVIDER_DEEZER: DeezerIngestProvider(client=dz_client, settings=self.settings),
            PROVIDER_YOUTUBE: YouTubeAudioIngestProvider(settings=self.settings),
            PROVIDER_INDIE: IndieUploadIngestProvider(settings=self.settings),
        }
        self.dispatcher = OTPDispatcher(self.settings)
        self.concurrency = concurrency or self.settings.worker_concurrency
        self.worker_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self._active_jobs = 0
        self._last_clustering_mono = 0.0
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task] = []

    def wake(self) -> None:
        """Wake idle worker coroutines immediately."""
        self._wake.set()

    async def start(self) -> None:
        """Recover stale jobs, auto-seed empty catalog, write heartbeat/snapshot and spawn worker loops."""
        await asyncio.to_thread(self.recover_stale_jobs)
        await seed.seed_catalog_if_empty(deezer_client=self.deezer_client, settings=self.settings)
        await asyncio.to_thread(self.record_heartbeat_and_check_stall)
        await asyncio.to_thread(self._maybe_refresh_snapshots, True)
        self._tasks = [asyncio.create_task(self._loop(i)) for i in range(self.concurrency)]
        self._tasks.append(asyncio.create_task(self._housekeeping_loop()))

    async def stop(self) -> None:
        """Cancel loops cleanly on shutdown."""
        self._stop.set()
        self._wake.set()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def recover_stale_jobs(self) -> int:
        """Re-queue stuck processing jobs whose claim exceeded job_stale_after_s."""
        cutoff = utcnow() - timedelta(seconds=self.settings.job_stale_after_s)
        with SessionLocal() as db:
            res = db.execute(
                update(IngestJob)
                .where(IngestJob.status == STATUS_PROCESSING, IngestJob.claimed_at < cutoff)
                .values(status=STATUS_QUEUED, claimed_by=None, stage="Reencolado tras reinicio")
            )
            db.commit()
            return res.rowcount or 0

    def claim_next(self) -> str | None:
        """Atomically claim the oldest queued job across worker processes."""
        with SessionLocal() as db:
            candidates = db.scalars(
                select(IngestJob.id)
                .where(IngestJob.status == STATUS_QUEUED)
                .order_by(IngestJob.created_at)
                .limit(5)
            ).all()
            for job_id in candidates:
                res = db.execute(
                    update(IngestJob)
                    .where(IngestJob.id == job_id, IngestJob.status == STATUS_QUEUED)
                    .values(
                        status=STATUS_PROCESSING,
                        claimed_by=self.worker_id,
                        claimed_at=utcnow(),
                        attempts=IngestJob.attempts + 1,
                        progress=5,
                        stage="Iniciando proceso",
                        updated_at=utcnow(),
                    )
                )
                db.commit()
                if res.rowcount == 1:
                    return job_id
        return None

    async def _loop(self, _index: int) -> None:
        """Worker loop claiming and processing jobs, refreshing snapshots once a burst drains."""
        processed_since_idle = 0
        while not self._stop.is_set():
            try:
                job_id = await asyncio.to_thread(self.claim_next)
            except Exception:
                log.exception("Failed claiming job")
                job_id = None
            if job_id is None:
                if processed_since_idle > 0 and self._active_jobs == 0:
                    processed_since_idle = 0
                    try:
                        await asyncio.to_thread(self._maybe_refresh_snapshots, True)
                    except Exception:
                        log.exception("Post-drain snapshot refresh failed")
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=self.settings.worker_poll_interval_s)
                except asyncio.TimeoutError:
                    pass
                continue
            await self.process(job_id)
            processed_since_idle += 1

    async def _housekeeping_loop(self) -> None:
        """Periodic heartbeat, 10-minute stall monitor and daily batch K-Means snapshot scheduler."""
        while not self._stop.is_set():
            try:
                await asyncio.sleep(30.0)
                await asyncio.to_thread(self.record_heartbeat_and_check_stall)
                await asyncio.to_thread(self._maybe_refresh_snapshots, False)
            except asyncio.CancelledError:
                break
            except Exception:
                log.exception("Worker housekeeping error")

    def _maybe_refresh_snapshots(self, force: bool = False) -> None:
        """Run batch float32 clustering snapshot on schedule (default once every 24h)."""
        interval_s = max(300.0, self.settings.clustering_interval_hours * 3600.0)
        now_m = time.monotonic()
        if not force and (now_m - self._last_clustering_mono) < interval_s:
            return
        with SessionLocal() as db:
            clustering.compute_and_store_snapshots(db)
        self._last_clustering_mono = now_m

    def record_heartbeat_and_check_stall(self) -> dict[str, int | bool]:
        """Update worker_heartbeats and fire a Lazarus P1 alert if ingest_jobs sits undrained >10 minutes."""
        now = utcnow()
        stall_limit_s = self.settings.stalled_queue_alert_minutes * 60
        with SessionLocal() as db:
            oldest_created = db.scalar(
                select(func.min(IngestJob.created_at)).where(IngestJob.status == STATUS_QUEUED)
            )
            if oldest_created is not None:
                if oldest_created.tzinfo is None:
                    oldest_age_s = max(0, int((now.replace(tzinfo=None) - oldest_created).total_seconds()))
                else:
                    oldest_age_s = max(0, int((now - oldest_created).total_seconds()))
            else:
                oldest_age_s = 0

            hb = db.get(WorkerHeartbeat, self.worker_id)
            if hb is None:
                hb = WorkerHeartbeat(
                    worker_id=self.worker_id,
                    last_seen_at=now,
                    active_jobs=self._active_jobs,
                    oldest_queued_age_s=oldest_age_s,
                )
                db.add(hb)
            else:
                hb.last_seen_at = now
                hb.active_jobs = self._active_jobs
                hb.oldest_queued_age_s = oldest_age_s

            should_alert = False
            if oldest_age_s >= stall_limit_s:
                if hb.last_alert_at is None:
                    should_alert = True
                else:
                    last_alert = hb.last_alert_at if hb.last_alert_at.tzinfo else hb.last_alert_at.replace(tzinfo=now.tzinfo)
                    if (now - last_alert).total_seconds() >= stall_limit_s:
                        should_alert = True
                if should_alert:
                    hb.last_alert_at = now

            db.commit()

        if should_alert:
            self.dispatcher.send_ops_alert(
                title="Cola ingest_jobs estancada en BSH",
                body=(
                    f"El worker {self.worker_id} detecto jobs en estado queued con {oldest_age_s}s "
                    f"sin drenar (umbral: {stall_limit_s}s)."
                ),
                urgency="P1_HIGH",
            )
        return {"oldest_queued_age_s": oldest_age_s, "alerted": should_alert}

    async def run_until_idle(self) -> None:
        """Drain all currently queued jobs and refresh snapshots (used in tests and CLI)."""
        while True:
            job_id = await asyncio.to_thread(self.claim_next)
            if job_id is None:
                break
            await self.process(job_id)
        await asyncio.to_thread(self._maybe_refresh_snapshots, True)
        await asyncio.to_thread(self.record_heartbeat_and_check_stall)

    async def process(self, job_id: str) -> None:
        """Execute one job inside /tmp/bns_jobs/{job_id}/, settling quota and cleaning all temporaries."""
        with SessionLocal() as db:
            job = db.get(IngestJob, job_id)
            if job is None:
                return
            db.expunge(job)

        provider = self.providers.get(job.provider)
        if provider is None:
            self._fail_job(job, "Proveedor de ingesta no soportado", f"Unknown provider: {job.provider}")
            return

        workdir = storage.create_job_workdir(job.id, self.settings)
        self._active_jobs += 1
        try:
            _update_job(job.id, progress=12, stage="Descargando audio")
            acquired = await provider.acquire(job, workdir)
            entry_id = await asyncio.to_thread(self._run_pipeline_sync, job.id, acquired, workdir)
            self._complete_job(job, entry_id)
        except ProviderError as exc:
            if exc.retryable and job.attempts < self.settings.job_max_attempts:
                _update_job(
                    job.id,
                    status=STATUS_QUEUED,
                    claimed_by=None,
                    progress=0,
                    stage="Reintentando descarga",
                    public_error=sanitize_public_error(str(exc)),
                    internal_error=str(exc)[:1000],
                )
            else:
                self._fail_job(job, sanitize_public_error(str(exc)), str(exc))
        except pipeline.PipelineValidationError as exc:
            self._fail_job(job, sanitize_public_error(str(exc)), str(exc))
        except Exception as exc:
            log.exception("Unhandled failure in job %s", job.id, extra={"job_id": job.id, "worker_id": self.worker_id})
            self._fail_job(job, "No fue posible procesar el audio", repr(exc))
        finally:
            self._active_jobs = max(0, self._active_jobs - 1)
            storage.cleanup_job_workdir(workdir)

    def _run_pipeline_sync(self, job_id: str, acquired, workdir) -> str:
        """Run single-pass audio/visual preparation synchronously in a worker thread."""
        def _progress(pct: int, stage_text: str) -> None:
            _update_job(job_id, progress=pct, stage=stage_text)

        with SessionLocal() as db:
            live_job = db.get(IngestJob, job_id)
            if live_job is None:
                raise RuntimeError("Job vanished during execution")
            entry = pipeline.process_acquired_media(
                db,
                job=live_job,
                acquired=acquired,
                workdir=workdir,
                progress_cb=_progress,
                settings=self.settings,
            )
            return entry.id

    def _complete_job(self, job: IngestJob, entry_id: str) -> None:
        """Mark job ready (100%) and finalize reserved external quota chip."""
        with SessionLocal() as db:
            if job.provider in EXTERNAL_PROVIDERS:
                quota.consume_chip_for_job(db, job.id)
            db.execute(
                update(IngestJob)
                .where(IngestJob.id == job.id)
                .values(
                    status=STATUS_READY,
                    progress=100,
                    stage="Listo",
                    catalog_entry_id=entry_id,
                    public_error=None,
                    updated_at=utcnow(),
                )
            )
            db.commit()

    def _fail_job(self, job: IngestJob, public_msg: str, internal_msg: str) -> None:
        """Mark job failed, purge any staged files and refund reserved daily quota chip."""
        with SessionLocal() as db:
            live_job = db.get(IngestJob, job.id)
            if live_job is not None:
                pipeline.purge_failed_job_artifacts(db, live_job, self.settings)
            if job.provider in EXTERNAL_PROVIDERS:
                quota.refund_chip_for_job(db, job.id)
            db.execute(
                update(IngestJob)
                .where(IngestJob.id == job.id)
                .values(
                    status=STATUS_FAILED,
                    progress=0,
                    stage="Error",
                    public_error=public_msg[:255],
                    internal_error=internal_msg[:1000],
                    updated_at=utcnow(),
                )
            )
            db.commit()


def check_worker_health(max_heartbeat_age_s: int = 120) -> tuple[bool, dict[str, object]]:
    """Evaluate worker liveness and queue drain SLA for container HEALTHCHECK and /healthz/worker."""
    settings = get_settings()
    now = utcnow()
    cutoff = now - timedelta(seconds=max_heartbeat_age_s)
    stall_s = settings.stalled_queue_alert_minutes * 60
    with SessionLocal() as db:
        rows = list(db.scalars(select(WorkerHeartbeat)))
    fresh = []
    max_oldest = 0
    for row in rows:
        seen = row.last_seen_at if row.last_seen_at.tzinfo else row.last_seen_at.replace(tzinfo=now.tzinfo)
        if seen >= cutoff:
            fresh.append(row.worker_id)
            max_oldest = max(max_oldest, row.oldest_queued_age_s)
    healthy = bool(fresh) and max_oldest < stall_s
    return healthy, {
        "healthy": healthy,
        "active_workers": fresh,
        "oldest_queued_age_s": max_oldest,
        "stall_threshold_s": stall_s,
    }


async def _main() -> None:
    """Standalone worker entrypoint (`python -m app.worker`) without startup DDL."""
    settings = get_settings()
    validate_runtime_security(settings)
    configure_logging(json_output=settings.log_json)
    storage.ensure_storage_layout(settings)
    worker = JobWorker()
    await worker.start()
    log.info("BSH worker online", extra={"worker_id": worker.worker_id})
    try:
        await asyncio.Event().wait()
    finally:
        await worker.stop()


if __name__ == "__main__":
    asyncio.run(_main())
