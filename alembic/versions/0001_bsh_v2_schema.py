"""BSH Plan Maestro v2 initial schema with FTS5 (SQLite) and pg_trgm (PostgreSQL).

Revision ID: 0001_bsh_v2
Revises: None
Create Date: 2026-12-23
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_bsh_v2"
down_revision = None
branch_labels = None
depends_on = None

JSONType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    """Create all BSH v2 relational tables and full-text search indexes."""
    bind = op.get_bind()
    dialect = bind.dialect.name

    if dialect == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

    op.create_table(
        "users",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("username", sa.String(40), nullable=False, unique=True),
        sa.Column("email", sa.String(254), nullable=False, unique=True),
        sa.Column("phone_e164", sa.String(16), nullable=False, unique=True),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("phone_verified", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("email_verified", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("token_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("palette_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cluster_id", sa.Integer(), nullable=True),
        sa.Column("is_admin", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_indie_artist", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_users_username", "users", ["username"], unique=True)
    op.create_index("ix_users_email", "users", ["email"], unique=True)
    op.create_index("ix_users_phone_e164", "users", ["phone_e164"], unique=True)

    op.create_table(
        "otp_challenges",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("user_id", sa.String(32), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("purpose", sa.String(24), nullable=False),
        sa.Column("channel_used", sa.String(16), nullable=False),
        sa.Column("target", sa.String(254), nullable=False),
        sa.Column("code_hmac", sa.String(64), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_otp_user_created", "otp_challenges", ["user_id", "created_at"])

    op.create_table(
        "groups",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("name", sa.String(60), nullable=False),
        sa.Column("description", sa.String(280), nullable=True),
        sa.Column("owner_user_id", sa.String(32), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "group_members",
        sa.Column("group_id", sa.String(32), sa.ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("user_id", sa.String(32), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("joined_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "group_invites",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("group_id", sa.String(32), sa.ForeignKey("groups.id", ondelete="CASCADE"), nullable=False),
        sa.Column("invited_user_id", sa.String(32), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("invited_by_user_id", sa.String(32), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("responded_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_group_invites_target_status", "group_invites", ["invited_user_id", "status"])

    op.create_table(
        "audio_blobs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("sha256_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("delivery_sha256", sa.String(64), nullable=False),
        sa.Column("delivery_rel_path", sa.String(255), nullable=False),
        sa.Column("delivery_mime", sa.String(64), nullable=False),
        sa.Column("delivery_codec", sa.String(24), nullable=False),
        sa.Column("delivery_bitrate_kbps", sa.Integer(), nullable=False),
        sa.Column("delivery_size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("legacy_aac_rel_path", sa.String(255), nullable=True),
        sa.Column("cold_master_rel_path", sa.String(255), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("bpm", sa.Float(), nullable=True),
        sa.Column("visual_genome", sa.BigInteger(), nullable=False),
        sa.Column("palette_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("motion_rel_path", sa.String(255), nullable=False),
        sa.Column("motion_frames", sa.Integer(), nullable=False),
        sa.Column("cover_hash", sa.String(32), nullable=True),
        sa.Column("cover_96_rel_path", sa.String(255), nullable=True),
        sa.Column("cover_512_rel_path", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_audio_blobs_sha256_hash", "audio_blobs", ["sha256_hash"], unique=True)
    op.create_index("ix_audio_blobs_delivery_sha256", "audio_blobs", ["delivery_sha256"])
    op.create_index("ix_audio_blobs_cover_hash", "audio_blobs", ["cover_hash"])

    op.create_table(
        "catalog_entries",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("blob_id", sa.String(32), sa.ForeignKey("audio_blobs.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("provider", sa.String(24), nullable=False),
        sa.Column("external_id", sa.String(128), nullable=True),
        sa.Column("isrc", sa.String(32), nullable=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("artist", sa.String(200), nullable=False),
        sa.Column("album", sa.String(200), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("is_indie", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("long_form_approved", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("owner_user_id", sa.String(32), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("group_id", sa.String(32), sa.ForeignKey("groups.id", ondelete="SET NULL"), nullable=True),
        sa.Column("visibility", sa.String(16), nullable=False),
        sa.Column("palette_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("visual_genome", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("cover_hash", sa.String(32), nullable=True),
        sa.Column("play_count", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_catalog_entries_blob_id", "catalog_entries", ["blob_id"])
    op.create_index("ix_catalog_entries_owner_user_id", "catalog_entries", ["owner_user_id"])
    op.create_index("ix_catalog_provider_ext", "catalog_entries", ["provider", "external_id"])
    op.create_index("ix_catalog_status_indie", "catalog_entries", ["status", "is_indie"])
    op.create_index("ix_catalog_group_vis", "catalog_entries", ["group_id", "visibility"])

    if dialect == "postgresql":
        op.execute(
            "CREATE INDEX ix_catalog_title_trgm ON catalog_entries USING gin (title gin_trgm_ops)"
        )
        op.execute(
            "CREATE INDEX ix_catalog_artist_trgm ON catalog_entries USING gin (artist gin_trgm_ops)"
        )
    elif dialect == "sqlite":
        op.execute(
            """
            CREATE VIRTUAL TABLE catalog_fts USING fts5(
                entry_id UNINDEXED,
                title,
                artist,
                album,
                tokenize='unicode61 remove_diacritics 2'
            )
            """
        )
        op.execute(
            """
            CREATE TRIGGER catalog_fts_ai AFTER INSERT ON catalog_entries BEGIN
                INSERT INTO catalog_fts(entry_id, title, artist, album)
                VALUES (new.id, new.title, new.artist, COALESCE(new.album, ''));
            END
            """
        )
        op.execute(
            """
            CREATE TRIGGER catalog_fts_ad AFTER DELETE ON catalog_entries BEGIN
                DELETE FROM catalog_fts WHERE entry_id = old.id;
            END
            """
        )
        op.execute(
            """
            CREATE TRIGGER catalog_fts_au AFTER UPDATE OF title, artist, album ON catalog_entries BEGIN
                DELETE FROM catalog_fts WHERE entry_id = old.id;
                INSERT INTO catalog_fts(entry_id, title, artist, album)
                VALUES (new.id, new.title, new.artist, COALESCE(new.album, ''));
            END
            """
        )

    op.create_table(
        "ingest_jobs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("provider", sa.String(24), nullable=False),
        sa.Column("user_id", sa.String(32), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("group_id", sa.String(32), sa.ForeignKey("groups.id", ondelete="SET NULL"), nullable=True),
        sa.Column("visibility", sa.String(16), nullable=False),
        sa.Column("external_id", sa.String(128), nullable=True),
        sa.Column("hint_title", sa.String(200), nullable=True),
        sa.Column("hint_artist", sa.String(200), nullable=True),
        sa.Column("hint_album", sa.String(200), nullable=True),
        sa.Column("hint_isrc", sa.String(32), nullable=True),
        sa.Column("staged_upload_path", sa.String(255), nullable=True),
        sa.Column("staged_cover_path", sa.String(255), nullable=True),
        sa.Column("long_form_approved", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "catalog_entry_id",
            sa.String(32),
            sa.ForeignKey("catalog_entries.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("progress", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("stage", sa.String(80), nullable=False),
        sa.Column("public_error", sa.String(255), nullable=True),
        sa.Column("internal_error", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("claimed_by", sa.String(64), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_ingest_jobs_status_created", "ingest_jobs", ["status", "created_at"])
    op.create_index("ix_ingest_jobs_provider_ext", "ingest_jobs", ["provider", "external_id"])

    op.create_table(
        "quota_reservations",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("user_id", sa.String(32), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("quota_day", sa.String(10), nullable=False),
        sa.Column("provider", sa.String(24), nullable=False),
        sa.Column("job_id", sa.String(32), sa.ForeignKey("ingest_jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("job_id", name="uq_quota_job"),
    )
    op.create_index("ix_quota_user_day_status", "quota_reservations", ["user_id", "quota_day", "status"])

    op.create_table(
        "play_events",
        sa.Column("event_id", sa.String(64), primary_key=True),
        sa.Column(
            "catalog_entry_id",
            sa.String(32),
            sa.ForeignKey("catalog_entries.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("user_id", sa.String(32), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("listened_ms", sa.Integer(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_play_events_catalog_entry_id", "play_events", ["catalog_entry_id"])
    op.create_index("ix_play_events_user_created", "play_events", ["user_id", "created_at"])

    op.create_table(
        "user_track_stats",
        sa.Column(
            "catalog_entry_id",
            sa.String(32),
            sa.ForeignKey("catalog_entries.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("user_id", sa.String(32), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("plays", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_played_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_user_track_stats_entry_plays", "user_track_stats", ["catalog_entry_id", "plays"])

    op.create_table(
        "system_snapshots",
        sa.Column("key", sa.String(96), primary_key=True),
        sa.Column("payload_json", JSONType, nullable=False),
        sa.Column("etag", sa.String(64), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "worker_heartbeats",
        sa.Column("worker_id", sa.String(80), primary_key=True),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("active_jobs", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("oldest_queued_age_s", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_alert_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Drop all BSH v2 tables and FTS virtual structures."""
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS catalog_fts_au")
        op.execute("DROP TRIGGER IF EXISTS catalog_fts_ad")
        op.execute("DROP TRIGGER IF EXISTS catalog_fts_ai")
        op.execute("DROP TABLE IF EXISTS catalog_fts")

    op.drop_table("worker_heartbeats")
    op.drop_table("system_snapshots")
    op.drop_table("user_track_stats")
    op.drop_table("play_events")
    op.drop_table("quota_reservations")
    op.drop_table("ingest_jobs")
    op.drop_table("catalog_entries")
    op.drop_table("audio_blobs")
    op.drop_table("group_invites")
    op.drop_table("group_members")
    op.drop_table("groups")
    op.drop_table("otp_challenges")
    op.drop_table("users")
