"""Failed-login throttling per account and per source address (Req 23.6).

Counters live in ``auth_attempts`` (fixed windows), so the limit holds across
replicas. Only failures are counted. Unknown accounts are counted too, so the
throttle does not reveal which accounts exist.
"""
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import sqlalchemy as sa

DEFAULT_MAX_PER_ACCOUNT = 5
DEFAULT_MAX_PER_IP = 20
DEFAULT_WINDOW_SECONDS = 900


def _positive_int(env, name: str, default: int) -> int:
    raw = env.get(name)
    if raw in (None, ""):
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < 1:
        raise ValueError(f"{name} must be at least 1")
    return value


@dataclass(frozen=True)
class ThrottleLimits:
    max_per_account: int = DEFAULT_MAX_PER_ACCOUNT
    max_per_ip: int = DEFAULT_MAX_PER_IP
    window_seconds: int = DEFAULT_WINDOW_SECONDS

    @classmethod
    def from_env(cls, environ=None) -> "ThrottleLimits":
        env = environ if environ is not None else os.environ
        return cls(
            max_per_account=_positive_int(env, "LOGIN_MAX_FAILURES_PER_ACCOUNT", DEFAULT_MAX_PER_ACCOUNT),
            max_per_ip=_positive_int(env, "LOGIN_MAX_FAILURES_PER_IP", DEFAULT_MAX_PER_IP),
            window_seconds=_positive_int(env, "LOGIN_THROTTLE_WINDOW_SECONDS", DEFAULT_WINDOW_SECONDS),
        )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_account(username: str) -> str:
    return (username or "").strip().lower()[:255]


class LoginThrottle:
    def __init__(self, engine, limits: ThrottleLimits, clock=_now):
        self.engine = engine
        self.limits = limits
        self._clock = clock

    def _window(self) -> datetime:
        now = self._clock()
        epoch = int(now.timestamp())
        start = epoch - epoch % self.limits.window_seconds
        return datetime.fromtimestamp(start, tz=timezone.utc)

    def retry_after(self) -> int:
        """Seconds until the current window ends."""
        window_end = self._window().timestamp() + self.limits.window_seconds
        return max(1, int(window_end - self._clock().timestamp()))

    def is_blocked(self, account: Optional[str], ip: str) -> bool:
        window = self._window()
        acct = normalize_account(account) if account else None
        with self.engine.connect() as conn:
            rows = conn.execute(sa.text(
                "SELECT subject_type, count FROM auth_attempts WHERE window_start = :w "
                "AND ((subject_type = 'ip' AND subject = :ip) "
                "  OR (subject_type = 'account' AND subject = :acct))"
            ), {"w": window, "ip": ip[:255], "acct": acct or ""}).all()
        for row in rows:
            if row.subject_type == "ip" and row.count >= self.limits.max_per_ip:
                return True
            if row.subject_type == "account" and acct and row.count >= self.limits.max_per_account:
                return True
        return False

    def record_failure(self, account: Optional[str], ip: str) -> None:
        window = self._window()
        subjects = [("ip", ip[:255])]
        if account:
            subjects.append(("account", normalize_account(account)))
        with self.engine.begin() as conn:
            for kind, subject in subjects:
                conn.execute(sa.text(
                    "INSERT INTO auth_attempts (subject_type, subject, window_start, count) "
                    "VALUES (:t, :s, :w, 1) "
                    "ON CONFLICT (subject_type, subject, window_start) "
                    "DO UPDATE SET count = auth_attempts.count + 1"
                ), {"t": kind, "s": subject, "w": window})
