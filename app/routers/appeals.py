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
from app.models import (
    OPEN_STATUSES,
    RESOLVED_STATUSES,
    Appeal,
    AppealStatus,
    Clinic,
    DeadlineSource,
    Document,
    PeerToPeer,
    RemittanceFile,
    User,
)
from app.schemas import (
    AppealDetail,
    AppealSummary,
    AuthorizeRequest,
    BatchUploadResult,
    DashboardStats,
    DocumentOut,
    OutcomeStats,
    PeerToPeerCreateRequest,
    PeerToPeerOut,
    PeerToPeerUpdateRequest,
    PlaybookEntryOut,
    RecordOutcomeRequest,
    RegenerateRequest,
    RejectRequest,
    RemittanceOut,
    SubmitRequest,
)
from app.services import billing, deadlines, delivery, edi835, fax, letters, ratelimit
from app.services import playbook as playbook_service
from app.services.jobs import enqueue
from app.services.pipeline import JOB_KIND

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
        appeal_deadline_at=appeal.appeal_deadline_at,
        deadline_source=appeal.deadline_source,
        days_to_deadline=deadlines.days_remaining(appeal.appeal_deadline_at),
        deadline_risk=deadlines.risk_band(appeal.appeal_deadline_at),
        recovered_amount=appeal.recovered_amount,
        outcome_recorded_at=appeal.outcome_recorded_at,
        is_duplicate=appeal.duplicate_of_id is not None,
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
        deadline_basis=deadlines.resolve(appeal.extraction).basis if appeal.extraction else None,
        payer_response_due_at=appeal.payer_response_due_at,
        outcome_notes=appeal.outcome_notes,
        payer_decision_date=appeal.payer_decision_date,
        duplicate_of_id=appeal.duplicate_of_id,
        peer_to_peer=[
            {
                "id": p2p.id,
                "requested_at": p2p.requested_at.isoformat() if p2p.requested_at else None,
                "scheduled_at": p2p.scheduled_at.isoformat() if p2p.scheduled_at else None,
                "completed_at": p2p.completed_at.isoformat() if p2p.completed_at else None,
                "payer_reviewer": p2p.payer_reviewer,
                "reference": p2p.reference,
                "outcome": p2p.outcome,
            }
            for p2p in db.execute(
                select(PeerToPeer)
                .where(PeerToPeer.appeal_id == appeal.id)
                .order_by(PeerToPeer.requested_at.desc())
            ).scalars().all()
        ] or None,
    )


def _month_start() -> datetime:
    now = datetime.now(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _enforce_entitlement(db: Session, clinic: Clinic) -> None:
    """Subscription check. No-op unless BILLING_ENABLED."""
    allowed, reason = billing.is_entitled(db, clinic)
    if not allowed:
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, detail=reason)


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
def _ingest_document(
    db: Session,
    *,
    principal: Principal,
    data: bytes,
    filename: str,
    content_type: str,
    request: Request,
    clinical_summary: str | None = None,
    source: str = "upload",
) -> tuple[Appeal, str | None]:
    """Store one denial and queue it. Returns (appeal, duplicate_note).

    Shared by single upload, batch upload, and 835 ingestion so all three get
    identical deduplication, retention stamping, and audit behaviour.
    """
    settings = get_settings()
    digest = hashlib.sha256(data).hexdigest()

    # Deduplicate on content. Re-uploading the same denial used to mint a second
    # appeal, burn a second quota slot, and risk two letters to the same payer.
    prior = db.execute(
        select(Appeal)
        .join(Document, Appeal.document_id == Document.id)
        .where(
            Appeal.clinic_id == principal.clinic_id,
            Document.sha256 == digest,
            Appeal.duplicate_of_id.is_(None),
        )
        .order_by(Appeal.created_at)
    ).scalars().first()

    document = Document(
        clinic_id=principal.clinic_id,
        uploaded_by=principal.id,
        filename=filename[:255],
        content_type=content_type,
        size_bytes=len(data),
        sha256=digest,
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

    duplicate_note = None
    if prior is not None:
        appeal.duplicate_of_id = prior.id
        appeal.status = AppealStatus.rejected
        duplicate_note = (
            f"This denial is identical to appeal {prior.id[:8].upper()}, uploaded "
            f"{prior.created_at:%Y-%m-%d}. It was not queued again."
        )
        appeal.pipeline_error = duplicate_note
        appeal.rejected_reason = duplicate_note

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
            "sha256": digest,
            "extraction_method": document.extraction_method,
            "via_api_key": principal.user is None,
            "source": source,
            "duplicate_of": prior.id if prior else None,
        },
    )

    if document.extracted_text and prior is None:
        # Queued rather than run in-process: a deploy mid-pipeline must not
        # strand the appeal.
        enqueue(
            db,
            JOB_KIND,
            {"appeal_id": appeal.id, "clinical_summary": clinical_summary},
            clinic_id=principal.clinic_id,
            dedupe_key=f"process:{appeal.id}",
        )

    return appeal, duplicate_note


