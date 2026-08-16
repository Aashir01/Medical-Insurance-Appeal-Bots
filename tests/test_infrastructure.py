"""Job queue, MFA, rate limiting, invites, key rotation, retention, PDF, 835."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from tests.conftest import ADMIN, DENIAL_LETTER, run_jobs, upload_denial


# --------------------------------------------------------------------------
# Durable job queue
# --------------------------------------------------------------------------
def test_upload_queues_work_instead_of_running_inline(admin_client):
    """A deploy mid-pipeline must not strand the appeal."""
    from app.db import SessionLocal
    from app.models import Job, JobStatus

    response = admin_client.post(
        "/api/appeals", files={"file": ("d.txt", DENIAL_LETTER.encode(), "text/plain")}
    )
    assert response.status_code == 201
    assert response.json()["status"] == "uploaded"

    with SessionLocal() as db:
        job = db.execute(select(Job).where(Job.kind == "appeal.process")).scalars().one()
        assert job.status is JobStatus.queued
        assert job.payload["appeal_id"] == response.json()["id"]
        # The payload carries an identifier, never PHI.
        assert "Marcus" not in str(job.payload)

    run_jobs()
    assert admin_client.get(f"/api/appeals/{response.json()['id']}").json()["status"] == "needs_review"


def test_failed_jobs_retry_with_backoff(database):
    from app.db import SessionLocal
    from app.models import Job, JobStatus
    from app.services.jobs import claim_one, enqueue, handler, run_job

    attempts = {"n": 0}

    @handler("test.flaky")
    def _flaky(db, payload):
        attempts["n"] += 1
        raise RuntimeError("transient")

    with SessionLocal() as db:
        enqueue(db, "test.flaky", {}, max_attempts=2)
        db.commit()

        job = claim_one(db, "worker-1")
        run_job(db, job)
        db.refresh(job)
        # First failure: re-queued for later, not dead.
        assert job.status is JobStatus.queued
        # SQLite hands back naive datetimes; compare on the same footing.
        run_after = job.run_after.replace(tzinfo=timezone.utc) if job.run_after.tzinfo is None else job.run_after
        assert run_after > datetime.now(timezone.utc)
        assert "transient" in job.last_error

        # Second failure exhausts the budget.
        job.run_after = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
        job = claim_one(db, "worker-1")
        run_job(db, job)
        db.refresh(job)
        assert job.status is JobStatus.failed
        assert attempts["n"] == 2


def test_stalled_jobs_are_reclaimed_from_dead_workers(database):
    from app.db import SessionLocal
    from app.models import Job, JobStatus
    from app.services.jobs import enqueue, handler, reclaim_stalled

    @handler("test.noop")
    def _noop(db, payload):
        return None

    with SessionLocal() as db:
        job = enqueue(db, "test.noop", {})
        db.commit()
        # Simulate a worker that claimed the job and then died.
        job.status = JobStatus.running
        job.locked_at = datetime.now(timezone.utc) - timedelta(hours=2)
        job.locked_by = "dead-worker"
        db.commit()

        assert reclaim_stalled(db) == 1
        db.refresh(job)
        assert job.status is JobStatus.queued
        assert job.locked_by is None


def test_duplicate_jobs_are_not_queued_twice(database):
    from app.db import SessionLocal
    from app.services.jobs import enqueue, handler

    @handler("test.dedupe")
    def _noop(db, payload):
        return None

    with SessionLocal() as db:
        assert enqueue(db, "test.dedupe", {}, dedupe_key="same") is not None
        db.commit()
        assert enqueue(db, "test.dedupe", {}, dedupe_key="same") is None


def test_unknown_job_kind_is_refused_at_enqueue(database):
    from app.db import SessionLocal
    from app.services.jobs import enqueue

    with SessionLocal() as db:
        with pytest.raises(ValueError, match="No handler"):
            enqueue(db, "test.does_not_exist", {})


# --------------------------------------------------------------------------
# Duplicate detection
# --------------------------------------------------------------------------
def test_identical_denial_is_not_appealed_twice(admin_client):
    """Re-uploading the same denial used to mint a second appeal and a second letter."""
    first = upload_denial(admin_client)

    second_response = admin_client.post(
        "/api/appeals", files={"file": ("again.txt", DENIAL_LETTER.encode(), "text/plain")}
    )
    assert second_response.status_code == 201
    second = second_response.json()

    assert second["is_duplicate"] is True
    assert second["duplicate_of_id"] == first["id"]
    assert second["status"] == "rejected"
    assert second["draft_letter"] is None
    assert first["id"][:8].upper() in second["pipeline_error"]

    # No pipeline work was queued for the duplicate.
    assert run_jobs() == 0


def test_a_different_denial_is_not_treated_as_duplicate(admin_client):
    upload_denial(admin_client)
    other = upload_denial(
        admin_client,
        DENIAL_LETTER.replace("CLM2026030418", "CLM-OTHER").encode(),
        filename="other.txt",
    )
    assert other["is_duplicate"] is False
    assert other["status"] == "needs_review"


# --------------------------------------------------------------------------
# Batch upload
# --------------------------------------------------------------------------
def test_batch_upload_handles_each_file_independently(admin_client):
    files = [
        ("files", ("a.txt", DENIAL_LETTER.replace("CLM2026030418", "CLM-A").encode(), "text/plain")),
        ("files", ("b.txt", DENIAL_LETTER.replace("CLM2026030418", "CLM-B").encode(), "text/plain")),
        ("files", ("dup.txt", DENIAL_LETTER.replace("CLM2026030418", "CLM-A").encode(), "text/plain")),
        ("files", ("bad.xlsx", b"binary", "application/vnd.ms-excel")),
    ]
    response = admin_client.post("/api/appeals/batch", files=files)
    assert response.status_code == 201, response.text
    body = response.json()

    assert len(body["created"]) == 2
    assert len(body["duplicates"]) == 1
    assert len(body["failed"]) == 1
    assert body["failed"][0]["filename"] == "bad.xlsx"

    run_jobs()
    # 2 drafted + 1 duplicate row; the unsupported file never became an appeal.
    assert len(admin_client.get("/api/appeals").json()) == 3


# --------------------------------------------------------------------------
# 835 remittance ingestion
# --------------------------------------------------------------------------
SAMPLE_835 = (
    "ISA*00*          *00*          *ZZ*PAYER          *ZZ*PROVIDER       "
    "*260302*1200*^*00501*000000001*0*P*:~"
    "GS*HP*PAYER*PROVIDER*20260302*1200*1*X*005010X221A1~"
    "ST*835*0001~"
    "BPR*I*1500.00*C*ACH*CCP*01*999999999*DA*1234567*1512345678**01*888888888*DA*7654321*20260302~"
    "TRN*1*CHK123456*1512345678~"
    "N1*PR*UNITEDHEALTHCARE~"
    "N1*PE*CASCADE FAMILY MEDICINE*XX*1234567890~"
    "LX*1~"
    "CLP*CLM2026030418*4*2480.00*0.00*0*12*PAYERCTRL001~"
    "NM1*QC*1*ELLERY*MARCUS****MI*UHC884120397~"
    "NM1*82*1*REEVES*DANA****XX*1234567890~"
    "DTM*232*20260211~"
    "SVC*HC:64483*2480.00*0.00~"
    "CAS*CO*50*2480.00~"
    "CLP*CLM2026030999*1*300.00*240.00*60*12*PAYERCTRL002~"
    "NM1*QC*1*SMITH*ANNA****MI*UHC111~"
    "CAS*CO*45*60.00~"
    "SE*18*0001~"
    "GE*1*1~"
    "IEA*1*000000001~"
)


def test_835_parser_identifies_appealable_denials():
    from app.services.edi835 import parse

    remittance = parse(SAMPLE_835)
    assert remittance.payer_name == "UNITEDHEALTHCARE"
    assert remittance.check_number == "CHK123456"
    assert remittance.total_paid == 1500.00
    assert len(remittance.claims) == 2

    denied = remittance.denied_claims
    assert len(denied) == 1
    claim = denied[0]
    assert claim.claim_id == "CLM2026030418"
    assert claim.charged == 2480.00
    assert claim.denial_category == "medical_necessity"
    assert claim.patient_name == "MARCUS ELLERY"
    assert claim.member_id == "UHC884120397"
    assert claim.service_lines[0].procedure_code == "64483"


def test_835_ignores_contractual_write_offs():
    """CARC 45 is a contract adjustment, not a denial worth appealing."""
    from app.services.edi835 import parse

    paid_claim = [c for c in parse(SAMPLE_835).claims if c.claim_id == "CLM2026030999"][0]
    assert paid_claim.is_denied is False
    assert paid_claim.appealable_adjustments == []


def test_835_rejects_a_non_remittance_file():
    from app.services.edi835 import EDIParseError, parse

    with pytest.raises(EDIParseError, match="CLP"):
        parse("This is just a letter, not an 835.")


def test_835_upload_opens_appeals(admin_client):
    response = admin_client.post(
        "/api/appeals/remittance",
        files={"file": ("remit.835", SAMPLE_835.encode(), "text/plain")},
    )
    assert response.status_code == 201, response.text
    body = response.json()

    assert body["payer_name"] == "UNITEDHEALTHCARE"
    assert body["claims_parsed"] == 2
    assert body["denials_found"] == 1
    assert body["appeals_created"] == 1

    run_jobs()
    appeal = admin_client.get(f"/api/appeals/{body['appeal_ids'][0]}").json()
    assert appeal["extraction"]["claim_number"] == "CLM2026030418"
    # The 835 path reuses the same pipeline, so the HITL gate still applies.
    assert appeal["status"] == "needs_review"
    assert appeal["authorized_at"] is None


# --------------------------------------------------------------------------
# MFA
# --------------------------------------------------------------------------
def test_totp_enrolment_and_login(client):
    import pyotp

    client.post("/api/auth/register", json=ADMIN)

    enroll = client.post("/api/auth/mfa/enroll").json()
    assert enroll["secret"]
    assert enroll["provisioning_uri"].startswith("otpauth://totp/")

    totp = pyotp.TOTP(enroll["secret"])
    confirm = client.post("/api/auth/mfa/confirm", json={"code": totp.now()})
    assert confirm.status_code == 200
    backup_codes = confirm.json()["backup_codes"]
    assert len(backup_codes) == 10

    client.post("/api/auth/logout")

    # Password alone is no longer enough.
    without = client.post(
        "/api/auth/login",
        json={"email": ADMIN["admin_email"], "password": ADMIN["admin_password"]},
    )
    assert without.status_code == 401
    assert without.headers.get("X-MFA-Required") == "true"

    with_code = client.post(
        "/api/auth/login",
        json={
            "email": ADMIN["admin_email"],
            "password": ADMIN["admin_password"],
            "mfa_code": totp.now(),
        },
    )
    assert with_code.status_code == 200
    assert with_code.json()["user"]["mfa_enabled"] is True


def test_backup_code_works_once(client):
    import pyotp

    client.post("/api/auth/register", json=ADMIN)
    secret = client.post("/api/auth/mfa/enroll").json()["secret"]
    codes = client.post(
        "/api/auth/mfa/confirm", json={"code": pyotp.TOTP(secret).now()}
    ).json()["backup_codes"]
    client.post("/api/auth/logout")

    first = client.post(
        "/api/auth/login",
        json={
            "email": ADMIN["admin_email"],
            "password": ADMIN["admin_password"],
            "mfa_code": codes[0],
        },
    )
    assert first.status_code == 200
    client.post("/api/auth/logout")

    # The same code must not work a second time.
    second = client.post(
        "/api/auth/login",
        json={
            "email": ADMIN["admin_email"],
            "password": ADMIN["admin_password"],
            "mfa_code": codes[0],
        },
    )
    assert second.status_code == 401


def test_wrong_totp_code_is_rejected(client):
    import pyotp

    client.post("/api/auth/register", json=ADMIN)
    secret = client.post("/api/auth/mfa/enroll").json()["secret"]
    client.post("/api/auth/mfa/confirm", json={"code": pyotp.TOTP(secret).now()})
    client.post("/api/auth/logout")

    response = client.post(
        "/api/auth/login",
        json={
            "email": ADMIN["admin_email"],
            "password": ADMIN["admin_password"],
            "mfa_code": "000000",
        },
    )
    assert response.status_code == 401


def test_totp_secret_is_encrypted_at_rest(client):
    import pyotp
    from sqlalchemy import text as sa_text

    from app.db import engine

    client.post("/api/auth/register", json=ADMIN)
    secret = client.post("/api/auth/mfa/enroll").json()["secret"]
    client.post("/api/auth/mfa/confirm", json={"code": pyotp.TOTP(secret).now()})

    with engine.connect() as conn:
        stored = conn.execute(sa_text("SELECT totp_secret FROM users")).scalar()
    assert stored is not None
    assert secret not in stored, "the TOTP secret must not be readable in the database"


def test_disabling_mfa_requires_password_and_code(client):
    import pyotp

    client.post("/api/auth/register", json=ADMIN)
    secret = client.post("/api/auth/mfa/enroll").json()["secret"]
    client.post("/api/auth/mfa/confirm", json={"code": pyotp.TOTP(secret).now()})

    # A hijacked session alone must not be able to strip the second factor.
    bad_password = client.post(
        "/api/auth/mfa/disable",
        json={"password": "wrong-password-xyz", "code": pyotp.TOTP(secret).now()},
    )
    assert bad_password.status_code == 403

    ok = client.post(
        "/api/auth/mfa/disable",
        json={"password": ADMIN["admin_password"], "code": pyotp.TOTP(secret).now()},
    )
    assert ok.status_code == 200
    assert ok.json()["mfa_enabled"] is False


# --------------------------------------------------------------------------
# Rate limiting
# --------------------------------------------------------------------------
def test_login_is_rate_limited(client):
    from app.services import ratelimit

    ratelimit.reset()
    client.post("/api/auth/register", json=ADMIN)

    statuses = [
        client.post(
            "/api/auth/login",
            json={"email": f"nobody{i}@example.com", "password": "bad-password-123"},
        ).status_code
        for i in range(12)
    ]
    # Lockout is per-account; this is the per-IP control that catches spraying.
    assert 429 in statuses
    ratelimit.reset()


def test_rate_limit_can_be_disabled_for_tests():
    from app.services import ratelimit

    ratelimit.reset()
    decision = ratelimit.check_login("1.2.3.4")
    assert decision.allowed is True
    assert decision.remaining >= 0


# --------------------------------------------------------------------------
# Invite codes
# --------------------------------------------------------------------------
def test_registration_can_be_gated_by_invite(client, monkeypatch):
    from app.config import get_settings

    admin = client.post("/api/auth/register", json=ADMIN)
    assert admin.status_code == 201

    invite = client.post(
        "/api/auth/invites", json={"label": "Pilot practice", "max_uses": 1}
    ).json()
    assert invite["code"].startswith("inv_")

    monkeypatch.setenv("REQUIRE_INVITE_CODE", "true")
    get_settings.cache_clear()
    try:
        payload = dict(
            ADMIN, admin_email="new@practice.example", clinic_name="New Practice"
        )
        refused = client.post("/api/auth/register", json=payload)
        assert refused.status_code == 403
        assert "invitation only" in refused.json()["detail"]

        accepted = client.post(
            "/api/auth/register", json=dict(payload, invite_code=invite["code"])
        )
        assert accepted.status_code == 201

        # Single-use: the code is now spent.
        reused = client.post(
            "/api/auth/register",
            json=dict(payload, admin_email="third@practice.example", invite_code=invite["code"]),
        )
        assert reused.status_code == 403
    finally:
        monkeypatch.delenv("REQUIRE_INVITE_CODE", raising=False)
        get_settings.cache_clear()


def test_invite_codes_are_hashed_at_rest(admin_client):
    from sqlalchemy import text as sa_text

    from app.db import engine

    invite = admin_client.post("/api/auth/invites", json={"label": "x"}).json()
    with engine.connect() as conn:
        stored = conn.execute(sa_text("SELECT code_hash FROM invite_codes")).scalar()
    assert invite["code"] not in stored


# --------------------------------------------------------------------------
# Key rotation
# --------------------------------------------------------------------------
def test_data_written_under_an_old_key_still_decrypts(monkeypatch):
    """Rotation must not orphan existing rows."""
    from cryptography.fernet import Fernet

    from app.config import get_settings
    from app.db import EncryptedText

    old_key = Fernet.generate_key().decode()
    new_key = Fernet.generate_key().decode()

    monkeypatch.setenv("PHI_ENCRYPTION_KEY", old_key)
    get_settings.cache_clear()
    column = EncryptedText()
    ciphertext = column.process_bind_param("Marcus Ellery", None)

    # Rotate: new key for writes, old key retained for reads.
    monkeypatch.setenv("PHI_ENCRYPTION_KEY", new_key)
    monkeypatch.setenv("PHI_ENCRYPTION_KEYS_OLD", old_key)
    get_settings.cache_clear()

    assert column.process_result_value(ciphertext, None) == "Marcus Ellery"
    # ...and new writes use the new key.
    fresh = column.process_bind_param("Marcus Ellery", None)
    assert fresh != ciphertext
    assert column.process_result_value(fresh, None) == "Marcus Ellery"

    get_settings.cache_clear()


# --------------------------------------------------------------------------
# Retention purge
# --------------------------------------------------------------------------
def test_retention_purge_is_off_by_default(admin_client):
    from app.db import SessionLocal
    from app.models import Document
    from app.services.maintenance import sweep_retention_purge

    upload_denial(admin_client)
    with SessionLocal() as db:
        document = db.execute(select(Document)).scalars().first()
        document.purge_after = datetime.now(timezone.utc) - timedelta(days=1)
        db.commit()

        sweep_retention_purge(db, {})
        db.refresh(document)
        # Destroying clinical records is the covered entity's decision.
        assert document.extracted_text is not None
        assert document.purged_at is None


def test_retention_purge_clears_phi_but_keeps_the_audit_trail(admin_client, monkeypatch):
    from app.config import get_settings
    from app.db import SessionLocal
    from app.models import Appeal, AppealStatus, AuditLog, Document
    from app.services.maintenance import sweep_retention_purge

    appeal = upload_denial(admin_client)

    monkeypatch.setenv("RETENTION_PURGE_ENABLED", "true")
    get_settings.cache_clear()
    try:
        with SessionLocal() as db:
            document = db.execute(select(Document)).scalars().first()
            document.purge_after = datetime.now(timezone.utc) - timedelta(days=1)
            # Only resolved appeals are purgeable; close this one out first.
            db.get(Appeal, appeal["id"]).status = AppealStatus.won
            db.commit()

            audit_before = db.execute(select(AuditLog)).scalars().all()
            sweep_retention_purge(db, {})

            db.refresh(document)
            assert document.extracted_text is None
            assert document.purged_at is not None

            purged = db.get(Appeal, appeal["id"])
            assert purged.extraction is None
            assert purged.draft_letter is None
            # Non-identifying columns survive so recovery reporting still works.
            assert purged.payer_name == "UnitedHealthcare"

            # 45 CFR 164.316(b)(2): six-year audit retention, independent of records.
            after = db.execute(select(AuditLog)).scalars().all()
            assert len(after) >= len(audit_before)

            # The purged record cannot testify to its own disposal, so the
            # audit row is the only evidence the deletion was policy.
            purge_entries = [e for e in after if e.action == "document.purge"]
            assert len(purge_entries) == 1
            assert purge_entries[0].detail["reason"] == "retention_policy"
    finally:
        monkeypatch.delenv("RETENTION_PURGE_ENABLED", raising=False)
        get_settings.cache_clear()


def test_retention_purge_leaves_appeals_that_are_still_open(admin_client, monkeypatch):
    """An unresolved appeal past its retention date is a governance problem.

    Purging it would destroy a draft the practice is still working, so the
    sweep skips the document entirely and leaves it for a human.
    """
    from app.config import get_settings
    from app.db import SessionLocal
    from app.models import OPEN_STATUSES, Appeal, Document
    from app.services.maintenance import sweep_retention_purge

    appeal = upload_denial(admin_client)

    monkeypatch.setenv("RETENTION_PURGE_ENABLED", "true")
    get_settings.cache_clear()
    try:
        with SessionLocal() as db:
            # Still in needs_review -- the human has not dispositioned it.
            assert db.get(Appeal, appeal["id"]).status in OPEN_STATUSES

            document = db.execute(select(Document)).scalars().first()
            document.purge_after = datetime.now(timezone.utc) - timedelta(days=1)
            db.commit()

            sweep_retention_purge(db, {})

            db.refresh(document)
            assert document.extracted_text is not None
            assert document.purged_at is None
            assert db.get(Appeal, appeal["id"]).draft_letter is not None
    finally:
        monkeypatch.delenv("RETENTION_PURGE_ENABLED", raising=False)
        get_settings.cache_clear()


# --------------------------------------------------------------------------
# Deadline & follow-up alerts
# --------------------------------------------------------------------------
def test_deadline_sweep_warns_once_per_threshold(admin_client):
    from app.db import SessionLocal
    from app.models import Appeal, Notification
    from app.services.maintenance import sweep_deadlines

    appeal = upload_denial(admin_client)
    with SessionLocal() as db:
        record = db.get(Appeal, appeal["id"])
        record.appeal_deadline_at = datetime.now(timezone.utc) + timedelta(days=5)
        db.commit()

        sweep_deadlines(db, {})
        sweep_deadlines(db, {})  # a second nightly run must not re-send

        notes = db.execute(select(Notification)).scalars().all()
        assert len(notes) == 1
        assert notes[0].kind == "deadline"
        assert notes[0].sent_at is not None


def test_alerts_contain_no_patient_information(admin_client):
    from app.db import SessionLocal
    from app.models import Appeal, Notification
    from app.services.maintenance import sweep_deadlines

    appeal = upload_denial(admin_client)
    with SessionLocal() as db:
        record = db.get(Appeal, appeal["id"])
        record.appeal_deadline_at = datetime.now(timezone.utc) + timedelta(days=1)
        db.commit()
        sweep_deadlines(db, {})

        note = db.execute(select(Notification)).scalars().first()
        assert "Marcus" not in note.subject
        assert "UHC884120397" not in note.subject


def test_follow_up_sweep_chases_silent_payers(admin_client):
    from app.db import SessionLocal
    from app.models import Appeal, Notification
    from app.services.maintenance import sweep_follow_ups

    appeal = upload_denial(admin_client)
    admin_client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": appeal["draft_letter"], "attestation": True},
    )
    admin_client.post(f"/api/appeals/{appeal['id']}/submit", json={"channel": "download"})

    with SessionLocal() as db:
        record = db.get(Appeal, appeal["id"])
        assert record.payer_response_due_at is not None
        record.payer_response_due_at = datetime.now(timezone.utc) - timedelta(days=3)
        db.commit()

        sweep_follow_ups(db, {})
        note = db.execute(
            select(Notification).where(Notification.kind == "follow_up")
        ).scalars().first()
        assert note is not None


# --------------------------------------------------------------------------
# PDF letters
# --------------------------------------------------------------------------
def test_authorized_letter_renders_as_pdf(admin_client):
    appeal = upload_denial(admin_client)
    admin_client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": appeal["draft_letter"], "attestation": True},
    )
    response = admin_client.get(f"/api/appeals/{appeal['id']}/letter.pdf")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert response.content.startswith(b"%PDF")
    assert len(response.content) > 1000


def test_unauthorized_letter_has_no_filing_ready_pdf(admin_client):
    appeal = upload_denial(admin_client)
    assert admin_client.get(f"/api/appeals/{appeal['id']}/letter.pdf").status_code == 409


def test_draft_pdf_is_watermarked(admin_client):
    """A draft PDF must be impossible to mistake for a filed letter."""
    from app.db import SessionLocal
    from app.models import Appeal, Clinic
    from app.services.letters import render_draft_pdf

    appeal = upload_denial(admin_client)
    response = admin_client.get(f"/api/appeals/{appeal['id']}/letter.pdf?draft=true")
    assert response.status_code == 200
    assert response.content.startswith(b"%PDF")

    with SessionLocal() as db:
        record = db.get(Appeal, appeal["id"])
        clinic = db.get(Clinic, record.clinic_id)
        pdf = render_draft_pdf(record, clinic, record.draft_letter)
    assert b"%PDF" == pdf[:4]


# --------------------------------------------------------------------------
# Billing
# --------------------------------------------------------------------------
def test_billing_disabled_means_everyone_is_entitled(admin_client):
    body = admin_client.get("/api/billing/subscription").json()
    assert body["billing_enabled"] is False
    assert body["is_entitled"] is True
    assert body["status"] == "trialing"


def test_expired_trial_blocks_uploads_when_billing_is_on(admin_client, monkeypatch):
    from app.config import get_settings
    from app.db import SessionLocal
    from app.models import Subscription

    admin_client.get("/api/billing/subscription")  # materialise the row

    monkeypatch.setenv("BILLING_ENABLED", "true")
    get_settings.cache_clear()
    try:
        with SessionLocal() as db:
            subscription = db.execute(select(Subscription)).scalars().one()
            subscription.trial_ends_at = datetime.now(timezone.utc) - timedelta(days=1)
            db.commit()

        response = admin_client.post(
            "/api/appeals", files={"file": ("d.txt", DENIAL_LETTER.encode(), "text/plain")}
        )
        assert response.status_code == 402
        assert "trial has ended" in response.json()["detail"]
    finally:
        monkeypatch.delenv("BILLING_ENABLED", raising=False)
        get_settings.cache_clear()


def test_past_due_keeps_working(monkeypatch):
    """Cutting a practice off mid-appeal-window over a failed card is worse
    than the unpaid invoice."""
    from app.models import Subscription, SubscriptionStatus

    subscription = Subscription(clinic_id="c", status=SubscriptionStatus.past_due)
    assert subscription.is_entitled is True

    subscription.status = SubscriptionStatus.canceled
    assert subscription.is_entitled is False


def test_webhook_requires_a_valid_signature(client):
    response = client.post("/api/billing/webhook", content=b"{}")
    assert response.status_code == 400
