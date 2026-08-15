"""Password hashing, signed session cookies, and API-key handling."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timezone
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.config import get_settings

SESSION_COOKIE = "mia_session"
_hasher = PasswordHasher()


# --------------------------------------------------------------------------
# Passwords
# --------------------------------------------------------------------------
def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        _hasher.verify(password_hash, password)
        return True
    except (VerifyMismatchError, InvalidHashError, ValueError):
        return False


def password_problems(password: str) -> list[str]:
    """NIST 800-63B-flavoured checks: length first, composition second."""
    problems: list[str] = []
    if len(password) < 12:
        problems.append("Password must be at least 12 characters.")
    if not any(c.isalpha() for c in password):
        problems.append("Password must contain a letter.")
    if not any(c.isdigit() for c in password):
        problems.append("Password must contain a digit.")
    return problems


# --------------------------------------------------------------------------
# Sessions
# --------------------------------------------------------------------------
def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt="mia-session")


def issue_session(user_id: str, clinic_id: str) -> str:
    now = datetime.now(timezone.utc).timestamp()
    return _serializer().dumps(
        {"uid": user_id, "cid": clinic_id, "iat": now, "seen": now}
    )


def read_session(token: str) -> dict[str, Any] | None:
    """Validate a session cookie against both idle and absolute timeouts."""
    settings = get_settings()
    absolute_max = settings.session_absolute_timeout_hours * 3600
    try:
        data = _serializer().loads(token, max_age=absolute_max)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(data, dict) or "uid" not in data:
        return None

    now = datetime.now(timezone.utc).timestamp()
    last_seen = float(data.get("seen", data.get("iat", 0)))
    if now - last_seen > settings.session_idle_timeout_minutes * 60:
        return None
    return data


def refresh_session(data: dict[str, Any]) -> str:
    """Slide the idle window forward while preserving the absolute deadline."""
    refreshed = dict(data)
    refreshed["seen"] = datetime.now(timezone.utc).timestamp()
    return _serializer().dumps(refreshed)


# --------------------------------------------------------------------------
# API keys
# --------------------------------------------------------------------------
API_KEY_PREFIX = "mia_sk_"


def generate_api_key() -> tuple[str, str, str]:
    """Return (full_key, prefix, hash). The full key is shown exactly once."""
    raw = secrets.token_urlsafe(32)
    full = f"{API_KEY_PREFIX}{raw}"
    return full, full[:12], hash_api_key(full)


def hash_api_key(full_key: str) -> str:
    # A high-entropy random token does not need a slow KDF; SHA-256 keeps
    # lookup cheap while never storing the key itself.
    return hashlib.sha256(full_key.encode("utf-8")).hexdigest()


def api_key_matches(full_key: str, stored_hash: str) -> bool:
    return hmac.compare_digest(hash_api_key(full_key), stored_hash)
