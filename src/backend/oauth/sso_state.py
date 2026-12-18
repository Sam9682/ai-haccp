"""Signed, single-use SSO_State (requirements 2.1, 2.3, 2.4, 2.5, 2.6).

The state is ``CookieSigner.dumps({"n": nonce})``: a nonce of 128+ bits, signed
and expiring after 10 minutes. It can be verified without any cookie. Single
use is enforced by inserting the SHA-256 of the nonce into ``sso_state_used``
(primary key), so a replay hits the key and is refused. Expired rows are purged
on each consumption.
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Callable, Optional

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

if TYPE_CHECKING:  # login.py needs FastAPI; the signer is only used by duck typing
    from .login import CookieSigner

STATE_TTL_SECONDS = 600
NONCE_BYTES = 16  # 128 bits


def new_nonce() -> str:
    return secrets.token_urlsafe(NONCE_BYTES)


def nonce_hash(nonce: str) -> str:
    return hashlib.sha256(nonce.encode("utf-8")).hexdigest()


def issue_state(signer: CookieSigner, nonce: Optional[str] = None) -> tuple[str, str]:
    """Return ``(state, nonce)``. The nonce is also stored in the Pending_Cookie."""
    nonce = nonce or new_nonce()
    return signer.dumps({"n": nonce}, ttl=STATE_TTL_SECONDS), nonce


def verify_state(signer: CookieSigner, state: Optional[str]) -> Optional[str]:
    """Return the nonce if the signature is valid and unexpired, else None."""
    data = signer.loads(state)
    nonce = data.get("n") if data else None
    return nonce if isinstance(nonce, str) and nonce else None


def consume_state(conn: sa.engine.Connection, signer: CookieSigner, state: Optional[str],
                  expected_nonce: Optional[str] = None,
                  clock: Callable[[], float] = None) -> Optional[str]:
    """Verify and consume a state. Return the nonce, or None when refused.

    Refused: bad signature, expired, nonce differs from ``expected_nonce`` (when
    given), or already consumed. Runs inside the caller's transaction.
    """
    nonce = verify_state(signer, state)
    if nonce is None:
        return None
    if expected_nonce is not None and not secrets.compare_digest(
            nonce.encode(), expected_nonce.encode()):
        return None
    now = datetime.fromtimestamp((clock or signer._clock)(), tz=timezone.utc)
    conn.execute(sa.text("DELETE FROM sso_state_used WHERE expires_at < :now"), {"now": now})
    try:
        with conn.begin_nested():
            conn.execute(
                sa.text("INSERT INTO sso_state_used (nonce_hash, expires_at) VALUES (:h, :e)"),
                {"h": nonce_hash(nonce), "e": now + timedelta(seconds=STATE_TTL_SECONDS)})
    except IntegrityError:
        return None
    return nonce
