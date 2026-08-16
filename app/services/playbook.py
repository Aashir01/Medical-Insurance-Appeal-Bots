"""Payer playbooks: recorded outcomes feeding back into the drafter.

This is the compounding asset. Every resolved appeal teaches the system which
arguments actually overturn a given payer's denials, and that evidence is placed
in front of the drafting agent on the next similar denial.

Two deliberate constraints:

  * **Aggregates only.** A playbook row is a count and a win rate over a
    (payer, denial_category) pair. No patient data crosses appeals, and nothing
    here is PHI.
  * **Tenant-scoped by default.** A clinic's outcomes inform that clinic's
    drafts. Cross-tenant pooling would be far more powerful and is a contractual
    question (and arguably a data-use one), not a default to assume.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models import Appeal, AppealStatus

#: Below this, a win rate is noise rather than signal.
MIN_SAMPLE = 3

WON_STATUSES = (AppealStatus.won, AppealStatus.partially_paid)
DECIDED_STATUSES = (
    AppealStatus.won,
    AppealStatus.partially_paid,
    AppealStatus.upheld,
)


@dataclass
class PlaybookEntry:
    payer_name: str
    denial_category: str
    decided: int
    won: int
    recovered: float
    #: Arguments used in appeals that were overturned, most recent first.
    winning_arguments: list[str] = field(default_factory=list)

    @property
    def win_rate(self) -> float:
        return (self.won / self.decided) if self.decided else 0.0

    def to_dict(self) -> dict:
        return {
            "payer_name": self.payer_name,
            "denial_category": self.denial_category,
            "decided": self.decided,
            "won": self.won,
            "win_rate": round(self.win_rate, 3),
            "recovered": round(self.recovered, 2),
            "winning_arguments": self.winning_arguments[:5],
        }


def build(db: Session, clinic_id: str, *, limit: int = 50) -> list[PlaybookEntry]:
    """Win rates by payer and denial category for one clinic."""
    rows = db.execute(
        select(
            Appeal.payer_name,
            Appeal.denial_category,
            func.count().label("decided"),
            func.sum(case((Appeal.status.in_(WON_STATUSES), 1), else_=0)).label("won"),
            func.coalesce(func.sum(Appeal.recovered_amount), 0.0).label("recovered"),
        )
        .where(
            Appeal.clinic_id == clinic_id,
            Appeal.status.in_(DECIDED_STATUSES),
            Appeal.payer_name.is_not(None),
        )
        .group_by(Appeal.payer_name, Appeal.denial_category)
        .order_by(func.count().desc())
        .limit(limit)
    ).all()

    return [
        PlaybookEntry(
            payer_name=row[0],
            denial_category=row[1] or "other",
            decided=int(row[2] or 0),
            won=int(row[3] or 0),
            recovered=float(row[4] or 0.0),
        )
        for row in rows
    ]


def lookup(
    db: Session, clinic_id: str, payer_name: str | None, denial_category: str | None
) -> PlaybookEntry | None:
    """The playbook entry matching one denial, if there is enough history."""
    if not payer_name:
        return None
    category = denial_category or "other"

    for entry in build(db, clinic_id):
        if entry.payer_name == payer_name and entry.denial_category == category:
            if entry.decided < MIN_SAMPLE:
                return None
            entry.winning_arguments = _winning_arguments(
                db, clinic_id, payer_name, category
            )
            return entry
    return None


def _winning_arguments(
    db: Session, clinic_id: str, payer_name: str, category: str
) -> list[str]:
    """Arguments from appeals this payer actually overturned."""
    appeals = db.execute(
        select(Appeal)
        .where(
            Appeal.clinic_id == clinic_id,
            Appeal.payer_name == payer_name,
            Appeal.denial_category == category,
            Appeal.status.in_(WON_STATUSES),
        )
        .order_by(Appeal.outcome_recorded_at.desc())
        .limit(10)
    ).scalars().all()

    seen: list[str] = []
    for appeal in appeals:
        findings = appeal.audit_findings or {}
        for argument in findings.get("strongest_arguments", []) or []:
            text = str(argument).strip()
            if text and text not in seen:
                seen.append(text)
    return seen


def format_for_prompt(entry: PlaybookEntry | None) -> str:
    """Render a playbook entry for the drafting prompt.

    Framed as observed history rather than instruction: the model should weigh
    it alongside the denial's own facts, not follow it mechanically.
    """
    if entry is None:
        return (
            "No outcome history yet for this payer and denial type. Argue the "
            "denial on its own facts."
        )

    lines = [
        f"This practice has appealed {entry.decided} {entry.denial_category.replace('_', ' ')} "
        f"denial(s) from {entry.payer_name}; {entry.won} were overturned "
        f"({entry.win_rate:.0%} success), recovering ${entry.recovered:,.2f}.",
    ]
    if entry.winning_arguments:
        lines.append("\nArguments used in the appeals that were overturned:")
        lines.extend(f"  - {a}" for a in entry.winning_arguments[:5])
        lines.append(
            "\nWeigh these against the present denial's facts. Do not reuse an "
            "argument the current record does not support."
        )
    if entry.decided >= MIN_SAMPLE and entry.win_rate < 0.25:
        lines.append(
            f"\nNote: this payer overturns few of these denials. Consider whether a "
            "peer-to-peer review or external review is the better route."
        )
    return "\n".join(lines)
