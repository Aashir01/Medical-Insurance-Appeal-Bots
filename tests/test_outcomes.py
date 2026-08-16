"""Outcome tracking, deadlines, playbooks, and peer-to-peer.

Outcome recording is the highest-value surface in the product: contingency
invoicing, the renewal ROI number, and the drafting playbook are all derived
from it. If these regress, the business model regresses.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from tests.conftest import DENIAL_LETTER, run_jobs, upload_denial


def _authorize_and_submit(client, appeal: dict) -> dict:
    client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": appeal["draft_letter"], "attestation": True},
    )
    response = client.post(
        f"/api/appeals/{appeal['id']}/submit", json={"channel": "download"}
    )
    assert response.status_code == 200, response.text
    return response.json()


def _filed(client, claim: str = "CLM2026030418") -> dict:
    appeal = upload_denial(
        client,
        DENIAL_LETTER.replace("CLM2026030418", claim).encode(),
        filename=f"{claim}.txt",
    )
    return _authorize_and_submit(client, appeal)


# --------------------------------------------------------------------------
# Recording outcomes
# --------------------------------------------------------------------------
def test_recording_a_win_captures_the_recovery(admin_client):
    appeal = _filed(admin_client)
    response = admin_client.post(
        f"/api/appeals/{appeal['id']}/outcome",
        json={"status": "won", "recovered_amount": 2480.0, "notes": "Overturned on review."},
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["status"] == "won"
    assert body["recovered_amount"] == 2480.0
    assert body["outcome_recorded_at"] is not None
    # Follow-up chasing stops once the payer has decided.
    assert body["payer_response_due_at"] is None


def test_a_win_without_an_amount_is_refused(admin_client):
    """An unquantified win cannot be invoiced or reported. Refuse it."""
    appeal = _filed(admin_client)
    response = admin_client.post(
        f"/api/appeals/{appeal['id']}/outcome", json={"status": "won"}
    )
    assert response.status_code == 400
    assert "recovered amount" in response.json()["detail"].lower()


def test_upheld_records_zero_recovery(admin_client):
    appeal = _filed(admin_client)
    body = admin_client.post(
        f"/api/appeals/{appeal['id']}/outcome",
        json={"status": "upheld", "recovered_amount": 999.0},
    ).json()
    # A loss is a loss regardless of what the caller passed.
    assert body["recovered_amount"] == 0.0


def test_outcome_requires_a_submitted_appeal(admin_client):
    appeal = upload_denial(admin_client)
    response = admin_client.post(
        f"/api/appeals/{appeal['id']}/outcome",
        json={"status": "won", "recovered_amount": 100.0},
    )
    assert response.status_code == 409


def test_pipeline_statuses_are_rejected_as_outcomes(admin_client):
    appeal = _filed(admin_client)
    response = admin_client.post(
        f"/api/appeals/{appeal['id']}/outcome", json={"status": "needs_review"}
    )
    assert response.status_code in (400, 422)


def test_outcome_is_audited_with_the_recovery_figure(admin_client):
    appeal = _filed(admin_client)
    admin_client.post(
        f"/api/appeals/{appeal['id']}/outcome",
        json={"status": "partially_paid", "recovered_amount": 1200.0},
    )
    entries = admin_client.get(
        "/api/audit", params={"action": "appeal.outcome", "resource_id": appeal["id"]}
    ).json()
    assert len(entries) == 1
    assert entries[0]["detail"]["recovered_amount"] == 1200.0
    assert entries[0]["detail"]["outcome"] == "partially_paid"


# --------------------------------------------------------------------------
# Recovery reporting
# --------------------------------------------------------------------------
def test_outcome_stats_drive_the_roi_conversation(admin_client):
    won = _filed(admin_client, "CLM-WON-1")
    admin_client.post(
        f"/api/appeals/{won['id']}/outcome",
        json={"status": "won", "recovered_amount": 2000.0},
    )
    partial = _filed(admin_client, "CLM-PARTIAL-1")
    admin_client.post(
        f"/api/appeals/{partial['id']}/outcome",
        json={"status": "partially_paid", "recovered_amount": 500.0},
    )
    lost = _filed(admin_client, "CLM-LOST-1")
    admin_client.post(f"/api/appeals/{lost['id']}/outcome", json={"status": "upheld"})

    stats = admin_client.get("/api/appeals/outcomes/stats").json()
    assert stats["decided"] == 3
    assert stats["won"] == 1
    assert stats["partially_paid"] == 1
    assert stats["upheld"] == 1
    assert stats["total_recovered"] == 2500.0
    assert stats["win_rate"] == pytest.approx(2 / 3, abs=0.01)
    assert stats["average_recovery"] == 1250.0
    assert stats["recovered_by_payer"][0]["payer_name"] == "UnitedHealthcare"


def test_dashboard_reports_recovery_and_deadline_pressure(admin_client):
    appeal = _filed(admin_client)
    admin_client.post(
        f"/api/appeals/{appeal['id']}/outcome",
        json={"status": "won", "recovered_amount": 2480.0},
    )
    stats = admin_client.get("/api/appeals/stats").json()

    assert stats["total_recovered"] == 2480.0
    assert stats["win_rate"] == 1.0
    assert stats["awaiting_outcome"] == 0
    for key in ("deadlines_expired", "deadlines_critical", "deadlines_urgent"):
        assert key in stats


def test_submitted_appeals_are_counted_as_awaiting_outcome(admin_client):
    _filed(admin_client)
    assert admin_client.get("/api/appeals/stats").json()["awaiting_outcome"] == 1


# --------------------------------------------------------------------------
# Deadlines
# --------------------------------------------------------------------------
def test_deadline_is_resolved_to_a_real_date(admin_client):
    """The letter states a 180-day window; that must become a tracked date."""
    appeal = upload_denial(admin_client)
    assert appeal["appeal_deadline_at"] is not None
    assert appeal["deadline_source"] == "derived"
    assert appeal["days_to_deadline"] is not None
    assert appeal["deadline_risk"] in ("comfortable", "urgent", "critical", "expired")
    assert "180-day window" in appeal["deadline_basis"]


def test_deadline_estimate_is_labelled_as_an_estimate():
    """A guessed deadline must never look like a stated one."""
    from app.services.deadlines import resolve

    resolved = resolve({"denial_date": "2026-03-02", "plan_type": "medicare_advantage"})
    assert resolved.source.value == "derived"
    assert "ESTIMATE" in resolved.basis
    # Medicare Advantage is 60 days, not the 180-day commercial default.
    assert resolved.due_at.date().isoformat() == "2026-05-01"


def test_stated_deadline_beats_a_derived_one():
    from app.services.deadlines import resolve

    resolved = resolve(
        {"appeal_deadline": "2026-06-01", "denial_date": "2026-03-02", "appeal_deadline_days": 30}
    )
    assert resolved.source.value == "stated"
    assert resolved.due_at.date().isoformat() == "2026-06-01"


def test_missing_dates_yield_unknown_not_a_guess():
    from app.services.deadlines import resolve

    resolved = resolve({"payer_name": "Aetna"})
    assert resolved.source.value == "unknown"
    assert resolved.due_at is None


@pytest.mark.parametrize(
    "days,expected",
    [(-1, "expired"), (3, "critical"), (14, "urgent"), (120, "comfortable")],
)
def test_risk_bands(days, expected):
    from app.services.deadlines import risk_band

    due = datetime.now(timezone.utc) + timedelta(days=days, hours=1)
    assert risk_band(due) == expected


# --------------------------------------------------------------------------
# Playbook
# --------------------------------------------------------------------------
def test_playbook_is_empty_until_outcomes_exist(admin_client):
    upload_denial(admin_client)
    assert admin_client.get("/api/appeals/playbook").json() == []


def test_playbook_learns_from_recorded_outcomes(admin_client):
    for index in range(4):
        appeal = _filed(admin_client, f"CLM-PB-{index}")
        outcome = "won" if index < 3 else "upheld"
        admin_client.post(
            f"/api/appeals/{appeal['id']}/outcome",
            json={
                "status": outcome,
                "recovered_amount": 1000.0 if outcome == "won" else None,
            },
        )

    playbook = admin_client.get("/api/appeals/playbook").json()
    assert playbook
    entry = playbook[0]
    assert entry["payer_name"] == "UnitedHealthcare"
    assert entry["denial_category"] == "medical_necessity"
    assert entry["decided"] == 4
    assert entry["won"] == 3
    assert entry["win_rate"] == 0.75
    assert entry["recovered"] == 3000.0


def test_playbook_ignores_thin_history():
    """Two data points is not a win rate. Don't feed noise to the drafter."""
    from app.services.playbook import PlaybookEntry, format_for_prompt

    assert "No outcome history" in format_for_prompt(None)

    entry = PlaybookEntry(
        payer_name="Aetna", denial_category="medical_necessity",
        decided=8, won=1, recovered=500.0,
    )
    text = format_for_prompt(entry)
    assert "8" in text and "Aetna" in text
    # A payer that rarely overturns should steer toward another route.
    assert "peer-to-peer" in text or "external review" in text


