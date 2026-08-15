"""SQLAlchemy models.

Multi-tenancy rule: every PHI-bearing table carries `clinic_id` and every query
in the routers is scoped through `app.deps`, never by raw primary key alone.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, EncryptedJSON, EncryptedText


def _uuid() -> str:
    return str(uuid.uuid4())


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Role(str, enum.Enum):
    """Least-privilege roles.

    Only `clinician` and `admin` may authorize an appeal for submission -- the
    human-in-the-loop gate that keeps clinical judgement with a licensed human.
    """

    admin = "admin"
    clinician = "clinician"
    staff = "staff"


class AppealStatus(str, enum.Enum):
    uploaded = "uploaded"
    processing = "processing"
    needs_review = "needs_review"
    authorized = "authorized"
    submitted = "submitted"
    rejected = "rejected"
    failed = "failed"


class Clinic(Base):
    __tablename__ = "clinics"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    npi: Mapped[str | None] = mapped_column(String(20))
    address: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(String(40))
    fax: Mapped[str | None] = mapped_column(String(40))
    monthly_appeal_quota: Mapped[int] = mapped_column(Integer, default=50)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    users: Mapped[list["User"]] = relationship(back_populates="clinic")


class User(Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("email", name="uq_users_email"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    clinic_id: Mapped[str] = mapped_column(ForeignKey("clinics.id"), nullable=False, index=True)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[Role] = mapped_column(Enum(Role), default=Role.staff, nullable=False)
    # Required before a user may authorize an appeal as a clinician.
    license_number: Mapped[str | None] = mapped_column(String(64))
    license_state: Mapped[str | None] = mapped_column(String(2))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    failed_login_count: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    clinic: Mapped[Clinic] = relationship(back_populates="users")

    @property
    def may_authorize(self) -> bool:
        return self.role in (Role.clinician, Role.admin) and bool(self.license_number)


class ApiKey(Base):
    """Hashed API key for programmatic denial uploads (EHR / fax bridge)."""

    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    clinic_id: Mapped[str] = mapped_column(ForeignKey("clinics.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    prefix: Mapped[str] = mapped_column(String(12), nullable=False, index=True)
    key_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    created_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Document(Base):
    """An uploaded denial letter (PDF / image / text). Body is PHI."""

    __tablename__ = "documents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    clinic_id: Mapped[str] = mapped_column(ForeignKey("clinics.id"), nullable=False, index=True)
    uploaded_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(120), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    # Extracted text is PHI -> encrypted at rest.
    extracted_text: Mapped[str | None] = mapped_column(EncryptedText)
    extraction_method: Mapped[str | None] = mapped_column(String(40))
    extraction_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    purge_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Appeal(Base):
    __tablename__ = "appeals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    clinic_id: Mapped[str] = mapped_column(ForeignKey("clinics.id"), nullable=False, index=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id"), nullable=False)
    created_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))

    status: Mapped[AppealStatus] = mapped_column(
        Enum(AppealStatus), default=AppealStatus.uploaded, nullable=False, index=True
    )

    # ---- Agent 1: structured extraction (all PHI) ----
    extraction: Mapped[dict | None] = mapped_column(EncryptedJSON)
    # ---- Agent 2: completeness audit ----
    audit_findings: Mapped[dict | None] = mapped_column(EncryptedJSON)
    # ---- Agent 3: policy retrieval (citations, not PHI) ----
    citations: Mapped[list | None] = mapped_column(JSON)
    # ---- Agent 4: drafted letter (PHI) ----
    draft_letter: Mapped[str | None] = mapped_column(EncryptedText)
    draft_model: Mapped[str | None] = mapped_column(String(80))
    draft_token_usage: Mapped[dict | None] = mapped_column(JSON)

    # Denormalised, non-identifying fields for dashboard filtering/sorting.
    payer_name: Mapped[str | None] = mapped_column(String(160))
    denial_code: Mapped[str | None] = mapped_column(String(40))
    billed_amount: Mapped[float | None] = mapped_column(Float)
    appeal_deadline: Mapped[str | None] = mapped_column(String(32))

    pipeline_error: Mapped[str | None] = mapped_column(Text)

    # ---- Human-in-the-loop gate ----
    authorized_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    authorized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    authorized_license: Mapped[str | None] = mapped_column(String(64))
    # The exact letter text the clinician approved. Never regenerated after this
    # point -- what was authorized is what gets submitted.
    authorized_letter: Mapped[str | None] = mapped_column(EncryptedText)
    attestation_text: Mapped[str | None] = mapped_column(Text)

    rejected_reason: Mapped[str | None] = mapped_column(Text)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    submission_channel: Mapped[str | None] = mapped_column(String(40))
    submission_reference: Mapped[str | None] = mapped_column(String(120))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class PolicyDocument(Base):
    """A chunk of payer policy / statute text in the retrieval corpus.

    Deliberately NOT PHI: this corpus is public regulatory and payer-policy
    material, which is why it can be embedded and searched without a BAA
    concern. Patient data is never written here.
    """

    __tablename__ = "policy_documents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    # NULL clinic_id == shared corpus available to every tenant.
    clinic_id: Mapped[str | None] = mapped_column(ForeignKey("clinics.id"), index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    citation: Mapped[str] = mapped_column(String(255), nullable=False)
    source_url: Mapped[str | None] = mapped_column(String(500))
    jurisdiction: Mapped[str | None] = mapped_column(String(40), index=True)
    payer: Mapped[str | None] = mapped_column(String(160), index=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AuditLog(Base):
    """Append-only audit trail -- HIPAA 164.312(b).

    Rows are never updated or deleted by application code.
    """

    __tablename__ = "audit_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    clinic_id: Mapped[str | None] = mapped_column(String(36), index=True)
    actor_id: Mapped[str | None] = mapped_column(String(36), index=True)
    actor_email: Mapped[str | None] = mapped_column(String(255))
    action: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    resource_type: Mapped[str | None] = mapped_column(String(60))
    resource_id: Mapped[str | None] = mapped_column(String(36), index=True)
    ip_address: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(255))
    # Metadata must stay free of PHI -- see app/audit.py.
    detail: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
