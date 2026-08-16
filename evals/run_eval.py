#!/usr/bin/env python
"""Extraction accuracy evaluation.

The extraction agent reads money-bearing fields — claim numbers, denial codes,
filing deadlines. Shipping a prompt or model change without measuring those is
flying blind, so this scores them against a labelled set.

    python evals/run_eval.py                        # offline engine
    LLM_PROVIDER=anthropic python evals/run_eval.py # the real model
    python evals/run_eval.py --json results.json    # machine-readable

Field weights reflect consequence, not convenience: getting `claim_number` wrong
means the appeal never reaches the claim, so it is weighted far above
`plan_name`.

The bundled cases are synthetic. **Replace them with ~100 real, de-identified
denials from your own pilot practices before trusting the numbers** — synthetic
letters are far tidier than a faxed scan, so scores here read high.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("DATABASE_URL", "sqlite:///./evals.db")
os.environ.setdefault("SESSION_SECRET", "eval-secret")

from app.agents import prompts  # noqa: E402
from app.agents.llm import get_provider  # noqa: E402
from app.agents.schemas import DenialExtraction  # noqa: E402
from app.config import get_settings  # noqa: E402

CASES_PATH = Path(__file__).parent / "cases"

#: field -> weight. Weight is "how badly does getting this wrong hurt".
FIELD_WEIGHTS: dict[str, float] = {
    "claim_number": 3.0,        # without it the appeal cannot be matched
    "payer_name": 3.0,          # without it the appeal cannot be addressed
    "denial_category": 2.5,     # drives the entire argument strategy
    "member_id": 2.0,
    "appeal_deadline_days": 2.0,  # a missed window is unrecoverable
    "total_billed_amount": 1.5,
    "denial_codes": 1.5,
    "patient_name": 1.0,
    "denial_date": 1.0,
    "plan_type": 1.0,
    "provider_npi": 0.5,
    "diagnosis_codes": 0.5,
    "is_denial_letter": 2.0,
}


@dataclass
class FieldResult:
    field: str
    expected: object
    actual: object
    correct: bool
    weight: float


@dataclass
class CaseResult:
    name: str
    fields: list[FieldResult] = field(default_factory=list)
    error: str | None = None

    @property
    def score(self) -> float:
        total = sum(f.weight for f in self.fields)
        earned = sum(f.weight for f in self.fields if f.correct)
        return (earned / total) if total else 0.0

    @property
    def misses(self) -> list[FieldResult]:
        return [f for f in self.fields if not f.correct]


def _normalise(value: object) -> object:
    """Compare on meaning, not formatting."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return round(float(value), 2)
    if isinstance(value, list):
        return sorted(str(v).strip().upper() for v in value if str(v).strip())
    text = str(value).strip()
    return text.upper() if text else None


def _matches(expected: object, actual: object) -> bool:
    expected_n, actual_n = _normalise(expected), _normalise(actual)
    if expected_n == actual_n:
        return True
    # A list expectation is satisfied when every expected item is present:
    # extra codes are noise, missing ones are the failure.
    if isinstance(expected_n, list) and isinstance(actual_n, list):
        return set(expected_n) <= set(actual_n)
    # Identifiers are often transcribed with punctuation differences.
    if isinstance(expected_n, str) and isinstance(actual_n, str):
        strip = str.maketrans("", "", " -/.#")
        return expected_n.translate(strip) == actual_n.translate(strip)
    return False


def load_cases() -> list[dict]:
    cases = []
    for path in sorted(CASES_PATH.glob("*.json")):
        with open(path) as handle:
            case = json.load(handle)
        case["name"] = path.stem
        cases.append(case)
    return cases


def run_case(provider, case: dict) -> CaseResult:
    result = CaseResult(name=case["name"])
    try:
        response = provider.structured(
            system=prompts.EXTRACTION_SYSTEM,
            prompt=prompts.extraction_prompt(case["document"]),
            schema=DenialExtraction,
            model=get_settings().extract_model,
        )
        extraction = response.value.model_dump()
    except Exception as exc:  # noqa: BLE001 - a crashed case scores zero, not aborts
        result.error = f"{type(exc).__name__}: {exc}"
        return result

    for name, expected in case["expected"].items():
        weight = FIELD_WEIGHTS.get(name, 1.0)
        actual = extraction.get(name)
        result.fields.append(
            FieldResult(name, expected, actual, _matches(expected, actual), weight)
        )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score extraction accuracy")
    parser.add_argument("--json", help="Write full results to this path")
    parser.add_argument(
        "--threshold",
        type=float,
        default=0.0,
        help="Exit non-zero if the weighted score falls below this (for CI)",
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    provider = get_provider()
    cases = load_cases()
    if not cases:
        print(f"No eval cases found in {CASES_PATH}")
        return 1

    print(f"Provider: {provider.name}  Model: {settings.extract_model}")
    print(f"Cases:    {len(cases)}")
    if provider.name == "deterministic":
        print(
            "\n  NOTE: the offline engine is regex-based and these synthetic cases\n"
            "  were written around it, so a high score here measures nothing about\n"
            "  model quality. Run with LLM_PROVIDER=anthropic against real\n"
            "  de-identified denials for a number worth acting on."
        )
    print()

    results = [run_case(provider, case) for case in cases]

    # --- per case ---
    for result in results:
        if result.error:
            print(f"  {result.name:<28} ERROR  {result.error}")
            continue
        flag = "ok " if result.score >= 0.9 else ("~  " if result.score >= 0.7 else "!! ")
        print(f"  {flag}{result.name:<28} {result.score:6.1%}")
        for miss in result.misses:
            print(f"        {miss.field}: expected {miss.expected!r}, got {miss.actual!r}")

    # --- per field, across cases: where is the model actually weak? ---
    per_field: dict[str, list[bool]] = {}
    for result in results:
        for item in result.fields:
            per_field.setdefault(item.field, []).append(item.correct)

    print("\nPer-field accuracy")
    for name, outcomes in sorted(
        per_field.items(), key=lambda kv: sum(kv[1]) / len(kv[1])
    ):
        rate = sum(outcomes) / len(outcomes)
        bar = "#" * int(rate * 20)
        print(f"  {name:<24} {rate:6.1%} {bar}")

    scored = [r for r in results if not r.error]
    overall = sum(r.score for r in scored) / len(scored) if scored else 0.0
    errors = len(results) - len(scored)

    print(f"\nWeighted score: {overall:.1%} over {len(scored)} case(s)")
    if errors:
        print(f"Errored cases:  {errors}")

    if args.json:
        payload = {
            "provider": provider.name,
            "model": settings.extract_model,
            "overall": overall,
            "cases": [
                {
                    "name": r.name,
                    "score": r.score,
                    "error": r.error,
                    "misses": [
                        {"field": m.field, "expected": m.expected, "actual": m.actual}
                        for m in r.misses
                    ],
                }
                for r in results
            ],
            "per_field": {k: sum(v) / len(v) for k, v in per_field.items()},
        }
        Path(args.json).write_text(json.dumps(payload, indent=2, default=str))
        print(f"Wrote {args.json}")

    if args.threshold and overall < args.threshold:
        print(f"\nFAIL: {overall:.1%} is below the {args.threshold:.1%} threshold")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
