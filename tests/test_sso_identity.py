"""authenticate_sso resolves by `sub` in strict mode (task 3.2).

Uses in-memory SQLite. ``oauth.sso_links.find_linked_user`` (task 2.2) is
replaced by a small SQL implementation with the same contract, so this file
does not depend on that task's timing.
"""
import sys
import types
from pathlib import Path

import pytest
import sqlalchemy as sa
from hypothesis import HealthCheck, given, settings, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
from oauth import identity  # noqa: E402


def _find_linked_user(conn, sub, provider="agentic-ai"):
    return conn.execute(sa.text(
        "SELECT u.id, u.email, u.password_hash, u.name, u.role, u.organization_id, u.is_active "
        "FROM sso_identities s JOIN users u ON u.id = s.user_id "
        "WHERE s.provider = :p AND s.subject = :s"), {"p": provider, "s": sub}).first()


@pytest.fixture
def engine(monkeypatch):
    mod = types.ModuleType("oauth.sso_links")
    mod.find_linked_user = _find_linked_user
    import oauth
    monkeypatch.setitem(sys.modules, "oauth.sso_links", mod)
    monkeypatch.setattr(oauth, "sso_links", mod, raising=False)
    eng = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool)
    with eng.begin() as c:
        c.execute(sa.text(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, password_hash TEXT, name TEXT, "
            "role TEXT, organization_id INTEGER, is_active BOOLEAN)"))
        c.execute(sa.text(
            "CREATE TABLE sso_identities (id INTEGER PRIMARY KEY, provider TEXT, subject TEXT, user_id INTEGER)"))
        c.execute(sa.text(
            "INSERT INTO users VALUES (1,'ann@x.fr','h','Ann','manager',7,1),"
            "(2,'off@x.fr','h','Off','user',7,0),(3,'orphan@x.fr','h','Orph','user',NULL,1)"))
        c.execute(sa.text(
            "INSERT INTO sso_identities VALUES (1,'agentic-ai','u_ann',1),(2,'agentic-ai','u_off',2),"
            "(3,'agentic-ai','u_orph',3)"))
    return eng


def _validator(info):
    return lambda token: info


def _count(engine):
    with engine.connect() as c:
        return c.execute(sa.text("SELECT count(*) FROM users")).scalar()


def test_strict_resolves_by_sub_whatever_the_email(engine):
    info = {"sub": "u_ann", "email": "other@elsewhere.com", "amr": ["pwd", "mfa"]}
    got = identity.authenticate_sso(engine, "t", _validator(info), mode="strict")
    assert (got.user_id, got.organization_id) == (1, 7)


def test_strict_refuses_without_link_and_creates_nothing(engine):
    info = {"sub": "u_new", "email": "ann@x.fr", "amr": ["mfa"]}
    assert identity.authenticate_sso(engine, "t", _validator(info), mode="strict") is None
    assert _count(engine) == 3


def test_strict_requires_mfa(engine):
    for amr in (["pwd"], [], None, "mfa-ish"):
        info = {"sub": "u_ann", "email": "ann@x.fr", "amr": amr}
        assert identity.authenticate_sso(engine, "t", _validator(info), mode="strict") is None


def test_strict_refuses_inactive_and_orgless_users(engine):
    for sub in ("u_off", "u_orph"):
        info = {"sub": sub, "amr": ["mfa"]}
        assert identity.authenticate_sso(engine, "t", _validator(info), mode="strict") is None


def test_strict_refuses_invalid_token_or_missing_sub(engine):
    assert identity.authenticate_sso(engine, "t", _validator(None), mode="strict") is None
    assert identity.authenticate_sso(engine, "t", _validator({"amr": ["mfa"]}), mode="strict") is None


def test_legacy_keeps_email_matching_without_mfa_or_link(engine):
    info = {"email": "ANN@x.fr"}
    assert identity.authenticate_sso(engine, "t", _validator(info)).user_id == 1
    assert identity.authenticate_sso(engine, "t", _validator({"email": "ghost@x.fr"})) is None
    assert identity.authenticate_sso(engine, "t", _validator({"email": "off@x.fr"})) is None
    assert _count(engine) == 3


@settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(amr=st.lists(st.sampled_from(["pwd", "mfa", "otp", "hwk", "sms"]), max_size=4))
def test_property_8_mfa_gate_in_strict_mode(engine, amr):
    """**Validates: Requirements 7.3**"""
    info = {"sub": "u_ann", "amr": amr}
    got = identity.authenticate_sso(engine, "t", _validator(info), mode="strict")
    assert (got is not None) == ("mfa" in amr)
