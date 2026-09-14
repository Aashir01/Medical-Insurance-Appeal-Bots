"""De-identification: the tool that makes a pilot's data ask clean.

These tests exist because this code is the only thing standing between a real
patient's name and an eval case that gets copied onto a laptop. A regression
here is a breach, not a bug, so the assertions are about what must NOT survive.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "deidentify", Path(__file__).resolve().parent.parent / "scripts" / "deidentify.py"
)
deid = importlib.util.module_from_spec(_SPEC)
sys.modules["deidentify"] = deid
_SPEC.loader.exec_module(deid)


LETTER = """Aetna Better Health
PO Box 14020, Lexington, KY 40512

NOTICE OF ADVERSE BENEFIT DETERMINATION
Date: 2026-03-02

Patient: Marcus Ellery
Member ID: W123456789
Claim Number: CLM2026030418
MRN: 88213004
Provider NPI: 1234567890
SSN: 412-88-9931
Phone: (503) 555-0143
Email: marcus.ellery@gmail.com
Date of Service: 2026-02-11
CPT: 64483
Diagnosis: M54.16
Denial Code: 50
Billed Amount: $2,480.00

Appeal within 180 days. Portal: https://provider.aetna.example/appeals
"""

IDENTIFIERS = [
    "Marcus Ellery", "W123456789", "CLM2026030418", "88213004",
    "1234567890", "412-88-9931", "555-0143", "marcus.ellery@gmail.com",
]


def test_no_identifier_survives():
    clean, report = deid.deidentify(LETTER)
    for value in IDENTIFIERS:
        assert value not in clean, f"{value!r} survived de-identification"
    assert report.counts()


def test_clinical_content_is_preserved():
    """Safe Harbor removes identifiers, not diagnoses.

    Stripping the CPT and ICD codes would make the letter useless for scoring
    an extractor, and they are not identifiers.
    """
    clean, _ = deid.deidentify(LETTER)
    assert "64483" in clean          # CPT
    assert "M54.16" in clean         # ICD-10
    assert "Denial Code: 50" in clean
    assert "180 days" in clean
    assert "Aetna Better Health" in clean   # the payer is not a patient


def test_surrogates_keep_the_shape_so_the_eval_still_tests_something():
    clean, report = deid.deidentify(LETTER)
    claim = next(f for f in report.findings if f.kind == "claim_number")
    assert len(claim.surrogate) == len(claim.original)
    assert claim.surrogate != claim.original
    assert claim.surrogate in clean

    npi = next(f for f in report.findings if f.kind == "npi")
    assert npi.surrogate.isdigit() and len(npi.surrogate) == 10


def test_the_same_letter_always_produces_the_same_surrogates():
    """Re-running the tool must not churn a committed eval set."""
    first, _ = deid.deidentify(LETTER)
    second, _ = deid.deidentify(LETTER)
    assert first == second


def test_each_letter_gets_its_own_surrogate_stream():
    """Two letters must not be de-identified into the same fake identifiers.

    Asserted across the whole mapping rather than on one draw: the name pool is
    small enough that two documents landing on the same fake name is ordinary
    luck, and a test that fails on luck teaches people to re-run it.
    """
    other = LETTER.replace("Marcus Ellery", "Dana Whitfield").replace("64483", "27447")
    _, ra = deid.deidentify(LETTER)
    _, rb = deid.deidentify(other)

    def mapping(report):
        return {(f.kind, f.surrogate) for f in report.findings}

    shared = mapping(ra) & mapping(rb)
    # The constant surrogates (a fixed placeholder URL, a truncated ZIP) are
    # meant to collide; the identifier-shaped ones are not.
    interesting = {k for k in shared if k[0] in {"ssn", "email", "mrn", "member_id",
                                                 "claim_number", "npi", "phone"}}
    assert not interesting, f"surrogates reused across documents: {interesting}"


def test_safe_harbor_mode_reduces_dates_to_the_year():
    clean, _ = deid.deidentify(LETTER, shift_dates=False)
    assert "2026-03-02" not in clean
    assert "2026-02-11" not in clean
    assert "2026" in clean


def test_date_shifting_preserves_the_interval_that_drives_deadlines():
    """A filing window is a difference between dates, so the difference must survive."""
    clean, report = deid.deidentify(LETTER, shift_dates=True)
    shifted = {f.original: f.surrogate for f in report.findings if f.kind == "date"}
    denial = date.fromisoformat(shifted["2026-03-02"])
    service = date.fromisoformat(shifted["2026-02-11"])
    assert (denial - service).days == (date(2026, 3, 2) - date(2026, 2, 11)).days
    assert "2026-03-02" not in clean


def test_phone_surrogates_use_the_reserved_fiction_range():
    """A surrogate that dials a real stranger is worse than the original."""
    _, report = deid.deidentify(LETTER)
    for finding in report.findings:
        if finding.kind == "phone":
            assert "555-01" in finding.surrogate


@pytest.mark.parametrize(
    "raw,digits",
    [("2026-03-02", 10), ("03/02/2026", 10)],
)
def test_both_common_date_formats_are_caught(raw, digits):
    text = f"Date of Service: {raw}\n"
    clean, report = deid.deidentify(text)
    assert raw not in clean
    assert any(f.kind == "date" for f in report.findings)


def test_a_letter_with_nothing_to_find_is_reported_as_such():
    """Silence must be visible: an empty report is the operator's cue to read it."""
    clean, report = deid.deidentify("The claim was denied as not medically necessary.\n")
    assert report.counts() == {}
    assert clean.strip()
