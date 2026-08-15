"""Append-only audit logging.

Two rules, both load-bearing for HIPAA:
  1. Every read or mutation of PHI produces a row.
  2. Audit metadata never itself contains PHI -- callers pass identifiers and
     counts, and `scrub()` is a backstop for keys that commonly leak.
"""

from __future__ import annotations

from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session

from app.models import AuditLog

# Keys that must never be persisted into the audit metadata blob.
_FORBIDDEN_KEYS = {
    "patient_name",
    "patient_dob",
    "date_of_birth",
    "member_id",
    "ssn",
    "address",
    "phone",
    "email",
    "extracted_text",
    "draft_letter",
    "letter",
    "body",
    "diagnosis",
    "notes",
}


def scrub(detail: dict[str, Any] | None) -> dict[str, Any] | None:
    if not detail:
        return None
    cleaned: dict[str, Any] = {}
    for key, value in detail.items():
        if key.lower() in _FORBIDDEN_KEYS:
            cleaned[key] = "[redacted]"
        elif isinstance(value, dict):
            cleaned[key] = scrub(value)
        elif isinstance(value, str) and len(value) > 300:
            cleaned[key] = value[:300] + "...[truncated]"
        else:
            cleaned[key] = value
    return cleaned


def record(
    db: Session,
    *,
    action: str,
    clinic_id: str | None = None,
    actor_id: str | None = None,
    actor_email: str | None = None,
    resource_type: str | None = None,
    resource_id: str | None = None,
    request: Request | None = None,
    detail: dict[str, Any] | None = None,
) -> AuditLog:
    entry = AuditLog(
        clinic_id=clinic_id,
        actor_id=actor_id,
        actor_email=actor_email,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        ip_address=_client_ip(request),
        user_agent=(request.headers.get("user-agent", "")[:255] if request else None),
        detail=scrub(detail),
    )
    db.add(entry)
    return entry


def _client_ip(request: Request | None) -> str | None:
    if request is None:
        return None
    # Trust X-Forwarded-For only for the left-most hop; the platform load
    # balancer appends the real client address there.
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return request.client.host if request.client else None
