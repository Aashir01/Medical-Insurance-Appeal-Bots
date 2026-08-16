"""Authentication, tenant isolation, PHI encryption, and audit logging."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from tests.conftest import ADMIN, upload_denial


# --------------------------------------------------------------------------
# Authentication
# --------------------------------------------------------------------------
def test_api_requires_authentication(client):
    for method, path in [
        ("get", "/api/appeals"),
        ("get", "/api/appeals/stats"),
        ("get", "/api/knowledge/documents"),
        ("get", "/api/audit"),
    ]:
        response = getattr(client, method)(path)
        assert response.status_code == 401, path


def test_login_failure_does_not_reveal_account_existence(client):
    client.post("/api/auth/register", json=ADMIN)

    unknown = client.post(
        "/api/auth/login", json={"email": "nobody@example.com", "password": "whatever12345"}
    )
    wrong = client.post(
        "/api/auth/login", json={"email": ADMIN["admin_email"], "password": "wrong-password-1"}
    )

    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json()["detail"] == wrong.json()["detail"]


def test_account_locks_after_repeated_failures(client):
    client.post("/api/auth/register", json=ADMIN)
    for _ in range(5):
        client.post(
            "/api/auth/login",
            json={"email": ADMIN["admin_email"], "password": "wrong-password-1"},
        )

    response = client.post(
        "/api/auth/login",
        json={"email": ADMIN["admin_email"], "password": ADMIN["admin_password"]},
    )
    assert response.status_code == 429


def test_weak_password_rejected(client):
    payload = dict(ADMIN, admin_password="short1")
    response = client.post("/api/auth/register", json=payload)
    assert response.status_code == 400
    assert "12 characters" in response.json()["detail"]


def test_logout_invalidates_the_session(admin_client):
    assert admin_client.get("/api/auth/me").status_code == 200
    admin_client.post("/api/auth/logout")
    assert admin_client.get("/api/auth/me").status_code == 401


# --------------------------------------------------------------------------
# Multi-tenancy
# --------------------------------------------------------------------------
@pytest.fixture
def two_clinics(client):
    """Two independent practices, each with a signed-in admin."""
    from app.main import create_app

    client.post("/api/auth/register", json=ADMIN)
    appeal_a = upload_denial(client)

    other = TestClient(create_app())
    other.post(
        "/api/auth/register",
        json={
            "clinic_name": "Rival Orthopedics",
            "admin_email": "admin@rival.example",
            "admin_full_name": "Jo Kim",
            "admin_password": "different-long-password-3",
        },
    )
    return client, other, appeal_a


def test_a_clinic_cannot_read_another_clinics_appeal(two_clinics):
    _, other, appeal_a = two_clinics
    response = other.get(f"/api/appeals/{appeal_a['id']}")
    # 404, not 403: existence itself must not be probeable.
    assert response.status_code == 404


def test_a_clinic_cannot_authorize_another_clinics_appeal(two_clinics):
    _, other, appeal_a = two_clinics
    response = other.post(
        f"/api/appeals/{appeal_a['id']}/authorize",
        json={"letter": "x" * 100, "attestation": True},
    )
    assert response.status_code in (403, 404)

    still = two_clinics[0].get(f"/api/appeals/{appeal_a['id']}").json()
    assert still["status"] == "needs_review"


def test_appeal_lists_are_isolated(two_clinics):
    own, other, _ = two_clinics
    assert len(own.get("/api/appeals").json()) == 1
    assert other.get("/api/appeals").json() == []


def test_private_policy_documents_are_isolated(two_clinics):
    own, other, _ = two_clinics
    created = own.post(
        "/api/knowledge/documents",
        json={
            "title": "Cascade internal appeal playbook",
            "citation": "INTERNAL-001",
            "body": "Our practice policy for spinal injection denials is as follows. " * 5,
        },
    )
    assert created.status_code == 201
    doc_id = created.json()["id"]

    own_ids = {d["id"] for d in own.get("/api/knowledge/documents").json()}
    other_ids = {d["id"] for d in other.get("/api/knowledge/documents").json()}

    assert doc_id in own_ids
    assert doc_id not in other_ids
    # ...and the shared federal corpus is visible to both.
    assert own_ids & other_ids

    assert other.delete(f"/api/knowledge/documents/{doc_id}").status_code == 404


# --------------------------------------------------------------------------
# Authorization / roles
# --------------------------------------------------------------------------
def test_staff_cannot_reach_admin_endpoints(staff_client):
    assert staff_client.get("/api/auth/users").status_code == 403
    assert staff_client.get("/api/audit").status_code == 403
    assert (
        staff_client.post(
            "/api/auth/api-keys", json={"name": "leak"}
        ).status_code
        == 403
    )


def test_clinician_account_requires_a_license_number(admin_client):
    response = admin_client.post(
        "/api/auth/users",
        json={
            "email": "doc@cascade.example",
            "full_name": "Dr Ada Okafor",
            "password": "yet-another-password-4",
            "role": "clinician",
        },
    )
    assert response.status_code == 400
    assert "license number" in response.json()["detail"]


# --------------------------------------------------------------------------
# API keys
# --------------------------------------------------------------------------
def test_api_key_can_upload_but_never_authorize(admin_client):
    created = admin_client.post("/api/auth/api-keys", json={"name": "EHR bridge"}).json()
    key = created["key"]

    from app.main import create_app

    machine = TestClient(create_app())
    from tests.conftest import DENIAL_LETTER

    upload = machine.post(
        "/api/appeals",
        files={"file": ("denial.txt", DENIAL_LETTER.encode(), "text/plain")},
        headers={"x-api-key": key},
    )
    assert upload.status_code == 201
    appeal_id = upload.json()["id"]

    # The machine identity may not authorize, and may not browse.
    blocked = machine.post(
        f"/api/appeals/{appeal_id}/authorize",
        json={"letter": "x" * 100, "attestation": True},
        headers={"x-api-key": key},
    )
    assert blocked.status_code == 403
    assert machine.get("/api/appeals", headers={"x-api-key": key}).status_code == 403


def test_revoked_api_key_stops_working(admin_client):
    created = admin_client.post("/api/auth/api-keys", json={"name": "temp"}).json()
    admin_client.post(f"/api/auth/api-keys/{created['id']}/revoke")

    from app.main import create_app
    from tests.conftest import DENIAL_LETTER

    machine = TestClient(create_app())
    response = machine.post(
        "/api/appeals",
        files={"file": ("denial.txt", DENIAL_LETTER.encode(), "text/plain")},
        headers={"x-api-key": created["key"]},
    )
    assert response.status_code == 401


def test_api_key_is_not_stored_in_plaintext(admin_client):
    created = admin_client.post("/api/auth/api-keys", json={"name": "audit me"}).json()
    from app.db import SessionLocal
    from app.models import ApiKey

    db = SessionLocal()
    try:
        record = db.execute(select(ApiKey)).scalars().one()
        assert record.key_hash != created["key"]
        assert created["key"] not in record.key_hash
    finally:
        db.close()


# --------------------------------------------------------------------------
# PHI at rest
# --------------------------------------------------------------------------
def test_phi_is_encrypted_in_the_database(admin_client):
    """The patient name must not be readable in the raw table bytes."""
    appeal = upload_denial(admin_client)
    assert appeal["extraction"]["patient_name"] == "Marcus Ellery"

    from app.db import engine

    with engine.connect() as conn:
        doc_rows = conn.execute(text("SELECT extracted_text FROM documents")).fetchall()
        appeal_rows = conn.execute(
            text("SELECT extraction, draft_letter FROM appeals")
        ).fetchall()

    raw = " ".join(str(cell) for row in doc_rows + appeal_rows for cell in row)
    assert "Marcus Ellery" not in raw
    assert "UHC884120397" not in raw
    # ...but the ORM still round-trips it.
    assert admin_client.get(f"/api/appeals/{appeal['id']}").json()["extraction"][
        "patient_name"
    ] == "Marcus Ellery"


def test_list_view_exposes_initials_only(admin_client):
    upload_denial(admin_client)
    summary = admin_client.get("/api/appeals").json()[0]
    assert summary["patient_label"] == "ME"
    assert "patient_name" not in summary


# --------------------------------------------------------------------------
# Audit trail
# --------------------------------------------------------------------------
def test_phi_reads_and_writes_are_audited(admin_client):
    appeal = upload_denial(admin_client)
    admin_client.get(f"/api/appeals/{appeal['id']}")

    entries = admin_client.get("/api/audit").json()
    actions = {e["action"] for e in entries}
    assert {"clinic.register", "appeal.upload", "appeal.view"} <= actions


def test_audit_metadata_never_contains_phi(admin_client):
    appeal = upload_denial(admin_client)
    admin_client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": appeal["draft_letter"], "attestation": True},
    )
    blob = str(admin_client.get("/api/audit").json())

    assert "Marcus Ellery" not in blob
    assert "UHC884120397" not in blob


def test_audit_is_scoped_to_the_clinic(two_clinics):
    _, other, _ = two_clinics
    entries = other.get("/api/audit").json()
    assert all(e["actor_email"] == "admin@rival.example" for e in entries)


# --------------------------------------------------------------------------
# HTTP hardening
# --------------------------------------------------------------------------
def test_security_headers_are_present(client):
    response = client.get("/healthz")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]


def test_phi_responses_are_not_cacheable(admin_client):
    response = admin_client.get("/api/appeals")
    assert "no-store" in response.headers["Cache-Control"]


def test_health_endpoint_reports_configuration(client):
    body = client.get("/healthz").json()
    assert body["status"] == "ok"
    assert body["phi_encryption"] == "enabled"
    assert body["llm_provider"] == "deterministic"
    # The schema was built by Alembic, so health must report it as current.
    assert body["schema_current"] is True