async def _read_upload(file: UploadFile) -> tuple[bytes, str]:
    settings = get_settings()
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
    return data, content_type


def _check_upload_limits(db: Session, principal: Principal) -> Clinic:
    clinic = db.get(Clinic, principal.clinic_id)
    if clinic is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Clinic not found.")

    decision = ratelimit.check_upload(clinic.id)
    if not decision.allowed:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Upload rate limit reached. Try again shortly.",
            headers={"Retry-After": str(decision.retry_after)},
        )
    _enforce_entitlement(db, clinic)
    _enforce_quota(db, clinic)
    return clinic


@router.post("", response_model=AppealDetail, status_code=status.HTTP_201_CREATED)
async def upload_denial(
    request: Request,
    file: UploadFile = File(..., description="Denial letter: PDF, image, or text."),
    clinical_summary: str | None = Form(
        default=None, description="Optional clinical context for the drafter."
    ),
    principal: Principal = Depends(current_principal),
    db: Session = Depends(get_db),
) -> AppealDetail:
    """Upload a denial and queue the agent pipeline.

    Accepts either an interactive session or an API key, so an EHR or fax
    bridge can post denials automatically.
    """
    _check_upload_limits(db, principal)
    data, content_type = await _read_upload(file)

    appeal, _ = _ingest_document(
        db,
        principal=principal,
        data=data,
        filename=file.filename or "denial",
        content_type=content_type,
        request=request,
        clinical_summary=clinical_summary,
    )
    db.commit()
    db.refresh(appeal)
    return _detail(db, appeal)


@router.post("/batch", response_model=BatchUploadResult, status_code=status.HTTP_201_CREATED)
async def upload_batch(
    request: Request,
    files: list[UploadFile] = File(..., description="Several denial letters at once."),
    principal: Principal = Depends(current_principal),
    db: Session = Depends(get_db),
) -> BatchUploadResult:
    """Upload many denials in one request.

    Remittances arrive in batches; making staff upload one file at a time is the
    difference between a tool they use and one they abandon. Each file succeeds
    or fails independently -- one bad scan does not lose the other nineteen.
    """
    if len(files) > 50:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, detail="Upload at most 50 files per batch."
        )

    result = BatchUploadResult()
    for upload in files:
        name = upload.filename or "denial"
        try:
            _check_upload_limits(db, principal)
            data, content_type = await _read_upload(upload)
            appeal, duplicate = _ingest_document(
                db,
                principal=principal,
                data=data,
                filename=name,
                content_type=content_type,
                request=request,
                source="batch",
            )
            db.commit()
            if duplicate:
                result.duplicates.append({"filename": name, "appeal_id": appeal.id})
            else:
                result.created.append(appeal.id)
        except HTTPException as exc:
            db.rollback()
            result.failed.append({"filename": name, "error": str(exc.detail)})
        except Exception as exc:  # noqa: BLE001 - one bad file must not sink the batch
            db.rollback()
            result.failed.append({"filename": name, "error": f"{type(exc).__name__}"})
    return result


