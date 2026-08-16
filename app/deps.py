"""Authentication / authorization dependencies.

`current_user` is the only door into the application. Everything downstream
receives a `Principal` whose `clinic_id` scopes every query.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import ApiKey, Clinic, Role, User
from app.security import (
    API_KEY_PREFIX,
    SESSION_COOKIE,
    api_key_matches,
    read_session,
    refresh_session,
)


@dataclass
class Principal:
    clinic_id: str
    user: User | None
    api_key: ApiKey | None = None

    @property
    def id(self) -> str | None:
        return self.user.id if self.user else None

    @property
    def email(self) -> str | None:
        return self.user.email if self.user else f"apikey:{self.api_key.prefix}"

    @property
    def role(self) -> Role | None:
        return self.user.role if self.user else None

    @property
    def may_authorize(self) -> bool:
        # An API key can upload denials but can never authorize an appeal.
        return bool(self.user and self.user.may_authorize)


def _unauthorized(detail: str = "Not authenticated") -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)


def current_principal(
    request: Request, db: Session = Depends(get_db)
) -> Principal:
    """Resolve a caller from either an API key header or a session cookie."""

    header_key = request.headers.get("x-api-key")
    if header_key and header_key.startswith(API_KEY_PREFIX):
        record = db.execute(
            select(ApiKey).where(
                ApiKey.prefix == header_key[:12], ApiKey.revoked_at.is_(None)
            )
        ).scalars().first()
        if not record or not api_key_matches(header_key, record.key_hash):
            raise _unauthorized("Invalid API key")
        record.last_used_at = datetime.now(timezone.utc)
        clinic = db.get(Clinic, record.clinic_id)
        if not clinic or not clinic.is_active:
            raise _unauthorized("Clinic is inactive")
        return Principal(clinic_id=record.clinic_id, user=None, api_key=record)

    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise _unauthorized()
    data = read_session(token)
    if not data:
        raise _unauthorized("Session expired")

    user = db.get(User, data["uid"])
    if not user or not user.is_active:
        raise _unauthorized("User is inactive")
    clinic = db.get(Clinic, user.clinic_id)
    if not clinic or not clinic.is_active:
        raise _unauthorized("Clinic is inactive")

    # Slide the idle timeout; the middleware in main.py writes the cookie back.
    request.state.refreshed_session = refresh_session(data)
    return Principal(clinic_id=user.clinic_id, user=user)


#: Routes a not-yet-enrolled user may reach when MFA is mandatory. Anything
#: else is blocked until the second factor is active.
_MFA_EXEMPT_PATHS = (
    "/api/auth/me",
    "/api/auth/logout",
    "/api/auth/mfa/enroll",
    "/api/auth/mfa/confirm",
)


def current_user(
    request: Request, principal: Principal = Depends(current_principal)
) -> Principal:
    """Require an interactive human session (rejects API keys)."""
    if principal.user is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This endpoint requires an interactive user session.",
        )

    # When the deployment mandates MFA, an un-enrolled session may do nothing
    # except enrol. Enforced here rather than at login so the user can still
    # obtain the session they need to set it up.
    from app.config import get_settings

    if get_settings().mfa_required and not principal.user.mfa_enabled:
        if request.url.path not in _MFA_EXEMPT_PATHS:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "This deployment requires multi-factor authentication. "
                    "Enrol at /api/auth/mfa/enroll before continuing."
                ),
                headers={"X-MFA-Enrollment-Required": "true"},
            )
    return principal


def require_admin(principal: Principal = Depends(current_user)) -> Principal:
    if principal.role != Role.admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Administrator role required."
        )
    return principal


def require_authorizer(principal: Principal = Depends(current_user)) -> Principal:
    """Gate for the human-in-the-loop authorization step.

    A licensed professional must be the one who releases an appeal. Staff
    accounts and unlicensed accounts are refused here, not in the UI.
    """
    if not principal.may_authorize:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Only a clinician or administrator with a recorded license number "
                "may authorize an appeal for submission."
            ),
        )
    return principal
