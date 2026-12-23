"""Job polling endpoints returning status (queued/processing/ready/failed), 0-100 progress and readable stage."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.api.routes.deezer import serialize_job
from app.db.session import get_db
from app.models import IngestJob, User
from app.schemas import JobOut

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


@router.get("", response_model=list[JobOut])
def list_jobs(
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(50, ge=1, le=200),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[JobOut]:
    """List recent ingest jobs owned by the caller (or all jobs for global admins)."""
    stmt = select(IngestJob).order_by(IngestJob.created_at.desc()).limit(limit)
    if not user.is_admin:
        stmt = stmt.where(IngestJob.user_id == user.id)
    if status_filter:
        stmt = stmt.where(IngestJob.status == status_filter)
    return [serialize_job(job) for job in db.scalars(stmt)]


@router.get("/{job_id}", response_model=JobOut)
def get_job(
    job_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> JobOut:
    """Return current job progress (0-100) and human-readable stage without internal server paths."""
    job = db.get(IngestJob, job_id)
    if job is None or (not user.is_admin and job.user_id != user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Trabajo no encontrado")
    return serialize_job(job)