@router.post("/remittance", response_model=RemittanceOut, status_code=status.HTTP_201_CREATED)
async def upload_remittance(
    request: Request,
    file: UploadFile = File(..., description="X12 835 electronic remittance advice."),
    principal: Principal = Depends(current_principal),
    db: Session = Depends(get_db),
) -> RemittanceOut:
    """Ingest an 835 remittance and open an appeal for each denied claim.

    This is the step that turns the product from a tool staff remember to use
    into part of the revenue-cycle pipeline: denials arrive from the
    clearinghouse rather than from someone scanning paper.
    """
    clinic = _check_upload_limits(db, principal)
    data = await file.read()
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="The uploaded file is empty.")

    record = RemittanceFile(
        clinic_id=principal.clinic_id,
        uploaded_by=principal.id,
        filename=(file.filename or "remittance.835")[:255],
        sha256=hashlib.sha256(data).hexdigest(),
    )

    try:
        remittance = edi835.parse(data.decode("utf-8", errors="replace"))
    except edi835.EDIParseError as exc:
        record.parse_error = str(exc)
        db.add(record)
        db.commit()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    record.payer_name = (remittance.payer_name or "")[:160] or None
    record.check_number = (remittance.check_number or "")[:64] or None
    record.total_paid = remittance.total_paid
    record.claims_parsed = len(remittance.claims)

    denied = remittance.denied_claims
    record.denials_found = len(denied)
    db.add(record)
    db.flush()

    appeal_ids: list[str] = []
    for claim in denied:
        # Only open appeals for claims with an appealable adjustment: a
        # contractual write-off is not a denial worth a letter.
        if not claim.appealable_adjustments:
            continue
        text = edi835.to_denial_text(remittance, claim)
        appeal, duplicate = _ingest_document(
            db,
            principal=principal,
            data=text.encode("utf-8"),
            filename=f"835-{claim.claim_id or 'claim'}.txt",
            content_type="text/plain",
            request=request,
            source="edi835",
        )
        if not duplicate:
            appeal_ids.append(appeal.id)

    record.appeals_created = len(appeal_ids)
    audit.record(
        db, action="remittance.ingest", clinic_id=principal.clinic_id,
        actor_id=principal.id, actor_email=principal.email,
        resource_type="remittance", resource_id=record.id, request=request,
        detail={
            "claims": record.claims_parsed,
            "denials": record.denials_found,
            "appeals_created": record.appeals_created,
            "payer": record.payer_name,
        },
    )
    db.commit()
    db.refresh(record)

    out = RemittanceOut.model_validate(record)
    out.appeal_ids = appeal_ids
    return out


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

    recovered = db.execute(
        select(func.coalesce(func.sum(Appeal.recovered_amount), 0.0)).where(
            Appeal.clinic_id == principal.clinic_id
        )
    ).scalar_one()

    decided_rows = db.execute(
        select(Appeal.status, func.count())
        .where(
            Appeal.clinic_id == principal.clinic_id,
            Appeal.status.in_(
                [AppealStatus.won, AppealStatus.partially_paid, AppealStatus.upheld]
            ),
        )
        .group_by(Appeal.status)
    ).all()
    decided = {row[0]: int(row[1]) for row in decided_rows}
    decided_total = sum(decided.values())
    wins = decided.get(AppealStatus.won, 0) + decided.get(AppealStatus.partially_paid, 0)

    # Deadline pressure: the number a practice manager actually acts on.
    unfiled = db.execute(
        select(Appeal.appeal_deadline_at).where(
            Appeal.clinic_id == principal.clinic_id,
            Appeal.status.in_([s for s in OPEN_STATUSES if s != AppealStatus.submitted]),
            Appeal.appeal_deadline_at.is_not(None),
        )
    ).scalars().all()
    bands = [deadlines.risk_band(d) for d in unfiled]

    awaiting_outcome = db.execute(
        select(func.count())
        .select_from(Appeal)
        .where(
            Appeal.clinic_id == principal.clinic_id,
            Appeal.status == AppealStatus.submitted,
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
        total_recovered=round(float(recovered or 0.0), 2),
        win_rate=round(wins / decided_total, 3) if decided_total else 0.0,
        deadlines_expired=bands.count("expired"),
        deadlines_critical=bands.count("critical"),
        deadlines_urgent=bands.count("urgent"),
        awaiting_outcome=awaiting_outcome,
    )


@router.get("/outcomes/stats", response_model=OutcomeStats)
def outcome_stats(
    principal: Principal = Depends(current_user), db: Session = Depends(get_db)
) -> OutcomeStats:
    """Recovery performance. This is the renewal conversation, in numbers."""
    rows = db.execute(
        select(Appeal.status, func.count(), func.coalesce(func.sum(Appeal.recovered_amount), 0.0))
        .where(Appeal.clinic_id == principal.clinic_id, Appeal.status.in_(RESOLVED_STATUSES))
        .group_by(Appeal.status)
    ).all()

    counts = {row[0]: int(row[1]) for row in rows}
    recovered_total = float(sum(row[2] or 0.0 for row in rows))

    won = counts.get(AppealStatus.won, 0)
    partial = counts.get(AppealStatus.partially_paid, 0)
    upheld = counts.get(AppealStatus.upheld, 0)
    no_response = counts.get(AppealStatus.no_response, 0)
    # Withdrawn appeals are excluded from the win rate: the payer never decided.
    decided = won + partial + upheld

    durations = db.execute(
        select(Appeal.submitted_at, Appeal.payer_decision_date).where(
            Appeal.clinic_id == principal.clinic_id,
            Appeal.submitted_at.is_not(None),
            Appeal.payer_decision_date.is_not(None),
        )
    ).all()
    spans = [
        (_aware(decision) - _aware(submitted)).days
        for submitted, decision in durations
        if submitted and decision
    ]

    by_payer = db.execute(
        select(
            Appeal.payer_name,
            func.count(),
            func.coalesce(func.sum(Appeal.recovered_amount), 0.0),
        )
        .where(Appeal.clinic_id == principal.clinic_id, Appeal.status.in_(RESOLVED_STATUSES))
        .group_by(Appeal.payer_name)
        .order_by(func.coalesce(func.sum(Appeal.recovered_amount), 0.0).desc())
        .limit(10)
    ).all()

    by_category = db.execute(
        select(
            Appeal.denial_category,
            func.count(),
            func.coalesce(func.sum(Appeal.recovered_amount), 0.0),
        )
        .where(Appeal.clinic_id == principal.clinic_id, Appeal.status.in_(RESOLVED_STATUSES))
        .group_by(Appeal.denial_category)
        .order_by(func.coalesce(func.sum(Appeal.recovered_amount), 0.0).desc())
        .limit(10)
    ).all()

    return OutcomeStats(
        decided=decided,
        won=won,
        partially_paid=partial,
        upheld=upheld,
        no_response=no_response,
        win_rate=round((won + partial) / decided, 3) if decided else 0.0,
        total_recovered=round(recovered_total, 2),
        average_recovery=round(recovered_total / (won + partial), 2) if (won + partial) else 0.0,
        average_days_to_decision=round(sum(spans) / len(spans), 1) if spans else None,
        recovered_by_payer=[
            {"payer_name": r[0] or "unidentified", "appeals": int(r[1]), "recovered": round(float(r[2] or 0), 2)}
            for r in by_payer
        ],
        recovered_by_category=[
            {"category": r[0] or "other", "appeals": int(r[1]), "recovered": round(float(r[2] or 0), 2)}
            for r in by_category
        ],
    )


@router.get("/playbook", response_model=list[PlaybookEntryOut])
def payer_playbook(
    principal: Principal = Depends(current_user), db: Session = Depends(get_db)
) -> list[PlaybookEntryOut]:
    """Win rates by payer and denial type, from this clinic's own outcomes.

    The same data is injected into the drafting prompt, so this view is also how
    staff see what the drafter is being told.
    """
    return [
        PlaybookEntryOut(**entry.to_dict())
        for entry in playbook_service.build(db, principal.clinic_id)
    ]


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
    # Enqueued in the same transaction as the status change, so the two cannot
    # disagree if the process dies between them.
    enqueue(
        db,
        JOB_KIND,
        {"appeal_id": appeal.id, "clinical_summary": payload.clinical_summary},
        clinic_id=principal.clinic_id,
    )
    db.commit()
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
    clinic = db.get(Clinic, appeal.clinic_id)
    if clinic is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Clinic not found.")
    try:
        package = delivery.build_package(appeal, payload.channel)
    except delivery.NotAuthorizedError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    # Transmit BEFORE recording the submission. An appeal marked filed that was
    # never actually sent is the one failure the practice cannot detect until
    # the window has closed.
    try:
        sent = delivery.transmit(appeal, clinic, package)
    except delivery.NotAuthorizedError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except fax.FaxError as exc:
        audit.record(
            db, action="appeal.submit_failed", clinic_id=principal.clinic_id,
            actor_id=principal.id, actor_email=principal.email,
            resource_type="appeal", resource_id=appeal.id, request=request,
            detail={"channel": package.channel, "error": str(exc)},
        )
        db.commit()
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    appeal.status = AppealStatus.submitted
    appeal.submitted_at = datetime.now(timezone.utc)
    appeal.submission_channel = package.channel
    # The vendor's id is what the billing office quotes when chasing a delivery
    # failure, so it wins over our own reference when there is one.
    appeal.submission_reference = sent.remote_id if sent else package.reference
    appeal.updated_at = appeal.submitted_at
    # Start the follow-up clock. Without this a filed appeal quietly becomes a
    # forgotten one and its outcome is never recorded.
    appeal.payer_response_due_at = appeal.submitted_at + timedelta(
        days=get_settings().payer_response_days
    )

    audit.record(
        db, action="appeal.submit", clinic_id=principal.clinic_id, actor_id=principal.id,
        actor_email=principal.email, resource_type="appeal", resource_id=appeal.id,
        request=request,
        detail={
            "channel": package.channel,
            "reference": appeal.submission_reference,
            "provider": sent.provider if sent else None,
        },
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


# --------------------------------------------------------------------------
# Peer-to-peer review
# --------------------------------------------------------------------------
@router.post(
    "/{appeal_id}/peer-to-peer",
    response_model=PeerToPeerOut,
    status_code=status.HTTP_201_CREATED,
)
def request_peer_to_peer(
    appeal_id: str,
    payload: PeerToPeerCreateRequest,
    request: Request,
    principal: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> PeerToPeer:
    """Track a peer-to-peer clinical review.

    The review agent recommends this route for medical-necessity denials; here
    it becomes trackable work rather than advice nobody actions.
    """
    appeal = _get_appeal(db, appeal_id, principal.clinic_id)
    review = PeerToPeer(
        clinic_id=principal.clinic_id,
        appeal_id=appeal.id,
        requested_by=principal.id,
        scheduled_at=payload.scheduled_at,
        payer_reviewer=payload.payer_reviewer,
        reference=payload.reference,
        notes=payload.notes,
        outcome="pending",
    )
    db.add(review)
    db.flush()
    audit.record(
        db, action="appeal.peer_to_peer_requested", clinic_id=principal.clinic_id,
        actor_id=principal.id, actor_email=principal.email,
        resource_type="appeal", resource_id=appeal.id, request=request,
    )
    db.commit()
    return review


@router.patch("/{appeal_id}/peer-to-peer/{review_id}", response_model=PeerToPeerOut)
def update_peer_to_peer(
    appeal_id: str,
    review_id: str,
    payload: PeerToPeerUpdateRequest,
    request: Request,
    principal: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> PeerToPeer:
    _get_appeal(db, appeal_id, principal.clinic_id)
    review = db.get(PeerToPeer, review_id)
    if review is None or review.appeal_id != appeal_id or review.clinic_id != principal.clinic_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Peer-to-peer review not found.")

    for field in ("scheduled_at", "completed_at", "payer_reviewer", "reference", "outcome", "notes"):
        value = getattr(payload, field)
        if value is not None:
            setattr(review, field, value)

    audit.record(
        db, action="appeal.peer_to_peer_updated", clinic_id=principal.clinic_id,
        actor_id=principal.id, actor_email=principal.email,
        resource_type="appeal", resource_id=appeal_id, request=request,
        detail={"outcome": review.outcome},
    )
    db.commit()
    return review


# --------------------------------------------------------------------------
# PDF output
# --------------------------------------------------------------------------
@router.get("/{appeal_id}/letter.pdf")
def download_letter_pdf(
    appeal_id: str,
    request: Request,
    draft: bool = False,
    principal: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> Response:
    """The filing-ready letter, on practice letterhead.

    `?draft=true` renders the unapproved draft for internal review; it is
    watermarked so it cannot be mistaken for something filable.
    """
    appeal = _get_appeal(db, appeal_id, principal.clinic_id)
    clinic = db.get(Clinic, appeal.clinic_id)
    if clinic is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Clinic not found.")

    if draft:
        if not appeal.draft_letter:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="No draft letter yet.")
        pdf = letters.render_draft_pdf(appeal, clinic, appeal.draft_letter)
        filename = f"appeal-{appeal.id[:8]}-DRAFT.pdf"
    else:
        try:
            delivery.assert_submittable(appeal)
        except delivery.NotAuthorizedError as exc:
            if appeal.status != AppealStatus.submitted:
                raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        pdf = letters.render_pdf(appeal, clinic)
        filename = f"appeal-{appeal.id[:8]}.pdf"

    audit.record(
        db, action="appeal.download_pdf", clinic_id=principal.clinic_id,
        actor_id=principal.id, actor_email=principal.email,
        resource_type="appeal", resource_id=appeal.id, request=request,
        detail={"draft": draft},
    )
    db.commit()

    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# Outcomes -- the loop closes here
# --------------------------------------------------------------------------
@router.post("/{appeal_id}/outcome", response_model=AppealDetail)
def record_outcome(
    appeal_id: str,
    payload: RecordOutcomeRequest,
    request: Request,
    principal: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> AppealDetail:
    """Record what the payer decided.

    Everything downstream depends on this one call: contingency invoicing, the
    ROI figure shown at renewal, and the payer playbook that tunes future
    drafts. An appeal without an outcome is a letter, not a recovery.
    """
    appeal = _get_appeal(db, appeal_id, principal.clinic_id)

    if payload.status not in RESOLVED_STATUSES:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail=(
                "Outcome must be one of: "
                + ", ".join(sorted(s.value for s in RESOLVED_STATUSES))
            ),
        )
    if appeal.status != AppealStatus.submitted and appeal.status not in RESOLVED_STATUSES:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=(
                "Only a submitted appeal can have an outcome recorded "
                f"(current status: {appeal.status.value})."
            ),
        )

    recovered = payload.recovered_amount
    if payload.status is AppealStatus.won and recovered is None:
        # A "win" with no number is useless for billing and for ROI.
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Recording a win requires the recovered amount.",
        )
    if payload.status in (AppealStatus.upheld, AppealStatus.no_response, AppealStatus.withdrawn):
        recovered = 0.0
    if payload.status is AppealStatus.partially_paid and not recovered:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Recording a partial payment requires the amount actually paid.",
        )

    now = datetime.now(timezone.utc)
    appeal.status = payload.status
    appeal.recovered_amount = recovered
    appeal.payer_decision_date = payload.payer_decision_date or now
    appeal.outcome_notes = payload.notes
    appeal.outcome_recorded_at = now
    appeal.outcome_recorded_by = principal.id
    appeal.payer_response_due_at = None  # stop chasing it
    appeal.updated_at = now

    audit.record(
        db, action="appeal.outcome", clinic_id=principal.clinic_id, actor_id=principal.id,
        actor_email=principal.email, resource_type="appeal", resource_id=appeal.id,
        request=request,
        detail={
            "outcome": payload.status.value,
            "recovered_amount": recovered,
            "billed_amount": appeal.billed_amount,
            "days_to_decision": (
                (_aware(appeal.payer_decision_date) - _aware(appeal.submitted_at)).days
                if appeal.submitted_at and appeal.payer_decision_date
                else None
            ),
        },
    )
    db.commit()
    return _detail(db, appeal)
