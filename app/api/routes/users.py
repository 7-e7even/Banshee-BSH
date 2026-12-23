"""User profile updates (with JWT revocation on password change), indie artist badge and admin controls."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, require_admin
from app.core.security import hash_password, verify_password
from app.db.session import get_db
from app.models import User
from app.schemas import UserPrivate, UserPublic, UserUpdate

router = APIRouter(prefix="/api/users", tags=["users"])


@router.get("", response_model=list[UserPrivate])
def list_users(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[User]:
    """List community accounts (global administrators only)."""
    return list(db.scalars(select(User).order_by(User.created_at).limit(limit).offset(offset)))


@router.patch("/me", response_model=UserPrivate)
def update_me(
    payload: UserUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> User:
    """Update palette_id immediately, or change email/password (requiring current_password and bumping token_version)."""
    if payload.palette_id is not None:
        user.palette_id = payload.palette_id

    if payload.email is not None or payload.password is not None:
        if not payload.current_password or not verify_password(payload.current_password, user.password_hash):
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="La contrasena actual es incorrecta")

    if payload.email is not None:
        new_email = payload.email.strip().lower()
        if new_email != user.email:
            clash = db.scalar(select(User.id).where(func.lower(User.email) == new_email, User.id != user.id))
            if clash:
                raise HTTPException(status.HTTP_409_CONFLICT, detail="El correo ya esta registrado")
            user.email = new_email
            user.email_verified = False

    if payload.password is not None:
        user.password_hash = hash_password(payload.password)
        user.token_version += 1

    db.commit()
    return user


@router.post("/{user_id}/indie", response_model=UserPrivate)
def set_indie_artist_status(
    user_id: str,
    enabled: bool = Query(True),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> User:
    """Grant or revoke verified independent artist status (global administrators only)."""
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Usuario no encontrado")
    target.is_indie_artist = enabled
    db.commit()
    return target


@router.post("/{user_id}/disable", response_model=UserPrivate)
def disable_user(
    user_id: str,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> User:
    """Disable an account and immediately invalidate all of its JWTs."""
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Usuario no encontrado")
    if target.id == admin.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="No puedes deshabilitar tu propia cuenta")
    target.is_active = False
    target.token_version += 1
    db.commit()
    return target


@router.get("/{user_id}", response_model=UserPublic)
def get_public_user(
    user_id: str,
    _: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> User:
    """Return public alias and palette of an active community member."""
    target = db.get(User, user_id)
    if target is None or not target.is_active:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Usuario no encontrado")
    return target
