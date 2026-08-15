"""Pydantic schemas that double as JSON-Schema contracts for the model.

These are passed to ``messages.parse(output_format=...)``, so the API enforces
the shape server-side. Keep them within the structured-output subset: no
numeric bounds, no string length limits, no recursion.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class ServiceLine(BaseModel):
    cpt_code: str | None = Field(default=None, description="CPT/HCPCS procedure code.")
    description: str | None = Field(default=None, description="Service description.")
    date_of_service: str | None = Field(default=None, description="ISO date if stated.")
    billed_amount: float | None = Field(default=None, description="Amount billed, USD.")
    denied_amount: float | None = Field(default=None, description="Amount denied, USD.")


class DenialExtraction(BaseModel):
    """Agent 1 output: everything a human would highlight on the denial letter."""

    payer_name: str | None = Field(default=None, description="Insurance company name.")
    plan_name: str | None = Field(default=None, description="Plan or product name.")
    plan_type: str | None = Field(
        default=None,
        description="One of: commercial, medicare_advantage, medicaid, aca_marketplace, self_funded_erisa, unknown.",
    )
    claim_number: str | None = None
    member_id: str | None = None
    group_number: str | None = None
    patient_name: str | None = None
    patient_dob: str | None = Field(default=None, description="ISO date if stated.")
    provider_name: str | None = None
    provider_npi: str | None = None
    denial_date: str | None = Field(default=None, description="ISO date of the denial notice.")
    denial_codes: list[str] = Field(
        default_factory=list, description="CARC/RARC or payer-specific denial codes."
    )
    denial_reason_verbatim: str | None = Field(
        default=None,
        description="The payer's stated reason, quoted verbatim from the letter.",
    )
    denial_category: str | None = Field(
        default=None,
        description=(
            "One of: medical_necessity, prior_authorization, experimental_investigational, "
            "out_of_network, timely_filing, coding_bundling, eligibility, "
            "duplicate_claim, documentation, other."
        ),
    )
    diagnosis_codes: list[str] = Field(default_factory=list, description="ICD-10 codes.")
    service_lines: list[ServiceLine] = Field(default_factory=list)
    total_billed_amount: float | None = None
    appeal_deadline: str | None = Field(
        default=None, description="ISO date the appeal must be filed by, if stated."
    )
    appeal_deadline_days: int | None = Field(
        default=None, description="Days to appeal, if the letter states a window."
    )
    appeal_address: str | None = None
    appeal_fax: str | None = None
    is_denial_letter: bool = Field(
        default=True,
        description="False if this document is not an insurance denial (e.g. an EOB with no denial, or an unrelated document).",
    )
    extraction_notes: str | None = Field(
        default=None, description="Anything ambiguous or illegible in the source."
    )
    confidence: float = Field(
        default=0.0, description="0.0-1.0 confidence in the overall extraction."
    )


class MissingItem(BaseModel):
    field: str = Field(description="The missing or doubtful field.")
    severity: str = Field(description="One of: blocking, important, minor.")
    why_it_matters: str = Field(description="Why the appeal is weaker without it.")
    how_to_resolve: str = Field(description="Concrete next step for clinic staff.")


class AppealAudit(BaseModel):
    """Agent 2 output: is this appeal actually filable as extracted?"""

    ready_to_draft: bool = Field(
        description="False when a blocking field is missing and a human must intervene first."
    )
    missing_items: list[MissingItem] = Field(default_factory=list)
    strongest_arguments: list[str] = Field(
        default_factory=list,
        description="Angles the appeal should lead with, given the denial category.",
    )
    recommended_appeal_level: str = Field(
        default="first_level_internal",
        description="One of: first_level_internal, second_level_internal, external_review, peer_to_peer.",
    )
    deadline_risk: str = Field(
        default="unknown", description="One of: expired, urgent, comfortable, unknown."
    )
    evidence_to_attach: list[str] = Field(
        default_factory=list,
        description="Records the clinic should attach (chart notes, imaging, prior auth history).",
    )
    summary: str = Field(default="", description="One paragraph for the reviewer.")
