"""Runtime configuration for BSH API and worker processes loaded from BNS_* environment variables."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEV_SECRET = "change-me-dev-secret-do-not-use-in-production-0000"
FORBIDDEN_PRODUCTION_SECRETS = {
    DEV_SECRET,
    "replace-with-at-least-32-random-characters-for-production",
    "replace-with-at-least-32-random-hex-characters",
    "changeme",
}

OTPChannelMode = Literal["sms_with_email_fallback", "email_only", "sms_only"]


class Settings(BaseSettings):
    """Typed configuration for BSH API, background worker and deployment adapters."""

    model_config = SettingsConfigDict(env_prefix="BNS_", env_file=".env", extra="ignore")

    app_name: str = "BSH Core API"
    environment: str = "development"

    database_url: str = "sqlite:///./bns-data/bsh.db"
    db_echo: bool = False

    secret_key: str = DEV_SECRET
    jwt_algorithm: str = "HS256"
    access_token_ttl_minutes: int = 60 * 12
    media_token_ttl_minutes: int = Field(default=20, ge=5, le=60)
    allow_registration: bool = True
    require_verified_account: bool = False
    bootstrap_admin_email: str = ""
    default_group_name: str = "BSH Nodo Inicial"

    cors_origins: str = (
        "http://localhost,https://localhost,capacitor://localhost,"
        "http://tauri.localhost,https://tauri.localhost,"
        "http://localhost:5173,http://localhost:8080,http://localhost:4173"
    )
    cors_origin_regex: str = ""
    trusted_proxy_ips: str = "127.0.0.1"

    storage_root: Path = Path("./bns-data/storage")
    cold_storage_root: Path = Path("./bns-data/cold-masters")
    quarantine_root: Path = Path("./bns-data/quarantine")
    job_workdir_root: Path = Path("/tmp/bns_jobs")

    nginx_accel_prefix: str = ""

    max_upload_bytes: int = 80 * 1024 * 1024
    max_cover_bytes: int = 5 * 1024 * 1024
    min_duration_s: int = 60
    max_duration_s: int = 600
    max_indie_approved_duration_s: int = 3600
    clamav_mode: str = Field(default="off", description="off | clamscan | clamdscan")
    clamav_required: bool = False

    ios_legacy_aac: bool = False
    analysis_sample_rate: int = 11025
    motion_fps: int = 20

    daily_external_quota: int = 3
    quota_timezone: str = "America/Mexico_City"

    deezer_public_api_url: str = "https://api.deezer.com"
    deezer_downloader_url: str = "http://localhost:5000"
    deezer_download_dir: Path = Path("./bns-data/deezer-downloads")
    deezer_remote_dir: str = "/mnt/deezer-downloader"
    deezer_music_root: str = ""
    deezer_timeout_s: float = 15.0
    deezer_task_timeout_s: int = 600
    deezer_poll_interval_s: float = 2.0
    provider_cooldown_s: float = 2.5

    ytdlp_binary: str = "yt-dlp"
    youtube_concurrency: int = 1
    youtube_task_timeout_s: int = 300

    search_cache_ttl_s: int = 180

    seed_on_empty_catalog: bool = True
    seed_query: str = "Peso Pluma"
    seed_limit: int = Field(default=15, ge=1, le=25)

    otp_channel: OTPChannelMode = "email_only"
    otp_ttl_minutes: int = 10
    otp_max_attempts: int = 5
    otp_cooldown_s: int = 60
    otp_daily_sms_limit: int = 3

    lazzarus_dispatch_url: str = ""
    lazzarus_dispatch_api_key: str = ""
    lazzarus_sms_gateway_domain: str = ""
    smtp_host: str = Field(default_factory=lambda: os.getenv("LAZZARUS_SMTP_HOST", ""))
    smtp_port: int = Field(default_factory=lambda: int(os.getenv("LAZZARUS_SMTP_PORT", "465")))
    smtp_use_ssl: bool = Field(
        default_factory=lambda: os.getenv("LAZZARUS_SMTP_USE_SSL", "true").lower() == "true"
    )
    smtp_user: str = Field(default_factory=lambda: os.getenv("LAZZARUS_SMTP_USER", ""))
    smtp_password: str = Field(default_factory=lambda: os.getenv("LAZZARUS_SMTP_APP_PASSWORD", ""))
    smtp_sender_name: str = Field(default_factory=lambda: os.getenv("LAZZARUS_SENDER_NAME", "BSH // Project Lazarus"))

    run_worker_in_api: bool = False
    worker_concurrency: int = 2
    worker_poll_interval_s: float = 3.0
    job_max_attempts: int = 2
    job_stale_after_s: int = 1200
    stalled_queue_alert_minutes: int = 10
    clustering_interval_hours: int = 24

    offline_license_ttl_days: int = 30
    max_devices_per_user: int = 5

    log_json: bool = True

    @field_validator("storage_root", "cold_storage_root", "quarantine_root", "job_workdir_root", "deezer_download_dir")
    @classmethod
    def _resolve_paths(cls, value: Path) -> Path:
        """Resolve configured directories to absolute canonical filesystem paths."""
        return Path(value).expanduser().resolve()

    @property
    def cors_origin_list(self) -> list[str]:
        """Return configured CORS origins as a list."""
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def is_production(self) -> bool:
        """Return True when running in production mode."""
        return self.environment.lower() in {"prod", "production"}


def validate_runtime_security(settings: Settings) -> None:
    """Abort startup in production if BNS_SECRET_KEY is weak, short or a known placeholder."""
    if not settings.is_production:
        return
    key = settings.secret_key.strip()
    if (
        len(key) < 32
        or key in FORBIDDEN_PRODUCTION_SECRETS
        or key.lower().startswith("replace-with-")
        or len(set(key)) < 10
    ):
        raise RuntimeError(
            "Refusing to start BSH in production: BNS_SECRET_KEY must be a high-entropy secret (>=32 chars)"
        )


@lru_cache
def get_settings() -> Settings:
    """Return the cached Settings singleton."""
    return Settings()
