"""Acceptance T09, T10, T24: idempotency and commit failures (task 10.5).

Req 27.11 (T09), 27.12 (T10), 27.26 (T24), 20.1, 20.4, 20.5, 20.6.

All tests drive `record_temperatures` through the real HTTP app and database. Faults
come from the `faults` fixture (`services.uow.fault_injector`). They skip when no
PostgreSQL is available.
"""
from __future__ import annotations

import uuid

import pytest


def _key() -> str:
    return str(uuid.uuid4())


def _args(world, key: str, temperature: float = 3.0) -> dict:
    """One compliant fridge reading (fixture limits 0 to 4 C)."""
    site = world.a
    return {
        "establishment_id": site.establishment.id,
        "idempotency_key": key,
        "records": [{
            "equipment_id": site.equipment["fridge"].id,
            "temperature": temperature,
            "unit": "C",
        }],
    }


@pytest.fixture
def op(world, mcp, token_for):
    """`op.call(args)`, `op.rows()`: record_temperatures as the tenant A operator."""
    token = token_for(world.a.operator)

    class Op:
        def call(self, args: dict) -> dict:
            return mcp.tool("record_temperatures", args, token=token)

    return Op()


@pytest.fixture
def rows(world, count_rows):
    return lambda: count_rows("temperature_logs", world.a.tenant.id)


def _data(result: dict) -> dict:
    return result["structuredContent"]


def _code(result: dict) -> str:
    assert result.get("isError") is True, result
    return _data(result)["error"]["code"]


def _record_ids(result: dict) -> list:
    return [r["record_id"] for r in _data(result)["records"]]


def test_T09_repeated_request_creates_no_duplicate(world, op, rows):
    args = _args(world, _key())
    before = rows()

    first = op.call(args)
    assert first["isError"] is False
    assert _data(first)["persisted"] is True
    assert not _data(first).get("idempotent_replay")
    assert rows() == before + 1

    second = op.call(args)
    assert second["isError"] is False
    assert _data(second)["idempotent_replay"] is True
    assert _record_ids(second) == _record_ids(first)
    assert rows() == before + 1


def test_T09_same_key_with_different_content_is_a_conflict(world, op, rows):
    key = _key()
    assert op.call(_args(world, key, 3.0))["isError"] is False
    before = rows()

    assert _code(op.call(_args(world, key, 2.0))) == "IDEMPOTENCY_CONFLICT"
    assert rows() == before


def test_T10_database_failure_never_confirms_persistence(world, op, rows, faults):
    args = _args(world, _key())
    before = rows()
    faults.arm("before_commit")

    result = op.call(args)

    assert _code(result) in {"DATABASE_UNAVAILABLE", "PERSISTENCE_UNKNOWN"}
    assert _data(result).get("persisted") is not True
    assert rows() == before


def test_T10_nothing_is_stored_and_the_retry_is_not_a_replay(world, op, rows, faults):
    args = _args(world, _key())
    before = rows()
    faults.arm("before_commit")
    op.call(args)
    assert rows() == before

    retry = op.call(args)
    assert retry["isError"] is False
    assert _data(retry)["persisted"] is True
    assert not _data(retry).get("idempotent_replay")
    assert rows() == before + 1


def test_T24_response_dropped_after_commit_reconciles_on_retry(world, op, rows, faults):
    """Variant 1: the commit is real, the client sees a failure."""
    args = _args(world, _key())
    before = rows()
    faults.arm("after_commit")

    lost = op.call(args)

    assert _code(lost) == "PERSISTENCE_UNKNOWN"
    assert _data(lost).get("persisted") is not True
    assert rows() == before + 1  # the first attempt really committed

    retry = op.call(args)
    assert retry["isError"] is False
    assert _data(retry)["idempotent_replay"] is True
    assert _data(retry)["persisted"] is True
    assert len(_record_ids(retry)) == 1
    assert rows() == before + 1

    again = op.call(args)
    assert _record_ids(again) == _record_ids(retry)
    assert rows() == before + 1


def test_T24_commit_round_trip_fails_retry_creates_rows_once(world, op, rows, faults):
    """Variant 2: the connection fails while COMMIT is in flight (outcome unknown).

    The injector fails the round trip before the server commits, so the retry finds
    no key row and runs as a first attempt. Whichever side of the commit the failure
    fell on (variant 1 covers the other side), exactly one set of rows exists.
    """
    args = _args(world, _key())
    before = rows()
    faults.arm("before_commit")

    failed = op.call(args)

    assert _code(failed) == "PERSISTENCE_UNKNOWN"
    assert _data(failed).get("persisted") is not True

    retry = op.call(args)
    assert retry["isError"] is False
    assert _data(retry)["persisted"] is True
    assert rows() == before + 1

    replay = op.call(args)
    assert _data(replay)["idempotent_replay"] is True
    assert _record_ids(replay) == _record_ids(retry)
    assert rows() == before + 1


def test_T24_failure_before_commit_retry_creates_rows_exactly_once(world, op, rows):
    """Variant 3: the work fails before COMMIT is sent. Nothing is written, no key row."""
    key = _key()
    before = rows()
    bad = _args(world, key)
    bad["records"][0]["equipment_id"] = 2_000_000_000  # unknown equipment, fails mid-transaction

    failed = op.call(bad)

    assert failed["isError"] is True
    assert _data(failed).get("persisted") is not True
    assert rows() == before

    good = _args(world, key)
    retry = op.call(good)
    assert retry["isError"] is False
    assert _data(retry)["persisted"] is True
    assert not _data(retry).get("idempotent_replay")
    assert rows() == before + 1

    replay = op.call(good)
    assert _data(replay)["idempotent_replay"] is True
    assert rows() == before + 1
