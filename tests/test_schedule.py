"""Pure unit tests for services/schedule (task 4.3). No database needed.
Req 13.3, 16.1-16.5, 16.9, 21.4, 21.5.
"""
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given, settings, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
from services.schedule import (  # noqa: E402
    CLEANING, TEMPERATURE, STATUSES, CleaningPolicy, ControlRecord, EquipmentControl, Schedule,
    ZoneControl, compute_controls, local_dt, missing_controls, resolve_relative_date, resolve_timezone,
)

PARIS = ZoneInfo("Europe/Paris")
ALL_DAYS = (1, 2, 3, 4, 5, 6, 7)


def at(y, m, d, hh=0, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=PARIS)


def run(schedule, start, end, now, equipment=(), zones=(), records=()):
    return compute_controls(schedule=schedule, equipment=list(equipment), zones=list(zones),
                            records=list(records), start_date=start, end_date=end, now=now,
                            timezone_name="Europe/Paris").instances


def statuses(instances):
    return [i.status for i in instances]


SCHED = Schedule(working_days=(1, 2, 3, 4, 5), opening_hours={"open": "08:00", "close": "20:00"},
                 temperature_slots=("08:00", "16:00"), tolerance_minutes=30)
FRI, SAT, MON = date(2025, 3, 14), date(2025, 3, 15), date(2025, 3, 17)


def test_temperature_slots_statuses():
    rec = ControlRecord(1, TEMPERATURE, "e", measured_date=FRI, measured_time=time(8, 10), compliant=True)
    out = run(SCHED, FRI, FRI, at(2025, 3, 14, 12), [EquipmentControl("e")], records=[rec])
    assert [(i.slot, i.status) for i in out] == [("08:00", "COMPLETED"), ("16:00", "PENDING")]
    out = run(SCHED, FRI, FRI, at(2025, 3, 14, 17), [EquipmentControl("e")], records=[rec])
    assert out[1].status == "OVERDUE"
    out = run(SCHED, FRI, FRI, at(2025, 3, 15, 0, 1), [EquipmentControl("e")], records=[rec])
    assert out[1].status == "MISSED"


def test_non_compliant_and_no_record_never_completed():
    rec = ControlRecord(1, TEMPERATURE, "e", measured_date=FRI, measured_time=time(16, 0), compliant=False)
    out = run(SCHED, FRI, FRI, at(2025, 3, 14, 18), [EquipmentControl("e")], records=[rec])
    assert statuses(out) == ["OVERDUE", "NON_COMPLIANT"]


def test_closed_day_not_required_and_exception():
    out = run(SCHED, SAT, SAT, at(2025, 3, 20), [EquipmentControl("e")], [ZoneControl("z", CleaningPolicy("daily"))])
    assert set(statuses(out)) == {"NOT_REQUIRED"}
    exc = Schedule(**{**SCHED.__dict__, "exceptions": [{"date": "2025-03-14", "closed": True}]})
    assert set(statuses(run(exc, FRI, FRI, at(2025, 3, 14, 9), [EquipmentControl("e")]))) == {"NOT_REQUIRED"}


def test_unknown_without_schedule_slots_or_policy():
    assert statuses(run(None, FRI, FRI, at(2025, 3, 14), [EquipmentControl("e")], [ZoneControl("z")])) == ["UNKNOWN"] * 2
    no_slots = Schedule(working_days=ALL_DAYS)
    assert statuses(run(no_slots, FRI, FRI, at(2025, 3, 14), [EquipmentControl("e")])) == ["UNKNOWN"]
    assert statuses(run(SCHED, FRI, FRI, at(2025, 3, 14), zones=[ZoneControl("z")])) == ["UNKNOWN"]


def test_untimed_record_fills_earliest_with_warning():
    rec = ControlRecord(1, TEMPERATURE, "e", measured_date=FRI, compliant=True)
    out = run(SCHED, FRI, FRI, at(2025, 3, 14, 9), [EquipmentControl("e")], records=[rec])
    assert out[0].status == "COMPLETED" and out[0].warnings == ("MEASUREMENT_TIME_NOT_PROVIDED",)
    assert out[1].record_id is None


def test_record_matches_at_most_one_instance():
    recs = [ControlRecord(i, TEMPERATURE, "e", measured_date=FRI, measured_time=time(8, 0), compliant=True)
            for i in (1, 2)]
    res = compute_controls(schedule=SCHED, equipment=[EquipmentControl("e")], zones=[], records=recs,
                           start_date=FRI, end_date=FRI, now=at(2025, 3, 14, 9), timezone_name="Europe/Paris")
    assert {i.record_id for i in res.instances} == {1, 2}  # second goes to nearest unmatched


def test_daily_cleaning_overdue_then_missed():
    z = [ZoneControl("z", CleaningPolicy("daily"))]
    assert run(SCHED, FRI, FRI, at(2025, 3, 14, 19), zones=z)[0].status == "PENDING"
    assert run(SCHED, FRI, FRI, at(2025, 3, 14, 21), zones=z)[0].status == "OVERDUE"
    assert run(SCHED, FRI, FRI, at(2025, 3, 15, 8), zones=z)[0].status == "MISSED"
    rec = ControlRecord(1, CLEANING, "z", measured_date=FRI, compliant=True)
    assert run(SCHED, FRI, FRI, at(2025, 3, 15, 8), zones=z, records=[rec])[0].status == "COMPLETED"


def test_working_days_exception_opening_does_not_create_instance():
    exc = Schedule(**{**SCHED.__dict__, "exceptions": [{"date": "2025-03-15", "closed": False}]})
    out = run(exc, SAT, SAT, at(2025, 3, 16), zones=[ZoneControl("z", CleaningPolicy("working_days"))])
    assert statuses(out) == ["NOT_REQUIRED"]


def test_every_n_hours_windows():
    z = [ZoneControl("z", CleaningPolicy("every_n_hours", {"n": 5}))]
    out = run(SCHED, FRI, FRI, at(2025, 3, 14, 9), zones=z)
    assert [i.slot for i in out] == ["08:00", "13:00", "18:00"]
    assert out[-1].window_end == at(2025, 3, 14, 20)


def test_every_n_days_not_shifted_when_closed():
    z = [ZoneControl("z", CleaningPolicy("every_n_days", {"n": 3, "anchor_date": "2025-03-14"}))]
    out = run(SCHED, FRI, date(2025, 3, 20), at(2025, 3, 30), zones=z)
    assert [(i.local_date, i.status) for i in out] == [(FRI, "MISSED"), (date(2025, 3, 17), "MISSED"), (date(2025, 3, 20), "MISSED")]
    out = run(SCHED, SAT, SAT, at(2025, 3, 30), zones=[ZoneControl("z", CleaningPolicy("every_n_days", {"n": 1, "anchor_date": "2025-03-14"}))])
    assert statuses(out) == ["NOT_REQUIRED"]


def test_weekly_monthly_custom():
    sched = Schedule(working_days=ALL_DAYS)
    now = at(2025, 6, 1)
    weekly = run(sched, date(2025, 1, 1), date(2025, 1, 14), now, zones=[ZoneControl("z", CleaningPolicy("weekly", {"weekday": 2}))])
    assert [i.local_date for i in weekly] == [date(2025, 1, 7), date(2025, 1, 14)]
    monthly = run(sched, date(2025, 2, 1), date(2025, 3, 31), now, zones=[ZoneControl("z", CleaningPolicy("monthly", {"day_of_month": 31}))])
    assert [i.local_date for i in monthly] == [date(2025, 2, 28), date(2025, 3, 31)]
    custom = run(sched, date(2025, 1, 1), date(2025, 1, 31), now, zones=[ZoneControl("z", CleaningPolicy("custom_calendar", {"dates": ["2025-01-05", "2025-01-20"]}))])
    assert [i.local_date for i in custom] == [date(2025, 1, 5), date(2025, 1, 20)]


def test_dst_gap_and_fold():
    gap = local_dt(date(2025, 3, 30), time(2, 30), PARIS)       # does not exist
    assert gap.fold == 0 and gap.utcoffset() == timedelta(hours=1)
    amb = local_dt(date(2025, 10, 26), time(2, 30), PARIS)      # occurs twice
    assert amb.utcoffset() == timedelta(hours=2)
    sched = Schedule(working_days=ALL_DAYS, temperature_slots=("02:30", "12:00"), tolerance_minutes=15)
    for d in (date(2025, 3, 30), date(2025, 10, 26)):
        out = run(sched, d, d, at(d.year, d.month, d.day, 23), [EquipmentControl("e")])
        assert len(out) == 2 and out[0].window_start < out[0].deadline


def test_dst_every_n_hours_uses_elapsed_time():
    sched = Schedule(working_days=ALL_DAYS)
    out = run(sched, date(2025, 3, 30), date(2025, 3, 30), at(2025, 4, 5), zones=[ZoneControl("z", CleaningPolicy("every_n_hours", {"n": 12}))])
    assert len(out) == 2  # 23-hour day: 12h + 11h


def test_timezone_helpers():
    assert resolve_timezone(None).key == "Europe/Paris"
    with pytest.raises(ValueError):
        resolve_timezone("Nowhere/Land")
    now = datetime(2025, 3, 14, 23, 30, tzinfo=timezone.utc)  # already 00:30 on the 15th in Paris
    assert resolve_relative_date("today", now, PARIS) == date(2025, 3, 15)
    assert resolve_relative_date("yesterday", now, PARIS) == date(2025, 3, 14)
    with pytest.raises(ValueError):
        compute_controls(schedule=None, equipment=[], zones=[], records=[], start_date=FRI, end_date=FRI,
                         now=datetime(2025, 3, 14))


@settings(max_examples=100, deadline=None)
@given(
    hour=st.integers(0, 23), day_off=st.integers(0, 6), has_rec=st.booleans(), compliant=st.booleans(),
    freq=st.sampled_from(["daily", "working_days", "every_n_hours", "every_n_days", "weekly", "monthly", "custom_calendar"]),
)
def test_property_every_control_has_one_status_and_no_record_never_completed(hour, day_off, has_rec, compliant, freq):
    """Every instance gets one valid status; without a matching record it is never COMPLETED."""
    params = {"every_n_hours": {"n": 4}, "every_n_days": {"n": 2, "anchor_date": "2025-03-01"},
              "weekly": {"weekday": 3}, "monthly": {"day_of_month": 15},
              "custom_calendar": {"dates": ["2025-03-12", "2025-03-13"]}}.get(freq, {})
    d = date(2025, 3, 10) + timedelta(days=day_off)
    recs = [ControlRecord(1, TEMPERATURE, "e", measured_date=d, measured_time=time(8, 0), compliant=compliant)] if has_rec else []
    out = run(SCHED, date(2025, 3, 10), date(2025, 3, 16), at(2025, 3, 12, hour), [EquipmentControl("e")],
              [ZoneControl("z", CleaningPolicy(freq, params))], recs)
    assert all(i.status in STATUSES for i in out)
    assert all(i.status != "COMPLETED" for i in out if i.record_id is None)
    assert all(i.status == "NOT_REQUIRED" for i in out if i.local_date.isoweekday() > 5)
    for i in missing_controls(out):
        assert i.status in ("OVERDUE", "MISSED", "UNKNOWN")
