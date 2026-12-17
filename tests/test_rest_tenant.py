"""REST tenant context helpers (task 9.1; Req 1.12, 18.6, 3.1).

These tests need no PostgreSQL. The tenant database path itself is covered by the
migrated-database fixtures in tests/conftest.py.
"""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))

import rest_tenant  # noqa: E402
from services.context import Membership, Role, TenantContext  # noqa: E402


@pytest.mark.parametrize(
    "value,expected",
    [("", False), ("sqlite:///x.db", False), ("postgresql+psycopg2://haccp_app@h/db", True)],
)
def test_tenant_mode_needs_a_non_sqlite_app_url(monkeypatch, value, expected):
    monkeypatch.setenv("DATABASE_URL_APP", value)
    assert rest_tenant.tenant_mode() is expected


def _session_with(ctx):
    s = Session()
    if ctx is not None:
        s.info["tenant_context"] = ctx
    return s


def _ctx(memberships, tenant_ids):
    return TenantContext(
        user_id=1, organization_id=1, memberships=tuple(memberships),
        tenant_establishment_ids=frozenset(tenant_ids),
    )


def test_single_establishment_id_rules():
    one = _ctx([Membership(Role.OPERATOR, 7)], {7, 8})
    wide_one_site = _ctx([Membership(Role.MANAGER, None)], {7})
    wide_two_sites = _ctx([Membership(Role.MANAGER, None)], {7, 8})
    assert rest_tenant.single_establishment_id(_session_with(one)) == 7
    assert rest_tenant.single_establishment_id(_session_with(wide_one_site)) == 7
    assert rest_tenant.single_establishment_id(_session_with(wide_two_sites)) is None
    assert rest_tenant.single_establishment_id(_session_with(_ctx([], {7}))) is None
    assert rest_tenant.single_establishment_id(_session_with(None)) is None  # SQLite fallback


def _dbapi_error(**attrs):
    return DBAPIError("UPDATE", {}, SimpleNamespace(**attrs))


def test_governed_error_detection_matches_only_hg001():
    assert rest_tenant.is_governed_mutation_error(_dbapi_error(pgcode="HG001"))
    assert rest_tenant.is_governed_mutation_error(_dbapi_error(sqlstate="HG001"))
    assert not rest_tenant.is_governed_mutation_error(_dbapi_error(pgcode="23505"))
    assert not rest_tenant.is_governed_mutation_error(ValueError("HG001"))


def test_session_controlling_the_transaction_really_commits_and_reapplies_settings():
    """Same Session setup as tenant_session, on SQLite: commit() must persist, and
    each new transaction must fire after_begin (where the tenant settings are set)."""
    from sqlalchemy import event

    engine = create_engine("sqlite://")
    with engine.connect() as conn:
        conn.execute(text("CREATE TABLE t (v INTEGER)"))
        conn.commit()
        tx = conn.begin()
        session = Session(bind=conn, autoflush=False, join_transaction_mode="control_fully")
        begins = []
        event.listen(session, "after_begin", lambda *a: begins.append(1))
        session.execute(text("INSERT INTO t VALUES (1)"))
        session.commit()
        session.execute(text("INSERT INTO t VALUES (2)"))
        session.commit()
        session.close()
        assert len(begins) == 2
        assert not tx.is_active
    with engine.connect() as other:
        assert other.execute(text("SELECT count(*) FROM t")).scalar() == 2
