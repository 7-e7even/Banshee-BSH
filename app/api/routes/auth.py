"""Registration (+52 E.164 + email), OTP verification via Lazarus, login, session revocation and 64 palettes."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.api.deps import auth_limiter, get_current_user, otp_limiter, rate_limit_ip, rate_limit_user
from app.core.config import get_settings
from app.core.palettes import PALETTES, PALETTES_BINARY_768
from app.core.security import (
    create_access_token,
    generate_otp_code,
    hash_otp_code,
    hash_password,
    needs_rehash,
    verify_otp_code,
    verify_password,
)
from app.core.utils import utcnow
from app.db.session import get_db
from app.models import ROLE_MEMBER, ROLE_OWNER, Group, GroupMember, OTPChallenge, User
from app.schemas import (
    LoginRequest,
    OTPChallengeOut,
    OTPRequest,
    OTPVerifyRequest,
    RegisterRequest,
    TokenResponse,
    UserPrivate,
)
from app.services.otp_dispatcher import OTPDispatcher, OTPDispatchError

router = APIRouter(prefix="/api/auth", tags=["auth"])
palettes_router = APIRouter(prefix="/api/palettes", tags=["palettes"])

_DUMMY_HASH = hash_password("bsh-constant-time-dummy-secret")


def default_group(db: Session) -> Group | None:
    """Return the default community group."""
    return db.scalar(select(Group).where(Group.is_default.is_(True)))


def _issue_token_response(
    user: User,
    otp_challenge_id: str | None = None,
    otp_channel: str | None = None,
) -> TokenResponse:
    """Issue a versioned JWT access token response."""
    return TokenResponse(
        access_token=create_access_token(user.id, user.token_version),
        expires_in=get_settings().access_token_ttl_minutes * 60,
        user_id=user.id,
        palette_id=user.palette_id,
        otp_challenge_id=otp_challenge_id,
        otp_channel=otp_channel,
    )


def _authenticate(db: Session, login_value: str, password: str) -> User:
    """Authenticate by username, email or +52 phone in constant-ish time."""
    ident = login_value.strip().lower()
    user = db.scalar(
        select(User).where(
            or_(
                func.lower(User.username) == ident,
                func.lower(User.email) == ident,
                User.phone_e164 == login_value.strip(),
            )
        )
    )
    if user is None:
        verify_password(password, _DUMMY_HASH)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Credenciales invalidas")
    if not verify_password(password, user.password_hash) or not user.is_active:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Credenciales invalidas")
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
        db.commit()
    return user


def _create_and_send_otp(db: Session, user: User, purpose: str) -> OTPChallenge:
    """Enforce 1/60s and 3/24h SMS/OTP dispatch limits, store HMAC-SHA256 challenge and dispatch via Lazarus."""
    settings = get_settings()
    now = utcnow()

    recent_60s = db.scalar(
        select(func.count())
        .select_from(OTPChallenge)
        .where(
            OTPChallenge.user_id == user.id,
            OTPChallenge.created_at >= now - timedelta(seconds=settings.otp_cooldown_s),
        )
    ) or 0
    if int(recent_60s) > 0:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Espera {settings.otp_cooldown_s}s antes de solicitar otro codigo",
        )

    day_count = db.scalar(
        select(func.count())
        .select_from(OTPChallenge)
        .where(
            OTPChallenge.user_id == user.id,
            OTPChallenge.created_at >= now - timedelta(hours=24),
        )
    ) or 0
    if int(day_count) >= settings.otp_daily_sms_limit:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Alcanzaste el limite de 3 codigos OTP en 24 horas",
        )

    code = generate_otp_code()
    challenge = OTPChallenge(
        user_id=user.id,
        purpose=purpose,
        channel_used="pending",
        target=user.phone_e164 if purpose == "verify_phone" else user.email,
        code_hmac="",
        max_attempts=settings.otp_max_attempts,
        expires_at=now + timedelta(minutes=settings.otp_ttl_minutes),
    )
    db.add(challenge)
    db.flush()
    challenge.code_hmac = hash_otp_code(challenge.id, code)

    dispatcher = OTPDispatcher(settings)
    try:
        channel_used = dispatcher.send_otp(
            phone_e164=user.phone_e164,
            email=user.email,
            username=user.username,
            code=code,
            purpose=purpose,
        )
    except OTPDispatchError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

    challenge.channel_used = channel_used
    db.commit()
    return challenge


@router.post(
    "/register",
    response_model=TokenResponse,
    status_code=201,
    dependencies=[Depends(rate_limit_ip(auth_limiter))],
)
def register(payload: RegisterRequest, db: Session = Depends(get_db)) -> TokenResponse:
    """Register an account with mandatory +52 phone; admin is granted ONLY via BNS_BOOTSTRAP_ADMIN_EMAIL."""
    settings = get_settings()
    email = payload.email.strip().lower()
    bootstrap_email = settings.bootstrap_admin_email.strip().lower()
    is_bootstrap_admin = bool(bootstrap_email) and email == bootstrap_email

    if not settings.allow_registration and not is_bootstrap_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="El registro publico esta cerrado")

    username = payload.username.strip()
    phone = payload.phone_e164.strip()
    clash = db.scalar(
        select(User.id).where(
            or_(
                func.lower(User.username) == username.lower(),
                func.lower(User.email) == email,
                User.phone_e164 == phone,
            )
        )
    )
    if clash:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Alias, correo o telefono +52 ya registrado")

    user = User(
        username=username,
        email=email,
        phone_e164=phone,
        password_hash=hash_password(payload.password),
        palette_id=payload.palette_id,
        is_admin=is_bootstrap_admin,
    )
    db.add(user)
    db.flush()

    group = default_group(db)
    if group is None:
        group = Group(
            name=settings.default_group_name,
            owner_user_id=user.id,
            is_default=True,
        )
        db.add(group)
        db.flush()
        db.add(GroupMember(group_id=group.id, user_id=user.id, role=ROLE_OWNER if is_bootstrap_admin else ROLE_MEMBER))
    else:
        db.add(GroupMember(group_id=group.id, user_id=user.id, role=ROLE_MEMBER))
    db.commit()

    otp_id: str | None = None
    otp_channel: str | None = None
    try:
        purpose = "verify_email" if settings.otp_channel == "email_only" else "verify_phone"
        challenge = _create_and_send_otp(db, user, purpose=purpose)
        otp_id = challenge.id
        otp_channel = challenge.channel_used
    except HTTPException:
        pass

    return _issue_token_response(user, otp_challenge_id=otp_id, otp_channel=otp_channel)


@router.post("/token", response_model=TokenResponse, dependencies=[Depends(rate_limit_ip(auth_limiter))])
def login_form(form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)) -> TokenResponse:
    """OAuth2 form-encoded login endpoint."""
    return _issue_token_response(_authenticate(db, form.username, form.password))


@router.post("/login", response_model=TokenResponse, dependencies=[Depends(rate_limit_ip(auth_limiter))])
def login_json(payload: LoginRequest, db: Session = Depends(get_db)) -> TokenResponse:
    """JSON login endpoint accepting username, email or +52 phone."""
    return _issue_token_response(_authenticate(db, payload.login, payload.password))


@router.post(
    "/otp/request",
    response_model=OTPChallengeOut,
    dependencies=[Depends(rate_limit_ip(otp_limiter)), Depends(rate_limit_user(otp_limiter))],
)
def request_otp(
    payload: OTPRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OTPChallengeOut:
    """Dispatch a new 6-digit OTP verification challenge obeying 1/60s and 3/24h limits."""
    challenge = _create_and_send_otp(db, user, purpose=payload.purpose)
    return OTPChallengeOut(
        challenge_id=challenge.id,
        channel_used=challenge.channel_used,
        expires_in=get_settings().otp_ttl_minutes * 60,
    )


@router.post(
    "/otp/verify",
    response_model=UserPrivate,
    dependencies=[Depends(rate_limit_ip(otp_limiter)), Depends(rate_limit_user(otp_limiter))],
)
def verify_otp(
    payload: OTPVerifyRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> User:
    """Validate an OTP code with HMAC-SHA256, 10-minute TTL and 5-attempt lockout."""
    challenge = db.get(OTPChallenge, payload.challenge_id)
    if challenge is None or challenge.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Desafio OTP no encontrado")
    if challenge.consumed_at is not None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Este codigo OTP ya fue utilizado")

    now = utcnow()
    expires = challenge.expires_at if challenge.expires_at.tzinfo else challenge.expires_at.replace(tzinfo=now.tzinfo)
    if now >= expires:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="El codigo OTP ha expirado")
    if challenge.attempts >= challenge.max_attempts:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, detail="Maximo de intentos OTP superado")

    challenge.attempts += 1
    if not verify_otp_code(challenge.id, payload.code, challenge.code_hmac):
        db.commit()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Codigo OTP incorrecto")

    challenge.consumed_at = now
    if challenge.channel_used == "sms" or challenge.purpose == "verify_phone":
        user.phone_verified = True
    if challenge.channel_used == "email" or challenge.purpose == "verify_email":
        user.email_verified = True
    db.commit()
    return user


@router.post("/logout-all", response_model=TokenResponse)
def logout_all_devices(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> TokenResponse:
    """Increment token_version to revoke all previously issued tokens across devices and return a fresh token."""
    user.token_version += 1
    db.commit()
    return _issue_token_response(user)


@router.get("/me", response_model=UserPrivate)
def get_me(user: User = Depends(get_current_user)) -> User:
    """Return the authenticated account profile."""
    return user


@palettes_router.get("")
def list_palettes() -> dict:
    """Return the 64 BSH dark-OLED palettes for reference or client bootstrap."""
    return {"count": len(PALETTES), "bytes_binary": 768, "palettes": list(PALETTES)}


@palettes_router.get(".bin")
def get_palettes_binary() -> Response:
    """Return the compact 768-byte RGB palette table (64 x 4 x 3 bytes) with immutable cache headers."""
    return Response(
        content=PALETTES_BINARY_768,
        media_type="application/octet-stream",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )
