"""TOTP multi-factor authentication.

Single-factor access to a system holding patient records is the first thing a
security assessor flags. This adds RFC 6238 TOTP with recovery codes.

Design notes:
  * The shared secret is stored in an encrypted column (`User.totp_secret`), so
    a database read alone does not yield a working second factor.
  * Backup codes are stored as hashes and consumed on use -- a stolen database
    must not hand over usable codes.
  * Enrolment is two-step: a secret is issued, then confirmed with a live code.
    MFA is not marked enabled until a code verifies, so a user cannot lock
    themselves out by walking away mid-setup.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from urllib.parse import quote

import pyotp

from app.config import get_settings

BACKUP_CODE_COUNT = 10
#: One period of clock skew either side. Wider windows meaningfully weaken TOTP.
VALID_WINDOW = 1


def new_secret() -> str:
    return pyotp.random_base32()


def provisioning_uri(secret: str, email: str) -> str:
    """otpauth:// URI for an authenticator app.

    Returned as a URI rather than a rendered QR image: the client renders it,
    so the secret never lands in an image cache or a server-side log.
    """
    settings = get_settings()
    return pyotp.TOTP(secret).provisioning_uri(
        name=email, issuer_name=quote(settings.mfa_issuer)
    )


def verify_code(secret: str | None, code: str) -> bool:
    if not secret or not code:
        return False
    cleaned = code.strip().replace(" ", "").replace("-", "")
    if not cleaned.isdigit():
        return False
    return pyotp.TOTP(secret).verify(cleaned, valid_window=VALID_WINDOW)


# --------------------------------------------------------------------------
# Backup codes
# --------------------------------------------------------------------------
def generate_backup_codes(count: int = BACKUP_CODE_COUNT) -> tuple[list[str], list[str]]:
    """Return (plaintext codes shown once, hashes to store)."""
    codes = [f"{secrets.token_hex(3)}-{secrets.token_hex(3)}" for _ in range(count)]
    return codes, [hash_backup_code(c) for c in codes]


def hash_backup_code(code: str) -> str:
    # High-entropy random codes do not need a slow KDF; SHA-256 keeps
    # verification cheap while never storing the code itself.
    return hashlib.sha256(_normalise(code).encode("utf-8")).hexdigest()


def consume_backup_code(code: str, stored: list[str] | None) -> list[str] | None:
    """Return the remaining hashes if `code` matched, else None.

    A backup code is single-use: the caller persists the returned list.
    """
    if not stored:
        return None
    candidate = hash_backup_code(code)
    for existing in stored:
        if hmac.compare_digest(candidate, existing):
            return [h for h in stored if not hmac.compare_digest(candidate, h)]
    return None


def _normalise(code: str) -> str:
    return code.strip().lower().replace(" ", "")
