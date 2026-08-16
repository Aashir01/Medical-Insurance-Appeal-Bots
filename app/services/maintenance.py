"""Scheduled sweeps: deadline alerts, payer follow-ups, retention purge.

All three run as jobs so they inherit the queue's retry and locking, and so a
single `python -m app.worker --sweep` cron entry drives them.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit
from app.config import get_settings
from app.models import (
    OPEN_STATUSES,
    Appeal,
    AppealStatus,
    Clinic,
    Document,
    User,
)
from app.services import notifications
from app.services.deadlines import days_remaining
from app.services.jobs import handler

logger = logging.getLogger(__name__)


def _clinic_recipient(db: Session, clinic: Clinic) -> str | None:
    """Where alerts go: the clinic's notification address, else an admin."""
    if clinic.notification_email:
        return clinic.notification_email
    admin = db.execute(
        select(User)
        .where(User.clinic_id == clinic.id, User.is_active.is_(True))
        .order_by(User.created_at)
    ).scalars().first()
    return admin.email if admin else None


# --------------------------------------------------------------------------
# Deadline alerts
# --------------------------------------------------------------------------
@handler("sweep.deadlines")
def sweep_deadlines(db: Session, payload: dict) -> None:
    """Warn on appeals approaching their filing deadline.

    Only unsubmitted appeals are considered -- once filed, the window no longer
    matters and a warning would be noise.
    """
    settings = get_settings()
    now = datetime.now(timezone.utc)
    lead_days = settings.alert_lead_days
    if not lead_days:
        return

    horizon = now + timedelta(days=max(lead_days))
    unfiled = [
        s for s in OPEN_STATUSES if s not in (AppealStatus.submitted,)
    ]

    appeals = db.execute(
        select(Appeal).where(
            Appeal.status.in_(unfiled),
            Appeal.appeal_deadline_at.is_not(None),
            Appeal.appeal_deadline_at <= horizon,
        )
    ).scalars().all()

    sent = 0
    for appeal in appeals:
        remaining = days_remaining(appeal.appeal_deadline_at, now)
        if remaining is None:
            continue

        if remaining < 0:
            bucket = "expired"
        else:
            # Fire at the tightest lead time the appeal has crossed, so an
            # appeal seen for the first time at T-3 still gets one warning.
            crossed = [d for d in lead_days if remaining <= d]
            if not crossed:
                continue
            bucket = f"t{min(crossed)}"

        clinic = db.get(Clinic, appeal.clinic_id)
        if clinic is None or not clinic.is_active:
            continue
        recipient = _clinic_recipient(db, clinic)
        if not recipient:
            continue

        short = appeal.id[:8].upper()
        if bucket == "expired":
            subject = f"[Appeals] Filing deadline PASSED — appeal {short}"
            urgency = (
                f"The filing deadline for this appeal passed "
                f"{abs(remaining)} day(s) ago."
            )
        else:
            subject = f"[Appeals] {remaining} day(s) to file — appeal {short}"
            urgency = f"This appeal must be filed within {remaining} day(s)."

        # Body carries identifiers and money only -- never patient details.
        body = (
            f"{urgency}\n\n"
            f"  Appeal:   {short}\n"
            f"  Payer:    {appeal.payer_name or 'unidentified'}\n"
            f"  Status:   {appeal.status.value}\n"
            f"  Billed:   {_money(appeal.billed_amount)}\n"
            f"  Deadline: {appeal.appeal_deadline_at:%Y-%m-%d} "
            f"({appeal.deadline_source.value})\n\n"
            f"Open it here: {settings.base_url}/#appeal-{appeal.id}\n\n"
            "This message intentionally contains no patient information."
        )

        result = notifications.deliver(
            db,
            clinic_id=appeal.clinic_id,
            kind="deadline",
            recipient=recipient,
            subject=subject,
            body=body,
            dedupe_key=f"deadline:{appeal.id}:{bucket}",
            resource_type="appeal",
            resource_id=appeal.id,
        )
        if result is not None:
            sent += 1

    if sent:
        logger.info("Deadline sweep sent %d alert(s)", sent)


