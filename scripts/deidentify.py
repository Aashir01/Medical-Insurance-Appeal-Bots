#!/usr/bin/env python
"""Turn real denial letters into de-identified evaluation cases.

The bundled eval cases are synthetic and were written around the offline
engine, so the score they produce measures nothing. The only fix is real
denials -- roughly 100 of them -- which is why this exists: it is the tool that
makes "we keep your de-identified letters" a clean ask in a pilot contract.

    python scripts/deidentify.py inbox/*.pdf --out evals/cases/
    python scripts/deidentify.py letter.pdf --report      # show what it found

**Surrogates, not blackout.** A letter with `[REDACTED]` where the claim number
was is useless for scoring an extractor whose whole job is finding claim
numbers. So each identifier is replaced by a realistic fake of the same shape,
consistently within a document, and the surrogate is written into the case's
`expected` block. The eval stays meaningful; the patient does not.

**What this is and is not.** This automates the mechanical part of 45 C.F.R.
164.514(b)(2) Safe Harbor -- finding and replacing the 18 identifier classes.
It is not a determination that a document is de-identified. Regex does not
understand a clinician's free-text note that mentions a patient's employer.
**Every output must be read by a human before it leaves your environment**,
which is what `--report` is for. If you need a defensible claim of
de-identification for a contract, get an expert determination under
164.514(b)(1).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import os  # noqa: E402

os.environ.setdefault("DATABASE_URL", "sqlite:///./deid.db")
os.environ.setdefault("SESSION_SECRET", "deidentify-cli")

SURNAMES = [
    "Alder", "Brannon", "Calloway", "Devlin", "Ellery", "Fenwick", "Garrity",
    "Holloway", "Ingersoll", "Janssen", "Kestrel", "Lindqvist", "Marchetti",
    "Norwood", "Ostrander", "Pemberton", "Quill", "Redmond", "Sarkisian",
    "Thackeray", "Underhill", "Vance", "Whitlock", "Yarborough", "Zelinsky",
]
GIVEN = [
    "Adrian", "Blythe", "Corin", "Dara", "Emory", "Finley", "Greer", "Harlow",
    "Imani", "Jules", "Kai", "Lennox", "Marlow", "Nico", "Oakley", "Quinn",
    "Rowan", "Sasha", "Tamsin", "Vesper", "Wren", "Zephyr",
]
STREETS = ["Alder St", "Birch Ave", "Cedar Ln", "Dogwood Way", "Elm Ct", "Fir Blvd"]


# --------------------------------------------------------------------------
# Identifier patterns
#
# Ordered: the most specific first, because an SSN also looks like a phone
# number if you squint, and whichever matches first wins.
# --------------------------------------------------------------------------
@dataclass
class Rule:
    kind: str
    pattern: re.Pattern
    #: Which capture group holds the identifier. 0 = the whole match.
    group: int = 0


RULES: list[Rule] = [
    Rule("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    Rule("email", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    Rule("url", re.compile(r"\bhttps?://\S+\b")),
    Rule("ip", re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")),
    Rule("mrn", re.compile(r"(?i)\b(?:MRN|medical\s+record(?:\s+(?:number|no\.?|#))?)\s*[:#]?\s*([A-Z0-9-]{4,20})\b"), group=1),
    Rule("member_id", re.compile(r"(?i)\b(?:member|subscriber|policy|beneficiary|HIC)\s*(?:id|number|no\.?|#)?\s*[:#]\s*([A-Z0-9-]{5,20})\b"), group=1),
    Rule("claim_number", re.compile(r"(?i)\bclaim\s*(?:number|no\.?|id|#)?\s*[:#]\s*([A-Z0-9-]{5,25})\b"), group=1),
    Rule("account", re.compile(r"(?i)\b(?:account|patient\s+acct)\s*(?:number|no\.?|#)?\s*[:#]\s*([A-Z0-9-]{4,20})\b"), group=1),
    Rule("npi", re.compile(r"(?i)\bNPI\s*[:#]?\s*(\d{10})\b"), group=1),
    Rule("license", re.compile(r"(?i)\b(?:license|lic\.?)\s*(?:number|no\.?|#)?\s*[:#]\s*([A-Z0-9-]{4,20})\b"), group=1),
    Rule("phone", re.compile(r"\b(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}\b")),
    Rule("zip", re.compile(r"\b\d{5}(?:-\d{4})?\b")),
    Rule("date", re.compile(r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4})\b")),
    # `[ \t]` deliberately, not `\s`: on a letter where the name is the last
    # thing on its line, `\s+` runs past the newline and swallows the label of
    # the following field ("Marcus Ellery\nMember" as one name).
    Rule("person", re.compile(r"(?i)\b(?:patient|member|subscriber|insured|enrollee)[ \t]*(?:name)?[ \t]*[:#][ \t]*([A-Z][a-z]+(?:[ \t]+[A-Z][a-z'.-]+){1,2})"), group=1),
]

#: Codes that look like identifiers but are clinical content. Safe Harbor
#: removes identifiers, not diagnoses -- and the eval needs these intact.
KEEP = re.compile(
    r"(?i)\b(?:CPT|HCPCS|ICD(?:-10)?(?:-CM)?|DRG|POS|CARC|RARC|denial\s+code|"
    r"reason\s+code|group\s+code)\b\s*[:#]?\s*[A-Z0-9.]+"
)


@dataclass
class Finding:
    kind: str
    original: str
    surrogate: str


@dataclass
class Report:
    source: str
    findings: list[Finding] = field(default_factory=list)
    date_shift_days: int = 0

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for f in self.findings:
            out[f.kind] = out.get(f.kind, 0) + 1
        return out


class Surrogates:
    """Stable fake values, seeded per document.

    Seeding from the document digest means the same letter always produces the
    same surrogates -- re-running the tool does not churn your eval set -- while
    two different letters never share a fake patient.
    """

    def __init__(self, seed: str, shift_dates: bool) -> None:
        self._rng = random.Random(hashlib.sha256(seed.encode()).hexdigest())
        self._map: dict[tuple[str, str], str] = {}
        self.shift_dates = shift_dates
        # A shift of 0 would be a no-op that looked like a shift.
        self.shift = self._rng.choice([d for d in range(-364, 365) if abs(d) > 30])

    def for_value(self, kind: str, original: str) -> str:
        key = (kind, original.upper())
        if key not in self._map:
            self._map[key] = self._mint(kind, original)
        return self._map[key]

    def _mint(self, kind: str, original: str) -> str:
        r = self._rng
        if kind == "person":
            # ~550 combinations, so two documents in a 100-case set will share a
            # fake name now and then. That is harmless -- collisions reduce
            # linkability rather than creating it -- but do not read a repeated
            # name in an eval set as the same patient appearing twice.
            return f"{r.choice(GIVEN)} {r.choice(SURNAMES)}"
        if kind == "ssn":
            return f"{r.randint(100, 665):03d}-{r.randint(10, 99):02d}-{r.randint(1000, 9999)}"
        if kind == "email":
            return f"{r.choice(GIVEN).lower()}.{r.choice(SURNAMES).lower()}@example.com"
        if kind == "url":
            return "https://example.com/portal"
        if kind == "ip":
            return "203.0.113." + str(r.randint(1, 254))
        if kind == "phone":
            # 555-01xx is reserved for fiction and can never reach a real line.
            return f"({r.randint(200, 989)}) 555-{r.randint(100, 199):04d}"
        if kind == "zip":
            # Safe Harbor allows the first three digits only when the wider
            # area holds more than 20,000 people; zeroing the rest is the
            # conservative reading.
            return original[:3] + "00"
        if kind == "npi":
            return str(r.randint(1000000000, 1999999999))
        if kind == "date":
            return self._shift_date(original)
        # Identifier-shaped codes: keep the shape, change the value, so an
        # extractor still has to find something that looks like a claim number.
        return _reshape(original, r)

    def _shift_date(self, original: str) -> str:
        parsed = _parse_date(original)
        if parsed is None:
            return "[DATE]"
        if not self.shift_dates:
            # Safe Harbor: year only.
            return str(parsed.year)
        moved = parsed + timedelta(days=self.shift)
        return moved.isoformat() if "-" in original else moved.strftime("%m/%d/%Y")


def _reshape(original: str, rng: random.Random) -> str:
    """Same length, same letter/digit layout, different value."""
    out = []
    for ch in original:
        if ch.isdigit():
            out.append(str(rng.randint(0, 9)))
        elif ch.isalpha():
            out.append(rng.choice("ABCDEFGHJKLMNPQRSTUVWXYZ"))
        else:
            out.append(ch)
    return "".join(out)


def _parse_date(value: str) -> date | None:
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


# --------------------------------------------------------------------------
# The pass itself
# --------------------------------------------------------------------------
def deidentify(text: str, *, shift_dates: bool = False, source: str = "") -> tuple[str, Report]:
    surrogates = Surrogates(seed=text, shift_dates=shift_dates)
    report = Report(source=source, date_shift_days=surrogates.shift if shift_dates else 0)

    # Spans holding clinical codes are protected from every rule below.
    protected = [m.span() for m in KEEP.finditer(text)]

    def is_protected(start: int, end: int) -> bool:
        return any(s <= start and end <= e for s, e in protected)

    for rule in RULES:
        replacements: list[tuple[int, int, str]] = []
        for match in rule.pattern.finditer(text):
            start, end = match.span(rule.group)
            if is_protected(start, end):
                continue
            original = match.group(rule.group)
            if not original.strip():
                continue
            surrogate = surrogates.for_value(rule.kind, original)
            replacements.append((start, end, surrogate))
            report.findings.append(Finding(rule.kind, original, surrogate))

        for start, end, surrogate in reversed(replacements):
            text = text[:start] + surrogate + text[end:]
        # Spans moved; recompute the protected map against the new text.
        protected = [m.span() for m in KEEP.finditer(text)]

    return text, report


# --------------------------------------------------------------------------
# Eval case assembly
# --------------------------------------------------------------------------
def build_case(clean_text: str) -> dict:
    """Run the extractor over the clean text to pre-fill `expected`.

    The output is a **draft**. The extractor is the thing under test, so its
    output is a starting point for a human to correct, never ground truth --
    labelling an eval set with the model's own answers measures agreement with
    itself and nothing else.
    """
    from app.agents import prompts
    from app.agents.llm import get_provider
    from app.agents.schemas import DenialExtraction
    from app.config import get_settings

    provider = get_provider()
    response = provider.structured(
        system=prompts.EXTRACTION_SYSTEM,
        prompt=prompts.extraction_prompt(clean_text),
        schema=DenialExtraction,
        model=get_settings().extract_model,
    )
    extracted = response.value.model_dump()

    fields = (
        "payer_name", "claim_number", "member_id", "patient_name",
        "denial_category", "denial_codes", "total_billed_amount",
        "appeal_deadline_days", "provider_npi", "plan_type", "denial_date",
        "diagnosis_codes", "is_denial_letter",
    )
    expected = {k: extracted.get(k) for k in fields if extracted.get(k) is not None}
    return {
        "document": clean_text,
        "expected": expected,
        "_review": "DRAFT labels from the extractor. Correct by hand against the "
                   "de-identified letter, then delete this key.",
    }


def read_text(path: Path) -> str:
    from app.agents.ocr import extract_text

    data = path.read_bytes()
    suffix = path.suffix.lower()
    content_type = {
        ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg", ".tiff": "image/tiff", ".webp": "image/webp",
    }.get(suffix, "text/plain")
    if content_type == "text/plain":
        return data.decode("utf-8", errors="replace")
    return extract_text(data, content_type, path.name).text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="De-identify denial letters into eval cases",
        epilog="Every output must be read by a human before it leaves your environment.",
    )
    parser.add_argument("paths", nargs="+", type=Path, help="Denial letters (pdf/txt/image)")
    parser.add_argument("--out", type=Path, help="Write eval case JSON into this directory")
    parser.add_argument("--report", action="store_true", help="Print what was replaced")
    parser.add_argument(
        "--shift-dates",
        action="store_true",
        help="Shift dates by a per-document offset instead of reducing to the "
             "year. Preserves filing-window intervals, so deadline evals still "
             "work -- but date shifting is NOT Safe Harbor and needs an expert "
             "determination or a data use agreement behind it.",
    )
    parser.add_argument(
        "--no-labels", action="store_true",
        help="Skip the extractor pass; emit the document only",
    )
    args = parser.parse_args(argv)

    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)

    total = 0
    for path in args.paths:
        if not path.exists():
            print(f"  !! {path}: not found")
            continue
        try:
            raw = read_text(path)
        except Exception as exc:  # noqa: BLE001
            print(f"  !! {path.name}: {type(exc).__name__}: {exc}")
            continue

        clean, report = deidentify(raw, shift_dates=args.shift_dates, source=path.name)
        counts = report.counts()
        summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "nothing found"
        print(f"  {path.name:<40} {summary}")

        if not counts:
            print("     ^ nothing matched. Check this by hand before trusting it.")

        if args.report:
            for finding in report.findings:
                print(f"       {finding.kind:<14} {finding.original!r} -> {finding.surrogate!r}")

        if args.out:
            case = {"document": clean} if args.no_labels else build_case(clean)
            target = args.out / f"{path.stem}.json"
            target.write_text(json.dumps(case, indent=2))
            print(f"     -> {target}")
        total += 1

    if args.shift_dates:
        print(
            "\nNOTE: dates were shifted, not removed. That preserves filing "
            "intervals but is not Safe Harbor -- do not call the output "
            "de-identified without an expert determination."
        )
    print(
        f"\n{total} file(s) processed. Read every output before it leaves your "
        "environment: this tool finds patterns, not meaning, and a name in a "
        "free-text clinical note will not match any pattern above."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
