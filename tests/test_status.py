"""Pure unit tests for services/status (task 4.11). No database needed.
Req 16.1, 16.2, 16.3, 16.6, 16.7, 16.8, 16.9.
"""
import sys
from datetime import date, datetime, time, timezone
from pathlib import Path

import pytest
from hypothesis import given, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
from services import schedule as sch  # noqa: E402
from services import status  # noqa: E402
from services.context import Membership, Role, TenantContext  # noqa: E402
from services.errors import ErrorCode, ServiceError  # noqa: E402

CTX = TenantContext(
    user_id=1, organization_id=1, memberships=(Membership(Role.OPERATOR, 5),),
    scopes=frozenset({"haccp.records.read"}), tenant_establishment_ids=frozenset({5}),
)
# 2025-03-14 is a Friday, Paris is UTC+1 on that date.
NOW = datetime(2025, 3, 14, 16, 0, tzinfo=timezone.utc)  # 17:00 local
SCHEDULE = {"working_days": [1, 2, 3, 4, 5], "opening_hours": None, "exceptions": [],
            "temperature_slots": ["08:00", "16:00"], "tolerance_minutes": 30}


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def first(self):
        return self.rows[0] if self.rows else None

    def all(self):
        return self.rows


class _Uow:
    def __init__(self, temps=(), cleans=(), schedule=SCHEDULE, zones=(), incidents=()):
        self.ctx = CTX
        self.temps, self.cleans, self.schedule = list(temps), list(cleans), schedule
        self.zones, self.incidents = list(zones), list(incidents)
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append(sql)
        if "FROM establishments" in sql:
            return _Result([{"id": 5, "name": "Site", "timezone": "Europe/Paris"}])
        if "FROM control_schedules" in sql:
            return _Result([self.schedule] if self.schedule else [])
        if "FROM equipment_aliases" in sql or "FROM cleaning_policies" in sql:
            return _Result([])
        if "FROM temperature_policies" in sql:
            return _Result([{"equipment_id": 1, "version": 1, "min_c": 0, "max_c": 4, "unit": "C",
                             "source": "user", "confirmed_by": 1, "confirmed_at": None},
                            {"equipment_id": 2, "version": 1, "min_c": -25, "max_c": -18,
                             "unit": "C", "source": "user", "confirmed_by": 1, "confirmed_at": None}])
        if "FROM equipment" in sql:
            return _Result([{"id": 1, "name": "Frigo", "type": "fridge", "active": True},
                            {"id": 2, "name": "Congélateur", "type": "freezer", "active": True}])
        if "FROM cleaning_zones" in sql:
            return _Result(self.zones)
        if "FROM temperature_records_effective" in sql:
            return _Result(self.temps)
        if "FROM cleaning_records_effective" in sql:
            return _Result(self.cleans)
        if "FROM incidents" in sql:
            return _Result(self.incidents)
        raise AssertionError(f"unexpected statement: {sql}")


def _t(id_, eq, hh, mm, compliant):
    return {"id": id_, "subject_id": eq, "measured_date": date(2025, 3, 14),
            "measured_time": time(hh, mm), "measured_at": None, "compliant": compliant}


def test_daily_status_counts():
    uow = _Uow(temps=[_t(10, 1, 8, 5, True), _t(11, 2, 8, 0, False), _t(12, 2, 16, 0, False)],
               incidents=[{"id": 77, "status": "open", "has_corrective_action": False,
                           "subject": "Congélateur"}])
    out = status.get_daily_status(uow, CTX, 5, "2025-03-14", now=NOW)
    assert out["temperature_controls"] == {"expected": 4, "completed": 3, "compliant": 1,
                                           "non_compliant": 2}
    assert out["missing_controls"] == [{"type": "temperature", "date": "2025-03-14",
                                        "equipment": "Frigo", "slot": "16:00", "status": "OVERDUE"}]
    assert out["open_incidents"] == [{"id": 77, "equipment": "Congélateur", "status": "open",
                                      "has_corrective_action": False}]
    assert out["timezone"] == "Europe/Paris" and out["establishment_id"] == 5
    assert any("temperature_records_effective" in s for s in uow.statements)


def test_no_record_is_never_completed():
    out = status.get_daily_status(_Uow(), CTX, 5, "2025-03-14", now=NOW)
    assert out["temperature_controls"]["completed"] == 0
    assert out["temperature_controls"]["compliant"] == 0
    assert out["temperature_controls"]["expected"] == 4


def test_not_required_excluded_from_expected():
    uow = _Uow()
    out = status.get_daily_status(uow, CTX, 5, "2025-03-15", now=NOW)  # Saturday
    assert out["temperature_controls"]["expected"] == 0
    assert out["missing_controls"] == []


def test_no_schedule_is_unknown_and_missing():
    out = status.get_daily_status(_Uow(schedule=None), CTX, 5, "2025-03-14", now=NOW)
    assert {m["status"] for m in out["missing_controls"]} == {"UNKNOWN"}
    assert out["temperature_controls"]["expected"] == 2


def test_missing_controls_period_overdue_then_missed():
    out = status.get_missing_controls(_Uow(), CTX, 5, "2025-03-13", "2025-03-14", now=NOW)
    by_day = {}
    for m in out["missing_controls"]:
        by_day.setdefault(m["date"], set()).add(m["status"])
    assert by_day == {"2025-03-13": {"MISSED"}, "2025-03-14": {"OVERDUE"}}


def test_invalid_period_and_permission():
    with pytest.raises(ServiceError) as e:
        status.get_missing_controls(_Uow(), CTX, 5, "2025-03-14", "2025-03-01", now=NOW)
    assert e.value.code is ErrorCode.MISSING_CONFIGURATION
    with pytest.raises(ServiceError) as e:
        status.get_daily_status(_Uow(), CTX, 99, "today", now=NOW)
    assert e.value.code is ErrorCode.ACCESS_DENIED


def test_relative_date_today_uses_establishment_timezone():
    late = datetime(2025, 3, 14, 23, 30, tzinfo=timezone.utc)  # 00:30 on the 15th in Paris
    assert status.get_daily_status(_Uow(), CTX, 5, "today", now=late)["date"] == "2025-03-15"


STATUS_ST = st.sampled_from(sch.STATUSES)


@given(st.lists(st.tuples(st.sampled_from([sch.TEMPERATURE, sch.CLEANING]), STATUS_ST), max_size=30))
def test_counts_match_instances(items):
    inst = [sch.ControlInstance(k, 1, date(2025, 3, 14), None, None, None, None, s)
            for k, s in items]
    t = status.daily_counts(inst, sch.TEMPERATURE)
    c = status.daily_counts(inst, sch.CLEANING)
    for kind, out in ((sch.TEMPERATURE, t), (sch.CLEANING, c)):
        mine = [s for k, s in items if k == kind]
        assert out["expected"] == sum(1 for s in mine if s != sch.NOT_REQUIRED)
        assert out["completed"] == mine.count(sch.COMPLETED) + mine.count(sch.NON_COMPLIANT)
    assert t["compliant"] == [s for k, s in items if k == sch.TEMPERATURE].count(sch.COMPLETED)
    assert c["pending"] == [s for k, s in items if k == sch.CLEANING].count(sch.PENDING)
    assert c["schedule_unknown"] == [s for k, s in items if k == sch.CLEANING].count(sch.UNKNOWN)
    got = status.missing_items(inst, {1: "e"}, {1: "z"})
    assert len(got) == sum(1 for _k, s in items if s in sch.MISSING_STATUSES)
