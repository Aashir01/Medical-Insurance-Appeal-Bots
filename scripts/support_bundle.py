#!/usr/bin/env python
"""Collect diagnostics a vendor can read without touching PHI.

This exists for a specific commercial reason. Self-hosted software sold to a
billing company is only outside HIPAA's business-associate definition for as
long as the vendor never has access to protected health information. The moment
a support conversation becomes "email me the logs" or "share your screen", that
position collapses and the vendor needs a BAA after all.

So: when something breaks, the operator runs

    python scripts/support_bundle.py --out bundle.json

and sends the result. It carries configuration, versions, schema state, queue
health, and counts -- never a document, a letter, a name, or an audit detail
blob. Every value is either a literal drawn from a fixed vocabulary (a status,
a job kind, a setting name) or an integer.

The guarantee is enforced, not asserted: `scan_for_phi()` runs over the finished
bundle before it is written, and `tests/test_support_bundle.py` builds a bundle
from a database seeded with real-looking patient data and fails if any of it
appears.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("DATABASE_URL", "sqlite:///./appeals.db")
os.environ.setdefault("SESSION_SECRET", "support-bundle-cli")

#: Settings safe to report verbatim. An allowlist, not a denylist: a new
#: setting is invisible to support until someone decides it is safe, which is
#: the correct direction for this to fail.
SAFE_SETTINGS = (
    "environment", "debug", "llm_provider", "anthropic_model",
    "anthropic_model_extract", "anthropic_model_draft", "anthropic_effort",
    "anthropic_effort_extract", "anthropic_max_tokens", "anthropic_prompt_caching",
    "anthropic_timeout_seconds", "session_idle_timeout_minutes",
    "session_absolute_timeout_hours", "max_failed_logins", "lockout_minutes",
    "mfa_required", "require_invite_code", "rate_limit_enabled",
    "login_rate_limit", "login_rate_window_seconds", "upload_rate_limit",
    "upload_rate_window_seconds", "max_upload_bytes",
    "default_monthly_appeal_quota", "document_retention_days",
    "retention_purge_enabled", "deadline_alert_days", "default_appeal_window_days",
    "payer_response_days", "billing_enabled", "trial_days", "worker_poll_seconds",
    "worker_batch_size", "job_lock_timeout_seconds", "fax_provider",
    "fax_cover_page", "fax_timeout_seconds",
)

#: Reported as "set" / "not set" only. Knowing whether a key exists is the
#: whole diagnostic value; the key itself never helps.
PRESENCE_ONLY = (
    "anthropic_api_key", "phi_encryption_key", "phi_encryption_keys_old",
    "session_secret", "smtp_host", "smtp_username", "smtp_password",
    "stripe_secret_key", "stripe_webhook_secret", "stripe_price_id",
    "documo_api_key", "srfax_access_id", "srfax_access_pwd",
    "fax_from_number", "fax_from_email", "smtp_from", "base_url",
    "database_url",
)


def _git_revision() -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
            cwd=Path(__file__).resolve().parent.parent,
        )
        return out.stdout.strip() or None
    except Exception:  # noqa: BLE001 - a tarball deploy has no git
        return None


def _package_versions() -> dict[str, str]:
    from importlib.metadata import PackageNotFoundError, version

    names = ("fastapi", "SQLAlchemy", "pydantic", "anthropic", "langgraph",
             "cryptography", "alembic", "reportlab", "httpx", "psycopg")
    out = {}
    for name in names:
        try:
            out[name] = version(name)
        except PackageNotFoundError:
            out[name] = "not installed"
    return out


def collect() -> dict:
    from sqlalchemy import func, select

    from app.config import get_settings
    from app.db import SessionLocal, schema_is_current
    from app.models import (
        Appeal, AuditLog, Clinic, Document, Job, JobStatus, Notification, User,
    )
    from app.services import fax

    settings = get_settings()
    bundle: dict = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "contains_phi": False,
        "host": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "revision": _git_revision(),
        },
        "packages": _package_versions(),
        "settings": {name: getattr(settings, name, None) for name in SAFE_SETTINGS},
        "secrets_present": {
            name: bool(getattr(settings, name, "")) for name in PRESENCE_ONLY
        },
        "database": {"dialect": settings.database_url.split(":", 1)[0]},
        "fax": {
            "configured": fax.is_configured(),
            "providers_available": fax.available(),
        },
    }

    try:
        with SessionLocal() as db:
            current, revision = schema_is_current()
            bundle["database"]["schema_current"] = current
            bundle["database"]["schema_revision"] = revision

            counts = {}
            for model, label in (
                (Clinic, "clinics"), (User, "users"), (Document, "documents"),
                (Appeal, "appeals"), (AuditLog, "audit_logs"),
                (Notification, "notifications"), (Job, "jobs"),
            ):
                counts[label] = db.execute(
                    select(func.count()).select_from(model)
                ).scalar_one()
            bundle["row_counts"] = counts

            # Appeals by status: the shape of a stuck pipeline, with no content.
            bundle["appeals_by_status"] = {
                str(status.value): n
                for status, n in db.execute(
                    select(Appeal.status, func.count()).group_by(Appeal.status)
                ).all()
            }

            bundle["jobs"] = {
                "by_status": {
                    str(s.value): n
                    for s, n in db.execute(
                        select(Job.status, func.count()).group_by(Job.status)
                    ).all()
                },
                "by_kind": {
                    kind: n
                    for kind, n in db.execute(
                        select(Job.kind, func.count()).group_by(Job.kind)
                    ).all()
                },
                # Exception *types* only. A traceback body on this service can
                # quote the document it was parsing.
                "failure_types": _failure_types(db, Job, JobStatus),
            }

            bundle["audit_actions"] = {
                action: n
                for action, n in db.execute(
                    select(AuditLog.action, func.count()).group_by(AuditLog.action)
                ).all()
            }
    except Exception as exc:  # noqa: BLE001 - a bundle from a broken box is the point
        # Type only. A database exception message can quote the row it choked
        # on, and rows here are encrypted PHI.
        bundle["database"]["error_type"] = type(exc).__name__

    return bundle


def _failure_types(db, Job, JobStatus) -> dict[str, int]:
    """Classify `last_error` down to its exception type and discard the rest."""
    from sqlalchemy import select

    rows = db.execute(
        select(Job.last_error).where(Job.status == JobStatus.failed)
    ).scalars().all()
    out: dict[str, int] = {}
    for error in rows:
        if not error:
            continue
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Timeout))", error.strip())
        label = match.group(1) if match else "Unclassified"
        out[label] = out.get(label, 0) + 1
    return out


# --------------------------------------------------------------------------
# The guarantee
# --------------------------------------------------------------------------
#: Keys whose values are free text and could carry anything. None should exist
#: in a bundle; this catches a future contributor adding one.
_FREE_TEXT_KEYS = re.compile(
    r"(?i)(letter|extraction|document|text|note|detail|summary|body|name|email|"
    r"patient|member|claim|subject|recipient|payload|traceback|error|message|reason)"
)

#: A value under a free-text key is tolerated only if it reads as a token rather
#: than as prose: no whitespace, bounded length. `OperationalError` passes;
#: `ValueError: could not parse 'Marcus Ellery...'` does not. Spaces are the
#: cheapest reliable signal that a human sentence got in.
_TOKEN = re.compile(r"^[\w.:/+-]{0,60}$")


def scan_for_phi(bundle: dict) -> list[str]:
    """Return reasons the bundle must not be sent. Empty means it is clean.

    Two checks, both structural rather than semantic: no key that names a
    free-text field, and no string value long enough to be prose. Guessing at
    whether a given string 'looks like' PHI is the losing version of this.
    """
    problems: list[str] = []

    def walk(node, path: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                here = f"{path}.{key}" if path else key
                # Row counts and status maps legitimately use these words as
                # keys with integer values; only free text is a problem.
                if (
                    _FREE_TEXT_KEYS.search(str(key))
                    and isinstance(value, str)
                    and not _TOKEN.match(value)
                ):
                    problems.append(f"{here}: free-text key holds prose")
                walk(value, here)
        elif isinstance(node, list):
            for i, value in enumerate(node):
                walk(value, f"{path}[{i}]")
        elif isinstance(node, str) and len(node) > 300:
            problems.append(f"{path}: string of {len(node)} chars is too long to vet")

    walk(bundle, "")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Collect PHI-free diagnostics")
    parser.add_argument("--out", type=Path, help="Write JSON here (default: stdout)")
    parser.add_argument(
        "--force", action="store_true",
        help="Write even if the PHI scan objects. Do not use to send a bundle.",
    )
    args = parser.parse_args(argv)

    bundle = collect()
    problems = scan_for_phi(bundle)
    if problems:
        print("REFUSING: the bundle did not pass its own PHI scan:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        if not args.force:
            return 1
        bundle["contains_phi"] = "unverified"

    text = json.dumps(bundle, indent=2, default=str)
    if args.out:
        args.out.write_text(text)
        print(f"Wrote {args.out} ({len(text)} bytes).")
        print("Read it before you send it. It is meant to be readable.")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
