"""Acceptance tests T14, T15 and T16 (task 10.8; Req 27.16, 27.17, 27.18).

T14  a missing daily cleaning is flagged.
T15  a closed restaurant respects the calendar.
T16  a monthly CSV export matches a golden file and the stored rows exactly.

Each test builds its own tenant, so schedules and zones configured here cannot affect
other acceptance tests that share the session `world`. All calls go through the real MCP
endpoint, and stored rows are read as owner.

The server reads the real clock, so T14 and T15 use days of the last completed week.
A control without a record on a past open day is MISSED (design: status table).

Golden file: `golden/t16_temperatures_2025-03.csv`. Values that depend on the database
run (row ids, user ids, equipment ids, insertion time) are replaced by stable
placeholders before comparing: ids become R1, R2... (E1 for equipment, U1 for users) in
order of first appearance, and `recorded_at` becomes `<recorded_at>`. Everything else is
compared as stored. The golden file uses LF; the raw export is checked separately for CRLF.
To regenerate it after an intended format change, run with `UPDATE_GOLDEN=1`.
"""
from __future__ import annotations

import csv
import io
import os
import secrets
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import text

GOLDEN = Path(__file__).parent / "golden" / "t16_temperatures_2025-03.csv"


def _key() -> str:
    return secrets.token_hex(8)


def _ok(result: dict) -> dict:
    assert not result.get("isError"), result
    return result["structuredContent"]


# --------------------------------------------------------------------------- T14, T15


@pytest.fixture
def week():
    """Monday..Sunday of a week that ended at least two days ago, as ISO date strings."""
    ref = date.today() - timedelta(days=8)
    monday = ref - timedelta(days=ref.weekday())
    return [(monday + timedelta(days=i)).isoformat() for i in range(7)]


@pytest.fixture
def kitchen(factories):
    """A private tenant: manager, one fridge with a confirmed policy, and one cleaning zone to add."""
    tenant = factories.tenant(f"acc-t14-{secrets.token_hex(3)}")
    est = factories.establishment(tenant, "Cuisine T14")
    manager = factories.user(tenant, role="manager")
    factories.membership(manager, role="manager", establishment=est, can_export=True)
    fridge = factories.equipment(est, name="frigo t14", type_="fridge")
    factories.threshold(fridge, "fridge", entered_by=manager)
    return {"tenant": tenant, "est": est, "manager": manager, "fridge": fridge}


def _configure(mcp, kitchen, token, *, exceptions=(), slots=()) -> int:
    """Open Monday to Saturday, one daily cleaning zone. Returns the zone id."""
    schedule = {"working_days": [1, 2, 3, 4, 5, 6], "opening_time": "08:00", "closing_time": "20:00",
                "tolerance_minutes": 30}
    if slots:
        schedule["temperature_slots"] = list(slots)
    if exceptions:
        schedule["exceptions"] = [{"date": d, "open": False, "note": "fermeture"} for d in exceptions]
    _ok(mcp.tool("configure_establishment", {
        "establishment_id": kitchen["est"].id, "idempotency_key": _key(), "schedule": schedule,
    }, token=token))
    zone = _ok(mcp.tool("configure_cleaning_zone", {
        "establishment_id": kitchen["est"].id, "idempotency_key": _key(),
        "name": "Sol cuisine", "policy": {"frequency_type": "daily"},
    }, token=token))
    return zone["zone_id"]


def _cleaning_missing(mcp, kitchen, token, start, end) -> list:
    out = _ok(mcp.tool("get_missing_controls", {
        "establishment_id": kitchen["est"].id, "from": start, "to": end}, token=token))
    return [m for m in out["missing_controls"] if m["type"] == "cleaning"]


def test_T14_missing_daily_cleaning_is_flagged(mcp, kitchen, token_for, week):
    token = token_for(kitchen["manager"])
    zone_id = _configure(mcp, kitchen, token)
    tuesday, wednesday = week[1], week[2]

    # Cleaning done on Tuesday only.
    _ok(mcp.tool("record_cleaning", {
        "establishment_id": kitchen["est"].id, "idempotency_key": _key(), "zone_id": zone_id,
        "measured_date": tuesday, "measured_time": "10:00", "result": "compliant",
    }, token=token))

    missing = _cleaning_missing(mcp, kitchen, token, tuesday, wednesday)
    assert [(m["date"], m["zone"], m["status"]) for m in missing] == [(wednesday, "Sol cuisine", "MISSED")]

    status = _ok(mcp.tool("get_daily_status", {
        "establishment_id": kitchen["est"].id, "date": wednesday}, token=token))
    assert status["cleaning_controls"]["expected"] == 1
    assert status["cleaning_controls"]["completed"] == 0
    assert any(m["type"] == "cleaning" and m["zone"] == "Sol cuisine" for m in status["missing_controls"])

    # Recording the cleaning clears the flag.
    _ok(mcp.tool("record_cleaning", {
        "establishment_id": kitchen["est"].id, "idempotency_key": _key(), "zone_id": zone_id,
        "measured_date": wednesday, "measured_time": "10:00", "result": "compliant",
    }, token=token))
    assert _cleaning_missing(mcp, kitchen, token, tuesday, wednesday) == []
    status = _ok(mcp.tool("get_daily_status", {
        "establishment_id": kitchen["est"].id, "date": wednesday}, token=token))
    assert status["cleaning_controls"]["completed"] == 1


