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
    Index,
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
    # --- pipeline ---
    uploaded = "uploaded"
    processing = "processing"
    needs_review = "needs_review"
    # --- human decision ---
    authorized = "authorized"
    rejected = "rejected"
    failed = "failed"
    # --- filed with the payer ---
    submitted = "submitted"
    # --- resolved: the loop closes here ---
    won = "won"
    partially_paid = "partially_paid"
    upheld = "upheld"
    no_response = "no_response"
    withdrawn = "withdrawn"


#: Statuses that mean the payer has (or will not) respond. Recovery is only
#: counted from these, which is what makes contingency billing possible.
RESOLVED_STATUSES = frozenset(
    {
        AppealStatus.won,
        AppealStatus.partially_paid,
        AppealStatus.upheld,
        AppealStatus.no_response,
        AppealStatus.withdrawn,
    }
)

#: Statuses where the practice still has money in play.
OPEN_STATUSES = frozenset(
    {
        AppealStatus.uploaded,
        AppealStatus.processing,
        AppealStatus.needs_review,
        AppealStatus.authorized,
        AppealStatus.submitted,
    }
)


class DeadlineSource(str, enum.Enum):
    stated = "stated"        # an explicit date on the denial letter
    derived = "derived"      # denial date + a stated or plan-typical window
    unknown = "unknown"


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
    # Where deadline and outcome reminders are sent.
    notification_email: Mapped[str | None] = mapped_column(String(255))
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

    # --- MFA (TOTP) ---
    # The shared secret is a credential: encrypted at rest like PHI.
    totp_secret: Mapped[str | None] = mapped_column(EncryptedText)
    mfa_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    mfa_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Hashes only -- a stolen database must not yield usable backup codes.
    backup_code_hashes: Mapped[list | None] = mapped_column(EncryptedJSON)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    clinic: Mapped[Clinic] = relationship(back_populates="users")

    @property
    def may_authorize(self) -> bool:
        return self.role in (Role.clinician, Role.admin) and bool(self.license_number)


class InviteCode(Base):
    """Gate on self-serve registration.

    Without this, `POST /api/auth/register` lets anyone mint a tenant on your
    infrastructure.
    """

    __tablename__ = "invite_codes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    code_hash: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    label: Mapped[str | None] = mapped_column(String(160))
    email: Mapped[str | None] = mapped_column(String(255))
    max_uses: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    use_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    @property
    def is_usable(self) -> bool:
        now = utcnow()
        if self.revoked_at is not None:
            return False
        if self.expires_at is not None and _aware(self.expires_at) <= now:
            return False
        return self.use_count < self.max_uses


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

    # --- retention ---
    purge_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Appeal(Base):
    __tablename__ = "appeals"
    __table_args__ = (
        Index("ix_appeals_clinic_status", "clinic_id", "status"),
        Index("ix_appeals_deadline", "clinic_id", "appeal_deadline_at"),
    )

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
    payer_name: Mapped[str | None] = mapped_column(String(160), index=True)
    denial_code: Mapped[str | None] = mapped_column(String(40))
    denial_category: Mapped[str | None] = mapped_column(String(60), index=True)
    billed_amount: Mapped[float | None] = mapped_column(Float)
    appeal_deadline: Mapped[str | None] = mapped_column(String(32))

    # ---- Deadline tracking ----
    # A lapsed appeal window is unrecoverable, so the date is materialised as a
    # real timestamp rather than left as extracted text.
    appeal_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deadline_source: Mapped[DeadlineSource] = mapped_column(
        Enum(DeadlineSource), default=DeadlineSource.unknown, nullable=False
    )
    #: Set once the payer's response window lapses, to drive follow-up.
    payer_response_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    pipeline_error: Mapped[str | None] = mapped_column(Text)

    # ---- Deduplication ----
    #: Points at the earlier appeal built from an identical source document.
    duplicate_of_id: Mapped[str | None] = mapped_column(ForeignKey("appeals.id"))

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

    # ---- Outcome: this is what closes the loop ----
    outcome_recorded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome_recorded_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    payer_decision_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recovered_amount: Mapped[float | None] = mapped_column(Float)
    outcome_notes: Mapped[str | None] = mapped_column(EncryptedText)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    @property
    def is_resolved(self) -> bool:
        return self.status in RESOLVED_STATUSES


