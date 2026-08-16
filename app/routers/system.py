"""Health checks and the compliance-facing audit trail view."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import engine, get_db, schema_is_current
from app.deps import Principal, require_admin
from app.models import AuditLog

router = APIRouter(tags=["system"])


class HealthOut(BaseModel):
    status: str
    environment: str
    database: str
    llm_provider: str
    llm_model: str | None = None
    phi_encryption: str
    schema_revision: str
    schema_current: bool


@router.get("/healthz", response_model=HealthOut)
def healthz(db: Session = Depends(get_db)) -> HealthOut:
    settings = get_settings()
    try:
        db.execute(text("SELECT 1"))
        database = "ok"
    except Exception:  # noqa: BLE001 - health check reports, never raises
        database = "unavailable"

    # Schema state is reported, but deliberately does NOT drive `status`: during
    # a rolling deploy the new code runs briefly against the old schema, and a
    # liveness probe that fails then would kill the pod mid-migration. Watch
    # `schema_current` on a dashboard instead of paging on it.
    current, revision = schema_is_current(db)
    return HealthOut(
        status="ok" if database == "ok" else "degraded",
        environment=settings.environment,
        database=database,
        llm_provider=settings.llm_provider,
        llm_model=settings.anthropic_model if settings.llm_provider == "anthropic" else None,
        phi_encryption="enabled" if settings.phi_encryption_key else "disabled",
        schema_revision=revision,
        schema_current=current,
    )


@router.get("/readyz")
def readyz() -> dict[str, str]:
    """Liveness probe that does not touch the database."""
    return {"status": "ready", "engine": engine.dialect.name}


class AuditEntryOut(BaseModel):
    id: str
    action: str
    actor_email: str | None = None
    resource_type: str | None = None
    resource_id: str | None = None
    ip_address: str | None = None
    detail: dict | None = None
    created_at: datetime


@router.get("/api/audit", response_model=list[AuditEntryOut], tags=["audit"])
def list_audit(
    limit: int = 200,
    offset: int = 0,
    action: str | None = None,
    resource_id: str | None = None,
    principal: Principal = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[AuditLog]:
    """Read the clinic's audit trail. Admin only; scoped to this clinic.

    The log is append-only -- there is deliberately no endpoint to edit or
    delete entries.
    """
    stmt = select(AuditLog).where(AuditLog.clinic_id == principal.clinic_id)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if resource_id:
        stmt = stmt.where(AuditLog.resource_id == resource_id)
    stmt = stmt.order_by(AuditLog.created_at.desc()).limit(min(limit, 1000)).offset(offset)
    return db.execute(stmt).scalars().all()
