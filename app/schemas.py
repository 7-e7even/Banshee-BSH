"""Pydantic v2 contracts aligned with BSH Plan Maestro v2 and Antonio's UI system."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field

Visibility = Literal["private", "group", "public"]
GroupRole = Literal["owner", "admin", "member"]
InviteDecision = Literal["accept", "decline"]
IngestProviderName = Literal["deezer", "youtube_audio", "indie_upload"]

PHONE_MX_E164_PATTERN = r"^\+52[2-9]\d{9}$"


class ORMModel(BaseModel):
    """Base schema supporting ORM attribute extraction."""

    model_config = ConfigDict(from_attributes=True)


def format_play_count(count: int) -> str:
    """Format play counters compactly as rendered in Antonio's track cards (e.g. 12.4k, 1.2M)."""
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}k"
    return str(count)


class RegisterRequest(BaseModel):
    """Account registration requiring a unique +52 E.164 phone and unique email."""

    username: str = Field(..., min_length=2, max_length=40, pattern=r"^[a-zA-Z0-9_.-]+$")
    email: EmailStr
    phone_e164: str = Field(..., pattern=PHONE_MX_E164_PATTERN)
    password: str = Field(..., min_length=10, max_length=256)
    palette_id: int = Field(default=0, ge=0, le=63)


class LoginRequest(BaseModel):
    """JSON login payload accepting username, email or +52 phone."""

    login: str = Field(..., min_length=2, max_length=254)
    password: str = Field(..., min_length=1, max_length=256)


class OTPRequest(BaseModel):
    """Request a new OTP verification code for the authenticated user."""

    purpose: Literal["verify_phone", "verify_email"] = "verify_phone"


class OTPChallengeOut(BaseModel):
    """OTP challenge dispatch confirmation."""

    challenge_id: str
    channel_used: str
    expires_in: int


class OTPVerifyRequest(BaseModel):
    """Submit a 6-digit OTP code against a pending challenge."""

    challenge_id: str
    code: str = Field(..., min_length=6, max_length=6, pattern=r"^\d{6}$")


class TokenResponse(BaseModel):
    """Bearer access token response with initial OTP challenge if unverified."""

    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user_id: str
    palette_id: int
    otp_challenge_id: str | None = None
    otp_channel: str | None = None


class UserPublic(ORMModel):
    """Public community member representation."""

    id: str
    username: str
    palette_id: int
    is_indie_artist: bool
    created_at: datetime


class UserPrivate(UserPublic):
    """Authenticated user's full account state."""

    email: str
    phone_e164: str
    phone_verified: bool
    email_verified: bool
    cluster_id: int | None
    is_admin: bool
    is_active: bool


class UserUpdate(BaseModel):
    """Self-service account update (password change increments token_version)."""

    email: EmailStr | None = None
    password: str | None = Field(default=None, min_length=10, max_length=256)
    current_password: str | None = None
    palette_id: int | None = Field(default=None, ge=0, le=63)


class GroupCreate(BaseModel):
    """Create a new community group."""

    name: str = Field(..., min_length=2, max_length=60)
    description: str | None = Field(default=None, max_length=280)


class GroupMemberOut(BaseModel):
    """Group member entry enriched with user palette."""

    user_id: str
    username: str
    palette_id: int
    role: str
    joined_at: datetime


class GroupOut(ORMModel):
    """Group summary and optional member roster."""

    id: str
    name: str
    description: str | None
    owner_user_id: str
    is_default: bool
    created_at: datetime
    my_role: str | None = None
    members: list[GroupMemberOut] = []


class GroupInviteCreate(BaseModel):
    """Invite a user to join a group (requires recipient acceptance)."""

    user_id: str | None = None
    username: str | None = None
    role: Literal["admin", "member"] = "member"


class GroupInviteOut(BaseModel):
    """Group invitation status."""

    id: str
    group_id: str
    group_name: str
    invited_user_id: str
    invited_by_user_id: str | None
    role: str
    status: str
    created_at: datetime


class GroupInviteDecisionRequest(BaseModel):
    """Accept or decline a pending group invitation."""

    decision: InviteDecision


class QuotaStatusOut(BaseModel):
    """Daily external ingest chip state for client-side countdown rendering."""

    daily_limit: int
    used: int
    remaining: int
    resets_at: datetime


class ExternalIngestRequest(BaseModel):
    """Request external track ingest from Deezer or YouTube Audio."""

    url_or_id: str = Field(..., min_length=1, max_length=300)
    group_id: str | None = None
    visibility: Visibility = "group"
    title: str | None = Field(default=None, max_length=200)
    artist: str | None = Field(default=None, max_length=200)
    album: str | None = Field(default=None, max_length=200)
    isrc: str | None = Field(default=None, max_length=32)


class JobOut(BaseModel):
    """Sanitized job progress view (0-100 progress + human-readable stage)."""

    id: str
    provider: str
    status: str
    progress: int
    stage: str
    track_id: str | None
    error: str | None
    created_at: datetime
    updated_at: datetime


class IngestResponse(BaseModel):
    """Outcome of an ingest or upload submission."""

    status: Literal["exists", "in_progress", "queued"]
    quota_spent: bool
    track_id: str | None = None
    job: JobOut | None = None
    quota: QuotaStatusOut | None = None


class TrackCardOut(BaseModel):
    """Compact track representation driving BSH lists, search, home and OPFS cache keys."""

    id: str
    provider: str
    external_id: str | None = None
    isrc: str | None = None
    title: str
    artist: str
    album: str | None = None
    duration_ms: int | None = None
    is_indie: bool
    long_form_approved: bool = False
    owner_user_id: str | None = None
    group_id: str | None = None
    visibility: str
    palette_id: int
    visual_genome: int
    audio_sha256: str | None = None
    audio_mime: str | None = None
    audio_size_bytes: int | None = None
    cover_96_url: str | None = None
    cover_512_url: str | None = None
    play_count: int
    play_count_display: str
    status: str
    created_at: datetime