def test_playbook_is_tenant_scoped(admin_client):
    from app.services.playbook import build
    from app.db import SessionLocal

    appeal = _filed(admin_client)
    admin_client.post(
        f"/api/appeals/{appeal['id']}/outcome",
        json={"status": "won", "recovered_amount": 100.0},
    )
    with SessionLocal() as db:
        assert build(db, "some-other-clinic") == []


# --------------------------------------------------------------------------
# Peer-to-peer
# --------------------------------------------------------------------------
def test_peer_to_peer_is_trackable(admin_client):
    appeal = upload_denial(admin_client)

    created = admin_client.post(
        f"/api/appeals/{appeal['id']}/peer-to-peer",
        json={"payer_reviewer": "Dr. Alvarez", "reference": "P2P-8891"},
    )
    assert created.status_code == 201
    review = created.json()
    assert review["outcome"] == "pending"

    updated = admin_client.patch(
        f"/api/appeals/{appeal['id']}/peer-to-peer/{review['id']}",
        json={"outcome": "overturned", "completed_at": datetime.now(timezone.utc).isoformat()},
    )
    assert updated.status_code == 200
    assert updated.json()["outcome"] == "overturned"

    detail = admin_client.get(f"/api/appeals/{appeal['id']}").json()
    assert detail["peer_to_peer"][0]["reference"] == "P2P-8891"


def test_peer_to_peer_is_tenant_scoped(admin_client, client):
    appeal = upload_denial(admin_client)
    review = admin_client.post(
        f"/api/appeals/{appeal['id']}/peer-to-peer", json={}
    ).json()

    from fastapi.testclient import TestClient
    from app.main import create_app

    other = TestClient(create_app())
    other.post(
        "/api/auth/register",
        json={
            "clinic_name": "Other Practice",
            "admin_email": "other@example.com",
            "admin_full_name": "Other Admin",
            "admin_password": "another-long-password-9",
        },
    )
    response = other.patch(
        f"/api/appeals/{appeal['id']}/peer-to-peer/{review['id']}",
        json={"outcome": "overturned"},
    )
    assert response.status_code == 404
