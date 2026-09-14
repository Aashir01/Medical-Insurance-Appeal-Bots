"""Submission of an authorized appeal.

The single most important rule in this product lives here: **nothing leaves the
building that a licensed human has not explicitly authorized.** The check is
enforced at this layer, not in the UI and not in the router, so that any future
caller -- a cron job, a bulk action, a webhook -- inherits it.

The letter that gets sent is `authorized_letter`: the exact text captured at the
moment of authorization. Later edits to the draft cannot change what was already
approved.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from app.models import Appeal, AppealStatus, Clinic
from app.services import fax, letters


class NotAuthorizedError(RuntimeError):
    """Raised when submission is attempted on an appeal no human has released."""


@dataclass
class SubmissionPackage:
    appeal_id: str
    channel: str
    letter: str
    authorized_by: str
    authorized_at: datetime
    reference: str


def assert_submittable(appeal: Appeal) -> None:
    """The human-in-the-loop gate. Every send path must call this first."""
    if appeal.status == AppealStatus.submitted:
        raise NotAuthorizedError("This appeal has already been submitted.")
    if appeal.status != AppealStatus.authorized:
        raise NotAuthorizedError(
            "This appeal has not been authorized. A licensed clinician must review "
            "and authorize the letter before it can be submitted."
        )
    if not appeal.authorized_by or not appeal.authorized_at:
        raise NotAuthorizedError("Authorization record is incomplete; re-authorize the appeal.")
    if not appeal.authorized_letter:
        raise NotAuthorizedError("No authorized letter text is on file for this appeal.")


def build_package(appeal: Appeal, channel: str) -> SubmissionPackage:
    """Prepare the artefact for the chosen channel.

    Channels:
      ``download`` -- the practice submits through the payer portal or its own
                      fax line. This is the default and needs no integration.
      ``fax``      -- transmitted by the operator's own fax vendor. Unconfigured
                      by default: fax credentials and the BAA behind them belong
                      to whoever runs the install, not to this software.
    """
    assert_submittable(appeal)

    if channel not in ("download", "fax"):
        raise NotAuthorizedError(f"Unknown submission channel '{channel}'.")

    if channel == "fax" and not fax.is_configured():
        raise NotAuthorizedError(
            "Fax delivery is not configured. Set FAX_PROVIDER and its credentials "
            "(see docs/INSTALL.md), or use the 'download' channel and submit "
            "through the payer portal."
        )

    return SubmissionPackage(
        appeal_id=appeal.id,
        channel=channel,
        letter=appeal.authorized_letter or "",
        authorized_by=appeal.authorized_by or "",
        authorized_at=appeal.authorized_at or datetime.now(timezone.utc),
        reference=f"MIA-{appeal.id[:8].upper()}",
    )


def resolve_fax_number(appeal: Appeal) -> str:
    """Where this appeal gets faxed.

    The extraction agent lifts the appeals fax number off the denial letter,
    because payers route appeals to a different number than claims and using
    the wrong one is a silent loss.
    """
    extraction = appeal.extraction or {}
    number = extraction.get("appeal_fax") or extraction.get("payer_fax")
    if not number:
        raise NotAuthorizedError(
            "No appeals fax number was found on the denial letter. Check the "
            "payer's appeal instructions and submit through the portal instead."
        )
    return str(number)


def transmit(appeal: Appeal, clinic: Clinic, package: SubmissionPackage):
    """Actually send, for channels that send.

    Called only with a package from `build_package`, which has already passed
    the human-in-the-loop gate. Returns the provider result for `fax` and
    ``None`` for `download`, where the human is the transport.

    A provider failure propagates: the caller must not mark the appeal
    submitted, because a filing that never arrived is worse than one that was
    never attempted.
    """
    if package.channel != "fax":
        return None

    pdf = letters.render_pdf(appeal, clinic, letter_text=package.letter)
    return fax.send(
        to=resolve_fax_number(appeal),
        pdf=pdf,
        filename=f"appeal-{appeal.id[:8]}.pdf",
        # Deliberately not the claim number: the vendor's job metadata is one
        # more place PHI would come to rest, and the letter itself carries the
        # claim number where the payer actually needs it.
        subject=f"Appeal {package.reference}",
    )
