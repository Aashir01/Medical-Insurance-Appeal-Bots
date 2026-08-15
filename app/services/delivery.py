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

from app.models import Appeal, AppealStatus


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
      ``fax``      -- placeholder for a BAA-covered fax vendor. Deliberately not
                      wired to a live vendor: signing a fax BAA and configuring
                      credentials is a deployment decision, not a code default.
    """
    assert_submittable(appeal)

    if channel not in ("download", "fax"):
        raise NotAuthorizedError(f"Unknown submission channel '{channel}'.")

    if channel == "fax":
        raise NotAuthorizedError(
            "Fax delivery is not configured. Connect a BAA-covered fax provider "
            "(see app/services/delivery.py) or use the 'download' channel and submit "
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
