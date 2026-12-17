"""Acceptance tests T12, T13 and T19 (task 10.7; Req 27.14, 27.15, 27.21).

T12  a correction keeps the original record.
T13  a threshold change keeps the history and the policy version stored on earlier records.
T19  a declared corrective action updates the incident.

Each test uses its own tenant, so changing thresholds here cannot affect other
acceptance tests that share the session `world`. All calls go through the real MCP
endpoint; database state is read as owner to check what was stored.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timezone

import pytest
from sqlalchemy import text


def _key() -> str:
    return secrets.token_hex(8)


@pytest.fixture
def site(factories):
    """A private tenant: manager, operator, and one fridge with a confirmed policy (version 1)."""
    tenant = factories.tenant(f"acc-t12-{secrets.token_hex(3)}")
    est = factories.establishment(tenant, "Cuisine T12")
    manager = factories.user(tenant, role="manager")
    factories.membership(manager, role="manager", establishment=est, can_export=True)
    operator = factories.user(tenant, role="operator")
    factories.membership(operator, role="operator", establishment=est)
    fridge = factories.equipment(est, name="frigo test", type_="fridge")
    policy = factories.threshold(fridge, "fridge", entered_by=manager)  # fixture limits 0..4
    return {"tenant": tenant, "est": est, "manager": manager, "operator": operator,
            "fridge": fridge, "policy": policy}


def _ok(result: dict) -> dict:
    assert not result.get("isError"), result
    return result["structuredContent"]


def _record(mcp, site, token, value, time="09:00") -> dict:
    out = _ok(mcp.tool("record_temperatures", {
        "establishment_id": site["est"].id, "idempotency_key": _key(),
        "records": [{"equipment_id": site["fridge"].id, "temperature": value,
                     "measured_date": "today", "measured_time": time}],
    }, token=token))
    assert out["persisted"] is True
    return out["records"][0]


def _row(owner_engine, table: str, row_id: int) -> dict:
    with owner_engine.connect() as conn:
        row = conn.execute(text(f"SELECT * FROM {table} WHERE id = :i"), {"i": row_id}).mappings().one()
    return dict(row)


def test_T12_correction_keeps_original(mcp, site, token_for, owner_engine, count_rows):
    operator_token = token_for(site["operator"])
    manager_token = token_for(site["manager"])
    original = _record(mcp, site, operator_token, "3.0")
    assert original["compliant"] is True
    before = _row(owner_engine, "temperature_logs", original["record_id"])
    org = site["tenant"].id
    audit_before = count_rows("audit_events", org)

    out = _ok(mcp.tool("correct_record", {
        "establishment_id": site["est"].id, "idempotency_key": _key(),
        "record_type": "temperature", "record_id": original["record_id"],
        "reason": "Erreur de saisie", "corrected_values": {"temperature": "6.0"},
    }, token=manager_token))
    new_id = out["new_record_id"]
    assert out["original_record_id"] == original["record_id"]
    assert new_id != original["record_id"]

    # The original row is unchanged, column for column.
    assert _row(owner_engine, "temperature_logs", original["record_id"]) == before
    # The new row is linked to it and carries the corrected value.
    new_row = _row(owner_engine, "temperature_logs", new_id)
    assert new_row["supersedes_id"] == original["record_id"]
    assert float(new_row["temperature"]) == 6.0
    with owner_engine.connect() as conn:
        links = conn.execute(text("SELECT count(*) FROM record_corrections WHERE organization_id = :o"),
                             {"o": org}).scalar_one()
    assert links == 1
    assert count_rows("audit_events", org) > audit_before

    # Effective listing shows the correction only; the history shows both.
    args = {"establishment_id": site["est"].id}
    effective = {r["id"] for r in _ok(mcp.tool("list_temperature_records", args, token=manager_token))["records"]}
    assert new_id in effective and original["record_id"] not in effective
    history = {r["id"] for r in _ok(mcp.tool(
        "list_temperature_records", {**args, "include_history": True}, token=manager_token))["records"]}
    assert {new_id, original["record_id"]} <= history


def test_T12_correction_without_reason_changes_nothing(mcp, site, token_for, owner_engine, count_rows):
    original = _record(mcp, site, token_for(site["operator"]), "3.0")
    org = site["tenant"].id
    rows_before = count_rows("temperature_logs", org)
    result = mcp.tool("correct_record", {
        "establishment_id": site["est"].id, "idempotency_key": _key(),
        "record_type": "temperature", "record_id": original["record_id"],
        "reason": "", "corrected_values": {"temperature": "6.0"},
    }, token=token_for(site["manager"]))
    assert result.get("isError") or "error" in result or "code" in result
    assert count_rows("temperature_logs", org) == rows_before


def test_T13_threshold_change_preserves_history(mcp, site, token_for, owner_engine):
    operator_token = token_for(site["operator"])
    manager_token = token_for(site["manager"])
    old = _record(mcp, site, operator_token, "3.0", "08:00")
    assert old["compliant"] is True and old["policy_version"] == 1
    assert (old["threshold_min"], old["threshold_max"]) == (0, 4)

    # The user sets a new limit. The value comes from the test, not from the server.
    cfg = _ok(mcp.tool("configure_establishment", {
        "establishment_id": site["est"].id, "idempotency_key": _key(),
        "thresholds": [{"equipment_id": site["fridge"].id, "min": "0", "max": "2"}],
    }, token=manager_token))
    assert len(cfg["policy_version_ids"]) == 1

    with owner_engine.connect() as conn:
        versions = conn.execute(text(
            "SELECT version, min_c, max_c, status FROM temperature_policies "
            "WHERE equipment_id = :q ORDER BY version"), {"q": site["fridge"].id}).all()
    assert [v[0] for v in versions] == [1, 2]
    assert (float(versions[0][1]), float(versions[0][2])) == (0.0, 4.0)  # version 1 untouched
    assert (float(versions[1][1]), float(versions[1][2])) == (0.0, 2.0)
    assert versions[1][3] == "confirmed"

    # The earlier record keeps the version and result it was stored with.
    stored = _row(owner_engine, "temperature_logs", old["record_id"])
    assert stored["policy_version"] == 1 and stored["compliant"] is True

    # The same value is now evaluated against version 2.
    new = _record(mcp, site, operator_token, "3.0", "10:00")
    assert new["policy_version"] == 2
    assert new["compliant"] is False
    assert new["threshold_max"] == 2


def test_T19_corrective_action_updates_incident(mcp, site, token_for, owner_engine):
    operator_token = token_for(site["operator"])
    bad = _record(mcp, site, operator_token, "7.5")
    assert bad["compliant"] is False
    incident_id = bad["incident_id"]
    assert incident_id is not None

    args = {"establishment_id": site["est"].id}
    listed = _ok(mcp.tool("list_incidents", args, token=operator_token))["incidents"]
    assert [i for i in listed if i["id"] == incident_id][0]["has_corrective_action"] is False

    out = _ok(mcp.tool("record_corrective_action", {
        **args, "idempotency_key": _key(), "incident_id": incident_id,
        "description": "Produits déplacés vers un autre frigo",
        "product_disposition": "TRANSFERRED",
        "performed_at": datetime.now(timezone.utc).isoformat(),
    }, token=operator_token))
    assert out["incident_id"] == incident_id

    incident = _row(owner_engine, "incidents", incident_id)
    assert incident["has_corrective_action"] is True
    assert incident["status"] == "open"  # declaring an action is not a closure
    action = _row(owner_engine, "corrective_actions", out["corrective_action_id"])
    assert action["incident_id"] == incident_id
    assert action["product_disposition"] == "TRANSFERRED"

    listed = _ok(mcp.tool("list_incidents", args, token=operator_token))["incidents"]
    assert [i for i in listed if i["id"] == incident_id][0]["has_corrective_action"] is True
