"""Acceptance T07, T08, T21 (task 10.4, Req 27.9, 27.10, 27.23).

T07 ambiguous equipment returns a confirmation request and creates no record.
T08 a missing temperature creates no record.
T21 an unknown measurement time leaves `measured_time` and `measured_at` empty
    and returns the MEASUREMENT_TIME_NOT_PROVIDED warning.

All three go through the real HTTP endpoint, dispatcher, services, and database.
"""
import secrets

import pytest
from sqlalchemy import text


def _key() -> str:
    return "t-" + secrets.token_hex(8)


@pytest.fixture(scope="module")
def ambiguous_site(factories):
    """A separate tenant with two equipment whose names share the words queried."""
    tenant = factories.tenant(f"acceptance-amb-{secrets.token_hex(3)}")
    est = factories.establishment(tenant, "Cuisine ambigue")
    user = factories.user(tenant, role="operator")
    factories.membership(user, role="operator", establishment=est, can_export=False)
    first = factories.equipment(est, name="Chambre froide 1", type_="fridge")
    second = factories.equipment(est, name="Chambre froide 2", type_="fridge")
    return tenant, est, user, (first, second)


def _log_count(count_rows, organization_id: int) -> int:
    return count_rows("temperature_logs", organization_id)


def test_T07_ambiguous_equipment_asks_for_confirmation_and_records_nothing(
        mcp, token_for, count_rows, ambiguous_site):
    tenant, est, user, (first, second) = ambiguous_site
    before = _log_count(count_rows, tenant.id)

    result = mcp.tool(
        "record_temperatures",
        {"establishment_id": est.id, "idempotency_key": _key(),
         "records": [{"equipment_name": "chambre froide", "temperature": 3.5}]},
        token=token_for(user))

    assert result["isError"] is True
    error = result["structuredContent"]["error"]
    assert error["code"] == "AMBIGUOUS_EQUIPMENT"
    candidate_ids = {c["id"] for c in error["details"]["candidates"]}
    assert candidate_ids == {first.id, second.id}
    assert result["structuredContent"].get("persisted") is not True
    assert _log_count(count_rows, tenant.id) == before


def test_T08_missing_temperature_creates_no_record(mcp, world, token_for, count_rows):
    site = world.a
    fridge = site.equipment["fridge"]
    before = _log_count(count_rows, site.tenant.id)

    result = mcp.tool(
        "record_temperatures",
        {"establishment_id": site.establishment.id, "idempotency_key": _key(),
         "records": [{"equipment_id": fridge.id, "measured_date": "today"}]},
        token=token_for(site.operator))

    assert result["isError"] is False
    data = result["structuredContent"]
    assert data["status"] == "not_recorded"
    assert data["persisted"] is False
    assert data["records"] == []
    assert [s["reason"] for s in data["skipped"]] == ["TEMPERATURE_MISSING"]
    assert _log_count(count_rows, site.tenant.id) == before


def test_T21_unknown_measurement_time_leaves_time_empty_with_warning(
        mcp, world, token_for, owner_engine):
    site = world.a
    fridge = site.equipment["fridge"]

    result = mcp.tool(
        "record_temperatures",
        {"establishment_id": site.establishment.id, "idempotency_key": _key(),
         "records": [{"equipment_id": fridge.id, "temperature": 3.0, "measured_date": "today"}]},
        token=token_for(site.operator))

    assert result["isError"] is False
    data = result["structuredContent"]
    assert data["status"] == "committed" and data["persisted"] is True
    assert len(data["records"]) == 1
    warnings = data["warnings"]
    assert [w["code"] for w in warnings] == ["MEASUREMENT_TIME_NOT_PROVIDED"]
    assert warnings[0]["equipment_id"] == fridge.id

    record_id = data["records"][0]["record_id"]
    with owner_engine.connect() as conn:
        row = conn.execute(
            text("SELECT measured_time, measured_at, recorded_at FROM temperature_logs WHERE id = :i"),
            {"i": record_id}).one()
    assert row.measured_time is None
    assert row.measured_at is None
    assert row.recorded_at is not None
