"""Record tool handlers (task 7.6). Fake services, no database."""
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))

from remote_mcp import handlers_records as h  # noqa: E402
from remote_mcp.registry import TOOL_REGISTRY  # noqa: E402
from services.errors import ServiceError  # noqa: E402

TOOLS = ("record_temperatures", "record_cleaning", "list_temperature_records", "list_cleaning_records")


@pytest.mark.parametrize("name", TOOLS)
def test_registry_resolves_handler(name):
    assert TOOL_REGISTRY[name].resolve_handler() is getattr(h, name)


def test_record_temperatures_forwards_records(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        h._temperatures, "record_temperatures",
        lambda uow, est, records: seen.update(est=est, records=records) or {"status": "committed"},
    )
    out = h.record_temperatures("U", None, {"records": [{"temperature": 3}], "idempotency_key": "k"}, 5)
    assert out == {"status": "committed"}
    assert seen == {"est": 5, "records": [{"temperature": 3}]}


def test_record_cleaning_forwards_fields(monkeypatch):
    seen = {}
    monkeypatch.setattr(h._cleanings, "record_cleaning", lambda uow, est, **kw: seen.update(est=est, **kw) or {})
    h.record_cleaning("U", None, {"measured_date": "today", "result": "compliant", "zone_name": "Sol"}, 2)
    assert seen["est"] == 2 and seen["zone_name"] == "Sol" and seen["zone_id"] is None
    assert seen["result"] == "compliant"


def test_list_temperature_records_maps_arguments_and_paginates(monkeypatch):
    seen = {}
    rows = [{"id": i} for i in range(h.PAGE_SIZE + 5)]

    def fake(uow, est, **kw):
        seen.update(kw)
        return rows

    monkeypatch.setattr(h._temperatures, "list_temperature_records", fake)
    args = {"from": "2024-01-01", "to": "2024-01-31", "equipment_id": 4, "include_history": True}
    first = h.list_temperature_records("U", None, args, 1)
    assert seen == {
        "start_date": date(2024, 1, 1), "end_date": date(2024, 1, 31),
        "equipment_id": 4, "include_superseded": True,
    }
    assert len(first["records"]) == h.PAGE_SIZE and first["next_cursor"]
    second = h.list_temperature_records("U", None, {"cursor": first["next_cursor"]}, 1)
    assert second == {"records": rows[h.PAGE_SIZE:], "next_cursor": None}


def test_list_cleaning_records_maps_arguments(monkeypatch):
    seen = {}
    monkeypatch.setattr(h._cleanings, "list_cleaning_records", lambda uow, est, **kw: seen.update(kw) or [])
    out = h.list_cleaning_records("U", None, {"zone_id": 9, "from": "2024-02-01"}, 1)
    assert out == {"records": [], "next_cursor": None}
    assert seen == {"start_date": date(2024, 2, 1), "end_date": None, "zone_id": 9, "include_history": False}


def test_invalid_date_and_cursor_are_service_errors(monkeypatch):
    monkeypatch.setattr(h._cleanings, "list_cleaning_records", lambda uow, est, **kw: [])
    with pytest.raises(ServiceError):
        h.list_cleaning_records("U", None, {"from": "nope"}, 1)
    with pytest.raises(ServiceError):
        h.list_cleaning_records("U", None, {"cursor": "garbage"}, 1)
