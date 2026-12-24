"""BSH FastAPI application factory, X-Request-ID JSON telemetry, selective gzip and health endpoints."""

from __future__ import annotations

import gzip
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app import __version__
from app.api.routes import auth, deezer, groups, jobs, offline, phase2, search_home, tracks, users
from app.core.config import get_settings, validate_runtime_security
from app.core.logging_obs import configure_logging, normalize_request_id, request_id_ctx
from app.db.session import SessionLocal
from app.services import storage
from app.worker import JobWorker, check_worker_health

log = logging.getLogger("bsh.http")


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    """Validate production secrets, prepare storage layout and run optional embedded worker (no startup DDL)."""
    settings = get_settings()
    validate_runtime_security(settings)
    configure_logging(json_output=settings.log_json)
    storage.ensure_storage_layout(settings)

    worker: JobWorker | None = None
    if settings.run_worker_in_api:
        dz_override = getattr(application.state, "deezer_client", None)
        prov_override = getattr(application.state, "providers", None)
        worker = JobWorker(deezer_client=dz_override, providers=prov_override)
        application.state.worker = worker
        await worker.start()
    try:
        yield
    finally:
        if worker is not None:
            await worker.stop()


def create_app() -> FastAPI:
    """Build and configure the BSH v2 FastAPI application."""
    settings = get_settings()
    docs_enabled = not settings.is_production
    application = FastAPI(
        title=settings.app_name,
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
    )

    origins = settings.cors_origin_list
    allow_wildcard = origins == ["*"]
    dev_lan_regex = r"^https?://(localhost|127\.0\.0\.1|192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|172\.(1[6-9]|2\d|3[0-1])\.\d+\.\d+)(:\d+)?$"
    origin_regex = settings.cors_origin_regex.strip() or (None if settings.is_production else dev_lan_regex)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=["*"] if allow_wildcard else origins,
        allow_origin_regex=None if allow_wildcard else origin_regex,
        allow_credentials=not allow_wildcard,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Range", "If-None-Match", "X-Request-ID"],
        expose_headers=[
            "Content-Range",
            "Accept-Ranges",
            "Content-Length",
            "Content-Disposition",
            "ETag",
            "X-Request-ID",
        ],
    )

    @application.middleware("http")
    async def observability_and_json_gzip(request: Request, call_next) -> Response:
        """Correlate X-Request-ID, emit JSON access logs, set defensive headers and gzip JSON (never audio)."""
        req_id = normalize_request_id(request.headers.get("x-request-id"), f"req_{uuid.uuid4().hex[:16]}")
        ctx_token = request_id_ctx.set(req_id)
        started = time.perf_counter()
        try:
            response: Response = await call_next(request)
            content_type = response.headers.get("content-type", "").lower()
            accept_enc = request.headers.get("accept-encoding", "").lower()
            if (
                "gzip" in accept_enc
                and "content-encoding" not in response.headers
                and content_type.startswith(("application/json", "text/"))
                and hasattr(response, "body")
                and isinstance(response.body, (bytes, bytearray))
                and len(response.body) >= 512
            ):
                compressed = gzip.compress(bytes(response.body), compresslevel=5)
                if len(compressed) < len(response.body):
                    response.body = compressed
                    response.headers["Content-Encoding"] = "gzip"
                    response.headers["Content-Length"] = str(len(compressed))
                    vary = response.headers.get("Vary", "")
                    response.headers["Vary"] = f"{vary}, Accept-Encoding".strip(", ")

            response.headers["X-Request-ID"] = req_id
            response.headers.setdefault("X-Content-Type-Options", "nosniff")
            response.headers.setdefault("X-Frame-Options", "DENY")
            response.headers.setdefault("Referrer-Policy", "no-referrer")

            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            log.info(
                "http_request",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": response.status_code,
                    "duration_ms": elapsed_ms,
                },
            )
            return response
        finally:
            request_id_ctx.reset(ctx_token)

    application.include_router(auth.router)
    application.include_router(auth.palettes_router)
    application.include_router(users.router)
    application.include_router(groups.router)
    application.include_router(deezer.deezer_router)
    application.include_router(deezer.youtube_router)
    application.include_router(deezer.quota_router)
    application.include_router(search_home.api_router)
    application.include_router(tracks.router)
    application.include_router(offline.offline_router)
    application.include_router(offline.track_offline_router)
    application.include_router(jobs.router)
    application.include_router(phase2.router)

    @application.get("/healthz", tags=["system"])
    def healthz() -> dict:
        """Liveness and database connectivity probe."""
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
        return {"status": "ok", "service": settings.app_name, "version": __version__}

    @application.get("/healthz/worker", tags=["system"])
    def healthz_worker() -> JSONResponse:
        """Independent worker liveness and 10-minute queue drain SLA probe."""
        healthy, details = check_worker_health()
        code = status.HTTP_200_OK if healthy else status.HTTP_503_SERVICE_UNAVAILABLE
        return JSONResponse(status_code=code, content=details)

    return application


app = create_app()
