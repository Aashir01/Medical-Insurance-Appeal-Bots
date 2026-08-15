"""Rule-based fallbacks powering ``DeterministicProvider``.

This is regex and templating, not intelligence. Its purpose is to let the whole
system -- upload, pipeline, review UI, authorization gate, export -- run offline
in tests, CI, and demos without an API key and without transmitting PHI.
"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

from pydantic import BaseModel

from app.agents.schemas import AppealAudit, DenialExtraction

# --------------------------------------------------------------------------
# Patterns
# --------------------------------------------------------------------------
# Longest label alternative first: "Claim Number:" must not match on bare
# "claim" and then capture the word "Number" as the value.
_PATTERNS = {
    "claim_number": r"claim(?:\s*(?:number|no\.?|id|#))?\s*[:#]\s*([A-Z0-9][A-Z0-9\-]{4,})",
    "member_id": r"(?:member|subscriber|policy)\s*(?:id|number|no\.?|#)\s*[:#]?\s*([A-Z0-9][A-Z0-9\-]{4,})",
    "group_number": r"group\s*(?:number|no\.?|#)\s*[:#]?\s*([A-Z0-9][A-Z0-9\-]{3,})",
    # Same-line only: \s+ would run across the newline into the next label.
    "patient_name": r"(?:patient|member)(?:[ \t]*name)?[ \t]*:[ \t]*([A-Z][A-Za-z.'\-]+(?:[ \t]+[A-Z][A-Za-z.'\-]+){0,3})",
    "provider_npi": r"\bNPI\s*[:#]?\s*(\d{10})\b",
    "appeal_fax": r"fax\s*[:#]?\s*(\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4})",
}

_DENIAL_CODE_RE = re.compile(r"\b(?:CARC|RARC|denial\s+code|reason\s+code)\s*[:#]?\s*([A-Z]{0,3}\d{1,3})\b", re.I)
_CPT_RE = re.compile(r"\b(?:CPT|HCPCS)\s*[:#]?\s*([0-9]{5}|[A-Z][0-9]{4})\b", re.I)
_ICD_RE = re.compile(r"\b([A-TV-Z][0-9][0-9AB](?:\.[0-9A-Z]{1,4})?)\b")
_MONEY_RE = re.compile(r"\$\s?([0-9][0-9,]*(?:\.[0-9]{2})?)")
_DATE_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|"
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},?\s+\d{4})\b",
    re.I,
)
_DEADLINE_DAYS_RE = re.compile(r"within\s+(\d{1,3})\s+(?:calendar\s+|business\s+)?days", re.I)

_PAYERS = [
    "UnitedHealthcare", "United Healthcare", "Aetna", "Cigna", "Humana",
    "Anthem Blue Cross", "Anthem", "Blue Cross Blue Shield", "Blue Shield",
    "Kaiser Permanente", "Centene", "Molina Healthcare", "Oscar Health",
    "Medicare", "Medicaid", "Tricare",
]

_CATEGORY_SIGNALS: list[tuple[str, tuple[str, ...]]] = [
    ("prior_authorization", ("prior authorization", "preauthorization", "pre-authorization", "no authorization on file")),
    ("experimental_investigational", ("experimental", "investigational", "unproven")),
    ("medical_necessity", ("not medically necessary", "medical necessity", "does not meet criteria", "not reasonable and necessary")),
    ("timely_filing", ("timely filing", "filing limit", "submitted after")),
    ("out_of_network", ("out of network", "out-of-network", "non-participating")),
    ("coding_bundling", ("bundled", "incidental", "inclusive to", "unbundl", "modifier", "coding error")),
    ("eligibility", ("not eligible", "coverage terminated", "not covered under", "ineligible")),
    ("duplicate_claim", ("duplicate claim", "previously processed", "duplicate submission")),
    ("documentation", ("insufficient documentation", "records not received", "additional information required")),
]

_ARGUMENTS: dict[str, list[str]] = {
    "medical_necessity": [
        "The treating provider's clinical judgment and the documented record establish medical necessity under the plan's own criteria.",
        "The payer's determination does not identify which specific criterion was unmet or which reviewer applied it.",
        "Conservative or first-line alternatives were tried and documented before this service was ordered.",
    ],
    "prior_authorization": [
        "Authorization was obtained, or the service met an urgent/emergent exception to the authorization requirement.",
        "A retrospective authorization review is warranted where the clinical indication is documented.",
    ],
    "experimental_investigational": [
        "The service is supported by peer-reviewed literature and specialty-society guidance, and is not investigational for this indication.",
        "The plan's own policy language does not exclude this indication.",
    ],
    "timely_filing": [
        "The claim was submitted within the filing window; proof of timely submission is attached.",
        "Good-cause circumstances toll the filing deadline.",
    ],
    "out_of_network": [
        "Network-adequacy provisions require in-network cost-sharing where no participating provider was reasonably available.",
        "The service was emergent, triggering the plan's emergency-services obligations.",
    ],
    "coding_bundling": [
        "The service was distinct and separately reportable; the appropriate modifier and documentation support separate payment.",
    ],
    "eligibility": [
        "The patient was an active, eligible member on the date of service; eligibility verification is attached.",
    ],
    "documentation": [
        "The requested documentation is enclosed with this appeal.",
    ],
}

_EVIDENCE: dict[str, list[str]] = {
    "medical_necessity": [
        "Office/progress notes covering the date of service",
        "Documentation of failed conservative therapy",
        "Relevant imaging or diagnostic results",
        "Letter of medical necessity from the treating provider",
    ],
    "prior_authorization": [
        "Authorization request and any reference number",
        "Payer call log (date, time, representative)",
        "Documentation of urgency, if applicable",
    ],
    "experimental_investigational": [
        "Peer-reviewed literature supporting the indication",
        "Applicable specialty-society guideline",
    ],
    "timely_filing": [
        "Clearinghouse acceptance report or EDI acknowledgement",
        "Original claim submission record",
    ],
    "coding_bundling": ["Operative or procedure note supporting separate reporting"],
    "eligibility": ["Eligibility verification for the date of service"],
    "documentation": ["The specific records the payer requested"],
}


# --------------------------------------------------------------------------
# Entry points
# --------------------------------------------------------------------------
def build(schema: type[BaseModel], prompt: str) -> dict[str, Any]:
    if schema is DenialExtraction:
        return _extract(_tag(prompt, "document"))
    if schema is AppealAudit:
        return _audit(_json_tag(prompt, "extraction"))
    raise NotImplementedError(f"No deterministic implementation for {schema.__name__}")


def _tag(text: str, name: str) -> str:
    match = re.search(rf"<{name}>\n?(.*?)\n?</{name}>", text, re.S)
    return match.group(1) if match else text


def _json_tag(text: str, name: str) -> dict[str, Any]:
    try:
        return json.loads(_tag(text, name))
    except json.JSONDecodeError:
        return {}


def _first(pattern: str, text: str) -> str | None:
    match = re.search(pattern, text, re.I)
    return match.group(1).strip() if match else None


# --------------------------------------------------------------------------
# Agent 1 (deterministic)
# --------------------------------------------------------------------------
def _extract(text: str) -> dict[str, Any]:
    lower = text.lower()

    payer = next((p for p in _PAYERS if p.lower() in lower), None)
    category = next(
        (cat for cat, signals in _CATEGORY_SIGNALS if any(s in lower for s in signals)),
        "other",
    )

    codes = sorted({m.group(1).upper() for m in _DENIAL_CODE_RE.finditer(text)})
    cpts = sorted({m.group(1).upper() for m in _CPT_RE.finditer(text)})
    icds = sorted({m.group(1).upper() for m in _ICD_RE.finditer(text)})[:10]
    amounts = [float(m.group(1).replace(",", "")) for m in _MONEY_RE.finditer(text)]
    dates = [m.group(1) for m in _DATE_RE.finditer(text)]

    reason = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        low = stripped.lower()
        if any(
            marker in low
            for marker in ("reason for denial", "denial reason", "we have denied", "is denied", "not medically necessary", "determination:")
        ):
            reason = stripped[:600]
            break

    deadline_days = _DEADLINE_DAYS_RE.search(text)

    is_denial = any(
        term in lower
        for term in (
            "denial",
            "denied",
            "adverse determination",
            "adverse benefit determination",
            "not covered",
            "non-covered",
            "not medically necessary",
            "unable to approve",
            "does not meet",
        )
    )

    filled = sum(
        1 for v in (payer, codes, reason, _first(_PATTERNS["claim_number"], text)) if v
    )

    return {
        "payer_name": payer,
        "plan_name": None,
        "plan_type": "medicare_advantage" if "medicare" in lower else "unknown",
        "claim_number": _first(_PATTERNS["claim_number"], text),
        "member_id": _first(_PATTERNS["member_id"], text),
        "group_number": _first(_PATTERNS["group_number"], text),
        "patient_name": _first(_PATTERNS["patient_name"], text),
        "patient_dob": None,
        "provider_name": None,
        "provider_npi": _first(_PATTERNS["provider_npi"], text),
        "denial_date": dates[0] if dates else None,
        "denial_codes": codes,
        "denial_reason_verbatim": reason,
        "denial_category": category,
        "diagnosis_codes": icds,
        "service_lines": [
            {
                "cpt_code": cpt,
                "description": None,
                "date_of_service": dates[1] if len(dates) > 1 else None,
                "billed_amount": amounts[0] if amounts else None,
                "denied_amount": None,
            }
            for cpt in cpts[:5]
        ],
        "total_billed_amount": max(amounts) if amounts else None,
        "appeal_deadline": None,
        "appeal_deadline_days": int(deadline_days.group(1)) if deadline_days else None,
        "appeal_address": None,
        "appeal_fax": _first(_PATTERNS["appeal_fax"], text),
        "is_denial_letter": is_denial,
        "extraction_notes": (
            "Generated by the offline deterministic extractor (regex-based). "
            "Field coverage is limited; verify every value against the source document."
        ),
        "confidence": round(min(0.25 + 0.15 * filled, 0.8), 2),
    }


# --------------------------------------------------------------------------
# Agent 2 (deterministic)
# --------------------------------------------------------------------------
def _audit(extraction: dict[str, Any]) -> dict[str, Any]:
    missing: list[dict[str, str]] = []

    def flag(field: str, severity: str, why: str, how: str) -> None:
        missing.append(
            {"field": field, "severity": severity, "why_it_matters": why, "how_to_resolve": how}
        )

    if not extraction.get("claim_number"):
        flag(
            "claim_number",
            "blocking",
            "Payers route appeals by claim number; without it the appeal cannot be matched to the claim.",
            "Pull the claim number from the EOB or the practice management system.",
        )
    if not extraction.get("payer_name"):
        flag(
            "payer_name",
            "blocking",
            "The appeal cannot be addressed without knowing the payer.",
            "Confirm the payer from the denial letterhead.",
        )
    if not extraction.get("member_id"):
        flag(
            "member_id",
            "important",
            "Member ID is required on most payer appeal forms.",
            "Copy the member ID from the patient's insurance card.",
        )
    if not extraction.get("denial_reason_verbatim"):
        flag(
            "denial_reason_verbatim",
            "important",
            "An appeal that does not answer the payer's stated reason is usually upheld.",
            "Locate the determination paragraph on the denial letter.",
        )
    if not extraction.get("denial_codes"):
        flag(
            "denial_codes",
            "minor",
            "The CARC/RARC code identifies the exact adjudication rule applied.",
            "Check the remittance advice for the adjustment reason code.",
        )

    category = extraction.get("denial_category") or "other"
    days = extraction.get("appeal_deadline_days")
    if extraction.get("appeal_deadline") or days:
        risk = "urgent" if (days or 999) <= 30 else "comfortable"
    else:
        risk = "unknown"
        flag(
            "appeal_deadline",
            "important",
            "Missing the filing deadline forfeits the appeal regardless of merit.",
            "Check the payer's appeal window for this plan type and calendar it.",
        )

    level = "peer_to_peer" if category == "medical_necessity" else "first_level_internal"

    return {
        "ready_to_draft": not any(m["severity"] == "blocking" for m in missing),
        "missing_items": missing,
        "strongest_arguments": _ARGUMENTS.get(
            category,
            ["The determination does not adequately explain the basis for denial under the plan terms."],
        ),
        "recommended_appeal_level": level,
        "deadline_risk": risk,
        "evidence_to_attach": _EVIDENCE.get(category, ["Complete medical records for the date of service"]),
        "summary": (
            f"Offline review of a {category.replace('_', ' ')} denial"
            f"{' from ' + extraction['payer_name'] if extraction.get('payer_name') else ''}. "
            f"{len(missing)} item(s) flagged. Deadline risk: {risk}."
        ),
    }


# --------------------------------------------------------------------------
# Agent 3 (deterministic)
# --------------------------------------------------------------------------
def compose_letter(prompt: str) -> str:
    extraction = _json_tag(prompt, "extraction")
    audit = _json_tag(prompt, "appeal_review")
    practice = _tag(prompt, "practice")
    authorities = _tag(prompt, "retrieved_authorities")

    payer = extraction.get("payer_name") or "[PAYER NAME]"
    claim = extraction.get("claim_number") or "[CLAIM NUMBER]"
    member = extraction.get("member_id") or "[MEMBER ID]"
    patient = extraction.get("patient_name") or "[PATIENT NAME]"
    dos = "[DATE OF SERVICE]"
    for line in extraction.get("service_lines") or []:
        if line.get("date_of_service"):
            dos = line["date_of_service"]
            break

    arguments = audit.get("strongest_arguments") or [
        "The determination does not adequately explain the basis for denial."
    ]
    evidence = audit.get("evidence_to_attach") or ["Complete medical records for the date of service"]

    citation_lines = [
        line.strip() for line in authorities.splitlines() if line.strip().startswith("[")
    ]

    body_arguments = "\n\n".join(f"{i}. {arg}" for i, arg in enumerate(arguments, start=1))
    enclosures = "\n".join(f"  - {item}" for item in evidence)
    citations_block = (
        "\n".join(f"  {c}" for c in citation_lines[:5])
        if citation_lines
        else "  [No policy excerpts were retrieved for this denial.]"
    )

    reason = extraction.get("denial_reason_verbatim") or "[PAYER'S STATED REASON]"

    return f"""\
{date.today().isoformat()}

{payer}
Appeals Department
{extraction.get("appeal_address") or "[APPEALS ADDRESS]"}

RE: Request for Appeal of Adverse Determination
    Patient:        {patient}
    Member ID:      {member}
    Claim Number:   {claim}
    Date of Service:{dos}

To the Appeals Review Committee:

This letter is submitted on behalf of the above-referenced patient to appeal the
denial of the claim identified above. The practice respectfully requests that
{payer} overturn its determination and process the claim for payment.

The determination stated: "{reason}"

The practice appeals on the following grounds:

{body_arguments}

Supporting authority:
{citations_block}

The clinical record supporting this appeal is enclosed:
{enclosures}

Please direct any questions regarding this appeal to the practice at the contact
information below. The practice requests written confirmation of receipt and a
written determination within the timeframe required by the plan and applicable
law.

Sincerely,


_______________________________
[TREATING PROVIDER NAME], [CREDENTIALS]
[NPI]
{practice.strip()}

Enclosures: as listed above

--------------------------------------------------------------------------
DRAFT -- generated offline by the deterministic engine. Requires review and
authorization by a licensed clinician before submission.
--------------------------------------------------------------------------
"""
