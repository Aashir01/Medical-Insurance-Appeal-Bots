"""Registration, login, session, users, and API keys."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit
from app.config import get_settings
from app.db import get_db
from app.deps import Principal, current_user, require_admin
from app.models import ApiKey, Clinic, InviteCode, Role, User
from app.schemas import (
    ApiKeyCreatedOut,
    ApiKeyCreateRequest,
    ApiKeyOut,
    ClinicOut,
    CreateUserRequest,
    InviteCodeCreatedOut,
    InviteCodeCreateRequest,
    InviteCodeOut,
    LoginRequest,
    MfaConfirmOut,
    MfaConfirmRequest,
    MfaDisableRequest,
    MfaEnrollOut,
    RegisterClinicRequest,
    SessionOut,
    UpdateProfileRequest,
    UserOut,
)
from app.security import (
    SESSION_COOKIE,
    generate_api_key,
    hash_api_key,
    hash_password,
    issue_session,
    password_problems,
    verify_password,
)
from app.services import mfa as mfa_service
from app.services import ratelimit

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _user_out(user: User) -> UserOut:
    return UserOut(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=user.role,
        license_number=user.license_number,
        license_state=user.license_state,
        may_authorize=user.may_authorize,
        is_active=user.is_active,
        mfa_enabled=user.mfa_enabled,
    )


def _set_session_cookie(response: Response, token: str) -> None:
    settings = get_settings()
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=settings.is_production,  # HTTPS-only outside local development
        max_age=settings.session_absolute_timeout_hours * 3600,
        path="/",
    )


@router.post("/register", response_model=SessionOut, status_code=status.HTTP_201_CREATED)
def register_clinic(
    payload: RegisterClinicRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> SessionOut:
    """Bootstrap a clinic with its first administrator.

    Note: this endpoint is open by design so a practice can self-serve onboard.
    Put it behind an invite code or your billing system before public launch.
    """
    settings = get_settings()
    invite: InviteCode | None = None
    if settings.require_invite_code:
        invite = _resolve_invite(db, payload.invite_code, payload.admin_email.lower())

    problems = password_problems(payload.admin_password)
    if problems:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=" ".join(problems))

    existing = db.execute(
        select(User).where(User.email == payload.admin_email.lower())
    ).scalars().first()
    if existing:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="That email is already registered.")

    clinic = Clinic(
        name=payload.clinic_name,
        npi=payload.npi,
        address=payload.address,
        phone=payload.phone,
        fax=payload.fax,
        monthly_appeal_quota=settings.default_monthly_appeal_quota,
        notification_email=payload.admin_email.lower(),
    )
    db.add(clinic)
    db.flush()

    user = User(
        clinic_id=clinic.id,
        email=payload.admin_email.lower(),
        full_name=payload.admin_full_name,
        password_hash=hash_password(payload.admin_password),
        role=Role.admin,
    )
    db.add(user)
    db.flush()

    if invite is not None:
        invite.use_count += 1

    audit.record(
        db,
        action="clinic.register",
        clinic_id=clinic.id,
        actor_id=user.id,
        actor_email=user.email,
        resource_type="clinic",
        resource_id=clinic.id,
        request=request,
    )
    db.commit()

    _set_session_cookie(response, issue_session(user.id, clinic.id))
    return SessionOut(user=_user_out(user), clinic=ClinicOut.model_validate(clinic))


@router.post("/login", response_model=SessionOut)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> SessionOut:
    settings = get_settings()

    # Lockout protects one account; rate limiting protects every account from
    # one attacker spraying a common password across the tenant.
    decision = ratelimit.check_login(_client_ip(request))
    if not decision.allowed:
        audit.record(
            db, action="auth.rate_limited", actor_email=payload.email.lower(),
            request=request, detail={"scope": "login"},
        )
        db.commit()
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many sign-in attempts. Try again shortly.",
            headers={"Retry-After": str(decision.retry_after)},
        )

    user = db.execute(
        select(User).where(User.email == payload.email.lower())
    ).scalars().first()

    # Uniform failure message: never reveal whether the account exists.
    invalid = HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password.")

    if user is None:
        audit.record(
            db, action="auth.login_failed", actor_email=payload.email.lower(),
            request=request, detail={"reason": "unknown_user"},
        )
        db.commit()
        raise invalid

    now = datetime.now(timezone.utc)
    if user.locked_until and user.locked_until.replace(tzinfo=timezone.utc) > now:
        audit.record(
            db, action="auth.login_locked", clinic_id=user.clinic_id, actor_id=user.id,
            actor_email=user.email, request=request,
        )
        db.commit()
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Account temporarily locked after repeated failed sign-ins.",
        )

    if not user.is_active or not verify_password(payload.password, user.password_hash):
        user.failed_login_count += 1
        if user.failed_login_count >= settings.max_failed_logins:
            user.locked_until = now + timedelta(minutes=settings.lockout_minutes)
            user.failed_login_count = 0
        audit.record(
            db, action="auth.login_failed", clinic_id=user.clinic_id, actor_id=user.id,
            actor_email=user.email, request=request, detail={"reason": "bad_credentials"},
        )
        db.commit()
        raise invalid

    # Password is correct. Now the second factor, if enrolled.
    if user.mfa_enabled:
        if not payload.mfa_code:
            # No state change to persist -- this is a prompt, not a failure, and
            # it must not count against the lockout budget.
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                detail="Enter the code from your authenticator app.",
                headers={"X-MFA-Required": "true"},
            )
        if not _verify_second_factor(db, user, payload.mfa_code):
            user.failed_login_count += 1
            if user.failed_login_count >= settings.max_failed_logins:
                user.locked_until = now + timedelta(minutes=settings.lockout_minutes)
                user.failed_login_count = 0
            audit.record(
                db, action="auth.mfa_failed", clinic_id=user.clinic_id, actor_id=user.id,
                actor_email=user.email, request=request,
            )
            db.commit()
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                detail="That verification code is not valid.",
                headers={"X-MFA-Required": "true"},
            )
    # When MFA is mandatory but not yet enrolled, the user still gets a session:
    # they need one to reach the enrolment endpoint. `current_user` blocks every
    # PHI route until enrolment completes.

    user.failed_login_count = 0
    user.locked_until = None
    user.last_login_at = now
    clinic = db.get(Clinic, user.clinic_id)
    if clinic is None or not clinic.is_active:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="This clinic is inactive.")

    audit.record(
        db, action="auth.login", clinic_id=user.clinic_id, actor_id=user.id,
        actor_email=user.email, request=request,
    )
    db.commit()

    _set_session_cookie(response, issue_session(user.id, user.clinic_id))
    return SessionOut(user=_user_out(user), clinic=ClinicOut.model_validate(clinic))


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    request: Request,
    db: Session = Depends(get_db),
    principal: Principal = Depends(current_user),
) -> Response:
    audit.record(
        db, action="auth.logout", clinic_id=principal.clinic_id, actor_id=principal.id,
        actor_email=principal.email, request=request,
    )
    db.commit()
    # Suppress the middleware's idle-refresh, which would otherwise re-issue the
    # cookie we are about to clear.
    request.state.refreshed_session = None

    # The cookie must be cleared on the response that is actually returned --
    # clearing it on the injected `response` would be silently dropped here.
    out = Response(status_code=status.HTTP_204_NO_CONTENT)
    out.delete_cookie(SESSION_COOKIE, path="/")
    return out


@router.get("/me", response_model=SessionOut)
def me(principal: Principal = Depends(current_user), db: Session = Depends(get_db)) -> SessionOut:
    clinic = db.get(Clinic, principal.clinic_id)
    return SessionOut(
        user=_user_out(principal.user),  # type: ignore[arg-type]
        clinic=ClinicOut.model_validate(clinic),
    )


@router.patch("/me", response_model=SessionOut)
def update_profile(
    payload: UpdateProfileRequest,
    request: Request,
    principal: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> SessionOut:
    """Update your own name and license details.

    A clinician or admin cannot authorize appeals until a license number is on
    file, so this is how a freshly registered practice unblocks itself.
    """
    user = principal.user
    assert user is not None  # current_user guarantees this

    changed: list[str] = []
    if payload.full_name is not None:
        user.full_name = payload.full_name
        changed.append("full_name")
    if payload.license_number is not None:
        user.license_number = payload.license_number.strip() or None
        changed.append("license_number")
    if payload.license_state is not None:
        user.license_state = payload.license_state.strip().upper() or None
        changed.append("license_state")

    audit.record(
        db, action="user.update_profile", clinic_id=principal.clinic_id, actor_id=user.id,
        actor_email=user.email, resource_type="user", resource_id=user.id,
        request=request, detail={"fields": changed},
    )
    db.commit()
    db.refresh(user)

    clinic = db.get(Clinic, user.clinic_id)
    return SessionOut(user=_user_out(user), clinic=ClinicOut.model_validate(clinic))


# --------------------------------------------------------------------------
# User management (admin only)
# --------------------------------------------------------------------------
@router.get("/users", response_model=list[UserOut])
def list_users(
    principal: Principal = Depends(require_admin), db: Session = Depends(get_db)
) -> list[UserOut]:
    users = db.execute(
        select(User).where(User.clinic_id == principal.clinic_id).order_by(User.created_at)
    ).scalars().all()
    return [_user_out(u) for u in users]


@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def create_user(
    payload: CreateUserRequest,
    request: Request,
    principal: Principal = Depends(require_admin),
    db: Session = Depends(get_db),
) -> UserOut:
    problems = password_problems(payload.password)
    if problems:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=" ".join(problems))
    if payload.role == Role.clinician and not payload.license_number:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="A clinician account requires a license number in order to authorize appeals.",
        )
    if db.execute(select(User).where(User.email == payload.email.lower())).scalars().first():
        raise HTTPException(status.HTTP_409_CONFLICT, detail="That email is already registered.")

    user = User(
        clinic_id=principal.clinic_id,
        email=payload.email.lower(),
        full_name=payload.full_name,
        password_hash=hash_password(payload.password),
        role=payload.role,
        license_number=payload.license_number,
        license_state=payload.license_state,
    )
    db.add(user)
    db.flush()
    audit.record(
        db, action="user.create", clinic_id=principal.clinic_id, actor_id=principal.id,
        actor_email=principal.email, resource_type="user", resource_id=user.id,
        request=request, detail={"role": payload.role.value},
    )
    db.commit()
    return _user_out(user)


@router.post("/users/{user_id}/deactivate", response_model=UserOut)
def deactivate_user(
    user_id: str,
    request: Request,
    principal: Principal = Depends(require_admin),
    db: Session = Depends(get_db),
) -> UserOut:
    if user_id == principal.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="You cannot deactivate yourself.")
    user = db.get(User, user_id)
    if user is None or user.clinic_id != principal.clinic_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="User not found.")
    user.is_active = False
    audit.record(
        db, action="user.deactivate", clinic_id=principal.clinic_id, actor_id=principal.id,
        actor_email=principal.email, resource_type="user", resource_id=user.id, request=request,
    )
    db.commit()
    return _user_out(user)


# --------------------------------------------------------------------------
# API keys (admin only)
# --------------------------------------------------------------------------
@router.get("/api-keys", response_model=list[ApiKeyOut])
def list_api_keys(
    principal: Principal = Depends(require_admin), db: Session = Depends(get_db)
) -> list[ApiKey]:
    return db.execute(
        select(ApiKey)
        .where(ApiKey.clinic_id == principal.clinic_id)
        .order_by(ApiKey.created_at.desc())
    ).scalars().all()


@router.post("/api-keys", response_model=ApiKeyCreatedOut, status_code=status.HTTP_201_CREATED)
def create_api_key(
    payload: ApiKeyCreateRequest,
    request: Request,
    principal: Principal = Depends(require_admin),
    db: Session = Depends(get_db),
) -> ApiKeyCreatedOut:
    full_key, prefix, key_hash = generate_api_key()
    record = ApiKey(
        clinic_id=principal.clinic_id,
        name=payload.name,
        prefix=prefix,
        key_hash=key_hash,
        created_by=principal.id,
    )
    db.add(record)
    db.flush()
    audit.record(
        db, action="apikey.create", clinic_id=principal.clinic_id, actor_id=principal.id,
        actor_email=principal.email, resource_type="api_key", resource_id=record.id,
        request=request, detail={"prefix": prefix},
    )
    db.commit()
    return ApiKeyCreatedOut(
        id=record.id, name=record.name, prefix=record.prefix,
        created_at=record.created_at, revoked_at=None, last_used_at=None, key=full_key,
    )


@router.post("/api-keys/{key_id}/revoke", response_model=ApiKeyOut)
def revoke_api_key(
    key_id: str,
    request: Request,
    principal: Principal = Depends(require_admin),
    db: Session = Depends(get_db),
) -> ApiKey:
    record = db.get(ApiKey, key_id)
    if record is None or record.clinic_id != principal.clinic_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="API key not found.")
    record.revoked_at = datetime.now(timezone.utc)
    audit.record(
        db, action="apikey.revoke", clinic_id=principal.clinic_id, actor_id=principal.id,
        actor_email=principal.email, resource_type="api_key", resource_id=record.id,
        request=request,
    )
    db.commit()
    return record


# --------------------------------------------------------------------------
# Multi-factor authentication
# --------------------------------------------------------------------------
def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return request.client.host if request.client else "unknown"


def _verify_second_factor(db: Session, user: User, code: str) -> bool:
    """A TOTP code, or a single-use backup code."""
    if mfa_service.verify_code(user.totp_secret, code):
        return True
    remaining = mfa_service.consume_backup_code(code, user.backup_code_hashes)
    if remaining is None:
        return False
    # Backup codes are single use: burn it.
    user.backup_code_hashes = remaining
    return True


@router.post("/mfa/enroll", response_model=MfaEnrollOut)
def mfa_enroll(
    request: Request,
    principal: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> MfaEnrollOut:
    """Issue a TOTP secret. Not active until confirmed with a live code."""
    user = principal.user
    assert user is not None
    if user.mfa_enabled:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="MFA is already enabled. Disable it first to re-enrol.",
        )

    secret = mfa_service.new_secret()
    user.totp_secret = secret
    audit.record(
        db, action="mfa.enroll_started", clinic_id=principal.clinic_id, actor_id=user.id,
        actor_email=user.email, request=request,
    )
    db.commit()
    return MfaEnrollOut(
        secret=secret,
        provisioning_uri=mfa_service.provisioning_uri(secret, user.email),
    )


@router.post("/mfa/confirm", response_model=MfaConfirmOut)
def mfa_confirm(
    payload: MfaConfirmRequest,
    request: Request,
    principal: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> MfaConfirmOut:
    """Activate MFA once the user proves their app is generating valid codes."""
    user = principal.user
    assert user is not None
    if not user.totp_secret:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Start enrolment first.")
    if not mfa_service.verify_code(user.totp_secret, payload.code):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="That code is not valid. Check your device clock and try again.",
        )

    codes, hashes = mfa_service.generate_backup_codes()
    user.mfa_enabled = True
    user.mfa_confirmed_at = datetime.now(timezone.utc)
    user.backup_code_hashes = hashes

    audit.record(
        db, action="mfa.enabled", clinic_id=principal.clinic_id, actor_id=user.id,
        actor_email=user.email, request=request,
        detail={"backup_codes_issued": len(codes)},
    )
    db.commit()
    return MfaConfirmOut(backup_codes=codes)


@router.post("/mfa/disable", response_model=UserOut)
def mfa_disable(
    payload: MfaDisableRequest,
    request: Request,
    principal: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> UserOut:
    """Turn MFA off. Requires the password AND a current code.

    Both are required deliberately: a hijacked live session should not be able
    to strip the second factor off the account.
    """
    user = principal.user
    assert user is not None
    if not user.mfa_enabled:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="MFA is not enabled.")
    if not verify_password(payload.password, user.password_hash):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Password is incorrect.")
    if not _verify_second_factor(db, user, payload.code):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="That code is not valid.")
    if get_settings().mfa_required:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="This deployment requires MFA; it cannot be disabled.",
        )

    user.mfa_enabled = False
    user.totp_secret = None
    user.backup_code_hashes = None
    user.mfa_confirmed_at = None
    audit.record(
        db, action="mfa.disabled", clinic_id=principal.clinic_id, actor_id=user.id,
        actor_email=user.email, request=request,
    )
    db.commit()
    return _user_out(user)


# --------------------------------------------------------------------------
# Invite codes
# --------------------------------------------------------------------------
def _resolve_invite(db: Session, code: str | None, email: str) -> InviteCode:
    """Validate a registration invite, or refuse the registration."""
    if not code:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="Registration is by invitation only. Enter your invite code.",
        )
    invite = db.execute(
        select(InviteCode).where(InviteCode.code_hash == hash_api_key(code.strip()))
    ).scalars().first()
    if invite is None or not invite.is_usable:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, detail="That invite code is not valid."
        )
    if invite.email and invite.email.lower() != email:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="That invite code was issued for a different email address.",
        )
    return invite


@router.get("/invites", response_model=list[InviteCodeOut])
def list_invites(
    principal: Principal = Depends(require_admin), db: Session = Depends(get_db)
) -> list[InviteCode]:
    return db.execute(
        select(InviteCode).order_by(InviteCode.created_at.desc()).limit(200)
    ).scalars().all()


@router.post(
    "/invites", response_model=InviteCodeCreatedOut, status_code=status.HTTP_201_CREATED
)
def create_invite(
    payload: InviteCodeCreateRequest,
    request: Request,
    principal: Principal = Depends(require_admin),
    db: Session = Depends(get_db),
) -> InviteCodeCreatedOut:
    """Mint a registration invite. The code is shown exactly once."""
    import secrets as _secrets

    code = f"inv_{_secrets.token_urlsafe(18)}"
    invite = InviteCode(
        code_hash=hash_api_key(code),
        label=payload.label,
        email=payload.email.lower() if payload.email else None,
        max_uses=payload.max_uses,
        expires_at=(
            datetime.now(timezone.utc) + timedelta(days=payload.expires_in_days)
            if payload.expires_in_days
            else None
        ),
    )
    db.add(invite)
    db.flush()
    audit.record(
        db, action="invite.create", clinic_id=principal.clinic_id, actor_id=principal.id,
        actor_email=principal.email, resource_type="invite_code", resource_id=invite.id,
        request=request, detail={"max_uses": payload.max_uses},
    )
    db.commit()
    return InviteCodeCreatedOut(
        id=invite.id, label=invite.label, email=invite.email, max_uses=invite.max_uses,
        use_count=invite.use_count, expires_at=invite.expires_at, revoked_at=None,
        created_at=invite.created_at, code=code,
    )


@router.post("/invites/{invite_id}/revoke", response_model=InviteCodeOut)
def revoke_invite(
    invite_id: str,
    request: Request,
    principal: Principal = Depends(require_admin),
    db: Session = Depends(get_db),
) -> InviteCode:
    invite = db.get(InviteCode, invite_id)
    if invite is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Invite not found.")
    invite.revoked_at = datetime.now(timezone.utc)
    audit.record(
        db, action="invite.revoke", clinic_id=principal.clinic_id, actor_id=principal.id,
        actor_email=principal.email, resource_type="invite_code", resource_id=invite.id,
        request=request,
    )
    db.commit()
    return invite
