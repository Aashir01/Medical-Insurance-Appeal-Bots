"""Request/response models for the HTTP API."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, EmailStr, Field

from app.models import AppealStatus, DeadlineSource, Role


# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------
class LoginRequest(BaseModel):
    email: EmailStr
    password: str
    #: TOTP code or a backup code, required once MFA is enrolled.
    mfa_code: str | None = Field(default=None, max_length=32)


class MfaRequiredOut(BaseModel):
    """Returned with HTTP 401 when credentials are right but MFA is missing."""

    mfa_required: bool = True
    detail: str = "Enter the code from your authenticator app."


class MfaEnrollOut(BaseModel):
    secret: str = Field(description="Shown once. Enter into an authenticator app.")
    provisioning_uri: str = Field(description="otpauth:// URI for QR rendering.")


class MfaConfirmRequest(BaseModel):
    code: str = Field(min_length=6, max_length=10)


class MfaConfirmOut(BaseModel):
    backup_codes: list[str] = Field(
        description="Single-use recovery codes. Shown once -- store them now."
    )


class MfaDisableRequest(BaseModel):
    password: str
    code: str = Field(min_length=6, max_length=10)


class InviteCodeCreateRequest(BaseModel):
    label: str | None = Field(default=None, max_length=160)
    email: EmailStr | None = None
    max_uses: int = Field(default=1, ge=1, le=1000)
    expires_in_days: int | None = Field(default=30, ge=1, le=365)


class InviteCodeOut(BaseModel):
    id: str
    label: str | None = None
    email: str | None = None
    max_uses: int
    use_count: int
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class InviteCodeCreatedOut(InviteCodeOut):
    code: str = Field(description="Shown once. It cannot be retrieved again.")


class RegisterClinicRequest(BaseModel):
    """First-run bootstrap: creates a clinic and its first administrator."""

    clinic_name: str = Field(min_length=2, max_length=255)
    #: Required when REQUIRE_INVITE_CODE is on.
    invite_code: str | None = Field(default=None, max_length=120)
    admin_email: EmailStr
    admin_full_name: str = Field(min_length=2, max_length=255)
    admin_password: str
    npi: str | None = Field(default=None, max_length=20)
    address: str | None = None
    phone: str | None = Field(default=None, max_length=40)
    fax: str | None = Field(default=None, max_length=40)


class CreateUserRequest(BaseModel):
    email: EmailStr
    full_name: str = Field(min_length=2, max_length=255)
    password: str
    role: Role = Role.staff
    license_number: str | None = Field(default=None, max_length=64)
    license_state: str | None = Field(default=None, max_length=2)


class UpdateProfileRequest(BaseModel):
    """Self-service profile edit.

    Recording a license number is what makes an account able to authorize
    appeals, so this is on the critical path for a solo practice that just
    registered.
    """

    full_name: str | None = Field(default=None, min_length=2, max_length=255)
    license_number: str | None = Field(default=None, max_length=64)
    license_state: str | None = Field(default=None, max_length=2)


class UserOut(BaseModel):
    id: str
    email: str
    full_name: str
    role: Role
    license_number: str | None = None
    license_state: str | None = None
    may_authorize: bool
    is_active: bool
    mfa_enabled: bool = False

    model_config = {"from_attributes": True}


class ClinicOut(BaseModel):
    id: str
    name: str
    npi: str | None = None
    address: str | None = None
    phone: str | None = None
    fax: str | None = None
    monthly_appeal_quota: int

    model_config = {"from_attributes": True}


class SessionOut(BaseModel):
    user: UserOut
    clinic: ClinicOut


class ApiKeyCreateRequest(BaseModel):
    name: str = Field(min_length=2, max_length=120)


class ApiKeyOut(BaseModel):
    id: str
    name: str
    prefix: str
    created_at: datetime
    revoked_at: datetime | None = None
    last_used_at: datetime | None = None

    model_config = {"from_attributes": True}


class ApiKeyCreatedOut(ApiKeyOut):
    key: str = Field(description="Shown once. Store it now -- it cannot be retrieved again.")


# --------------------------------------------------------------------------
# Documents & appeals
# --------------------------------------------------------------------------
class DocumentOut(BaseModel):
    id: str
    filename: str
    content_type: str
    size_bytes: int
    extraction_method: str | None = None
    extraction_error: str | None = None
    created_at: datetime
    text_preview: str | None = None


class AppealSummary(BaseModel):
    id: str
    status: AppealStatus
    payer_name: str | None = None
    denial_code: str | None = None
    billed_amount: float | None = None
    appeal_deadline: str | None = None
    patient_label: str | None = Field(
        default=None,
        description="Initials only. The full name is never sent to the list view.",
    )
    created_at: datetime
    updated_at: datetime
    authorized_at: datetime | None = None
    submitted_at: datetime | None = None

    # --- deadline tracking ---
    appeal_deadline_at: datetime | None = None
    deadline_source: DeadlineSource = DeadlineSource.unknown
    days_to_deadline: int | None = None
    deadline_risk: str = "unknown"

    # --- outcome ---
    recovered_amount: float | None = None
    outcome_recorded_at: datetime | None = None
    is_duplicate: bool = False


class AppealDetail(AppealSummary):
    document: DocumentOut | None = None
    extraction: dict[str, Any] | None = None
    audit_findings: dict[str, Any] | None = None
    citations: list[dict[str, Any]] | None = None
    draft_letter: str | None = None
    draft_model: str | None = None
    draft_token_usage: dict[str, Any] | None = None
    pipeline_error: str | None = None
    authorized_letter: str | None = None
    authorized_by_name: str | None = None
    rejected_reason: str | None = None
    submission_channel: str | None = None
    submission_reference: str | None = None
    deadline_basis: str | None = None
    payer_response_due_at: datetime | None = None
    outcome_notes: str | None = None
    payer_decision_date: datetime | None = None
    duplicate_of_id: str | None = None
    peer_to_peer: list[dict[str, Any]] | None = None


class RecordOutcomeRequest(BaseModel):
    """Close the loop on a filed appeal.

    This is the data the whole business model rests on: without it there is no
    recovery figure to bill against, no ROI to show at renewal, and no signal to
    tune the agents with.
    """

    status: AppealStatus = Field(
        description="won | partially_paid | upheld | no_response | withdrawn"
    )
    recovered_amount: float | None = Field(
        default=None, ge=0, description="Amount the payer actually paid, USD."
    )
    payer_decision_date: datetime | None = None
    notes: str | None = Field(default=None, max_length=4000)


class OutcomeStats(BaseModel):
    decided: int
    won: int
    partially_paid: int
    upheld: int
    no_response: int
    win_rate: float
    total_recovered: float
    average_recovery: float
    average_days_to_decision: float | None = None
    #: Contingency fee at the configured rate, for practices billed that way.
    recovered_by_payer: list[dict[str, Any]] = Field(default_factory=list)
    recovered_by_category: list[dict[str, Any]] = Field(default_factory=list)


class PlaybookEntryOut(BaseModel):
    payer_name: str
    denial_category: str
    decided: int
    won: int
    win_rate: float
    recovered: float
    winning_arguments: list[str] = Field(default_factory=list)


class PeerToPeerCreateRequest(BaseModel):
    scheduled_at: datetime | None = None
    payer_reviewer: str | None = Field(default=None, max_length=160)
    reference: str | None = Field(default=None, max_length=120)
    notes: str | None = Field(default=None, max_length=4000)


class PeerToPeerUpdateRequest(BaseModel):
    scheduled_at: datetime | None = None
    completed_at: datetime | None = None
    payer_reviewer: str | None = Field(default=None, max_length=160)
    reference: str | None = Field(default=None, max_length=120)
    outcome: str | None = Field(default=None, description="overturned | upheld | pending")
    notes: str | None = Field(default=None, max_length=4000)


class PeerToPeerOut(BaseModel):
    id: str
    appeal_id: str
    requested_at: datetime
    scheduled_at: datetime | None = None
    completed_at: datetime | None = None
    payer_reviewer: str | None = None
    reference: str | None = None
    outcome: str | None = None

    model_config = {"from_attributes": True}


class RemittanceOut(BaseModel):
    id: str
    filename: str
    payer_name: str | None = None
    check_number: str | None = None
    total_paid: float | None = None
    claims_parsed: int
    denials_found: int
    appeals_created: int
    parse_error: str | None = None
    created_at: datetime
    appeal_ids: list[str] = Field(default_factory=list)

    model_config = {"from_attributes": True}


class BatchUploadResult(BaseModel):
    created: list[str] = Field(default_factory=list)
    duplicates: list[dict[str, str]] = Field(default_factory=list)
    failed: list[dict[str, str]] = Field(default_factory=list)


class SubscriptionOut(BaseModel):
    plan: str
    status: str
    included_appeals: int
    current_period_end: datetime | None = None
    cancel_at_period_end: bool = False
    trial_ends_at: datetime | None = None
    is_entitled: bool
    billing_enabled: bool


class CheckoutOut(BaseModel):
    url: str


class AuthorizeRequest(BaseModel):
    """The human-in-the-loop payload.

    ``letter`` is the text as it appears in the reviewer's editor at the moment
    they click authorize -- edits included. That exact text is what is frozen
    and, later, submitted.
    """

    letter: str = Field(min_length=50, description="The final letter text being authorized.")
    attestation: bool = Field(
        description="Must be true. The reviewer attests they have read the letter."
    )


class RejectRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=2000)


class SubmitRequest(BaseModel):
    channel: str = Field(default="download", description="download | fax")


class RegenerateRequest(BaseModel):
    clinical_summary: str | None = Field(
        default=None,
        max_length=8000,
        description="Optional clinical context the practice wants the letter to draw on.",
    )


# --------------------------------------------------------------------------
# Knowledge base
# --------------------------------------------------------------------------
class PolicyDocumentIn(BaseModel):
    title: str = Field(min_length=2, max_length=255)
    citation: str = Field(min_length=2, max_length=255)
    body: str = Field(min_length=20)
    jurisdiction: str | None = Field(default=None, max_length=40)
    payer: str | None = Field(default=None, max_length=160)
    source_url: str | None = Field(default=None, max_length=500)


class PolicyDocumentOut(BaseModel):
    id: str
    title: str
    citation: str
    jurisdiction: str | None = None
    payer: str | None = None
    source_url: str | None = None
    is_shared: bool
    created_at: datetime


class SearchResultOut(BaseModel):
    id: str
    title: str
    citation: str
    score: float
    excerpt: str
    jurisdiction: str | None = None
    payer: str | None = None


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------
class DashboardStats(BaseModel):
    total_appeals: int
    by_status: dict[str, int]
    awaiting_review: int
    authorized_this_month: int
    appeals_this_month: int
    monthly_quota: int
    quota_remaining: int
    potential_recovery: float = Field(
        description="Sum of billed amounts on appeals not yet resolved. An upper bound, not a forecast."
    )
    total_recovered: float = Field(
        default=0.0, description="Actually recovered on resolved appeals."
    )
    win_rate: float = Field(default=0.0, description="Won / decided.")
    deadlines_expired: int = 0
    deadlines_critical: int = Field(default=0, description="Due within 7 days.")
    deadlines_urgent: int = Field(default=0, description="Due within 21 days.")
    awaiting_outcome: int = Field(
        default=0, description="Submitted but no payer decision recorded."
    )
