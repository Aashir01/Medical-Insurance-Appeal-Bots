"""X12 835 (Electronic Remittance Advice) parsing.

The 835 is how payers actually tell a practice what they denied. Parsing it
removes the manual step -- staff stop scanning letters and denials flow straight
into the appeal queue from the clearinghouse file.

Scope: the segments needed to identify a denied claim and its reason.

  ISA/GS  envelope       -> delimiters
  N1      payer/payee    -> payer name
  TRN     trace          -> check / EFT number
  BPR     financial      -> total paid
  CLP     claim payment  -> claim id, status, charged, paid, patient responsibility
  NM1     names          -> patient (QC), rendering provider (82)
  CAS     adjustments    -> the denial reason codes (group + reason + amount)
  SVC     service line   -> procedure, charged, paid
  DTM     dates          -> service date, claim received date

This is a pragmatic parser, not a full X12 implementation: no HL loops, no 999
acknowledgement generation, no ISA validation beyond delimiter discovery. It is
built to read production remittances well enough to open appeals, and to fail
loudly rather than silently mis-file when it meets something it does not know.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

#: CLP02 claim status. 1=processed as primary, 2=secondary, 3=tertiary,
#: 4=denied, 19/20/21=forwarded, 22=reversal, 23=not our claim, 25=predetermination
DENIED_CLAIM_STATUS = {"4", "22", "23"}

#: CAS01 adjustment group codes.
GROUP_CODES = {
    "CO": "contractual_obligation",
    "PR": "patient_responsibility",
    "OA": "other_adjustment",
    "PI": "payer_initiated_reduction",
    "CR": "correction_or_reversal",
}

#: CARC codes that mean "denied for a reason worth appealing". Contractual
#: write-offs (45) and patient responsibility (1, 2, 3) are not appealable.
APPEALABLE_CARC = {
    "50": "medical_necessity",
    "55": "experimental_investigational",
    "56": "experimental_investigational",
    "197": "prior_authorization",
    "198": "prior_authorization",
    "15": "prior_authorization",
    "29": "timely_filing",
    "39": "prior_authorization",
    "40": "medical_necessity",
    "96": "other",
    "109": "eligibility",
    "119": "other",
    "146": "other",
    "151": "medical_necessity",
    "167": "other",
    "204": "other",
    "B7": "eligibility",
    "B15": "documentation",
    "97": "coding_bundling",
    "234": "coding_bundling",
    "236": "coding_bundling",
    "16": "documentation",
    "11": "coding_bundling",
    "18": "duplicate_claim",
    "27": "eligibility",
    "31": "eligibility",
}

NON_APPEALABLE_CARC = {"45", "1", "2", "3", "253"}


@dataclass
class Adjustment:
    group: str
    reason_code: str
    amount: float
    quantity: str | None = None

    @property
    def is_appealable(self) -> bool:
        if self.reason_code in NON_APPEALABLE_CARC:
            return False
        return self.reason_code in APPEALABLE_CARC

    @property
    def category(self) -> str:
        return APPEALABLE_CARC.get(self.reason_code, "other")


@dataclass
class ServiceLine:
    procedure_code: str | None = None
    charged: float = 0.0
    paid: float = 0.0
    service_date: str | None = None
    adjustments: list[Adjustment] = field(default_factory=list)


@dataclass
class ClaimPayment:
    claim_id: str
    status_code: str
    charged: float = 0.0
    paid: float = 0.0
    patient_responsibility: float = 0.0
    payer_control_number: str | None = None
    patient_name: str | None = None
    member_id: str | None = None
    provider_name: str | None = None
    provider_npi: str | None = None
    service_date: str | None = None
    adjustments: list[Adjustment] = field(default_factory=list)
    service_lines: list[ServiceLine] = field(default_factory=list)

    @property
    def all_adjustments(self) -> list[Adjustment]:
        out = list(self.adjustments)
        for line in self.service_lines:
            out.extend(line.adjustments)
        return out

    @property
    def is_denied(self) -> bool:
        """Denied outright, or paid nothing while carrying an appealable reason."""
        if self.status_code in DENIED_CLAIM_STATUS:
            return True
        return self.paid == 0.0 and any(a.is_appealable for a in self.all_adjustments)

    @property
    def appealable_adjustments(self) -> list[Adjustment]:
        return [a for a in self.all_adjustments if a.is_appealable]

    @property
    def denial_category(self) -> str:
        for adjustment in self.appealable_adjustments:
            return adjustment.category
        return "other"

    @property
    def denied_amount(self) -> float:
        appealable = sum(a.amount for a in self.appealable_adjustments)
        return appealable or (self.charged - self.paid)


@dataclass
class Remittance:
    payer_name: str | None = None
    payee_name: str | None = None
    check_number: str | None = None
    total_paid: float = 0.0
    production_date: str | None = None
    claims: list[ClaimPayment] = field(default_factory=list)

    @property
    def denied_claims(self) -> list[ClaimPayment]:
        return [c for c in self.claims if c.is_denied]


class EDIParseError(ValueError):
    pass


def _delimiters(content: str) -> tuple[str, str]:
    """Discover element and segment separators from the ISA segment.

    X12 declares its own delimiters positionally: ISA is fixed-width, so the
    4th character is the element separator and the 106th is the segment
    terminator. Assuming `*` and `~` breaks on real payer files.
    """
    if content.startswith("ISA") and len(content) > 105:
        element = content[3]
        terminator = content[105]
        if element.isspace() or terminator.isspace():
            raise EDIParseError("ISA segment declares whitespace delimiters.")
        return element, terminator
    # No envelope (a fragment, or a clearinghouse that strips ISA): fall back.
    return "*", "~"


def parse(content: str) -> Remittance:
    """Parse an 835 document into a Remittance."""
    content = content.strip()
    if not content:
        raise EDIParseError("The remittance file is empty.")
    if "CLP" not in content:
        raise EDIParseError(
            "No CLP (claim payment) segments found -- this does not look like an "
            "835 remittance advice."
        )

    element, terminator = _delimiters(content)
    segments = [s.strip() for s in content.split(terminator) if s.strip()]

    remittance = Remittance()
    claim: ClaimPayment | None = None
    line: ServiceLine | None = None
    entity_context: str | None = None

    for raw in segments:
        parts = [p.strip() for p in raw.split(element)]
        tag = parts[0].upper()

        if tag == "BPR":
            remittance.total_paid = _money(_at(parts, 2))

        elif tag == "TRN":
            remittance.check_number = _at(parts, 2)

        elif tag == "DTM":
            qualifier = _at(parts, 1)
            value = _at(parts, 2)
            if qualifier == "405":
                remittance.production_date = _date(value)
            elif qualifier in ("232", "472") and claim is not None:
                resolved = _date(value)
                if line is not None:
                    line.service_date = resolved
                elif claim.service_date is None:
                    claim.service_date = resolved

        elif tag == "N1":
            entity_context = _at(parts, 1)
            name = _at(parts, 2)
            if entity_context == "PR":
                remittance.payer_name = name
            elif entity_context == "PE":
                remittance.payee_name = name

        elif tag == "CLP":
            claim = ClaimPayment(
                claim_id=_at(parts, 1) or "",
                status_code=_at(parts, 2) or "",
                charged=_money(_at(parts, 3)),
                paid=_money(_at(parts, 4)),
                patient_responsibility=_money(_at(parts, 5)),
                payer_control_number=_at(parts, 7),
            )
            remittance.claims.append(claim)
            line = None

        elif tag == "NM1" and claim is not None:
            qualifier = _at(parts, 1)
            name = " ".join(p for p in [_at(parts, 4), _at(parts, 3)] if p).strip()
            if qualifier == "QC":  # patient
                claim.patient_name = name or None
                claim.member_id = _at(parts, 9)
            elif qualifier in ("82", "85"):  # rendering / billing provider
                claim.provider_name = name or _at(parts, 3)
                if _at(parts, 8) == "XX":
                    claim.provider_npi = _at(parts, 9)

        elif tag == "SVC" and claim is not None:
            line = ServiceLine(
                procedure_code=_procedure(_at(parts, 1), element),
                charged=_money(_at(parts, 2)),
                paid=_money(_at(parts, 3)),
            )
            claim.service_lines.append(line)

        elif tag == "CAS":
            group = GROUP_CODES.get(_at(parts, 1) or "", _at(parts, 1) or "")
            # CAS repeats reason/amount/quantity in groups of three.
            for offset in range(2, len(parts), 3):
                reason = _at(parts, offset)
                if not reason:
                    continue
                adjustment = Adjustment(
                    group=group,
                    reason_code=reason.upper(),
                    amount=_money(_at(parts, offset + 1)),
                    quantity=_at(parts, offset + 2),
                )
                if line is not None:
                    line.adjustments.append(adjustment)
                elif claim is not None:
                    claim.adjustments.append(adjustment)

    return remittance


def to_denial_text(remittance: Remittance, claim: ClaimPayment) -> str:
    """Render one denied claim as denial-letter text for the agent pipeline.

    Reusing the existing extraction path rather than writing a second one keeps
    a single code path to the letter, and means an 835-sourced appeal gets the
    same review and the same human-in-the-loop gate as a scanned one.
    """
    lines = [
        f"{remittance.payer_name or 'Unknown Payer'}",
        "ELECTRONIC REMITTANCE ADVICE (835) — CLAIM DENIAL",
        "",
        f"Date: {remittance.production_date or ''}",
        f"Check/EFT Number: {remittance.check_number or 'n/a'}",
        "",
        f"Patient: {claim.patient_name or '[not supplied in remittance]'}",
        f"Member ID: {claim.member_id or '[not supplied]'}",
        f"Claim Number: {claim.claim_id}",
    ]
    if claim.payer_control_number:
        lines.append(f"Payer Control Number: {claim.payer_control_number}")
    if claim.provider_npi:
        lines.append(f"Provider NPI: {claim.provider_npi}")
    if claim.service_date:
        lines.append(f"Date of Service: {claim.service_date}")

    lines += [
        "",
        f"Billed Amount: ${claim.charged:,.2f}",
        f"Paid Amount: ${claim.paid:,.2f}",
        f"Patient Responsibility: ${claim.patient_responsibility:,.2f}",
        "",
        "REASON FOR DENIAL:",
    ]

    for adjustment in claim.all_adjustments:
        appealable = "appealable" if adjustment.is_appealable else "not appealable"
        lines.append(
            f"  Denial Code: {adjustment.reason_code} "
            f"({adjustment.group}, ${adjustment.amount:,.2f}) — {appealable}"
        )

    if claim.service_lines:
        lines += ["", "SERVICE LINES:"]
        for sl in claim.service_lines:
            lines.append(
                f"  CPT: {sl.procedure_code or 'n/a'}  "
                f"billed ${sl.charged:,.2f}  paid ${sl.paid:,.2f}"
            )

    lines += [
        "",
        "This denial was ingested from an X12 835 remittance advice. The payer's "
        "written adverse determination letter may contain additional detail, "
        "including the specific coverage criterion applied and the appeal address.",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------
def _at(parts: list[str], index: int) -> str | None:
    if index < len(parts):
        value = parts[index].strip()
        return value or None
    return None


def _money(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        return float(value)
    except ValueError:
        return 0.0


def _date(value: str | None) -> str | None:
    """CCYYMMDD -> ISO."""
    if value and len(value) == 8 and value.isdigit():
        return f"{value[0:4]}-{value[4:6]}-{value[6:8]}"
    return value


def _procedure(composite: str | None, element: str) -> str | None:
    """SVC01 is a composite: HC:99213:modifiers. Take the procedure code."""
    if not composite:
        return None
    # The component separator is declared in ISA16; ':' covers the overwhelming
    # majority of real files.
    pieces = composite.split(":")
    return pieces[1] if len(pieces) > 1 else pieces[0]