class TrackUpdate(BaseModel):
    """Editable catalog entry fields."""

    title: str | None = Field(default=None, max_length=200)
    artist: str | None = Field(default=None, max_length=200)
    album: str | None = Field(default=None, max_length=200)
    visibility: Visibility | None = None
    group_id: str | None = None
    palette_id: int | None = Field(default=None, ge=0, le=63)
    long_form_approved: bool | None = None


class TrackListOut(BaseModel):
    """Paginated catalog response."""

    count: int
    total: int
    offset: int
    limit: int
    tracks: list[TrackCardOut]


class MediaTokenResponse(BaseModel):
    """Short-lived (15-30 min) renewable media URLs and immutable cache metadata."""

    token: str
    expires_in: int
    audio_sha256: str
    audio_mime: str
    stream_url: str
    legacy_aac_stream_url: str | None = None
    motion_url: str
    cover_96_url: str | None = None
    cover_512_url: str | None = None
    next_recommended: list[TrackCardOut] = []


class TopListenerOut(BaseModel):
    """Aggregated listener summary for privacy-preserving provenance."""

    alias: str
    palette_id: int
    plays: int


class ProvenanceOut(BaseModel):
    """Privacy-safe provenance showing first ingestor alias and aggregated Top 5 listeners."""

    track_id: str
    provider: str
    is_indie: bool
    first_ingestor_alias: str | None
    first_ingestor_palette_id: int | None
    play_count: int
    play_count_display: str
    created_at: datetime
    top_listeners: list[TopListenerOut]


class ExternalSearchItemOut(BaseModel):
    """Sanitized public Deezer search item (no raw upstream dump, expiring preview notice)."""

    provider: str = "deezer"
    external_id: str
    title: str
    artist: str
    album: str | None = None
    duration_s: int
    isrc: str | None = None
    preview_url: str | None = None
    deezer_link: str
    in_catalog_track_id: str | None = None
    in_progress_job_id: str | None = None
    requires_quota_chip: bool = True
    quota_notice: str = "Requiere 1/3 ficha diaria"


class UnifiedSearchResponse(BaseModel):
    """Unified GET /api/search response: BSH exclusives -> ready catalog -> external Deezer."""

    query: str
    min_s: int
    max_s: int
    exclusives_indie: list[TrackCardOut]
    catalog_ready: list[TrackCardOut]
    external_deezer: list[ExternalSearchItemOut]


class AcousticClusterCardOut(BaseModel):
    """Cluster card model matching Antonio's TU CLUSTER ACUSTICO section."""

    cluster_id: int
    node_label: str
    archetype: str
    subtitle: str
    accent_palette_ids: list[int]
    cluster_genome: int
    summary: str
    member_count: int


class HomeResponse(BaseModel):
    """Single-request GET /api/home snapshot payload."""

    user: UserPublic
    quota: QuotaStatusOut
    exclusives_indie: list[TrackCardOut]
    acoustic_cluster: AcousticClusterCardOut
    node_trending: list[TrackCardOut]
    next_recommended: list[TrackCardOut]


class PlayReportItem(BaseModel):
    """Single client-reported listen event."""

    event_id: str = Field(..., min_length=8, max_length=64, pattern=r"^[a-zA-Z0-9_.:-]+$")
    track_id: str = Field(..., min_length=4, max_length=32)
    listened_ms: int = Field(..., ge=1000, le=7_200_000)
    completed_at: datetime | None = None


class PlayBatchRequest(BaseModel):
    """Batched offline-capable listen report payload."""

    events: list[PlayReportItem] = Field(..., min_length=1, max_length=100)


class PlayBatchResponse(BaseModel):
    """Result of batched listen ingestion."""

    accepted: int
    duplicates: int
    rejected_short: int


class DeviceRegisterRequest(BaseModel):
    """Register an Android/PWA device to receive hardware-sealed offline vault keys."""

    device_name: str = Field(..., min_length=2, max_length=80)
    platform: Literal["android", "pwa"] = "android"


class DeviceOut(ORMModel):
    """Registered user device view."""

    id: str
    device_name: str
    platform: str
    is_active: bool
    last_used_at: datetime
    created_at: datetime


class DeviceRegisterResponse(BaseModel):
    """One-time Device Wrapping Key (DWK) handshake to seal inside Android Hardware Keystore."""

    device: DeviceOut
    device_wrapping_key_b64: str
    key_algorithm: str = "AES-256-GCM"


class OfflineLicenseRequest(BaseModel):
    """Request an offline encrypted vault license bound to a registered device."""

    device_id: str = Field(..., min_length=6, max_length=32)


class OfflineLicenseBatchRenewRequest(BaseModel):
    """Renew multiple offline track licenses for an active device in a single roundtrip."""

    device_id: str = Field(..., min_length=6, max_length=32)
    track_ids: list[str] = Field(..., min_length=1, max_length=200)


class OfflineLicenseResponse(BaseModel):
    """Device-wrapped AES-256-CTR credentials and opaque download URLs for encrypted offline storage."""

    track_id: str
    device_id: str
    opaque_filename: str
    opaque_motion_filename: str
    cipher: str = "AES-256-CTR"
    key_wrap: str = "AES-256-GCM"
    wrapped_key_material_b64: str
    aad_context: str
    audio_mime: str
    plaintext_sha256: str
    plaintext_size_bytes: int
    encrypted_audio_url: str
    encrypted_motion_url: str
    license_expires_at: datetime
