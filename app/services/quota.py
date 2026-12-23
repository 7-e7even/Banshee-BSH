"""Atomic daily external ingest quota (3 chips/day in America/Mexico_City) with automatic failure refund."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.utils import utcnow
from app.models import QUOTA_CONSUMED, QUOTA_REFUNDED, QUOTA_RESERVED, QuotaReservation, User
from app.schemas import QuotaStatusOut


class QuotaExhaustedError(Exception):
    """Raised when a user has no remaining daily external ingest chips."""

    def __init__(self, quota: QuotaStatusOut) -> None:
        super().__init__("Daily external ingest quota exhausted")
        self.quota = quota


def current_quota_window(settings: Settings | None = None, now_utc: datetime | None = None) -> tuple[str, datetime]:
    """Return (YYYY-MM-DD quota_day, UTC resets_at timestamp for next local midnight)."""
    cfg = settings or get_settings()
    ref = now_utc or utcnow()
    tz = ZoneInfo(cfg.quota_timezone)
    local_now = ref.astimezone(tz)
    quota_day = local_now.date().isoformat()
    next_midnight_local = datetime.combine(local_now.date() + timedelta(days=1), time.min, tzinfo=tz)
    return quota_day, next_midnight_local.astimezone(timezone.utc)


def get_quota_status(db: Session, user_id: str, settings: Settings | None = None) -> QuotaStatusOut:
    """Compute current chip usage and exact resets_at without polling overhead."""
    cfg = settings or get_settings()
    quota_day, resets_at = current_quota_window(cfg)
    used = db.scalar(
        select(func.count())
        .select_from(QuotaReservation)
        .where(
            QuotaReservation.user_id == user_id,
            QuotaReservation.quota_day == quota_day,
            QuotaReservation.status.in_([QUOTA_RESERVED, QUOTA_CONSUMED]),
        )
    ) or 0
    limit = cfg.daily_external_quota
    remaining = max(0, limit - int(used))
    return QuotaStatusOut(daily_limit=limit, used=int(used), remaining=remaining, resets_at=resets_at)


def reserve_chip_for_job(
    db: Session,
    *,
    user_id: str,
    provider: str,
    job_id: str,
    settings: Settings | None = None,
) -> tuple[QuotaReservation, QuotaStatusOut]:
    """Serialize per-user quota checks and reserve 1 daily chip inside the caller's transaction."""
    cfg = settings or get_settings()
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        db.execute(select(User.id).where(User.id == user_id).with_for_update())
    elif dialect == "sqlite":
        db.execute(text("SELECT 1"))

    quota_day, resets_at = current_quota_window(cfg)
    used = db.scalar(
        select(func.count())
        .select_from(QuotaReservation)
        .where(
            QuotaReservation.user_id == user_id,
            QuotaReservation.quota_day == quota_day,
            QuotaReservation.status.in_([QUOTA_RESERVED, QUOTA_CONSUMED]),
        )
    ) or 0
    limit = cfg.daily_external_quota
    if int(used) >= limit:
        raise QuotaExhaustedError(
            QuotaStatusOut(daily_limit=limit, used=int(used), remaining=0, resets_at=resets_at)
        )

    reservation = QuotaReservation(
        user_id=user_id,
        quota_day=quota_day,
        provider=provider,
        job_id=job_id,
        status=QUOTA_RESERVED,
    )
    db.add(reservation)
    db.flush()
    new_used = int(used) + 1
    status_out = QuotaStatusOut(
        daily_limit=limit,
        used=new_used,
        remaining=max(0, limit - new_used),
        resets_at=resets_at,
    )
    return reservation, status_out


def consume_chip_for_job(db: Session, job_id: str) -> None:
    """Finalize a reserved chip once external ingest succeeds."""
    db.execute(
        update(QuotaReservation)
        .where(QuotaReservation.job_id == job_id, QuotaReservation.status == QUOTA_RESERVED)
        .values(status=QUOTA_CONSUMED, updated_at=utcnow())
    )


def refund_chip_for_job(db: Session, job_id: str) -> None:
    """Return a reserved chip to the user when an external ingest job fails."""
    db.execute(
        update(QuotaReservation)
        .where(QuotaReservation.job_id == job_id, QuotaReservation.status == QUOTA_RESERVED)
        .values(status=QUOTA_REFUNDED, updated_at=utcnow())
    )
