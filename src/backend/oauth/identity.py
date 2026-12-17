"""Identity hook for the OAuth login page (task 6.3, requirement 4.3).

Implements the hook recorded in docs/feasibility/spike-sso-hook.md. Both
functions return the user and tenant ids, or None. Neither issues the legacy
JWT, and neither imports ``main.py``.

The user lookup goes through the ``auth_find_user`` security-definer function
on PostgreSQL, because the row level security of ``users`` hides every row
until a tenant is set, and no tenant is known before login. Other dialects
(the SQLite test database) query ``users`` directly.
"""
import hashlib
import hmac
import json
import logging
import urllib.request
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import urlsplit

import sqlalchemy as sa

log = logging.getLogger(__name__)

# Verified against when the account does not exist, so that an unknown account
# and a wrong password take about the same time.
_dummy_hash: Optional[str] = None

SsoValidator = Callable[[str], Optional[dict]]


@dataclass(frozen=True)
class UserIdentity:
    user_id: int
    organization_id: int


def _bcrypt_verify(plain: str, stored_hash: str) -> bool:
    try:
        from passlib.context import CryptContext
        return CryptContext(schemes=["bcrypt"], deprecated="auto").verify(plain, stored_hash)
    except Exception:
        return False


def _burn_time(password: str) -> None:
    global _dummy_hash
    try:
        from passlib.context import CryptContext
        ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")
        if _dummy_hash is None:
            _dummy_hash = ctx.hash("unused-password")
        ctx.verify(password, _dummy_hash)
    except Exception:
        pass


def verify_password(plain: str, stored_hash: str) -> bool:
    """Same two-step check as main.py /auth/login: bcrypt, then unsalted sha256.

    The sha256 fallback exists for the demo and admin users (audit finding).
    """
    if not isinstance(stored_hash, str) or not stored_hash:
        return False
    if _bcrypt_verify(plain, stored_hash):
        return True
    return hmac.compare_digest(hashlib.sha256(plain.encode()).hexdigest(), stored_hash)


def find_user(conn, username: str):
    if conn.dialect.name == "postgresql":
        return conn.execute(sa.text("SELECT * FROM auth_find_user(:u)"), {"u": username}).first()
    return conn.execute(sa.text(
        "SELECT id, email, password_hash, name, role, organization_id, is_active "
        "FROM users WHERE lower(email) = lower(:u) LIMIT 1"), {"u": username}).first()


def _identity(row) -> Optional[UserIdentity]:
    # A user without a tenant cannot receive a grant.
    if row is None or not row.is_active or row.organization_id is None:
        return None
    return UserIdentity(user_id=row.id, organization_id=row.organization_id)


def authenticate_password(engine, username: str, password: str) -> Optional[UserIdentity]:
    with engine.connect() as conn:
        row = find_user(conn, username)
    if row is None:
        _burn_time(password)
        return None
    ok = verify_password(password, row.password_hash)
    return _identity(row) if ok else None


def authenticate_sso(engine, sso_token: str, validate: SsoValidator) -> Optional[UserIdentity]:
    """Look up the user whose email the provider vouches for. Never creates accounts."""
    info = validate(sso_token)
    email = info.get("email") if isinstance(info, dict) else None
    if not isinstance(email, str) or not email:
        return None
    with engine.connect() as conn:
        return _identity(find_user(conn, email))


def http_sso_validator(provider_url: str, timeout: float = 5.0) -> SsoValidator:
    """POST {provider}/sso/validate with {"token": ...} (docs/SSO_README.md)."""
    parts = urlsplit(provider_url)
    if parts.scheme != "https" and not (
            parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1", "::1"}):
        raise ValueError("SSO_PROVIDER_URL must be an HTTPS URL")
    endpoint = provider_url.rstrip("/") + "/sso/validate"

    def validate(token: str) -> Optional[dict]:
        req = urllib.request.Request(
            endpoint, data=json.dumps({"token": token}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (scheme checked)
                body = json.loads(resp.read(65536))
        except Exception:
            log.warning("SSO validation request failed")
            return None
        if isinstance(body, dict) and body.get("valid") is True and isinstance(body.get("user"), dict):
            return body["user"]
        return None

    return validate
