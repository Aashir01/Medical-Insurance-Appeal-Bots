"""Denial upload, pipeline orchestration, review, authorization, submission."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
    status,
)
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import audit
from app.agents import ocr
from app.config import get_settings
from app.db import get_db
from app.deps import Principal, current_principal, current_user, require_authorizer
from app.models import Appeal, AppealStatus, Clinic, Document, User
from app.schemas import (
    AppealDetail,
    AppealSummary,
    AuthorizeRequest,
    DashboardStats,
    DocumentOut,
    RegenerateRequest,
    RejectRequest,
    SubmitRequest,
)
from app.services import delivery
from app.services.pipeline import process_appeal

router = APIRouter(prefix="/api/appeals", tags=["appeals"])

ATTESTATION = (
    "I am a licensed clinician or authorized administrator of this practice. I have "
    "reviewed this appeal letter in full, I confirm the clinical and factual statements "
    "it contains are accurate to the best of my knowledge, and I authorize it for "
    "submission to the payer."
)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _get_appeal(db: Session, appeal_id: str, clinic_id: str) -> Appeal:
    """Fetch an appeal scoped to the caller's clinic.

    A wrong-tenant id returns 404, not 403: the caller must not be able to
    probe for the existence of another practice's records.
    """
    appeal = db.get(Appeal, appeal_id)
    if appeal is None or appeal.clinic_id != clinic_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Appeal not found.")
    return appeal


def _initials(extraction: dict | None) -> str | None:
    """Reduce a patient name to initials for list views (minimum necessary)."""
    if not extraction:
        return None
    name = extraction.get("patient_name")
    if not name:
        return None
    parts = [p for p in str(name).replace(",", " ").split() if p]
    return "".join(p[0].upper() for p in parts[:3]) or None


def _summary(appeal: Appeal) -> AppealSummary:
    return AppealSummary(
        id=appeal.id,
        status=appeal.status,
        payer_name=appeal.payer_name,
        denial_code=appeal.denial_code,
        billed_amount=appeal.billed_amount,
        appeal_deadline=appeal.appeal_deadline,
        patient_label=_initials(appeal.extraction),
        created_at=appeal.created_at,
        updated_at=appeal.updated_at,
        authorized_at=appeal.authorized_at,
        submitted_at=appeal.submitted_at,
    )


def _detail(db: Session, appeal: Appeal) -> AppealDetail:
    document = db.get(Document, appeal.document_id)
    authorizer = db.get(User, appeal.authorized_by) if appeal.authorized_by else None
    return AppealDetail(
        **_summary(appeal).model_dump(),
        document=(
            DocumentOut(
                id=document.id,
                filename=document.filename,
                content_type=document.content_type,
                size_bytes=document.size_bytes,
                extraction_method=document.extraction_method,
                extraction_error=document.extraction_error,
                created_at=document.created_at,
                text_preview=(document.extracted_text or "")[:4000] or None,
            )
            if document
            else None
        ),
        extraction=appeal.extraction,
        audit_findings=appeal.audit_findings,
        citations=appeal.citations,
        draft_letter=appeal.draft_letter,
        draft_model=appeal.draft_model,
        draft_token_usage=appeal.draft_token_usage,
        pipeline_error=appeal.pipeline_error,
        authorized_letter=appeal.authorized_letter,
        authorized_by_name=authorizer.full_name if authorizer else None,
        rejected_reason=appeal.rejected_reason,
        submission_channel=appeal.submission_channel,
        submission_reference=appeal.submission_reference,
    )


def _month_start() -> datetime:
    now = datetime.now(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _enforce_quota(db: Session, clinic: Clinic) -> None:
    used = db.execute(
        select(func.count())
        .select_from(Appeal)
        .where(Appeal.clinic_id == clinic.id, Appeal.created_at >= _month_start())
    ).scalar_one()
    if used >= clinic.monthly_appeal_quota:
        raise HTTPException(
            status.HTTP_402_PAYMENT_REQUIRED,
            detail=(
                f"Monthly appeal quota reached ({clinic.monthly_appeal_quota}). "
                "Upgrade the plan or wait for the next billing cycle."
            ),
        )


# --------------------------------------------------------------------------
# Upload
# --------------------------------------------------------------------------
@router.post("", response_model=AppealDetail, status_code=status.HTTP_201_CREATED)
async def upload_denial(
    request: Request,
    background: BackgroundTasks,
    file: UploadFile = File(..., description="Denial letter: PDF, image, or text."),
    clinical_summary: str | None = Form(
        default=None, description="Optional clinical context for the drafter."
    ),
    principal: Principal = Depends(current_principal),
    db: Session = Depends(get_db),
) -> AppealDetail:
    """Upload a denial and kick off the agent pipeline.

    Accepts either an interactive session or an API key, so an EHR or fax
    bridge can post denials automatically.
    """
    settings = get_settings()
    clinic = db.get(Clinic, principal.clinic_id)
    if clinic is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Clinic not found.")
    _enforce_quota(db, clinic)

    data = await file.read()
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="The uploaded file is empty.")
    if len(data) > settings.max_upload_bytes:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File exceeds the {settings.max_upload_bytes // (1024 * 1024)} MB limit.",
        )

    content_type = (file.content_type or "application/octet-stream").split(";")[0].strip()
    if content_type not in ocr.SUPPORTED_TYPES:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Unsupported file type '{content_type}'. "
            f"Supported: {', '.join(sorted(ocr.SUPPORTED_TYPES))}.",
        )

    document = Document(
        clinic_id=principal.clinic_id,
        uploaded_by=principal.id,
        filename=(file.filename or "denial")[:255],
        content_type=content_type,
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        purge_after=datetime.now(timezone.utc)
        + timedelta(days=settings.document_retention_days),
    )

    # Extraction runs inline so the caller learns immediately if the scan is
    # unreadable -- that is a re-upload, not a background failure.
    try:
        extracted = ocr.extract_text(data, content_type, document.filename)
        document.extracted_text = extracted.text
        document.extraction_method = extracted.method
        document.extraction_error = extracted.warning
    except ocr.ExtractionError as exc:
        document.extraction_error = str(exc)

    db.add(document)
    db.flush()

    appeal = Appeal(
        clinic_id=principal.clinic_id,
        document_id=document.id,
        created_by=principal.id,
        status=AppealStatus.uploaded if document.extracted_text else AppealStatus.failed,
        pipeline_error=None if document.extracted_text else document.extraction_error,
    )
    db.add(appeal)
    db.flush()

    audit.record(
        db,
        action="appeal.upload",
        clinic_id=principal.clinic_id,
        actor_id=principal.id,
        actor_email=principal.email,
        resource_type="appeal",
        resource_id=appeal.id,
        request=request,
        detail={
            "filename": document.filename,
            "content_type": content_type,
            "size_bytes": len(data),
            "sha256": document.sha256,
            "extraction_method": document.extraction_method,
            "via_api_key": principal.user is None,
        },
    )
    db.commit()

    if document.extracted_text:
        background.add_task(process_appeal, appeal.id, clinical_summary)

    db.refresh(appeal)
    return _detail(db, appeal)


# --------------------------------------------------------------------------
# Read
# --------------------------------------------------------------------------
@router.get("", response_model=list[AppealSummary])
def list_appeals(
    status_filter: AppealStatus | None = None,
    limit: int = 100,
    offset: int = 0,
    principal: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> list[AppealSummary]:
    stmt = select(Appeal).where(Appeal.clinic_id == principal.clinic_id)
    if status_filter:
        stmt = stmt.where(Appeal.status == status_filter)
    stmt = stmt.order_by(Appeal.created_at.desc()).limit(min(limit, 500)).offset(offset)
    return [_summary(a) for a in db.execute(stmt).scalars().all()]


@router.get("/stats", response_model=DashboardStats)
def stats(
    principal: Principal = Depends(current_user), db: Session = Depends(get_db)
) -> DashboardStats:
    clinic = db.get(Clinic, principal.clinic_id)
    rows = db.execute(
        select(Appeal.status, func.count())
        .where(Appeal.clinic_id == principal.clinic_id)
        .group_by(Appeal.status)
    ).all()
    by_status = {row[0].value: row[1] for row in rows}

    month_start = _month_start()
    this_month = db.execute(
        select(func.count())
        .select_from(Appeal)
        .where(Appeal.clinic_id == principal.clinic_id, Appeal.created_at >= month_start)
    ).scalar_one()
    authorized_month = db.execute(
        select(func.count())
        .select_from(Appeal)
        .where(
            Appeal.clinic_id == principal.clinic_id,
            Appeal.authorized_at.is_not(None),
            Appeal.authorized_at >= month_start,
        )
    ).scalar_one()
    open_value = db.execute(
        select(func.coalesce(func.sum(Appeal.billed_amount), 0.0)).where(
            Appeal.clinic_id == principal.clinic_id,
            Appeal.status.in_(
                [
                    AppealStatus.uploaded,
                    AppealStatus.processing,
                    AppealStatus.needs_review,
                    AppealStatus.authorized,
                    AppealStatus.submitted,
                ]
            ),
        )
    ).scalar_one()

    quota = clinic.monthly_appeal_quota if clinic else 0
    return DashboardStats(
        total_appeals=sum(by_status.values()),
        by_status=by_status,
        awaiting_review=by_status.get(AppealStatus.needs_review.value, 0),
        authorized_this_month=authorized_month,
        appeals_this_month=this_month,
        monthly_quota=quota,
        quota_remaining=max(quota - this_month, 0),
        potential_recovery=float(open_value or 0.0),
    )


@router.get("/{appeal_id}", response_model=AppealDetail)
def get_appeal(
    appeal_id: str,
    request: Request,
    principal: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> AppealDetail:
    appeal = _get_appeal(db, appeal_id, principal.clinic_id)
    # Opening an appeal is a PHI read and is logged as one.
    audit.record(
        db, action="appeal.view", clinic_id=principal.clinic_id, actor_id=principal.id,
        actor_email=principal.email, resource_type="appeal", resource_id=appeal.id,
        request=request,
    )
    db.commit()
    return _detail(db, appeal)


# --------------------------------------------------------------------------
# Pipeline control
# --------------------------------------------------------------------------
@router.post("/{appeal_id}/regenerate", response_model=AppealDetail)
def regenerate(
    appeal_id: str,
    payload: RegenerateRequest,
    request: Request,
    background: BackgroundTasks,
    principal: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> AppealDetail:
    """Re-run the pipeline, optionally with clinical context added by staff."""
    appeal = _get_appeal(db, appeal_id, principal.clinic_id)
    if appeal.status in (AppealStatus.authorized, AppealStatus.submitted):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=(
                "This appeal has already been authorized. Redrafting would replace text a "
                "clinician signed off on -- reject it first if it needs to change."
            ),
        )

    appeal.status = AppealStatus.processing
    appeal.pipeline_error = None
    audit.record(
        db, action="appeal.regenerate", clinic_id=principal.clinic_id, actor_id=principal.id,
        actor_email=principal.email, resource_type="appeal", resource_id=appeal.id,
        request=request, detail={"with_clinical_summary": bool(payload.clinical_summary)},
    )
    db.commit()

    background.add_task(process_appeal, appeal.id, payload.clinical_summary)
    db.refresh(appeal)
    return _detail(db, appeal)


# --------------------------------------------------------------------------
# Human-in-the-loop
# --------------------------------------------------------------------------
@router.post("/{appeal_id}/authorize", response_model=AppealDetail)
def authorize(
    appeal_id: str,
    payload: AuthorizeRequest,
    request: Request,
    principal: Principal = Depends(require_authorizer),
    db: Session = Depends(get_db),
) -> AppealDetail:
    """Authorize an appeal for submission.

    This is the liability boundary of the product. Reaching it requires:
      * a licensed clinician or admin (enforced by `require_authorizer`),
      * an appeal in `needs_review`,
      * an explicit attestation,
      * the reviewer's own final letter text, which is frozen here.

    The AI never advances an appeal past this point on its own.
    """
    appeal = _get_appeal(db, appeal_id, principal.clinic_id)

    if not payload.attestation:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="You must attest that you have reviewed the letter before authorizing it.",
        )
    if appeal.status != AppealStatus.needs_review:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"Only an appeal awaiting review can be authorized (current status: {appeal.status.value}).",
        )
    if not appeal.draft_letter:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="This appeal has no draft letter to authorize.",
        )

    now = datetime.now(timezone.utc)
    appeal.status = AppealStatus.authorized
    appeal.authorized_by = principal.id
    appeal.authorized_at = now
    appeal.authorized_license = principal.user.license_number if principal.user else None
    appeal.authorized_letter = payload.letter
    appeal.attestation_text = ATTESTATION
    appeal.updated_at = now

    audit.record(
        db,
        action="appeal.authorize",
        clinic_id=principal.clinic_id,
        actor_id=principal.id,
        actor_email=principal.email,
        resource_type="appeal",
        resource_id=appeal.id,
        request=request,
        detail={
            "license_number": appeal.authorized_license,
            "letter_sha256": hashlib.sha256(payload.letter.encode("utf-8")).hexdigest(),
            "edited_from_draft": payload.letter.strip() != (appeal.draft_letter or "").strip(),
            "attestation": ATTESTATION,
        },
    )
    db.commit()
    return _detail(db, appeal)


@router.post("/{appeal_id}/reject", response_model=AppealDetail)
def reject(
    appeal_id: str,
    payload: RejectRequest,
    request: Request,
    principal: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> AppealDetail:
    """Reject a draft. Also the way to unlock an authorized appeal for redrafting."""
    appeal = _get_appeal(db, appeal_id, principal.clinic_id)
    if appeal.status == AppealStatus.submitted:
        raise HTTPException(
            status.HTTP_409_CONFLICT, detail="This appeal has already been submitted."
        )

    appeal.status = AppealStatus.rejected
    appeal.rejected_reason = payload.reason
    # Clear the authorization: nothing may be submitted on a stale approval.
    appeal.authorized_by = None
    appeal.authorized_at = None
    appeal.authorized_letter = None
    appeal.authorized_license = None
    appeal.updated_at = datetime.now(timezone.utc)

    audit.record(
        db, action="appeal.reject", clinic_id=principal.clinic_id, actor_id=principal.id,
        actor_email=principal.email, resource_type="appeal", resource_id=appeal.id,
        request=request, detail={"reason": payload.reason[:300]},
    )
    db.commit()
    return _detail(db, appeal)


@router.post("/{appeal_id}/submit", response_model=AppealDetail)
def submit(
    appeal_id: str,
    payload: SubmitRequest,
    request: Request,
    principal: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> AppealDetail:
    """Mark an authorized appeal as submitted to the payer."""
    appeal = _get_appeal(db, appeal_id, principal.clinic_id)
    try:
        package = delivery.build_package(appeal, payload.channel)
    except delivery.NotAuthorizedError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    appeal.status = AppealStatus.submitted
    appeal.submitted_at = datetime.now(timezone.utc)
    appeal.submission_channel = package.channel
    appeal.submission_reference = package.reference
    appeal.updated_at = appeal.submitted_at

    audit.record(
        db, action="appeal.submit", clinic_id=principal.clinic_id, actor_id=principal.id,
        actor_email=principal.email, resource_type="appeal", resource_id=appeal.id,
        request=request,
        detail={"channel": package.channel, "reference": package.reference},
    )
    db.commit()
    return _detail(db, appeal)


@router.get("/{appeal_id}/letter.txt")
def download_letter(
    appeal_id: str,
    request: Request,
    principal: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Download the authorized letter for filing.

    Only the authorized text is downloadable. An unreviewed draft is visible in
    the review UI but is never packaged as a filing-ready artefact.
    """
    appeal = _get_appeal(db, appeal_id, principal.clinic_id)
    try:
        delivery.assert_submittable(appeal)
    except delivery.NotAuthorizedError as exc:
        if appeal.status != AppealStatus.submitted:
            raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    audit.record(
        db, action="appeal.download", clinic_id=principal.clinic_id, actor_id=principal.id,
        actor_email=principal.email, resource_type="appeal", resource_id=appeal.id,
        request=request,
    )
    db.commit()

    return Response(
        content=appeal.authorized_letter or "",
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="appeal-{appeal.id[:8]}.txt"',
            "Cache-Control": "no-store",
        },
    )
