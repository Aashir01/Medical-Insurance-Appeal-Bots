"""Outbound alerts (deadline warnings, follow-up reminders).

Two rules:

  1. **No PHI in the message body.** An alert says "appeal ABC12345 is due in
     7 days", never the patient's name or diagnosis. Email is not a channel you
     control, and most practice inboxes are not under your BAA.
  2. **Send exactly once.** Every notification carries a `dedupe_key` with a
     UNIQUE constraint, so a nightly sweep that re-evaluates the same appeal
     does not re-send yesterday's warning.

Delivery is pluggable. With no SMTP host configured the console transport logs
the message and marks it sent, so the whole path is exercisable in development
without a mail account.
"""

from __future__ import annotations

import logging
import smtplib
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Notification

logger = logging.getLogger(__name__)


@dataclass
class Message:
    recipient: str
    subject: str
    body: str


class Transport:
    name = "base"

    def send(self, message: Message) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class ConsoleTransport(Transport):
    """Development transport: logs instead of sending."""

    name = "console"

    def send(self, message: Message) -> None:
        logger.info(
            "[notification:console] to=%s subject=%s\n%s",
            message.recipient,
            message.subject,
            message.body,
        )


class SMTPTransport(Transport):
    name = "smtp"

    def send(self, message: Message) -> None:
        settings = get_settings()
        email = EmailMessage()
        email["From"] = settings.smtp_from
        email["To"] = message.recipient
        email["Subject"] = message.subject
        email.set_content(message.body)

        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as server:
            if settings.smtp_use_tls:
                server.starttls()
            if settings.smtp_username:
                server.login(settings.smtp_username, settings.smtp_password)
            server.send_message(email)


def get_transport() -> Transport:
    return SMTPTransport() if get_settings().email_configured else ConsoleTransport()


def deliver(
    db: Session,
    *,
    clinic_id: str,
    kind: str,
    recipient: str,
    subject: str,
    body: str,
    dedupe_key: str,
    resource_type: str | None = None,
    resource_id: str | None = None,
) -> Notification | None:
    """Send a notification once. Returns None if it was already sent.

    The ledger row is inserted and committed *before* the send, so a crash
    mid-send fails closed (no duplicate) rather than open (a second copy).
    """
    transport = get_transport()
    record = Notification(
        clinic_id=clinic_id,
        kind=kind,
        channel=transport.name,
        recipient=recipient,
        subject=subject,
        resource_type=resource_type,
        resource_id=resource_id,
        dedupe_key=dedupe_key,
    )
    db.add(record)
    try:
        db.commit()
    except IntegrityError:
        # The UNIQUE constraint did its job: another sweep already claimed this.
        db.rollback()
        return None

    try:
        transport.send(Message(recipient=recipient, subject=subject, body=body))
        record.sent_at = datetime.now(timezone.utc)
    except Exception as exc:  # noqa: BLE001 - a bad mail server must not kill the sweep
        logger.error("Notification %s delivery failed: %s", record.id, exc)
        record.error = f"{type(exc).__name__}: {exc}"[:2000]
    db.commit()
    return record
