"""Request/response models for the HTTP API."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, EmailStr, Field

from app.models import AppealStatus, Role


# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------
class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class RegisterClinicRequest(BaseModel):
    """First-run bootstrap: creates a clinic and its first administrator."""

    clinic_name: str = Field(min_length=2, max_length=255)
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
