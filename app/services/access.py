"""Authorization rules for groups, accepted memberships, catalog entry visibility and cold master access."""

from __future__ import annotations

from sqlalchemy import false, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql import Select

from app.models import (
    PROVIDER_INDIE,
    ROLE_ADMIN,
    ROLE_OWNER,
    VISIBILITY_GROUP,
    VISIBILITY_PUBLIC,
    CatalogEntry,
    Group,
    GroupMember,
    User,
)


def user_group_ids(db: Session, user_id: str) -> list[str]:
    """Return active group IDs where user_id is an accepted member."""
    return list(db.scalars(select(GroupMember.group_id).where(GroupMember.user_id == user_id)))


def membership(db: Session, group_id: str, user_id: str) -> GroupMember | None:
    """Fetch active group membership row or None."""
    return db.get(GroupMember, {"group_id": group_id, "user_id": user_id})


def can_manage_group(db: Session, group: Group, user: User) -> bool:
    """Return True for group owners, group admins or global administrators."""
    if user.is_admin or group.owner_user_id == user.id:
        return True
    mem = membership(db, group.id, user.id)
    return mem is not None and mem.role in {ROLE_OWNER, ROLE_ADMIN}


def visible_entries_filter(db: Session, user: User, stmt: Select) -> Select:
    """Restrict a CatalogEntry query to entries visible to the caller."""
    if user.is_admin:
        return stmt
    groups = user_group_ids(db, user.id)
    group_clause = CatalogEntry.group_id.in_(groups) if groups else false()
    return stmt.where(
        or_(
            CatalogEntry.visibility == VISIBILITY_PUBLIC,
            CatalogEntry.owner_user_id == user.id,
            (CatalogEntry.visibility == VISIBILITY_GROUP) & group_clause,
        )
    )


def can_view_entry(db: Session, entry: CatalogEntry, user: User) -> bool:
    """Return True if user may stream or inspect the catalog entry."""
    if user.is_admin or entry.visibility == VISIBILITY_PUBLIC or entry.owner_user_id == user.id:
        return True
    if entry.visibility == VISIBILITY_GROUP and entry.group_id:
        return membership(db, entry.group_id, user.id) is not None
    return False


def can_edit_entry(entry: CatalogEntry, user: User) -> bool:
    """Return True if user is the entry owner or a global administrator."""
    return user.is_admin or entry.owner_user_id == user.id


def can_download_cold_master(entry: CatalogEntry, user: User) -> bool:
    """Restrict master file download strictly to global admins or the original indie_upload owner."""
    if user.is_admin:
        return True
    return entry.provider == PROVIDER_INDIE and entry.owner_user_id == user.id
