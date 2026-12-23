"""Group management requiring explicit recipient acceptance before joining."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.utils import sanitize_text, utcnow
from app.db.session import get_db
from app.models import (
    INVITE_ACCEPTED,
    INVITE_DECLINED,
    INVITE_PENDING,
    ROLE_OWNER,
    Group,
    GroupInvite,
    GroupMember,
    User,
)
from app.schemas import (
    GroupCreate,
    GroupInviteCreate,
    GroupInviteDecisionRequest,
    GroupInviteOut,
    GroupMemberOut,
    GroupOut,
)
from app.services.access import can_manage_group, membership

router = APIRouter(prefix="/api/groups", tags=["groups"])


def _serialize_group(db: Session, group: Group, viewer: User, include_members: bool = True) -> GroupOut:
    """Serialize a group with member aliases and palette IDs."""
    my_mem = membership(db, group.id, viewer.id)
    members_out: list[GroupMemberOut] = []
    if include_members:
        rows = db.execute(
            select(GroupMember, User.username, User.palette_id)
            .join(User, User.id == GroupMember.user_id)
            .where(GroupMember.group_id == group.id)
            .order_by(GroupMember.joined_at)
        ).all()
        members_out = [
            GroupMemberOut(
                user_id=gm.user_id,
                username=uname,
                palette_id=int(pal or 0) % 64,
                role=gm.role,
                joined_at=gm.joined_at,
            )
            for gm, uname, pal in rows
        ]
    return GroupOut(
        id=group.id,
        name=group.name,
        description=group.description,
        owner_user_id=group.owner_user_id,
        is_default=group.is_default,
        created_at=group.created_at,
        my_role=my_mem.role if my_mem else ("admin" if viewer.is_admin else None),
        members=members_out,
    )


@router.get("", response_model=list[GroupOut])
def list_groups(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list[GroupOut]:
    """List groups where the authenticated user is an active member."""
    if user.is_admin:
        groups = list(db.scalars(select(Group).order_by(Group.created_at)))
    else:
        groups = list(
            db.scalars(
                select(Group)
                .join(GroupMember, GroupMember.group_id == Group.id)
                .where(GroupMember.user_id == user.id)
                .order_by(Group.created_at)
            )
        )
    return [_serialize_group(db, g, user, include_members=False) for g in groups]


@router.post("", response_model=GroupOut, status_code=201)
def create_group(
    payload: GroupCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> GroupOut:
    """Create a new community group owned by the caller."""
    name = sanitize_text(payload.name, 60)
    if not name or len(name) < 2:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Nombre de grupo invalido")
    group = Group(
        name=name,
        description=sanitize_text(payload.description, 280),
        owner_user_id=user.id,
        is_default=False,
    )
    db.add(group)
    db.flush()
    db.add(GroupMember(group_id=group.id, user_id=user.id, role=ROLE_OWNER))
    db.commit()
    return _serialize_group(db, group, user, include_members=True)


@router.get("/invites/pending", response_model=list[GroupInviteOut])
def list_my_pending_invites(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[GroupInviteOut]:
    """List pending group invitations addressed to the caller."""
    rows = db.execute(
        select(GroupInvite, Group.name)
        .join(Group, Group.id == GroupInvite.group_id)
        .where(GroupInvite.invited_user_id == user.id, GroupInvite.status == INVITE_PENDING)
        .order_by(GroupInvite.created_at.desc())
    ).all()
    return [
        GroupInviteOut(
            id=inv.id,
            group_id=inv.group_id,
            group_name=gname,
            invited_user_id=inv.invited_user_id,
            invited_by_user_id=inv.invited_by_user_id,
            role=inv.role,
            status=inv.status,
            created_at=inv.created_at,
        )
        for inv, gname in rows
    ]


@router.post("/invites/{invite_id}/respond", response_model=GroupInviteOut)
def respond_to_invite(
    invite_id: str,
    payload: GroupInviteDecisionRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> GroupInviteOut:
    """Accept or decline a group invitation; membership is created ONLY upon acceptance."""
    invite = db.get(GroupInvite, invite_id)
    if invite is None or invite.invited_user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Invitacion no encontrada")
    if invite.status != INVITE_PENDING:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="La invitacion ya fue respondida")

    group = db.get(Group, invite.group_id)
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Grupo no encontrado")

    invite.responded_at = utcnow()
    if payload.decision == "accept":
        invite.status = INVITE_ACCEPTED
        if membership(db, group.id, user.id) is None:
            db.add(GroupMember(group_id=group.id, user_id=user.id, role=invite.role))
    else:
        invite.status = INVITE_DECLINED
    db.commit()

    return GroupInviteOut(
        id=invite.id,
        group_id=invite.group_id,
        group_name=group.name,
        invited_user_id=invite.invited_user_id,
        invited_by_user_id=invite.invited_by_user_id,
        role=invite.role,
        status=invite.status,
        created_at=invite.created_at,
    )


@router.get("/{group_id}", response_model=GroupOut)
def get_group(group_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> GroupOut:
    """Inspect a group and its active member roster."""
    group = db.get(Group, group_id)
    if group is None or (not user.is_admin and membership(db, group.id, user.id) is None):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Grupo no encontrado")
    return _serialize_group(db, group, user, include_members=True)


@router.post("/{group_id}/invites", response_model=GroupInviteOut, status_code=201)
def invite_group_member(
    group_id: str,
    payload: GroupInviteCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> GroupInviteOut:
    """Create a pending invitation for a user to join a group (never force-adds without consent)."""
    group = db.get(Group, group_id)
    if group is None or (not user.is_admin and membership(db, group.id, user.id) is None):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Grupo no encontrado")
    if not can_manage_group(db, group, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Permisos insuficientes en el grupo")

    target: User | None = None
    if payload.user_id:
        target = db.get(User, payload.user_id)
    elif payload.username:
        target = db.scalar(select(User).where(func.lower(User.username) == payload.username.strip().lower()))
    if target is None or not target.is_active:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Usuario invitado no encontrado")

    if membership(db, group.id, target.id) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="El usuario ya es miembro activo del grupo")

    existing_invite = db.scalar(
        select(GroupInvite).where(
            GroupInvite.group_id == group.id,
            GroupInvite.invited_user_id == target.id,
            GroupInvite.status == INVITE_PENDING,
        )
    )
    if existing_invite is not None:
        existing_invite.role = payload.role
        db.commit()
        invite = existing_invite
    else:
        invite = GroupInvite(
            group_id=group.id,
            invited_user_id=target.id,
            invited_by_user_id=user.id,
            role=payload.role,
            status=INVITE_PENDING,
        )
        db.add(invite)
        db.commit()

    return GroupInviteOut(
        id=invite.id,
        group_id=group.id,
        group_name=group.name,
        invited_user_id=invite.invited_user_id,
        invited_by_user_id=invite.invited_by_user_id,
        role=invite.role,
        status=invite.status,
        created_at=invite.created_at,
    )


@router.delete("/{group_id}/members/{member_user_id}", response_model=GroupOut)
def remove_group_member(
    group_id: str,
    member_user_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> GroupOut:
    """Leave a group or remove a member (group owner/admin required to remove others)."""
    group = db.get(Group, group_id)
    if group is None or (not user.is_admin and membership(db, group.id, user.id) is None):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Grupo no encontrado")
    if member_user_id == group.owner_user_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="El propietario no puede abandonar el grupo")
    if member_user_id != user.id and not can_manage_group(db, group, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Permisos insuficientes en el grupo")
    existing = membership(db, group.id, member_user_id)
    if existing is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Miembro no encontrado")
    db.delete(existing)
    db.commit()
    return _serialize_group(db, group, user, include_members=True)
