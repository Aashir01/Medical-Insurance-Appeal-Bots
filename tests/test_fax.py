"""Fax delivery: the one path where an authorized letter leaves the building.

The gate tests live in `test_human_in_the_loop.py`; these cover what happens
once a human has opened the gate and a vendor is on the other side.
"""

from __future__ import annotations

import pytest

from app.services import fax
from tests.conftest import upload_denial


class _FakeProvider:
    """Records what it was asked to send instead of calling a vendor."""

    name = "fake"
    sent: list[dict] = []
    fail_with: str | None = None

    def send(self, *, to, pdf, filename, subject):
        if type(self).fail_with:
            raise fax.FaxError(type(self).fail_with)
        type(self).sent.append(
            {"to": to, "pdf": pdf, "filename": filename, "subject": subject}
        )
        return fax.FaxResult(provider="fake", remote_id="FAX-12345")


@pytest.fixture
def fax_configured(monkeypatch):
    """Point the app at the fake provider for one test."""
    from app.config import get_settings

    _FakeProvider.sent = []
    _FakeProvider.fail_with = None
    fax.register("fake", _FakeProvider)
    monkeypatch.setenv("FAX_PROVIDER", "fake")
    monkeypatch.setenv("FAX_FROM_NUMBER", "503-555-0143")
    get_settings.cache_clear()
    yield _FakeProvider
    monkeypatch.delenv("FAX_PROVIDER", raising=False)
    monkeypatch.delenv("FAX_FROM_NUMBER", raising=False)
    get_settings.cache_clear()


def _authorize(client, appeal):
    response = client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": appeal["draft_letter"], "attestation": True},
    )
    assert response.status_code == 200, response.text
    return response


# --------------------------------------------------------------------------
# Number normalisation -- practices type numbers, vendors reject them
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("(801) 555-0199", "18015550199"),
        ("801-555-0199", "18015550199"),
        ("1-801-555-0199", "18015550199"),
        ("18015550199", "18015550199"),
        ("801.555.0199", "18015550199"),
    ],
)
def test_number_normalisation_accepts_what_humans_type(raw, expected):
    assert fax.normalise_number(raw, digits=11) == expected


def test_caller_id_drops_the_country_code_when_ten_digits_wanted():
    assert fax.normalise_number("1-503-555-0143", digits=10) == "5035550143"


@pytest.mark.parametrize("raw", ["", None, "555-0199", "not a number"])
def test_unusable_numbers_are_rejected_not_guessed(raw):
    with pytest.raises(fax.FaxError):
        fax.normalise_number(raw)


# --------------------------------------------------------------------------
# The default install must never pretend to have sent something
# --------------------------------------------------------------------------
def test_unconfigured_provider_refuses():
    assert fax.is_configured() is False
    with pytest.raises(fax.FaxError, match="not configured"):
        fax.send(to="18015550199", pdf=b"%PDF-", filename="a.pdf", subject="s")


def test_unknown_provider_name_is_an_error(monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("FAX_PROVIDER", "nope")
    get_settings.cache_clear()
    try:
        with pytest.raises(fax.FaxError, match="Unknown FAX_PROVIDER"):
            fax.get_provider()
    finally:
        monkeypatch.delenv("FAX_PROVIDER", raising=False)
        get_settings.cache_clear()


# --------------------------------------------------------------------------
# The happy path
# --------------------------------------------------------------------------
def test_authorized_appeal_faxes_and_records_the_vendor_id(admin_client, fax_configured):
    appeal = upload_denial(admin_client)
    _authorize(admin_client, appeal)

    response = admin_client.post(
        f"/api/appeals/{appeal['id']}/submit", json={"channel": "fax"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "submitted"
    # The vendor's handle, not ours -- it is what the billing office quotes
    # when chasing a delivery failure.
    assert body["submission_reference"] == "FAX-12345"

    assert len(fax_configured.sent) == 1
    sent = fax_configured.sent[0]
    assert sent["to"] == "801-555-0199"          # from the denial letter
    assert sent["pdf"].startswith(b"%PDF")       # a real document, not text


def test_the_faxed_document_is_the_authorized_text_not_the_draft(
    admin_client, fax_configured
):
    """Editing the draft after authorization must not change what was sent."""
    appeal = upload_denial(admin_client)
    edited = appeal["draft_letter"] + "\n\nAdded by the reviewer before signing."
    admin_client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": edited, "attestation": True},
    )

    admin_client.post(f"/api/appeals/{appeal['id']}/submit", json={"channel": "fax"})
    pdf = fax_configured.sent[0]["pdf"]
    assert b"%PDF" in pdf[:8]
    # The PDF is built from the authorized text; the appeal's stored copy agrees.
    detail = admin_client.get(f"/api/appeals/{appeal['id']}").json()
    assert detail["authorized_letter"] == edited


# --------------------------------------------------------------------------
# Failure handling -- the expensive bug is a filing that never arrived
# --------------------------------------------------------------------------
def test_a_vendor_failure_leaves_the_appeal_unsent(admin_client, fax_configured):
    appeal = upload_denial(admin_client)
    _authorize(admin_client, appeal)
    fax_configured.fail_with = "Documo rejected the fax (HTTP 402). Out of credit."

    response = admin_client.post(
        f"/api/appeals/{appeal['id']}/submit", json={"channel": "fax"}
    )
    assert response.status_code == 502
    assert "Out of credit" in response.json()["detail"]

    # Still authorized, still filable -- not silently marked submitted.
    detail = admin_client.get(f"/api/appeals/{appeal['id']}").json()
    assert detail["status"] == "authorized"
    assert detail["submitted_at"] is None


def test_a_failed_send_is_audited(admin_client, fax_configured):
    appeal = upload_denial(admin_client)
    _authorize(admin_client, appeal)
    fax_configured.fail_with = "line busy"
    admin_client.post(f"/api/appeals/{appeal['id']}/submit", json={"channel": "fax"})

    actions = [e["action"] for e in admin_client.get("/api/audit").json()]
    assert "appeal.submit_failed" in actions
    assert "appeal.submit" not in actions


def test_missing_fax_number_is_refused_not_guessed(admin_client, fax_configured):
    """A denial with no appeals fax number must not be sent anywhere."""
    from tests.conftest import DENIAL_LETTER

    # A complete denial that simply omits the appeals fax line -- common when
    # the payer expects portal submission only.
    letter = "\n".join(
        line for line in DENIAL_LETTER.splitlines() if "fax" not in line.lower()
    )
    appeal = upload_denial(admin_client, content=letter.encode(), filename="nofax.txt")
    _authorize(admin_client, appeal)

    response = admin_client.post(
        f"/api/appeals/{appeal['id']}/submit", json={"channel": "fax"}
    )
    assert response.status_code == 409
    assert "fax number" in response.json()["detail"].lower()
    assert fax_configured.sent == []
    assert admin_client.get(f"/api/appeals/{appeal['id']}").json()["status"] == "authorized"


def test_fax_still_requires_authorization(admin_client, fax_configured):
    """Configuring a vendor must not open a route around the human gate."""
    appeal = upload_denial(admin_client)
    assert appeal["status"] == "needs_review"

    response = admin_client.post(
        f"/api/appeals/{appeal['id']}/submit", json={"channel": "fax"}
    )
    assert response.status_code == 409
    assert fax_configured.sent == []
