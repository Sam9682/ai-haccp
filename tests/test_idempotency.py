"""Pure unit tests for services/idempotency (task 4.5). No database needed.

A small in-memory unit of work stands in for PostgreSQL. Req 11.7, 20.1-20.7.
"""
import sys
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, strategies as st
from sqlalchemy.exc import IntegrityError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))

from services import idempotency as idem  # noqa: E402
from services.context import Membership, Role, SCOPES, TenantContext  # noqa: E402
from services.errors import ErrorCode, ServiceError  # noqa: E402
from services.idempotency import fingerprint, run_idempotent  # noqa: E402


def test_fingerprint_ignores_key_and_dict_order():
    a = fingerprint("op", {"b": 1, "a": Decimal("2.50"), "idempotency_key": "k1"})
    b = fingerprint("op", {"a": Decimal("2.50"), "b": 1, "idempotency_key": "k2"})
    assert a == b and len(a) == 64


def test_fingerprint_differs_on_content_and_operation():
    base = fingerprint("op", {"a": 1})
    assert base != fingerprint("op", {"a": 2})
    assert base != fingerprint("other", {"a": 1})
    assert fingerprint("op", {"a": Decimal("2.5")}) != fingerprint("op", {"a": Decimal("2.50")})


@given(st.dictionaries(st.text(max_size=5), st.integers(), max_size=5), st.text(max_size=10))
def test_fingerprint_independent_of_key_value(args, k):
    assert fingerprint("op", {**args, "idempotency_key": k}) == fingerprint("op", args)


class _Result:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class FakeDB:
    def __init__(self):
        self.keys = {}  # (org, op, key) -> (fp, response)
        self.rows = []
        self.fail_commit = None  # "before" | "unknown" | "after"
        self.race = False


class FakeUoW:
    def __init__(self, db):
        self.db = db
        self.pending_rows = []
        self.pending_key = None
        self.persisted = False
        self.finished = False

    def execute(self, sql, params=None):
        if "pg_advisory" in sql:
            return _Result(None)
        if sql.startswith("SELECT fingerprint"):
            k = (params["org"], params["op"], params["key"])
            return _Result(self.db.keys.get(k))
        if sql.startswith("INSERT INTO idempotency_keys"):
            import json

            k = (params["org"], params["op"], params["key"])
            if self.db.race or k in self.db.keys:
                if self.db.race:  # the other transaction committed first
                    self.db.keys[k] = (params["fp"], json.loads(params["resp"]))
                    self.db.race = False
                    # keep the first result of the winner, not ours
                    self.db.keys[k] = (params["fp"], {"winner": True})
                raise IntegrityError("INSERT", {}, _PgErr("23505"))
            self.pending_key = (k, (params["fp"], json.loads(params["resp"])))
            return _Result(None)
        raise AssertionError(sql)

    def rollback(self):
        self.pending_rows, self.pending_key, self.finished = [], None, True

    def commit(self):
        mode = self.db.fail_commit
        if mode == "before":
            self.rollback()
            raise ServiceError(ErrorCode.DATABASE_UNAVAILABLE)
        self.db.rows += self.pending_rows
        if self.pending_key:
            self.db.keys[self.pending_key[0]] = self.pending_key[1]
        self.finished = True
        if mode == "unknown":
            raise ServiceError(ErrorCode.PERSISTENCE_UNKNOWN)
        self.persisted = True


class _PgErr(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.pgcode = code


@pytest.fixture
def db(monkeypatch):
    database = FakeDB()

    @contextmanager
    def fake_uow(ctx, **kwargs):
        u = FakeUoW(database)
        try:
            yield u
        finally:
            if not u.finished:
                u.rollback()

    monkeypatch.setattr(idem._uow, "unit_of_work", fake_uow)
    return database


CTX = TenantContext(
    user_id=1, organization_id=7, memberships=(Membership(Role.MANAGER, 1),),
    scopes=frozenset(SCOPES), tenant_establishment_ids=frozenset({1}),
)


def _work(n=1):
    def work(uow):
        uow.pending_rows.extend(["row"] * n)
        return {"status": "recorded", "count": n, "total": Decimal("1.50")}

    return work


def test_first_call_persists_after_commit(db):
    r = run_idempotent(CTX, "record", "k", {"a": 1}, _work())
    assert r["persisted"] is True and "idempotent_replay" not in r
    assert len(db.rows) == 1


def test_retry_replays_without_writing(db):
    first = run_idempotent(CTX, "record", "k", {"a": 1}, _work())
    again = run_idempotent(CTX, "record", "k", {"a": 1}, _work())
    assert again == {**first, "idempotent_replay": True}
    assert len(db.rows) == 1


def test_same_key_different_content_conflicts(db):
    run_idempotent(CTX, "record", "k", {"a": 1}, _work())
    with pytest.raises(ServiceError) as e:
        run_idempotent(CTX, "record", "k", {"a": 2}, _work())
    assert e.value.code is ErrorCode.IDEMPOTENCY_CONFLICT
    assert len(db.rows) == 1


def test_key_is_scoped_to_operation(db):
    run_idempotent(CTX, "record", "k", {"a": 1}, _work())
    run_idempotent(CTX, "other", "k", {"a": 1}, _work())
    assert len(db.rows) == 2


def test_failure_before_commit_then_retry_creates_rows_once(db):
    db.fail_commit = "before"
    with pytest.raises(ServiceError) as e:
        run_idempotent(CTX, "record", "k", {"a": 1}, _work())
    assert e.value.code is ErrorCode.DATABASE_UNAVAILABLE and db.rows == []
    db.fail_commit = None
    assert run_idempotent(CTX, "record", "k", {"a": 1}, _work())["persisted"] is True
    assert len(db.rows) == 1


def test_unknown_commit_outcome_then_retry_replays(db):
    db.fail_commit = "unknown"  # the commit really happened, the response was lost
    with pytest.raises(ServiceError) as e:
        run_idempotent(CTX, "record", "k", {"a": 1}, _work())
    assert e.value.code is ErrorCode.PERSISTENCE_UNKNOWN
    db.fail_commit = None
    r = run_idempotent(CTX, "record", "k", {"a": 1}, _work())
    assert r["idempotent_replay"] is True and r["persisted"] is True
    assert len(db.rows) == 1


def test_unique_violation_rereads_stored_result(db):
    db.race = True
    r = run_idempotent(CTX, "record", "k", {"a": 1}, _work())
    assert r == {"winner": True, "persisted": True, "idempotent_replay": True}
    assert db.rows == []


def test_missing_key_is_rejected(db):
    with pytest.raises(ServiceError) as e:
        run_idempotent(CTX, "record", "", {}, _work())
    assert e.value.code is ErrorCode.MISSING_CONFIGURATION
