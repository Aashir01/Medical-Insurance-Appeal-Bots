"""Starter corpus of appeal-relevant federal authority.

IMPORTANT -- read before relying on this in production:

These are working summaries written to bootstrap retrieval, not legal advice and
not verbatim regulatory text. Timeframes and requirements vary by plan type,
funding arrangement, and state, and regulations are amended. Before a practice
goes live you should:

  * verify each summary against the current text on eCFR / CMS,
  * replace or supplement these with the payer-specific medical policy bulletins
    and provider manuals that actually govern the practice's contracts,
  * add the state insurance code and external-review statute for each state the
    practice operates in.

Payer medical policies are the highest-yield additions -- most commercial
denials turn on the payer's own published coverage criteria. Load those via
POST /api/knowledge/documents.
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import PolicyDocument
from app.rag.store import add_document

SEED_DOCUMENTS: list[dict] = [
    {
        "title": "ERISA claims procedure: content required in an adverse benefit determination",
        "citation": "29 C.F.R. § 2560.503-1(g)",
        "jurisdiction": "federal",
        "source_url": "https://www.ecfr.gov/current/title-29/section-2560.503-1",
        "body": (
            "For employee benefit plans governed by ERISA, a notice of adverse benefit "
            "determination must set out the specific reason or reasons for the denial, "
            "reference the specific plan provisions on which the determination is based, "
            "describe any additional material or information needed to perfect the claim "
            "and explain why it is necessary, and describe the plan's review procedures "
            "and applicable time limits. For group health plans, the notice must also "
            "disclose any internal rule, guideline, protocol, or similar criterion relied "
            "upon, or state that one was relied upon and that a copy is available free of "
            "charge on request. Where the denial rests on medical necessity, experimental "
            "treatment, or a similar exclusion, the plan must provide either an explanation "
            "of the scientific or clinical judgment applying the plan terms to the "
            "claimant's medical circumstances, or a statement that such an explanation is "
            "available free of charge on request. A determination that fails to identify "
            "the criterion applied is a common and well-founded basis for appeal."
        ),
    },
    {
        "title": "ERISA claims procedure: full and fair review rights on appeal",
        "citation": "29 C.F.R. § 2560.503-1(h)",
        "jurisdiction": "federal",
        "source_url": "https://www.ecfr.gov/current/title-29/section-2560.503-1",
        "body": (
            "A claimant under an ERISA-governed group health plan must be given at least "
            "180 days following receipt of an adverse benefit determination to appeal. The "
            "review must not defer to the initial determination and must be conducted by a "
            "named fiduciary who is neither the individual who made the initial "
            "determination nor that individual's subordinate. Where the determination is "
            "based in whole or in part on a medical judgment, the plan must consult a "
            "health care professional with appropriate training and experience in the "
            "relevant field, and that professional must not have been consulted on the "
            "initial determination (nor be that person's subordinate). The claimant is "
            "entitled, free of charge, to reasonable access to and copies of all documents, "
            "records, and other information relevant to the claim, and may submit written "
            "comments, documents, records, and other information, all of which must be "
            "considered on review regardless of whether they were submitted or considered "
            "initially."
        ),
    },
    {
        "title": "ACA internal appeals and external review for non-grandfathered plans",
        "citation": "45 C.F.R. § 147.136",
        "jurisdiction": "federal",
        "source_url": "https://www.ecfr.gov/current/title-45/section-147.136",
        "body": (
            "Non-grandfathered group health plans and health insurance issuers offering "
            "non-grandfathered coverage must comply with the ERISA internal claims and "
            "appeals requirements plus additional protections, and must provide an external "
            "review process. Coverage must continue pending the outcome of an internal "
            "appeal of a rescission or of an ongoing course of treatment. The claimant must "
            "be provided, free of charge, any new or additional evidence or rationale "
            "considered or relied upon in connection with the claim, sufficiently in advance "
            "of the determination to allow a reasonable opportunity to respond. Where the "
            "plan fails to adhere to the requirements, the claimant may be deemed to have "
            "exhausted the internal process and may proceed directly to external review, "
            "subject to a narrow exception for de minimis violations. Eligible adverse "
            "determinations involving medical judgment or rescission may be taken to an "
            "independent review organization whose decision binds the plan."
        ),
    },
    {
        "title": "Medicare Advantage: reconsideration of an adverse organization determination",
        "citation": "42 C.F.R. §§ 422.582, 422.590",
        "jurisdiction": "federal",
        "payer": "Medicare Advantage",
        "source_url": "https://www.ecfr.gov/current/title-42/part-422/subpart-M",
        "body": (
            "An enrollee, or a provider acting as the enrollee's authorized representative, "
            "may request reconsideration of an adverse Medicare Advantage organization "
            "determination. The request must generally be filed within 60 calendar days of "
            "the date of the notice of the organization determination, and the plan may "
            "extend that period for good cause shown. For standard reconsiderations of a "
            "service request the plan must notify the enrollee of its decision as "
            "expeditiously as the enrollee's health condition requires and no later than 30 "
            "calendar days; for payment requests the period is 60 calendar days. Where "
            "applying the standard timeframe could seriously jeopardize the enrollee's life, "
            "health, or ability to regain maximum function, an expedited reconsideration "
            "must be decided within 72 hours. A reconsideration involving medical necessity "
            "must be reviewed by a physician with expertise in the field of medicine "
            "appropriate to the service at issue. If the plan affirms its adverse "
            "determination in whole or in part, it must forward the case to the independent "
            "review entity."
        ),
    },
    {
        "title": "Medicare fee-for-service: redetermination, the first level of appeal",
        "citation": "42 C.F.R. §§ 405.940–405.958",
        "jurisdiction": "federal",
        "payer": "Medicare",
        "source_url": "https://www.ecfr.gov/current/title-42/part-405/subpart-I",
        "body": (
            "A party dissatisfied with an initial determination on a Medicare fee-for-service "
            "claim may request a redetermination by the Medicare Administrative Contractor. "
            "The request must be filed within 120 calendar days of receipt of the notice of "
            "initial determination, with receipt presumed five days after the date of the "
            "notice absent evidence to the contrary. The contractor generally issues its "
            "decision within 60 calendar days of receipt. The redetermination must be "
            "conducted by contractor personnel not involved in the initial determination. "
            "Evidence not submitted at the initial level may be submitted with the "
            "redetermination request. Subsequent levels are reconsideration by a Qualified "
            "Independent Contractor, a hearing before an Administrative Law Judge subject to "
            "the amount-in-controversy threshold, Medicare Appeals Council review, and "
            "judicial review."
        ),
    },
    {
        "title": "Medicaid managed care: appeals of an adverse benefit determination",
        "citation": "42 C.F.R. §§ 438.402, 438.408",
        "jurisdiction": "federal",
        "payer": "Medicaid",
        "source_url": "https://www.ecfr.gov/current/title-42/part-438/subpart-F",
        "body": (
            "An enrollee, or a provider acting on the enrollee's behalf with the enrollee's "
            "written consent, may file an appeal of an adverse benefit determination with a "
            "Medicaid managed care plan. The appeal must generally be filed within 60 "
            "calendar days from the date on the adverse benefit determination notice. The "
            "plan must resolve a standard appeal and give notice within state-established "
            "timeframes not exceeding 30 calendar days from receipt, and an expedited appeal "
            "within 72 hours where the standard timeframe could seriously jeopardize the "
            "enrollee's life, health, or ability to attain, maintain, or regain maximum "
            "function. The enrollee must exhaust the plan's internal appeal process before "
            "requesting a state fair hearing, and may request a fair hearing within the "
            "period the state sets, which must be no less than 90 days from the plan's notice "
            "of resolution."
        ),
    },
    {
        "title": "Medicare medical necessity: the statutory coverage standard",
        "citation": "42 U.S.C. § 1395y(a)(1)(A) (Social Security Act § 1862(a)(1)(A))",
        "jurisdiction": "federal",
        "payer": "Medicare",
        "source_url": "https://www.ssa.gov/OP_Home/ssact/title18/1862.htm",
        "body": (
            "Medicare does not pay for items or services that are not reasonable and "
            "necessary for the diagnosis or treatment of illness or injury, or to improve the "
            "functioning of a malformed body member. Coverage policy applying this standard "
            "is expressed through National Coverage Determinations and, where none applies, "
            "through contractor Local Coverage Determinations and associated billing and "
            "coding articles. An appeal of a medical-necessity denial is strongest when it "
            "identifies the specific NCD or LCD the contractor applied and demonstrates, "
            "against the record, that the coverage criteria in that policy are met — or that "
            "no applicable policy excludes the service for the documented indication."
        ),
    },
    {
        "title": "Medicare timely filing: the one-year claim submission limit",
        "citation": "42 C.F.R. § 424.44",
        "jurisdiction": "federal",
        "payer": "Medicare",
        "source_url": "https://www.ecfr.gov/current/title-42/section-424.44",
        "body": (
            "A claim for Medicare payment must be filed no later than the end of the calendar "
            "year following the year in which the services were furnished, subject to a "
            "narrow set of exceptions recognised by CMS — including administrative error by "
            "Medicare or its agents, retroactive Medicare entitlement, retroactive "
            "disenrollment from a Medicare Advantage plan, and retroactive Medicaid "
            "entitlement. An appeal of a timely-filing denial generally turns on documentary "
            "proof of the original submission date, such as a clearinghouse acceptance report "
            "or electronic acknowledgement, or on establishing that a recognised exception "
            "applies. Commercial payer filing limits are set by contract and are typically "
            "far shorter — check the participation agreement and provider manual."
        ),
    },
    {
        "title": "No Surprises Act: emergency services coverage without prior authorization",
        "citation": "42 U.S.C. § 300gg-111; 45 C.F.R. § 149.110",
        "jurisdiction": "federal",
        "source_url": "https://www.ecfr.gov/current/title-45/part-149",
        "body": (
            "A group health plan or issuer offering emergency services must cover them "
            "without any requirement for prior authorization and without regard to whether "
            "the furnishing provider or facility is a participating provider or facility. "
            "Emergency services are determined using the prudent layperson standard — whether "
            "a prudent layperson with average knowledge of health and medicine could "
            "reasonably expect the absence of immediate medical attention to place health in "
            "serious jeopardy — and coverage may not be denied on the basis of the final "
            "diagnosis. Cost-sharing for out-of-network emergency services must be no greater "
            "than for in-network services and must count toward in-network deductibles and "
            "out-of-pocket maximums. A retrospective denial of emergency services based on "
            "the final diagnosis rather than the presenting symptoms conflicts with this "
            "standard."
        ),
    },
    {
        "title": "Mental health and substance use disorder parity in coverage criteria",
        "citation": "42 U.S.C. § 300gg-26; 45 C.F.R. § 146.136",
        "jurisdiction": "federal",
        "source_url": "https://www.ecfr.gov/current/title-45/section-146.136",
        "body": (
            "A plan that provides both medical/surgical benefits and mental health or "
            "substance use disorder benefits may not impose treatment limitations on the "
            "latter that are more restrictive than the predominant limitations applied to "
            "substantially all medical/surgical benefits in the same classification. This "
            "extends to non-quantitative treatment limitations — medical management "
            "standards, prior authorization, concurrent review, level-of-care criteria, and "
            "provider network admission standards — which must be comparable and applied no "
            "more stringently than for medical/surgical benefits, both as written and in "
            "operation. On request, a plan must disclose the criteria for medical necessity "
            "determinations for mental health and substance use disorder benefits and the "
            "reason for any denial. A behavioral-health level-of-care denial applying "
            "proprietary criteria is a candidate for a parity-based challenge alongside the "
            "clinical argument."
        ),
    },
    {
        "title": "State external review: independent review after internal appeals",
        "citation": "45 C.F.R. § 147.136(c)–(d) (state and federal external review processes)",
        "jurisdiction": "federal",
        "source_url": "https://www.ecfr.gov/current/title-45/section-147.136",
        "body": (
            "Where internal appeals are exhausted (or deemed exhausted), an eligible adverse "
            "benefit determination involving medical judgment, rescission, or a surprise "
            "billing determination may be submitted to external review by an independent "
            "review organization. States operating a compliant external review process apply "
            "their own insurance code; where a state process does not apply — commonly for "
            "self-funded ERISA plans — the federal process applies instead. Filing windows "
            "are typically four months from the final internal denial, and expedited external "
            "review is available where the standard timeframe would seriously jeopardize the "
            "claimant's life or health. The independent reviewer's decision binds the plan. "
            "Practices should confirm the applicable process and deadline for each specific "
            "plan, since funding arrangement determines which regime governs."
        ),
    },
    {
        "title": "Appealing a bundling or NCCI edit denial",
        "citation": "CMS National Correct Coding Initiative Policy Manual (general guidance)",
        "jurisdiction": "federal",
        "payer": "Medicare",
        "source_url": "https://www.cms.gov/medicare/coding-billing/national-correct-coding-initiative-ncci-edits",
        "body": (
            "Procedure-to-procedure edits bundle services that are ordinarily performed "
            "together, paying only the column-one code. Many edits carry a modifier indicator "
            "of 1, meaning the edit may be overridden with an appropriate modifier when the "
            "services were genuinely distinct — a separate encounter, a separate anatomic "
            "site or organ system, or a separate lesion or injury. Where the indicator is 0 "
            "the edit may not be overridden. A bundling denial is best answered either by "
            "submitting a corrected claim with the supported modifier, or, where the claim was "
            "coded correctly, by appealing with the operative or procedure note demonstrating "
            "the distinct nature of the service. Note that a coding correction is generally a "
            "corrected-claim workflow rather than an appeal; filing the wrong one wastes the "
            "appeal window."
        ),
    },
]


def seed(db: Session, *, force: bool = False) -> int:
    """Load the starter corpus into the shared (tenant-less) library."""
    existing = db.execute(
        select(func.count())
        .select_from(PolicyDocument)
        .where(PolicyDocument.clinic_id.is_(None))
    ).scalar_one()
    if existing and not force:
        return 0

    known = {
        row[0]
        for row in db.execute(
            select(PolicyDocument.citation).where(PolicyDocument.clinic_id.is_(None))
        ).all()
    }

    added = 0
    for entry in SEED_DOCUMENTS:
        if entry["citation"] in known:
            continue
        add_document(db, clinic_id=None, **entry)
        added += 1
    db.commit()
    return added
