"""Add user_devices table for encrypted offline vault device binding.

Revision ID: 0002_offline_vault
Revises: 0001_bsh_v2
Create Date: 2026-12-23
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_offline_vault"
down_revision = "0001_bsh_v2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create user_devices table for mobile offline vault key wrapping."""
    op.create_table(
        "user_devices",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("user_id", sa.String(32), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("device_name", sa.String(80), nullable=False),
        sa.Column("platform", sa.String(24), nullable=False),
        sa.Column("key_salt_hex", sa.String(64), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_user_devices_user_active", "user_devices", ["user_id", "is_active"])


def downgrade() -> None:
    """Drop user_devices table."""
    op.drop_index("ix_user_devices_user_active", table_name="user_devices")
    op.drop_table("user_devices")
