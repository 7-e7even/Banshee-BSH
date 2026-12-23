"""BSH v2 relational models: users, OTP, groups/invites, CAS blobs, catalog, quota, plays and snapshots."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.utils import new_id, utcnow
from app.db.session import Base

JSONType = JSON().with_variant(JSONB(), "postgresql")

ROLE_OWNER = "owner"
ROLE_ADMIN = "admin"
ROLE_MEMBER = "member"

INVITE_PENDING = "pending"
INVITE_ACCEPTED = "accepted"
INVITE_DECLINED = "declined"

VISIBILITY_PRIVATE = "private"
VISIBILITY_GROUP = "group"
VISIBILITY_PUBLIC = "public"

PROVIDER_DEEZER = "deezer"
PROVIDER_YOUTUBE = "youtube_audio"
PROVIDER_INDIE = "indie_upload"
EXTERNAL_PROVIDERS = (PROVIDER_DEEZER, PROVIDER_YOUTUBE)

STATUS_QUEUED = "queued"
STATUS_PROCESSING = "processing"
STATUS_READY = "ready"
STATUS_FAILED = "failed"

QUOTA_RESERVED = "reserved"
QUOTA_CONSUMED = "consumed"
QUOTA_REFUNDED = "refunded"


class User(Base):
    """Registered BSH community member with mandatory +52 phone, revocable token_version and UI palette."""

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("usr"))
    username: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    phone_e164: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    phone_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    token_version: Mapped[int] = mapped_column(Integer, default=1)
    palette_id: Mapped[int] = mapped_column(Integer, default=0)
    cluster_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_indie_artist: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    memberships: Mapped[list[GroupMember]] = relationship(back_populates="user", cascade="all, delete-orphan")


class OTPChallenge(Base):
    """HMAC-SHA256 OTP verification challenge with 10-minute TTL and 5-attempt cap."""

    __tablename__ = "otp_challenges"
    __table_args__ = (Index("ix_otp_user_created", "user_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("otp"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    purpose: Mapped[str] = mapped_column(String(24))
    channel_used: Mapped[str] = mapped_column(String(16))
    target: Mapped[str] = mapped_column(String(254))
    code_hmac: Mapped[str] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Group(Base):
    """Acoustic circle or collective of users sharing catalog entries."""

    __tablename__ = "groups"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("grp"))
    name: Mapped[str] = mapped_column(String(60))
    description: Mapped[str | None] = mapped_column(String(280), nullable=True)
    owner_user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    members: Mapped[list[GroupMember]] = relationship(back_populates="group", cascade="all, delete-orphan")


class GroupMember(Base):
    """Active group membership created only by group creation, default bootstrap or accepted invite."""

    __tablename__ = "group_members"

    group_id: Mapped[str] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    role: Mapped[str] = mapped_column(String(16), default=ROLE_MEMBER)
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    group: Mapped[Group] = relationship(back_populates="members")
    user: Mapped[User] = relationship(back_populates="memberships")


class GroupInvite(Base):
    """Pending or resolved invitation requiring explicit acceptance by the invited user."""

    __tablename__ = "group_invites"
    __table_args__ = (Index("ix_group_invites_target_status", "invited_user_id", "status"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("inv"))
    group_id: Mapped[str] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"))
    invited_user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    invited_by_user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    role: Mapped[str] = mapped_column(String(16), default=ROLE_MEMBER)
    status: Mapped[str] = mapped_column(String(16), default=INVITE_PENDING)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AudioBlob(Base):
    """Content-addressed single-version audio asset, 4-bit motion binary, 32-bit genome and WebP covers."""

    __tablename__ = "audio_blobs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("blb"))
    sha256_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    delivery_sha256: Mapped[str] = mapped_column(String(64), index=True)
    delivery_rel_path: Mapped[str] = mapped_column(String(255))
    delivery_mime: Mapped[str] = mapped_column(String(64))
    delivery_codec: Mapped[str] = mapped_column(String(24))
    delivery_bitrate_kbps: Mapped[int] = mapped_column(Integer)
    delivery_size_bytes: Mapped[int] = mapped_column(BigInteger)
    legacy_aac_rel_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cold_master_rel_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer)
    bpm: Mapped[float | None] = mapped_column(Float, nullable=True)
    visual_genome: Mapped[int] = mapped_column(BigInteger)
    palette_id: Mapped[int] = mapped_column(Integer, default=0)
    motion_rel_path: Mapped[str] = mapped_column(String(255))
    motion_frames: Mapped[int] = mapped_column(Integer)
    cover_hash: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    cover_96_rel_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cover_512_rel_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CatalogEntry(Base):
    """User- or group-scoped catalog entry separated from physical AudioBlob bytes."""

    __tablename__ = "catalog_entries"
    __table_args__ = (
        Index("ix_catalog_provider_ext", "provider", "external_id"),
        Index("ix_catalog_status_indie", "status", "is_indie"),
        Index("ix_catalog_group_vis", "group_id", "visibility"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("trk"))
    blob_id: Mapped[str | None] = mapped_column(
        ForeignKey("audio_blobs.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    provider: Mapped[str] = mapped_column(String(24))
    external_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    isrc: Mapped[str | None] = mapped_column(String(32), nullable=True)
    title: Mapped[str] = mapped_column(String(200))
    artist: Mapped[str] = mapped_column(String(200))
    album: Mapped[str | None] = mapped_column(String(200), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_indie: Mapped[bool] = mapped_column(Boolean, default=False)
    long_form_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    owner_user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    group_id: Mapped[str | None] = mapped_column(
        ForeignKey("groups.id", ondelete="SET NULL"), nullable=True
    )
    visibility: Mapped[str] = mapped_column(String(16), default=VISIBILITY_GROUP)
    palette_id: Mapped[int] = mapped_column(Integer, default=0)
    visual_genome: Mapped[int] = mapped_column(BigInteger, default=0)
    cover_hash: Mapped[str | None] = mapped_column(String(32), nullable=True)
    play_count: Mapped[int] = mapped_column(BigInteger, default=0)
    status: Mapped[str] = mapped_column(String(16), default=STATUS_PROCESSING)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    blob: Mapped[AudioBlob | None] = relationship()


class IngestJob(Base):
    """Persistent worker job tracking progress 0-100 and sanitized stage messages."""

    __tablename__ = "ingest_jobs"
    __table_args__ = (
        Index("ix_ingest_jobs_status_created", "status", "created_at"),
        Index("ix_ingest_jobs_provider_ext", "provider", "external_id"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("job"))
    provider: Mapped[str] = mapped_column(String(24))
    user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    group_id: Mapped[str | None] = mapped_column(ForeignKey("groups.id", ondelete="SET NULL"), nullable=True)
    visibility: Mapped[str] = mapped_column(String(16), default=VISIBILITY_GROUP)
    external_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    hint_title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    hint_artist: Mapped[str | None] = mapped_column(String(200), nullable=True)
    hint_album: Mapped[str | None] = mapped_column(String(200), nullable=True)
    hint_isrc: Mapped[str | None] = mapped_column(String(32), nullable=True)
    staged_upload_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    staged_cover_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    long_form_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    catalog_entry_id: Mapped[str | None] = mapped_column(
        ForeignKey("catalog_entries.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(16), default=STATUS_QUEUED)
    progress: Mapped[int] = mapped_column(Integer, default=0)
    stage: Mapped[str] = mapped_column(String(80), default="En cola")
    public_error: Mapped[str | None] = mapped_column(String(255), nullable=True)
    internal_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    claimed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class QuotaReservation(Base):
    """Atomic daily external ingest chip reservation (max 3/day, auto-refunded on failure)."""

    __tablename__ = "quota_reservations"
    __table_args__ = (
        UniqueConstraint("job_id", name="uq_quota_job"),
        Index("ix_quota_user_day_status", "user_id", "quota_day", "status"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("qta"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    quota_day: Mapped[str] = mapped_column(String(10))
    provider: Mapped[str] = mapped_column(String(24))
    job_id: Mapped[str] = mapped_column(ForeignKey("ingest_jobs.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(16), default=QUOTA_RESERVED)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class PlayEvent(Base):
    """Deduplicated client-reported listen (>=30s or >=50% track duration)."""

    __tablename__ = "play_events"
    __table_args__ = (Index("ix_play_events_user_created", "user_id", "created_at"),)

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    catalog_entry_id: Mapped[str] = mapped_column(
        ForeignKey("catalog_entries.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    listened_ms: Mapped[int] = mapped_column(Integer)
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class UserTrackStat(Base):
    """Pre-aggregated play count per (catalog_entry_id, user_id) for instant Top 5 provenance and clustering."""

    __tablename__ = "user_track_stats"
    __table_args__ = (Index("ix_user_track_stats_entry_plays", "catalog_entry_id", "plays"),)

    catalog_entry_id: Mapped[str] = mapped_column(
        ForeignKey("catalog_entries.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    plays: Mapped[int] = mapped_column(Integer, default=0)
    last_played_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SystemSnapshot(Base):
    """Precomputed JSON snapshots for <10ms /api/home and /api/phase2/* reads."""

    __tablename__ = "system_snapshots"

    key: Mapped[str] = mapped_column(String(96), primary_key=True)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSONType)
    etag: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WorkerHeartbeat(Base):
    """Independent liveness and queue drain telemetry written by worker processes."""

    __tablename__ = "worker_heartbeats"

    worker_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    active_jobs: Mapped[int] = mapped_column(Integer, default=0)
    oldest_queued_age_s: Mapped[int] = mapped_column(Integer, default=0)
    last_alert_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UserDevice(Base):
    """Registered client device authorized to unwrap AES-256-GCM offline vault licenses."""

    __tablename__ = "user_devices"
    __table_args__ = (Index("ix_user_devices_user_active", "user_id", "is_active"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("dev"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    device_name: Mapped[str] = mapped_column(String(80))
    platform: Mapped[str] = mapped_column(String(24), default="android")
    key_salt_hex: Mapped[str] = mapped_column(String(64))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