def test_T15_closed_days_respect_the_calendar(mcp, kitchen, token_for, week):
    token = token_for(kitchen["manager"])
    thursday, sunday = week[3], week[6]
    _configure(mcp, kitchen, token, exceptions=[thursday], slots=["08:00"])
    open_days = {d for i, d in enumerate(week) if i not in (3, 6)}  # Mon, Tue, Wed, Fri, Sat

    # No record exists, so every open day has a missing cleaning and a missing temperature.
    out = _ok(mcp.tool("get_missing_controls", {
        "establishment_id": kitchen["est"].id, "from": week[0], "to": week[6]}, token=token))
    for kind in ("cleaning", "temperature"):
        days = {m["date"] for m in out["missing_controls"] if m["type"] == kind}
        assert days == open_days, kind

    # A weekly closing day (Sunday) and an exceptional closure (Thursday) expect nothing.
    for closed in (sunday, thursday):
        status = _ok(mcp.tool("get_daily_status", {
            "establishment_id": kitchen["est"].id, "date": closed}, token=token))
        assert status["temperature_controls"]["expected"] == 0, closed
        assert status["cleaning_controls"]["expected"] == 0, closed
        assert status["missing_controls"] == [], closed

    # An open day still expects them.
    status = _ok(mcp.tool("get_daily_status", {
        "establishment_id": kitchen["est"].id, "date": week[4]}, token=token))
    assert status["temperature_controls"]["expected"] == 1
    assert status["cleaning_controls"]["expected"] == 1


# --------------------------------------------------------------------------- T16

EQUIPMENT_NAME = 'Frigo, bac "1"'  # comma and quotes exercise RFC 4180 quoting


@pytest.fixture
def register_site(factories):
    tenant = factories.tenant(f"acc-t16-{secrets.token_hex(3)}")
    est = factories.establishment(tenant, "Cuisine T16")  # Europe/Paris
    manager = factories.user(tenant, role="manager")
    factories.membership(manager, role="manager", establishment=est, can_export=True)
    operator = factories.user(tenant, role="operator")
    factories.membership(operator, role="operator", establishment=est)
    fridge = factories.equipment(est, name=EQUIPMENT_NAME, type_="fridge")
    factories.threshold(fridge, "fridge", entered_by=manager)  # fixture limits 0..4
    return {"tenant": tenant, "est": est, "manager": manager, "operator": operator, "fridge": fridge}


def _record(mcp, site, token, day, value, time=None) -> int:
    rec = {"equipment_id": site["fridge"].id, "temperature": value, "measured_date": day}
    if time:
        rec["measured_time"] = time
    out = _ok(mcp.tool("record_temperatures", {
        "establishment_id": site["est"].id, "idempotency_key": _key(), "records": [rec],
    }, token=token))
    assert out["persisted"] is True
    return out["records"][0]["record_id"]


def _normalize(csv_text: str) -> str:
    """Replace run-specific values by placeholders, see the module docstring. Returns LF text."""
    rows = list(csv.reader(io.StringIO(csv_text, newline="")))
    header, body = rows[0], rows[1:]
    col = {name: i for i, name in enumerate(header)}
    maps: dict = {"rec": {}, "equipment_id": {}, "recorded_by": {}}
    prefix = {"rec": "R", "equipment_id": "E", "recorded_by": "U"}

    def tag(kind: str, value: str) -> str:
        if value == "":
            return ""
        return maps[kind].setdefault(value, f"{prefix[kind]}{len(maps[kind]) + 1}")

    for r in body:  # record ids first, in row order, so links to later rows get stable names
        tag("rec", r[col["record_id"]])
    for r in body:
        r[col["record_id"]] = tag("rec", r[col["record_id"]])
        r[col["supersedes_id"]] = tag("rec", r[col["supersedes_id"]])
        r[col["superseded_by"]] = tag("rec", r[col["superseded_by"]])
        r[col["equipment_id"]] = tag("equipment_id", r[col["equipment_id"]])
        r[col["recorded_by"]] = tag("recorded_by", r[col["recorded_by"]])
        r[col["recorded_at"]] = "<recorded_at>"
    out = io.StringIO(newline="")
    csv.writer(out, dialect="excel", lineterminator="\n").writerows([header, *body])
    return out.getvalue()


