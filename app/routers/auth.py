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
from app.models import ApiKey, Clinic, Role, User
from app.schemas import (
    ApiKeyCreatedOut,
    ApiKeyCreateRequest,
    ApiKeyOut,
    ClinicOut,
    CreateUserRequest,
    LoginRequest,
    RegisterClinicRequest,
    SessionOut,
    UpdateProfileRequest,
    UserOut,
)
from app.security import (
    SESSION_COOKIE,
    generate_api_key,
    hash_password,
    issue_session,
    password_problems,
    verify_password,
)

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
        monthly_appeal_quota=get_settings().default_monthly_appeal_quota,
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
