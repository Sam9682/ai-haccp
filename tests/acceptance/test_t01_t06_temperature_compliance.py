"""Acceptance T01 to T06: temperature compliance (task 10.3, Req 27.3 to 27.8).

Thresholds come from `factories.THRESHOLD_FIXTURES` (freezer max -18, fridge 0 to 4,
vegetable fridge 2 to 8). Boundary values are read from the fixture, not hard-coded
in the application. Every call goes through the HTTP MCP endpoint as the operator.
"""
from __future__ import annotations

import uuid
from decimal import Decimal

from factories import THRESHOLD_FIXTURES


def _record(mcp, site, token, kind: str, value) -> dict:
    """Record one reading and return (structuredContent of the call)."""
    equipment = site.equipment[kind]
    result = mcp.tool(
        "record_temperatures",
        {
            "establishment_id": site.establishment.id,
            "idempotency_key": str(uuid.uuid4()),
            "records": [{
                "equipment_id": equipment.id,
                "temperature": value,
                "unit": "C",
                "measured_date": "today",
                "measured_time": "10:00",
            }],
        },
        token=token,
    )
    assert not result.get("isError"), result
    data = result["structuredContent"]
    assert data["persisted"] is True, data
    assert len(data["records"]) == 1, data
    return data["records"][0]


def _incidents(owner_engine, record_id: int) -> int:
    from sqlalchemy import text
    with owner_engine.connect() as conn:
        return conn.execute(
            text("SELECT count(*) FROM incidents WHERE source_record_type = 'temperature' "
                 "AND source_record_id = :r"), {"r": record_id}).scalar_one()


def test_T01_freezer_compliant(mcp, world, token_for, owner_engine):
    rec = _record(mcp, world.a, token_for(world.a.operator), "freezer", -19)
    assert rec["compliant"] is True
    assert rec["incident_id"] is None
    assert _incidents(owner_engine, rec["record_id"]) == 0


def test_T02_freezer_at_the_limit_compliant(mcp, world, token_for):
    limit = THRESHOLD_FIXTURES["freezer"][1]  # -18
    rec = _record(mcp, world.a, token_for(world.a.operator), "freezer", float(limit))
    assert rec["compliant"] is True
    assert rec["incident_id"] is None


def test_T03_freezer_out_of_range_creates_an_incident(mcp, world, token_for, owner_engine):
    rec = _record(mcp, world.a, token_for(world.a.operator), "freezer", -4)
    assert rec["compliant"] is False
    assert rec["corrective_action_required"] is True
    assert rec["incident_id"] is not None
    assert _incidents(owner_engine, rec["record_id"]) == 1


def test_T04_vegetable_fridge_compliant(mcp, world, token_for):
    lo, hi = THRESHOLD_FIXTURES["vegetable_fridge"]
    assert lo <= Decimal(2) <= hi
    rec = _record(mcp, world.a, token_for(world.a.operator), "vegetable_fridge", 2)
    assert rec["compliant"] is True
    assert rec["incident_id"] is None


def test_T05_fridge_at_the_limit_compliant(mcp, world, token_for):
    # The fixture upper limit of the fridge is 4 C (Req 27.7 quotes 5 C, which the
    # fixture would reject). The test uses the fixture limit, as the task requires.
    limit = THRESHOLD_FIXTURES["fridge"][1]
    rec = _record(mcp, world.a, token_for(world.a.operator), "fridge", float(limit))
    assert rec["compliant"] is True
    assert rec["incident_id"] is None


def test_T06_fridge_above_the_limit_non_compliant(mcp, world, token_for):
    limit = THRESHOLD_FIXTURES["fridge"][1]
    assert Decimal(6) > limit
    rec = _record(mcp, world.a, token_for(world.a.operator), "fridge", 6)
    assert rec["compliant"] is False
    assert rec["incident_id"] is not None
