"""Agent pipeline: extraction, audit, retrieval, drafting, and graph routing."""

from __future__ import annotations

from tests.conftest import DENIAL_LETTER, run_jobs, upload_denial


def test_full_pipeline_produces_a_reviewable_appeal(admin_client):
    appeal = upload_denial(admin_client)

    assert appeal["status"] == "needs_review"

    extraction = appeal["extraction"]
    assert extraction["payer_name"] == "UnitedHealthcare"
    assert extraction["claim_number"] == "CLM2026030418"
    assert extraction["member_id"] == "UHC884120397"
    assert extraction["denial_category"] == "medical_necessity"
    assert extraction["total_billed_amount"] == 2480.0
    assert extraction["appeal_deadline_days"] == 180
    assert extraction["is_denial_letter"] is True

    assert appeal["audit_findings"]["ready_to_draft"] is True
    assert appeal["citations"], "expected policy retrieval to return authority"
    assert "UnitedHealthcare" in appeal["draft_letter"]
    assert "CLM2026030418" in appeal["draft_letter"]


def test_graph_halts_when_blocking_data_is_missing(admin_client):
    """A denial with no claim number must not silently produce a confident letter."""
    thin = b"""\
Aetna

We have reviewed your submission. The service has been denied because it is not
medically necessary. No claim or member identifiers accompany this notice.
"""
    appeal = upload_denial(admin_client, thin, filename="thin.txt")

    assert appeal["status"] == "needs_review"
    assert appeal["draft_letter"] is None
    assert appeal["audit_findings"]["ready_to_draft"] is False
    assert "claim_number" in appeal["pipeline_error"]

    blocking = [
        item["field"]
        for item in appeal["audit_findings"]["missing_items"]
        if item["severity"] == "blocking"
    ]
    assert "claim_number" in blocking


def test_non_denial_document_is_rejected_early(admin_client):
    """A referral letter is not an appealable denial; say so instead of drafting."""
    unrelated = b"""\
Dear Dr. Patel,

Thank you for seeing Ms. Alvarez in consultation last week. Her blood pressure
is well controlled and I have adjusted her lisinopril to 20mg daily. I will see
her again in three months.

Warm regards,
Dr. Chen
"""
    appeal = upload_denial(admin_client, unrelated, filename="referral.txt")

    assert appeal["draft_letter"] is None
    assert appeal["status"] == "needs_review"
    assert "does not appear to be an insurance denial" in appeal["pipeline_error"]


def test_empty_and_unsupported_uploads_are_refused(admin_client):
    empty = admin_client.post(
        "/api/appeals", files={"file": ("empty.txt", b"", "text/plain")}
    )
    assert empty.status_code == 400

    unsupported = admin_client.post(
        "/api/appeals",
        files={"file": ("sheet.xlsx", b"PK\x03\x04binary", "application/vnd.ms-excel")},
    )
    assert unsupported.status_code == 415


def test_pdf_without_text_layer_reports_a_useful_error(admin_client):
    """A scanned PDF must produce actionable guidance, not an empty extraction."""
    import io

    from pypdf import PdfWriter

    # A structurally valid PDF whose page carries no text layer -- exactly what a
    # faxed scan looks like to the parser.
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    buffer = io.BytesIO()
    writer.write(buffer)
    blank_pdf = buffer.getvalue()
    response = admin_client.post(
        "/api/appeals", files={"file": ("scan.pdf", blank_pdf, "application/pdf")}
    )
    assert response.status_code == 201
    appeal = response.json()
    assert appeal["status"] == "failed"
    assert "OCR" in appeal["pipeline_error"] or "text layer" in appeal["pipeline_error"]


def test_regenerate_reruns_the_pipeline(admin_client):
    appeal = upload_denial(admin_client)
    response = admin_client.post(
        f"/api/appeals/{appeal['id']}/regenerate",
        json={"clinical_summary": "Patient completed 8 weeks of physical therapy without relief."},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "processing"

    run_jobs()
    refreshed = admin_client.get(f"/api/appeals/{appeal['id']}").json()
    assert refreshed["status"] == "needs_review"
    assert refreshed["draft_letter"]


def test_stats_reflect_pipeline_activity(admin_client):
    # Distinct claim numbers: identical uploads are now deduplicated.
    upload_denial(admin_client)
    upload_denial(
        admin_client,
        DENIAL_LETTER.replace("CLM2026030418", "CLM2026030419").encode(),
        filename="second.txt",
    )
    stats = admin_client.get("/api/appeals/stats").json()

    assert stats["total_appeals"] == 2
    assert stats["awaiting_review"] == 2
    assert stats["appeals_this_month"] == 2
    assert stats["quota_remaining"] == stats["monthly_quota"] - 2
    assert stats["potential_recovery"] == 4960.0


def test_graph_runs_standalone(admin_client):
    """The LangGraph pipeline is callable outside the HTTP layer."""
    from app.agents.graph import run_pipeline
    from app.agents.llm import DeterministicProvider
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        state = run_pipeline(
            provider=DeterministicProvider(),
            db=db,
            document_text=DENIAL_LETTER,
            clinic_block="Cascade Family Medicine",
            clinic_id="does-not-matter",
        )
    finally:
        db.close()

    assert state["extraction"]["claim_number"] == "CLM2026030418"
    assert state["audit"]["ready_to_draft"] is True
    assert state["draft_letter"]
    assert "usage" in state
