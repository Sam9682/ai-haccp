"""Spike (task 1.2): resolve a user id from password login or SSO callback.

Throwaway proof of concept. It never issues the legacy JWT and does not import
`main.py` (importing it builds the FastAPI app and reads JWT_SECRET).
Run: python src/backend/oauth/spike_identity_hook.py
"""
import hashlib
import hmac
import os
import sys
from typing import Callable, Optional

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from passlib.context import CryptContext  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# An SSO validator takes the token and returns user info
# ({"email": ...}) or None. Production code would POST to
# {SSO_PROVIDER_URL}/sso/validate with {"token": token}.
SsoValidator = Callable[[str], Optional[dict]]


def verify_password(plain: str, stored_hash: str) -> bool:
    """Same two-step check as main.py /auth/login: bcrypt, then unsalted sha256."""
    try:
        if pwd_context.verify(plain, stored_hash):
            return True
    except Exception:
        pass
    return hmac.compare_digest(hashlib.sha256(plain.encode()).hexdigest(), stored_hash)


def authenticate_password(db: Session, email: str, password: str) -> Optional[int]:
    from models import User

    user = db.query(User).filter(User.email == email).first()
    if user is None or not user.is_active:
        return None
    return user.id if verify_password(password, user.password_hash) else None


def authenticate_sso(db: Session, sso_token: str, validate: SsoValidator) -> Optional[int]:
    from models import User

    info = validate(sso_token)
    if not info or not info.get("email"):
        return None
    # Look up only. Never auto-create accounts from an OAuth login.
    user = db.query(User).filter(User.email == info["email"]).first()
    if user is None or not user.is_active:
        return None
    return user.id


def _demo() -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from models import Base, Organization, User

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    org = Organization(name="Spike", type="restaurant")
    db.add(org)
    db.commit()
    db.add_all([
        User(email="bc@x.fr", password_hash=pwd_context.hash("pw1"), name="B", role="manager", organization_id=org.id),
        User(email="sha@x.fr", password_hash=hashlib.sha256(b"pw2").hexdigest(), name="S", role="admin", organization_id=org.id),
        User(email="off@x.fr", password_hash=hashlib.sha256(b"pw3").hexdigest(), name="O", role="user", organization_id=org.id, is_active=False),
    ])
    db.commit()
    ids = {u.email: u.id for u in db.query(User).all()}

    fake_provider = {"good-token": {"email": "bc@x.fr"}, "unknown-user": {"email": "nobody@x.fr"}}
    validate = fake_provider.get

    checks = [
        ("password, bcrypt hash", authenticate_password(db, "bc@x.fr", "pw1") == ids["bc@x.fr"]),
        ("password, sha256 hash", authenticate_password(db, "sha@x.fr", "pw2") == ids["sha@x.fr"]),
        ("wrong password", authenticate_password(db, "bc@x.fr", "bad") is None),
        ("inactive user", authenticate_password(db, "off@x.fr", "pw3") is None),
        ("sso valid token", authenticate_sso(db, "good-token", validate) == ids["bc@x.fr"]),
        ("sso invalid token", authenticate_sso(db, "forged", validate) is None),
        ("sso unknown user, no auto-create", authenticate_sso(db, "unknown-user", validate) is None
         and db.query(User).filter(User.email == "nobody@x.fr").count() == 0),
    ]
    for name, ok in checks:
        print(("PASS " if ok else "FAIL ") + name)
    sys.exit(0 if all(ok for _, ok in checks) else 1)


if __name__ == "__main__":
    _demo()
