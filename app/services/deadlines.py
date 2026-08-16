"""Appeal deadline computation.

A lapsed appeal window is unrecoverable: the claim is dead regardless of merit.
So the extracted deadline is resolved to a real timestamp at pipeline time and
tracked, rather than left as a string nobody acts on.

Precedence:
  1. An explicit date stated on the letter          -> DeadlineSource.stated
  2. Denial date + a window stated on the letter    -> DeadlineSource.derived
  3. Denial date + the plan type's typical window   -> DeadlineSource.derived
  4. Nothing usable                                 -> DeadlineSource.unknown

Case 3 is a *estimate*, and the UI labels it as one. Filing windows are set by
plan documents and state law, so a derived date is a prompt to go look it up,
never an authority to rely on.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from app.config import get_settings
from app.models import DeadlineSource

#: Typical first-level appeal windows, in days, by extracted plan type. These
#: are common defaults, not guarantees -- always confirm against the plan.
PLAN_TYPE_WINDOWS: dict[str, int] = {
    "commercial": 180,
    "self_funded_erisa": 180,   # 29 C.F.R. 2560.503-1(h): at least 180 days
    "aca_marketplace": 180,     # 45 C.F.R. 147.136
    "medicare_advantage": 60,   # 42 C.F.R. 422.582
    "medicaid": 60,             # 42 C.F.R. 438.402
    "unknown": 0,               # 0 == fall back to the configured default
}

_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_US = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})")
_MONTHS = {
    m.lower(): i
    for i, m in enumerate(
        [
            "January", "February", "March", "April", "May", "June",
            "July", "August", "September", "October", "November", "December",
        ],
        start=1,
    )
}
_LONG = re.compile(
    r"^([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4})"
)


@dataclass
class ResolvedDeadline:
    due_at: datetime | None
    source: DeadlineSource
    #: Human-readable explanation shown next to the date in the UI.
    basis: str


def parse_date(value: str | None) -> date | None:
    """Parse the date formats that actually appear on denial letters."""
    if not value:
        return None
    text = str(value).strip()

    match = _ISO.match(text)
    if match:
        return _safe_date(int(match.group(1)), int(match.group(2)), int(match.group(3)))

    match = _US.match(text)
    if match:
        month, day, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
        if year < 100:
            year += 2000
        return _safe_date(year, month, day)

    match = _LONG.match(text)
    if match:
        month = _MONTHS.get(match.group(1).lower())
        if month:
            return _safe_date(int(match.group(3)), month, int(match.group(2)))
    return None


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def resolve(extraction: dict | None) -> ResolvedDeadline:
    """Work out when this appeal must be filed."""
    if not extraction:
        return ResolvedDeadline(None, DeadlineSource.unknown, "No extraction available.")

    settings = get_settings()

    # 1. An explicit date on the letter always wins.
    stated = parse_date(extraction.get("appeal_deadline"))
    if stated:
        return ResolvedDeadline(
            _end_of_day(stated),
            DeadlineSource.stated,
            "Filing deadline stated on the denial letter.",
        )

    denial_date = parse_date(extraction.get("denial_date"))
    if not denial_date:
        return ResolvedDeadline(
            None,
            DeadlineSource.unknown,
            "The letter states no filing deadline and no denial date was found. "
            "Confirm the window with the payer.",
        )

    # 2. A window stated on the letter ("within 180 days").
    window = extraction.get("appeal_deadline_days")
    if isinstance(window, int) and window > 0:
        return ResolvedDeadline(
            _end_of_day(denial_date + timedelta(days=window)),
            DeadlineSource.derived,
            f"Derived: denial dated {denial_date.isoformat()} plus the "
            f"{window}-day window stated on the letter.",
        )

    # 3. The plan type's typical window -- an estimate, labelled as one.
    plan_type = str(extraction.get("plan_type") or "unknown").lower()
    days = PLAN_TYPE_WINDOWS.get(plan_type) or settings.default_appeal_window_days
    return ResolvedDeadline(
        _end_of_day(denial_date + timedelta(days=days)),
        DeadlineSource.derived,
        f"ESTIMATE: denial dated {denial_date.isoformat()} plus the {days}-day window "
        f"typical for {plan_type.replace('_', ' ')} plans. The letter stated no deadline "
        "-- confirm against the plan documents before relying on this date.",
    )


def _end_of_day(value: date) -> datetime:
    # Deadlines are dates, not instants; treat the whole final day as available.
    return datetime.combine(value, time(23, 59, 59), tzinfo=timezone.utc)


def days_remaining(due_at: datetime | None, now: datetime | None = None) -> int | None:
    if due_at is None:
        return None
    now = now or datetime.now(timezone.utc)
    if due_at.tzinfo is None:
        due_at = due_at.replace(tzinfo=timezone.utc)
    return (due_at - now).days


def risk_band(due_at: datetime | None, now: datetime | None = None) -> str:
    remaining = days_remaining(due_at, now)
    if remaining is None:
        return "unknown"
    if remaining < 0:
        return "expired"
    if remaining <= 7:
        return "critical"
    if remaining <= 21:
        return "urgent"
    return "comfortable"
