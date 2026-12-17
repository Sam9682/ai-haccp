"""Unit tests for the scheduled maintenance jobs (Req 19.6, 20.6, 17.5), on in-memory SQLite."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
from services import audit, maintenance  # noqa: E402

NOW = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def engine():
    eng = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    with eng.begin() as c:
        c.execute(text("CREATE TABLE idempotency_keys (id INTEGER PRIMARY KEY, created_at TIMESTAMP)"))
        c.execute(text("CREATE TABLE export_files (id INTEGER PRIMARY KEY, expires_at TIMESTAMP)"))
        c.execute(text("CREATE TABLE audit_events (id INTEGER PRIMARY KEY, organization_id INT, "
                       "seq INT, hash TEXT)"))
    audit._last_anchored.clear()
    return eng


def _insert(eng, table, col, values):
    with eng.begin() as c:
        for v in values:
            c.execute(text(f"INSERT INTO {table} ({col}) VALUES (:v)"), {"v": v})


def _count(eng, table):
    with eng.connect() as c:
        return c.execute(text(f"SELECT count(*) FROM {table}")).scalar()


def test_retention_default_and_invalid():
    assert maintenance.idempotency_retention_days({}) == 30
    assert maintenance.idempotency_retention_days({"IDEMPOTENCY_RETENTION_DAYS": "7"}) == 7
    assert maintenance.idempotency_retention_days({"IDEMPOTENCY_RETENTION_DAYS": "0"}) == 30
    assert maintenance.idempotency_retention_days({"IDEMPOTENCY_RETENTION_DAYS": "x"}) == 30


def test_purge_idempotency_keys_only_old(engine):
    _insert(engine, "idempotency_keys", "created_at",
            [NOW - timedelta(days=31), NOW - timedelta(days=29)])
    assert maintenance.purge_idempotency_keys(engine, retention_days=30, now=NOW) == 1
    assert _count(engine, "idempotency_keys") == 1


def test_purge_expired_exports_only_expired(engine):
    _insert(engine, "export_files", "expires_at", [NOW - timedelta(minutes=1), NOW + timedelta(minutes=1)])
    assert maintenance.purge_expired_exports(engine, now=NOW) == 1
    assert _count(engine, "export_files") == 1


def test_purge_failure_returns_none(engine):
    with engine.begin() as c:
        c.execute(text("DROP TABLE export_files"))
    assert maintenance.purge_expired_exports(engine, now=NOW) is None


def test_anchor_posts_latest_per_tenant_and_not_twice(engine):
    with engine.begin() as c:
        for org, seq, h in [(1, 1, "a"), (1, 2, "b"), (2, 1, "c")]:
            c.execute(text("INSERT INTO audit_events (organization_id, seq, hash) VALUES (:o,:s,:h)"),
                      {"o": org, "s": seq, "h": h})
    posts = []
    poster = lambda url, payload: posts.append((url, payload))  # noqa: E731
    assert maintenance.anchor_audit_chains(engine, url="http://x", poster=poster) == 2
    assert {(p["organization_id"], p["seq"], p["hash"]) for _, p in posts} == {(1, 2, "b"), (2, 1, "c")}
    assert maintenance.anchor_audit_chains(engine, url="http://x", poster=poster) == 0


def test_anchor_failure_does_not_raise_and_retries(engine, monkeypatch):
    with engine.begin() as c:
        c.execute(text("INSERT INTO audit_events (organization_id, seq, hash) VALUES (1,1,'a')"))
    failures = []
    monkeypatch.setattr(maintenance, "_metric", lambda name, *a: failures.append(name))

    def boom(url, payload):
        raise RuntimeError("down")

    assert maintenance.anchor_audit_chains(engine, url="http://x", poster=boom) == 0
    assert failures == ["record_audit_anchor_failure"]
    posts = []
    assert maintenance.anchor_audit_chains(
        engine, url="http://x", poster=lambda u, p: posts.append(p)) == 1
    assert len(posts) == 1


def test_anchor_noop_without_url(engine, monkeypatch):
    monkeypatch.delenv("AUDIT_ANCHOR_URL", raising=False)
    assert maintenance.anchor_audit_chains(engine) == 0
