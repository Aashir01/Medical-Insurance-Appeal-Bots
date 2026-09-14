"""The support bundle must be safe to email to a software vendor.

That is not a nicety. Self-hosted software sits outside HIPAA's
business-associate definition only while the vendor has no access to PHI, and
"send me your logs" is how that position is usually lost. So this test seeds a
database with realistic patient data, builds a bundle, and fails if any of it
comes back.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

from tests.conftest import upload_denial

_SPEC = importlib.util.spec_from_file_location(
    "support_bundle", Path(__file__).resolve().parent.parent / "scripts" / "support_bundle.py"
)
bundle_mod = importlib.util.module_from_spec(_SPEC)
sys.modules["support_bundle"] = bundle_mod
_SPEC.loader.exec_module(bundle_mod)


DENIAL = """UnitedHealthcare
NOTICE OF ADVERSE BENEFIT DETERMINATION
Date: 2026-03-02

Patient: Marcus Ellery
Member ID: UHC884120397
Claim Number: CLM2026030418
Provider NPI: 1234567890
Billed Amount: $2,480.00
Appeals Fax: 801-555-0199

REASON FOR DENIAL: not medically necessary. Denial Code: 50
An appeal must be submitted in writing within 180 days of this notice.
"""

#: Everything in the letter that must never reach a vendor.
SECRETS = [
    "Marcus Ellery", "Ellery", "UHC884120397", "CLM2026030418",
    "1234567890", "medically necessary", "2,480.00",
]


def test_bundle_contains_no_patient_data(admin_client):
    appeal = upload_denial(admin_client, content=DENIAL.encode(), filename="real.txt")
    admin_client.post(
        f"/api/appeals/{appeal['id']}/authorize",
        json={"letter": appeal["draft_letter"], "attestation": True},
    )
    admin_client.post(f"/api/appeals/{appeal['id']}/submit", json={"channel": "download"})

    text = json.dumps(bundle_mod.collect(), default=str)
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked into the support bundle"


def test_bundle_still_says_something_useful(admin_client):
    """A bundle that leaks nothing but also diagnoses nothing is not worth sending."""
    upload_denial(admin_client, content=DENIAL.encode(), filename="real.txt")
    bundle = bundle_mod.collect()

    assert bundle["row_counts"]["appeals"] >= 1
    assert bundle["appeals_by_status"]                     # the pipeline's shape
    assert bundle["jobs"]["by_kind"]                       # what the worker ran
    assert "appeal.upload" in bundle["audit_actions"]      # activity, not content
    assert bundle["database"]["schema_current"] is True
    assert bundle["packages"]["fastapi"]


def test_secrets_are_reported_as_present_never_as_values(admin_client):
    bundle = bundle_mod.collect()
    presence = bundle["secrets_present"]
    assert set(presence.values()) <= {True, False}
    assert "session_secret" in presence
    # The database URL can name a host and credentials; only its dialect ships.
    assert bundle["database"]["dialect"] in ("sqlite", "postgresql+psycopg", "postgresql")
    text = json.dumps(bundle, default=str)
    from app.config import get_settings

    assert get_settings().session_secret not in text


def test_the_scan_catches_a_free_text_field_someone_adds_later():
    """The guarantee has to survive a future contributor."""
    clean = {"row_counts": {"appeals": 3}, "jobs": {"by_kind": {"appeal.process": 3}}}
    assert bundle_mod.scan_for_phi(clean) == []

    leaky = dict(clean, last_error="ValueError: could not parse 'Marcus Ellery, DOB ...'")
    assert bundle_mod.scan_for_phi(leaky)

    wordy = dict(clean, notes="x" * 400)
    assert bundle_mod.scan_for_phi(wordy)


def test_a_real_bundle_passes_its_own_scan(admin_client):
    upload_denial(admin_client, content=DENIAL.encode(), filename="real.txt")
    assert bundle_mod.scan_for_phi(bundle_mod.collect()) == []