class PeerToPeer(Base):
    """A peer-to-peer clinical review request.

    The audit agent recommends `peer_to_peer` for medical-necessity denials; this
    is where that recommendation becomes trackable work rather than advice.
    """

    __tablename__ = "peer_to_peer_reviews"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    clinic_id: Mapped[str] = mapped_column(ForeignKey("clinics.id"), nullable=False, index=True)
    appeal_id: Mapped[str] = mapped_column(ForeignKey("appeals.id"), nullable=False, index=True)
    requested_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payer_reviewer: Mapped[str | None] = mapped_column(String(160))
    reference: Mapped[str | None] = mapped_column(String(120))
    outcome: Mapped[str | None] = mapped_column(String(40))  # overturned | upheld | pending
    notes: Mapped[str | None] = mapped_column(EncryptedText)


class RemittanceFile(Base):
    """An ingested X12 835 electronic remittance advice."""

    __tablename__ = "remittance_files"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    clinic_id: Mapped[str] = mapped_column(ForeignKey("clinics.id"), nullable=False, index=True)
    uploaded_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    payer_name: Mapped[str | None] = mapped_column(String(160))
    check_number: Mapped[str | None] = mapped_column(String(64))
    total_paid: Mapped[float | None] = mapped_column(Float)
    claims_parsed: Mapped[int] = mapped_column(Integer, default=0)
    denials_found: Mapped[int] = mapped_column(Integer, default=0)
    appeals_created: Mapped[int] = mapped_column(Integer, default=0)
    parse_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class JobStatus(str, enum.Enum):
    queued = "queued"
    running = "running"
    succeeded = "succeeded"
    failed = "failed"


class Job(Base):
    """Durable background work.

    Replaces in-process BackgroundTasks so a deploy mid-pipeline cannot strand an
    appeal in `processing` with no retry. A DB table rather than Redis: one less
    piece of infrastructure to run under a BAA, and the volumes here are small.
    """

    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_claimable", "status", "run_after"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    clinic_id: Mapped[str | None] = mapped_column(String(36), index=True)
    kind: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    #: Identifiers and flags only -- never PHI. The worker re-reads PHI from the
    #: database under the job's own transaction.
    payload: Mapped[dict | None] = mapped_column(JSON)
    status: Mapped[JobStatus] = mapped_column(
        Enum(JobStatus), default=JobStatus.queued, nullable=False, index=True
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locked_by: Mapped[str | None] = mapped_column(String(80))
    last_error: Mapped[str | None] = mapped_column(Text)
    #: Prevents a duplicate enqueue of the same logical work.
    dedupe_key: Mapped[str | None] = mapped_column(String(160), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Notification(Base):
    """Outbound alert log.

    Doubles as the dedupe ledger: `dedupe_key` stops a nightly sweep from
    re-sending the same T-7 deadline warning every night.
    """

    __tablename__ = "notifications"
    __table_args__ = (UniqueConstraint("dedupe_key", name="uq_notifications_dedupe"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    clinic_id: Mapped[str] = mapped_column(String(36), index=True)
    kind: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    channel: Mapped[str] = mapped_column(String(30), nullable=False)
    recipient: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    resource_type: Mapped[str | None] = mapped_column(String(60))
    resource_id: Mapped[str | None] = mapped_column(String(36), index=True)
    dedupe_key: Mapped[str] = mapped_column(String(200), nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SubscriptionStatus(str, enum.Enum):
    trialing = "trialing"
    active = "active"
    past_due = "past_due"
    canceled = "canceled"
    unpaid = "unpaid"


class Subscription(Base):
    """Billing state mirrored from Stripe.

    Stripe is the source of truth; this row is the local cache the request path
    reads so entitlement checks never make a network call.
    """

    __tablename__ = "subscriptions"
    __table_args__ = (UniqueConstraint("clinic_id", name="uq_subscription_clinic"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    clinic_id: Mapped[str] = mapped_column(ForeignKey("clinics.id"), nullable=False, index=True)
    stripe_customer_id: Mapped[str | None] = mapped_column(String(120), index=True)
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(120), index=True)
    plan: Mapped[str] = mapped_column(String(60), default="base", nullable=False)
    status: Mapped[SubscriptionStatus] = mapped_column(
        Enum(SubscriptionStatus), default=SubscriptionStatus.trialing, nullable=False
    )
    included_appeals: Mapped[int] = mapped_column(Integer, default=50, nullable=False)
    current_period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, default=False)
    trial_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    @property
    def is_entitled(self) -> bool:
        """Whether the clinic may consume paid features right now."""
        if self.status in (SubscriptionStatus.active, SubscriptionStatus.trialing):
            if self.status is SubscriptionStatus.trialing and self.trial_ends_at:
                return _aware(self.trial_ends_at) > utcnow()
            return True
        # past_due keeps working: cutting off a practice mid-appeal-window over a
        # failed card does more harm than the unpaid invoice is worth.
        return self.status is SubscriptionStatus.past_due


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


def _aware(value: datetime) -> datetime:
    """SQLite hands back naive datetimes; normalise before comparing."""
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