# --------------------------------------------------------------------------
# Payer follow-up
# --------------------------------------------------------------------------
@handler("sweep.follow_ups")
def sweep_follow_ups(db: Session, payload: dict) -> None:
    """Chase submitted appeals the payer has not answered.

    Without this, a submitted appeal silently becomes a forgotten appeal, and
    the outcome data the business model depends on never gets recorded.
    """
    now = datetime.now(timezone.utc)
    appeals = db.execute(
        select(Appeal).where(
            Appeal.status == AppealStatus.submitted,
            Appeal.payer_response_due_at.is_not(None),
            Appeal.payer_response_due_at <= now,
        )
    ).scalars().all()

    for appeal in appeals:
        clinic = db.get(Clinic, appeal.clinic_id)
        if clinic is None or not clinic.is_active:
            continue
        recipient = _clinic_recipient(db, clinic)
        if not recipient:
            continue

        short = appeal.id[:8].upper()
        overdue = (now - _aware(appeal.payer_response_due_at)).days
        notifications.deliver(
            db,
            clinic_id=appeal.clinic_id,
            kind="follow_up",
            recipient=recipient,
            subject=f"[Appeals] No payer response — appeal {short}",
            body=(
                f"This appeal was filed {_days_since(appeal.submitted_at, now)} day(s) ago "
                f"and the expected response window lapsed {overdue} day(s) ago.\n\n"
                f"  Appeal: {short}\n"
                f"  Payer:  {appeal.payer_name or 'unidentified'}\n"
                f"  Billed: {_money(appeal.billed_amount)}\n\n"
                "Call the payer for status, then record the outcome so recovery "
                "is tracked:\n"
                f"  {get_settings().base_url}/#appeal-{appeal.id}\n\n"
                "This message intentionally contains no patient information."
            ),
            dedupe_key=f"followup:{appeal.id}:{appeal.payer_response_due_at:%Y%m%d}",
            resource_type="appeal",
            resource_id=appeal.id,
        )


# --------------------------------------------------------------------------
# Retention purge
# --------------------------------------------------------------------------
@handler("sweep.retention_purge")
def sweep_retention_purge(db: Session, payload: dict) -> None:
    """Delete PHI whose retention period has elapsed.

    Off by default (`RETENTION_PURGE_ENABLED`). Destroying clinical records is
    the covered entity's decision, and the schedule varies by state -- this code
    should not pick one silently.

    Only documents whose appeals have all been resolved are purged; anything
    still in flight is skipped and logged.

    Audit rows are deliberately NOT purged: 45 C.F.R. 164.316(b)(2) requires six
    years of documentation, and the audit trail carries no PHI by construction.
    """
    settings = get_settings()
    if not settings.retention_purge_enabled:
        logger.info("Retention purge is disabled; skipping (RETENTION_PURGE_ENABLED=false)")
        return

    now = datetime.now(timezone.utc)
    limit = int(payload.get("limit", 500))

    documents = db.execute(
        select(Document)
        .where(
            Document.purge_after.is_not(None),
            Document.purge_after <= now,
            Document.purged_at.is_(None),
        )
        .limit(limit)
    ).scalars().all()

    purged = 0
    skipped = 0
    for document in documents:
        appeals = db.execute(
            select(Appeal).where(Appeal.document_id == document.id)
        ).scalars().all()

        # An appeal still in flight past its retention date is a governance
        # problem, not a delete target: wiping the draft would destroy work the
        # practice is mid-way through. Leave it for a human to resolve.
        if any(appeal.status in OPEN_STATUSES for appeal in appeals):
            skipped += 1
            continue

        document.extracted_text = None
        document.purged_at = now
        document.extraction_error = "Purged under the configured retention policy."

        # Clear the PHI carried on every appeal built from this document, while
        # keeping the non-identifying columns that outcome reporting needs.
        for appeal in appeals:
            appeal.extraction = None
            appeal.audit_findings = None
            appeal.draft_letter = None
            appeal.authorized_letter = None
            appeal.outcome_notes = None

        # The destroyed record cannot testify to its own disposal, so the audit
        # row is the only durable evidence that the purge was policy and not an
        # incident. It outlives the PHI by design (164.316(b)(2)).
        audit.record(
            db,
            action="document.purge",
            clinic_id=document.clinic_id,
            resource_type="document",
            resource_id=document.id,
            detail={
                "reason": "retention_policy",
                "purge_after": document.purge_after.isoformat(),
                "appeals_cleared": len(appeals),
            },
        )
        purged += 1

    db.commit()
    if purged:
        logger.info("Retention purge cleared PHI from %d document(s)", purged)
    if skipped:
        logger.warning(
            "Retention purge skipped %d document(s) whose appeals are still open",
            skipped,
        )


def _money(value: float | None) -> str:
    return f"${value:,.2f}" if value is not None else "unknown"


def _days_since(value: datetime | None, now: datetime) -> int:
    if value is None:
        return 0
    return (now - _aware(value)).days


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
