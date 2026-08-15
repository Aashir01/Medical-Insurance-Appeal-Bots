"""Runs the agent graph against a stored document and persists the result."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.agents.graph import run_pipeline
from app.agents.llm import get_provider
from app.db import SessionLocal
from app.models import Appeal, AppealStatus, Clinic, Document

logger = logging.getLogger(__name__)


def clinic_block(clinic: Clinic) -> str:
    lines = [clinic.name]
    if clinic.address:
        lines.append(clinic.address)
    if clinic.phone:
        lines.append(f"Phone: {clinic.phone}")
    if clinic.fax:
        lines.append(f"Fax: {clinic.fax}")
    if clinic.npi:
        lines.append(f"NPI: {clinic.npi}")
    return "\n".join(lines)


def process_appeal(appeal_id: str, clinical_summary: str | None = None) -> None:
    """Background entrypoint. Owns its own DB session and never raises."""
    db = SessionLocal()
    try:
        _process(db, appeal_id, clinical_summary)
    except Exception:  # noqa: BLE001 - background task must not crash the worker
        logger.exception("Pipeline crashed for appeal %s", appeal_id)
        _mark_failed(db, appeal_id, "An internal error occurred while processing this appeal.")
    finally:
        db.close()


def _mark_failed(db: Session, appeal_id: str, message: str) -> None:
    try:
        appeal = db.get(Appeal, appeal_id)
        if appeal:
            appeal.status = AppealStatus.failed
            appeal.pipeline_error = message
            appeal.updated_at = datetime.now(timezone.utc)
            db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("Could not record failure for appeal %s", appeal_id)
        db.rollback()


def _process(db: Session, appeal_id: str, clinical_summary: str | None) -> None:
    appeal = db.get(Appeal, appeal_id)
    if appeal is None:
        logger.warning("Appeal %s vanished before processing", appeal_id)
        return

    # Authorized/submitted appeals are immutable: re-running the pipeline would
    # replace text a clinician already signed off on.
    if appeal.status in (AppealStatus.authorized, AppealStatus.submitted):
        logger.warning("Refusing to reprocess appeal %s in status %s", appeal_id, appeal.status)
        return

    document = db.get(Document, appeal.document_id)
    clinic = db.get(Clinic, appeal.clinic_id)
    if document is None or clinic is None:
        _mark_failed(db, appeal_id, "The source document is no longer available.")
        return
    if not document.extracted_text:
        _mark_failed(db, appeal_id, document.extraction_error or "No text could be extracted.")
        return

    appeal.status = AppealStatus.processing
    appeal.pipeline_error = None
    db.commit()

    state = run_pipeline(
        provider=get_provider(),
        db=db,
        document_text=document.extracted_text,
        clinic_block=clinic_block(clinic),
        clinic_id=appeal.clinic_id,
        clinical_summary=clinical_summary,
    )

    extraction = state.get("extraction") or None
    appeal.extraction = extraction
    appeal.audit_findings = state.get("audit") or None
    appeal.citations = state.get("citations") or None
    appeal.draft_token_usage = state.get("usage") or None

    if extraction:
        appeal.payer_name = _clip(extraction.get("payer_name"), 160)
        codes = extraction.get("denial_codes") or []
        appeal.denial_code = _clip(codes[0] if codes else None, 40)
        appeal.billed_amount = _as_float(extraction.get("total_billed_amount"))
        appeal.appeal_deadline = _clip(extraction.get("appeal_deadline"), 32)

    if state.get("error"):
        appeal.status = AppealStatus.failed
        appeal.pipeline_error = state["error"]
    elif state.get("halted_reason"):
        # Not a failure: a human needs to supply something before drafting.
        appeal.status = AppealStatus.needs_review
        appeal.pipeline_error = state["halted_reason"]
    else:
        appeal.draft_letter = state.get("draft_letter")
        appeal.draft_model = _clip(state.get("draft_model"), 80)
        appeal.status = (
            AppealStatus.needs_review if appeal.draft_letter else AppealStatus.failed
        )
        if not appeal.draft_letter:
            appeal.pipeline_error = "The pipeline finished without producing a letter."

    appeal.updated_at = datetime.now(timezone.utc)
    db.commit()
    logger.info("Appeal %s finished with status %s", appeal_id, appeal.status.value)


def _clip(value, length: int) -> str | None:
    if value is None:
        return None
    return str(value)[:length]


def _as_float(value) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