def test_T16_monthly_csv_matches_golden_and_stored_rows(mcp, register_site, token_for, owner_engine):
    from services.exports import REGISTERS  # lazy: the harness skips when the stack is missing

    site = register_site
    operator_token = token_for(site["operator"])
    manager_token = token_for(site["manager"])
    args = {"establishment_id": site["est"].id}

    # Outside the month: must not appear in the export.
    _record(mcp, site, operator_token, "2025-02-28", "3.0", "09:00")
    _record(mcp, site, operator_token, "2025-04-01", "3.0", "09:00")
    # Inside March 2025.
    _record(mcp, site, operator_token, "2025-03-03", "3.0", "08:00")
    wrong = _record(mcp, site, operator_token, "2025-03-03", "6.5", "16:00")
    _record(mcp, site, operator_token, "2025-03-12", "2.5")                  # no time
    _record(mcp, site, operator_token, "2025-03-12", "5.25", "10:00")
    _record(mcp, site, operator_token, "2025-03-31", "4.0", "09:00")         # inclusive limit
    _ok(mcp.tool("correct_record", {
        **args, "idempotency_key": _key(), "record_type": "temperature", "record_id": wrong,
        "reason": "Erreur de lecture", "corrected_values": {"temperature": "3.5"},
    }, token=manager_token))

    export = _ok(mcp.tool("export_register", {
        **args, "register_type": "temperatures", "start_date": "2025-03-01",
        "end_date": "2025-03-31", "format": "csv",
    }, token=manager_token))
    assert export["delivery"] == "inline"
    raw = export["content"]
    assert not raw.startswith("\ufeff")
    assert "\r\n" in raw and "\n" not in raw.replace("\r\n", "")

    # 1. Golden file.
    normalized = _normalize(raw)
    if os.environ.get("UPDATE_GOLDEN") == "1":
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_bytes(normalized.encode("utf-8"))
    assert normalized == GOLDEN.read_bytes().decode("utf-8").replace("\r\n", "\n")

    # 2. Stored rows: same count, same values, same order.
    rows = list(csv.DictReader(io.StringIO(raw, newline="")))
    assert list(rows[0].keys()) == [c[0] for c in REGISTERS["temperatures"]]
    with owner_engine.connect() as conn:
        stored = conn.execute(text(
            "SELECT id, measured_date, measured_time, temperature, threshold_min, threshold_max, "
            "compliant, policy_version, supersedes_id FROM temperature_logs "
            "WHERE organization_id = :o AND establishment_id = :e "
            "AND measured_date BETWEEN '2025-03-01' AND '2025-03-31' "
            "ORDER BY measured_date, measured_time NULLS FIRST, id"),
            {"o": site["tenant"].id, "e": site["est"].id}).mappings().all()
        total = conn.execute(text(
            "SELECT count(*) FROM temperature_logs WHERE organization_id = :o AND establishment_id = :e"),
            {"o": site["tenant"].id, "e": site["est"].id}).scalar_one()
    assert total == len(stored) + 2  # the two rows outside March exist but are not exported
    assert len(rows) == len(stored) == export["row_count"] == 6
    superseded = {s["supersedes_id"] for s in stored if s["supersedes_id"] is not None}
    for csv_row, db_row in zip(rows, stored):
        assert int(csv_row["record_id"]) == db_row["id"]
        assert csv_row["measured_date"] == db_row["measured_date"].isoformat()
        assert csv_row["measured_time"] == (db_row["measured_time"].isoformat() if db_row["measured_time"] else "")
        assert Decimal(csv_row["temperature"]) == db_row["temperature"]
        assert Decimal(csv_row["threshold_min"]) == db_row["threshold_min"]
        assert Decimal(csv_row["threshold_max"]) == db_row["threshold_max"]
        assert csv_row["compliant"] == ("yes" if db_row["compliant"] else "no")
        assert int(csv_row["policy_version"]) == db_row["policy_version"]
        assert (int(csv_row["supersedes_id"]) if csv_row["supersedes_id"] else None) == db_row["supersedes_id"]
        assert csv_row["effective"] == ("no" if db_row["id"] in superseded else "yes")
