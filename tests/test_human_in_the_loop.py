"""The human-in-the-loop gate.

These are the highest-value tests in the suite: they encode the rule that shifts
clinical and legal liability away from the software. If any of them fail, the
product must not ship.
"""

from __future__ import annotations

import pytest

from tests.conftest import upload_denial


def test_pipeline_stops_at_needs_review(admin_client):
    """The AI drafts, then stops. It never advances an appeal on its own."""
    appeal = upload_denial(admin_client)
    assert appeal["status"] == "needs_review"
    assert appeal["draft_letter"], "expected a draft letter"
    assert appeal["authorized_at"] is None
    assert appeal["authorized_letter"] is None
    assert appeal["submitted_at"] is None


def test_unauthorized_appeal_cannot_be_submitted(admin_client):
    appeal = upload_denial(admin_client)
    response = admin_client.post(
        f"/api/appeals/{appeal['id']}/submit", json={"channel": "download"}
    )
    assert response.status_code == 409
    assert "not been authorized" in response.json()["detail"]


def test_unauthorized_letter_cannot_be_downloaded(admin_client):
    """A draft is visible for review but is never a filing-ready artefact."""
    appeal = upload_denial(admin_client)
    response = admin_client.get(f"/api/appeals/{appeal['id']}/letter.txt")
    assert response.status_code == 409


def test_staff_without_license_cannot_authorize(staff_client):
    """Role gate: an unlicensed staff account is refused at the API, not the UI."""
    appeal = upload_denial(staff_client)
    response = staff_client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": "x" * 100, "attestation": True},
    )
    assert response.status_code == 403
    assert "clinician or administrator" in response.json()["detail"]

    # And it is genuinely un-submitted, not merely un-rendered.
    still = staff_client.get(f"/api/appeals/{appeal['id']}").json()
    assert still["status"] == "needs_review"


def test_recording_a_license_unblocks_authorization(client):
    """A freshly registered practice must be able to unblock itself."""
    from tests.conftest import ADMIN

    session = client.post("/api/auth/register", json=ADMIN).json()
    assert session["user"]["may_authorize"] is False

    appeal = upload_denial(client)
    blocked = client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": appeal["draft_letter"], "attestation": True},
    )
    assert blocked.status_code == 403

    updated = client.patch(
        "/api/auth/me", json={"license_number": "MD-40021", "license_state": "or"}
    ).json()
    assert updated["user"]["may_authorize"] is True
    assert updated["user"]["license_state"] == "OR"

    allowed = client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": appeal["draft_letter"], "attestation": True},
    )
    assert allowed.status_code == 200


def test_staff_cannot_grant_themselves_authorization_by_role(staff_client):
    """A license alone must not promote a staff account past the role gate."""
    updated = staff_client.patch(
        "/api/auth/me", json={"license_number": "MD-00000"}
    ).json()
    assert updated["user"]["role"] == "staff"
    assert updated["user"]["may_authorize"] is False

    appeal = upload_denial(staff_client)
    response = staff_client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": appeal["draft_letter"], "attestation": True},
    )
    assert response.status_code == 403


def test_authorization_requires_attestation(admin_client):
    appeal = upload_denial(admin_client)
    response = admin_client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": appeal["draft_letter"], "attestation": False},
    )
    assert response.status_code == 400
    assert "attest" in response.json()["detail"].lower()


def test_authorize_freezes_the_reviewed_text(admin_client):
    """What the clinician approved is what gets filed -- edits included."""
    appeal = upload_denial(admin_client)
    edited = appeal["draft_letter"] + "\n\nAdditional note added by the reviewing clinician."

    response = admin_client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": edited, "attestation": True},
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["status"] == "authorized"
    assert body["authorized_letter"] == edited
    assert body["authorized_letter"] != body["draft_letter"]
    assert body["authorized_at"] is not None
    assert body["authorized_by_name"] == "Dana Reeves"

    download = admin_client.get(f"/api/appeals/{appeal['id']}/letter.txt")
    assert download.status_code == 200
    assert download.text == edited


def test_authorized_appeal_cannot_be_silently_redrafted(admin_client):
    """Regeneration must not overwrite text a clinician already signed."""
    appeal = upload_denial(admin_client)
    admin_client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": appeal["draft_letter"], "attestation": True},
    )
    response = admin_client.post(
        f"/api/appeals/{appeal['id']}/regenerate", json={"clinical_summary": "new context"}
    )
    assert response.status_code == 409


def test_rejection_revokes_authorization(admin_client):
    """Rejecting an authorized appeal must clear the approval, not just the status."""
    appeal = upload_denial(admin_client)
    admin_client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": appeal["draft_letter"], "attestation": True},
    )
    rejected = admin_client.post(
        f"/api/appeals/{appeal['id']}/reject", json={"reason": "Wrong date of service"}
    ).json()

    assert rejected["status"] == "rejected"
    assert rejected["authorized_letter"] is None
    assert rejected["authorized_at"] is None

    # ...and it is no longer submittable.
    response = admin_client.post(
        f"/api/appeals/{appeal['id']}/submit", json={"channel": "download"}
    )
    assert response.status_code == 409


def test_submit_then_double_submit_is_rejected(admin_client):
    appeal = upload_denial(admin_client)
    admin_client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": appeal["draft_letter"], "attestation": True},
    )
    first = admin_client.post(
        f"/api/appeals/{appeal['id']}/submit", json={"channel": "download"}
    )
    assert first.status_code == 200
    assert first.json()["status"] == "submitted"
    assert first.json()["submission_reference"]

    second = admin_client.post(
        f"/api/appeals/{appeal['id']}/submit", json={"channel": "download"}
    )
    assert second.status_code == 409
    assert "already been submitted" in second.json()["detail"]


def test_fax_channel_is_not_silently_enabled(admin_client):
    """An unconfigured delivery channel must fail loudly, never no-op as success."""
    appeal = upload_denial(admin_client)
    admin_client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": appeal["draft_letter"], "attestation": True},
    )
    response = admin_client.post(
        f"/api/appeals/{appeal['id']}/submit", json={"channel": "fax"}
    )
    assert response.status_code == 409
    assert "not configured" in response.json()["detail"]

    assert admin_client.get(f"/api/appeals/{appeal['id']}").json()["status"] == "authorized"


@pytest.mark.parametrize("channel", ["email", "carrier-pigeon", ""])
def test_unknown_channel_rejected(admin_client, channel):
    appeal = upload_denial(admin_client)
    admin_client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": appeal["draft_letter"], "attestation": True},
    )
    response = admin_client.post(
        f"/api/appeals/{appeal['id']}/submit", json={"channel": channel}
    )
    assert response.status_code == 409


def test_authorization_is_recorded_in_the_audit_trail(admin_client):
    appeal = upload_denial(admin_client)
    admin_client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": appeal["draft_letter"], "attestation": True},
    )
    entries = admin_client.get(
        "/api/audit", params={"action": "appeal.authorize", "resource_id": appeal["id"]}
    ).json()

    assert len(entries) == 1
    entry = entries[0]
    assert entry["actor_email"] == "admin@cascade.example"
    assert entry["detail"]["license_number"] == "MD-99887"
    assert entry["detail"]["letter_sha256"]
    assert "attestation" in entry["detail"]
