"""Fixed-window rate limiting.

Account lockout protects one account; it does nothing about an attacker spraying
one password across many accounts, or about a runaway client hammering the
upload endpoint. This is the missing control.

Implementation is an in-process counter. That is honest about its limits: with
several web workers each keeps its own window, so the effective limit is
`limit x workers`. For a single small instance that is fine, and it costs no
extra infrastructure. Behind a load balancer with many instances, put the real
limit in the WAF/proxy layer -- see docs/HIPAA.md.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from app.config import get_settings


@dataclass
class Decision:
    allowed: bool
    remaining: int
    retry_after: int


class FixedWindowLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        # key -> (window_start, count)
        self._windows: dict[str, tuple[float, int]] = {}

    def check(self, key: str, limit: int, window_seconds: int) -> Decision:
        now = time.monotonic()
        with self._lock:
            self._maybe_evict(now, window_seconds)
            start, count = self._windows.get(key, (now, 0))
            if now - start >= window_seconds:
                start, count = now, 0
            count += 1
            self._windows[key] = (start, count)

        if count > limit:
            return Decision(
                allowed=False,
                remaining=0,
                retry_after=max(1, int(window_seconds - (now - start))),
            )
        return Decision(allowed=True, remaining=max(0, limit - count), retry_after=0)

    def reset(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._windows.clear()
            else:
                self._windows.pop(key, None)

    def _maybe_evict(self, now: float, window_seconds: int) -> None:
        """Drop expired windows so the dict cannot grow without bound."""
        if len(self._windows) < 5000:
            return
        cutoff = now - window_seconds
        for key in [k for k, (start, _) in self._windows.items() if start < cutoff]:
            self._windows.pop(key, None)


_limiter = FixedWindowLimiter()


def check_login(identifier: str) -> Decision:
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return Decision(True, settings.login_rate_limit, 0)
    return _limiter.check(
        f"login:{identifier}",
        settings.login_rate_limit,
        settings.login_rate_window_seconds,
    )


def check_upload(clinic_id: str) -> Decision:
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return Decision(True, settings.upload_rate_limit, 0)
    return _limiter.check(
        f"upload:{clinic_id}",
        settings.upload_rate_limit,
        settings.upload_rate_window_seconds,
    )


def reset(key: str | None = None) -> None:
    """Test hook."""
    _limiter.reset(key)
