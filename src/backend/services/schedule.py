"""Pure computation of expected controls and their statuses (Req 13.3, 16, 21.4, 21.5).

No database access, no I/O. Callers pass a configuration snapshot, the effective
records of the period and ``now`` (timezone-aware).

Conventions for the JSON configuration (stored in ``control_schedules``):

- ``working_days``: ISO weekday numbers, Monday = 1 ... Sunday = 7. ``weekday`` in a
  ``weekly`` policy uses the same numbers.
- ``opening_hours``: ``{"open": "08:00", "close": "20:00"}`` for every day, optionally
  overridden per ISO weekday: ``{"default": {...}, "1": {...}}``. Missing hours mean
  00:00 to 24:00. ``"24:00"`` is accepted as a close time.
- ``exceptions``: list of ``{"date": "2025-12-25", "closed": true}`` or
  ``{"date": "...", "closed": false, "open": "10:00", "close": "14:00"}``.
- ``temperature_slots``: list of ``"HH:MM"`` strings.

All comparisons between instants are done in UTC, because aware datetimes that share
one ``ZoneInfo`` compare by wall clock and ignore ``fold``.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TIMEZONE = "Europe/Paris"
WARNING_TIME_NOT_PROVIDED = "MEASUREMENT_TIME_NOT_PROVIDED"

PENDING = "PENDING"
COMPLETED = "COMPLETED"
OVERDUE = "OVERDUE"
MISSED = "MISSED"
NON_COMPLIANT = "NON_COMPLIANT"
NOT_REQUIRED = "NOT_REQUIRED"
UNKNOWN = "UNKNOWN"
STATUSES = (PENDING, COMPLETED, OVERDUE, MISSED, NON_COMPLIANT, NOT_REQUIRED, UNKNOWN)
MISSING_STATUSES = (OVERDUE, MISSED, UNKNOWN)

FREQUENCY_TYPES = (
    "daily", "working_days", "every_n_hours", "every_n_days",
    "weekly", "monthly", "custom_calendar",
)

TEMPERATURE = "temperature"
CLEANING = "cleaning"


# --------------------------------------------------------------------------- inputs

@dataclass(frozen=True)
class Schedule:
    working_days: Sequence[int] = (1, 2, 3, 4, 5, 6, 7)
    opening_hours: Optional[Mapping[str, Any]] = None
    exceptions: Sequence[Mapping[str, Any]] = ()
    temperature_slots: Sequence[str] = ()
    tolerance_minutes: int = 0


@dataclass(frozen=True)
class EquipmentControl:
    equipment_id: Any
    has_confirmed_policy: bool = True


@dataclass(frozen=True)
class CleaningPolicy:
    frequency_type: str
    params: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ZoneControl:
    zone_id: Any
    policy: Optional[CleaningPolicy] = None


@dataclass(frozen=True)
class ControlRecord:
    """An effective record. ``compliant`` is None when no verdict exists."""
    id: Any
    kind: str                       # TEMPERATURE or CLEANING
    subject_id: Any                 # equipment_id or zone_id
    measured_date: Optional[date] = None
    measured_time: Optional[time] = None
    measured_at: Optional[datetime] = None
    compliant: Optional[bool] = None


# -------------------------------------------------------------------------- outputs

@dataclass(frozen=True)
class ControlInstance:
    kind: str
    subject_id: Any
    local_date: date
    slot: Optional[str]
    window_start: Optional[datetime]
    window_end: Optional[datetime]
    deadline: Optional[datetime]
    status: str
    record_id: Any = None
    warnings: tuple = ()


@dataclass(frozen=True)
class ScheduleResult:
    instances: tuple
    unmatched_record_ids: tuple = ()


# ------------------------------------------------------------------------ time helpers

def resolve_timezone(name: Optional[str]) -> ZoneInfo:
    """Return the establishment timezone, Europe/Paris when none is set (Req 21.5)."""
    try:
        return ZoneInfo(name or DEFAULT_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ValueError(f"unknown timezone: {name!r}") from exc


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("naive datetime")
    return dt.astimezone(timezone.utc)


def local_dt(d: date, t: time, tz: ZoneInfo) -> datetime:
    """Local wall time to an aware datetime, ``fold=0`` for gaps and repeats."""
    return datetime(d.year, d.month, d.day, t.hour, t.minute, t.second, tzinfo=tz, fold=0)


def _at(d: date, hhmm: str, tz: ZoneInfo) -> datetime:
    """Local datetime for ``HH:MM``. ``24:00`` is midnight of the next day."""
    t = _parse_hhmm(hhmm)
    if t == "24:00":
        return local_dt(d + timedelta(days=1), time(0, 0), tz)
    return local_dt(d, t, tz)


def _parse_hhmm(value: str):
    if isinstance(value, time):
        return value
    text = str(value).strip()
    if text == "24:00":
        return "24:00"
    h, m = text.split(":")[:2]
    return time(int(h), int(m))


def resolve_relative_date(token: str, now: datetime, tz: ZoneInfo) -> date:
    """``today``, ``yesterday`` or an ISO date, in the establishment timezone (Req 21.4)."""
    today = now.astimezone(tz).date()
    key = token.strip().lower()
    if key == "today":
        return today
    if key == "yesterday":
        return today - timedelta(days=1)
    return date.fromisoformat(token)


def _day_end(d: date, tz: ZoneInfo) -> datetime:
    return local_dt(d + timedelta(days=1), time(0, 0), tz)


# ---------------------------------------------------------------------- calendar logic

def _exception_for(schedule: Schedule, d: date) -> Optional[Mapping[str, Any]]:
    iso = d.isoformat()
    for exc in schedule.exceptions or ():
        if str(exc.get("date")) == iso:
            return exc
    return None


def is_open(schedule: Schedule, d: date) -> bool:
    exc = _exception_for(schedule, d)
    if exc is not None:
        return not bool(exc.get("closed", True))
    return d.isoweekday() in set(schedule.working_days)


def opening_window(schedule: Schedule, d: date, tz: ZoneInfo) -> tuple:
    """(open, close) local datetimes for an open day."""
    exc = _exception_for(schedule, d)
    hours: Mapping[str, Any] = {}
    if exc is not None and exc.get("open") and exc.get("close"):
        hours = exc
    else:
        oh = schedule.opening_hours or {}
        if "open" in oh or "close" in oh:
            hours = oh
        else:
            hours = oh.get(str(d.isoweekday())) or oh.get("default") or {}
    start = _at(d, hours.get("open", "00:00"), tz)
    end = _at(d, hours.get("close", "24:00"), tz)
    if _utc(end) <= _utc(start):
        end = _day_end(d, tz)
    return start, end


def _daterange(start: date, end: date) -> Iterable[date]:
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


# ----------------------------------------------------------------------- status table

def _missing_status(now: datetime, deadline: datetime, tz: ZoneInfo) -> str:
    """Status of an instance without a matching record."""
    if _utc(now) <= _utc(deadline):
        return PENDING
    deadline_local_date = _utc(deadline).astimezone(tz).date()
    if _utc(now) < _utc(_day_end(deadline_local_date, tz)):
        return OVERDUE
    return MISSED


def _status(closed: bool, unknown: bool, matched: Optional[ControlRecord],
            now: datetime, deadline: Optional[datetime], tz: ZoneInfo) -> str:
    if closed:
        return NOT_REQUIRED
    if unknown or deadline is None:
        return UNKNOWN
    if matched is not None:
        if matched.compliant is None:
            return UNKNOWN
        return COMPLETED if matched.compliant else NON_COMPLIANT
    return _missing_status(now, deadline, tz)


# --------------------------------------------------------------------- record helpers

def _record_date(rec: ControlRecord, tz: ZoneInfo) -> Optional[date]:
    if rec.measured_date is not None:
        return rec.measured_date
    if rec.measured_at is not None:
        return rec.measured_at.astimezone(tz).date()
    return None


def _record_instant(rec: ControlRecord, d: date, tz: ZoneInfo) -> Optional[datetime]:
    if rec.measured_at is not None:
        return rec.measured_at
    if rec.measured_time is not None:
        return local_dt(d, rec.measured_time, tz)
    return None


def _match_timed_slots(records: Sequence[ControlRecord], d: date, windows: Sequence[tuple],
                       tz: ZoneInfo) -> dict:
    """Match records to windows ``(center, lo, hi)``. Returns {window_index: record}.

    1. A timed record goes to the unmatched window that contains it (closest centre).
    2. Remaining timed records go to the nearest unmatched window.
    3. Records without time fill the earliest unmatched windows in order.
    """
    matched: dict = {}
    used: set = set()
    timed, untimed = [], []
    for rec in records:
        inst = _record_instant(rec, d, tz)
        (timed if inst is not None else untimed).append((inst, rec))
    timed.sort(key=lambda p: (_utc(p[0]), str(p[1].id)))
    leftovers = []
    for inst, rec in timed:
        u = _utc(inst)
        cands = [i for i, (c, lo, hi) in enumerate(windows)
                 if i not in matched and _utc(lo) <= u <= _utc(hi)]
        if cands:
            i = min(cands, key=lambda i: abs((_utc(windows[i][0]) - u).total_seconds()))
            matched[i] = rec
        else:
            leftovers.append((inst, rec))
    for inst, rec in leftovers:
        u = _utc(inst)
        cands = [i for i in range(len(windows)) if i not in matched]
        if not cands:
            break
        i = min(cands, key=lambda i: abs((_utc(windows[i][0]) - u).total_seconds()))
        matched[i] = rec
    flagged = set()
    for _inst, rec in sorted(untimed, key=lambda p: str(p[1].id)):
        free = [i for i in range(len(windows)) if i not in matched]
        if not free:
            break
        matched[free[0]] = rec
        flagged.add(free[0])
    used.update(matched)
    return matched, flagged


# ------------------------------------------------------------------------ temperatures

def _temperature_instances(eq: EquipmentControl, schedule: Optional[Schedule], records: Sequence[ControlRecord],
                           days: Sequence[date], now: datetime, tz: ZoneInfo, matched_ids: set) -> list:
    out: list = []
    by_day: dict = {}
    for rec in records:
        d = _record_date(rec, tz)
        if d is not None:
            by_day.setdefault(d, []).append(rec)
    for d in days:
        if schedule is None:
            out.append(ControlInstance(TEMPERATURE, eq.equipment_id, d, None, None, None, None, UNKNOWN))
            continue
        closed = not is_open(schedule, d)
        slots = sorted({str(s) for s in schedule.temperature_slots or ()}, key=lambda s: _utc(_at(d, s, tz)))
        if closed:
            if slots:
                for s in slots:
                    out.append(ControlInstance(TEMPERATURE, eq.equipment_id, d, s, None, None, None, NOT_REQUIRED))
            else:
                out.append(ControlInstance(TEMPERATURE, eq.equipment_id, d, None, None, None, None, NOT_REQUIRED))
            continue
        if not slots or not eq.has_confirmed_policy:
            out.append(ControlInstance(TEMPERATURE, eq.equipment_id, d, None, None, None, None, UNKNOWN))
            continue
        tol = timedelta(minutes=max(0, int(schedule.tolerance_minutes or 0)))
        windows = []
        for s in slots:
            c = _at(d, s, tz)
            windows.append((c, _utc(c) - tol, _utc(c) + tol))
        matched, flagged = _match_timed_slots(by_day.get(d, []), d, windows, tz)
        for i, s in enumerate(slots):
            c, lo, hi = windows[i]
            rec = matched.get(i)
            deadline = hi.astimezone(tz)
            if rec is not None:
                matched_ids.add(rec.id)
            out.append(ControlInstance(
                TEMPERATURE, eq.equipment_id, d, s, lo.astimezone(tz), deadline, deadline,
                _status(False, False, rec, now, deadline, tz),
                rec.id if rec is not None else None,
                (WARNING_TIME_NOT_PROVIDED,) if i in flagged else (),
            ))
    return out


# --------------------------------------------------------------------------- cleanings

def _int_param(params: Mapping[str, Any], key: str) -> int:
    try:
        return int(params[key])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"cleaning policy parameter {key!r} is required") from exc


def _matches_day(policy: CleaningPolicy, d: date, schedule: Schedule) -> bool:
    """Whether a day-window instance exists on ``d`` for day-based frequencies."""
    ft, p = policy.frequency_type, policy.params
    if ft in ("daily", "every_n_hours"):
        return True
    if ft == "working_days":
        return True  # closed / non-working days become NOT_REQUIRED below
    if ft == "every_n_days":
        n = _int_param(p, "n")
        if n < 1:
            raise ValueError("n must be at least 1")
        anchor = p["anchor_date"]
        anchor = anchor if isinstance(anchor, date) else date.fromisoformat(str(anchor))
        return (d - anchor).days % n == 0
    if ft == "weekly":
        return d.isoweekday() == _int_param(p, "weekday")
    if ft == "monthly":
        dom = _int_param(p, "day_of_month")
        return d.day == min(dom, calendar.monthrange(d.year, d.month)[1])
    if ft == "custom_calendar":
        return d.isoformat() in {str(x) if not isinstance(x, date) else x.isoformat() for x in p.get("dates", ())}
    raise ValueError(f"unknown frequency type: {ft!r}")


def _cleaning_instances(zone: ZoneControl, schedule: Optional[Schedule], records: Sequence[ControlRecord],
                        days: Sequence[date], now: datetime, tz: ZoneInfo, matched_ids: set) -> list:
    out: list = []
    by_day: dict = {}
    for rec in records:
        d = _record_date(rec, tz)
        if d is not None:
            by_day.setdefault(d, []).append(rec)
    policy = zone.policy
    if policy is not None and policy.frequency_type not in FREQUENCY_TYPES:
        raise ValueError(f"unknown frequency type: {policy.frequency_type!r}")
    for d in days:
        if schedule is None:
            out.append(ControlInstance(CLEANING, zone.zone_id, d, None, None, None, None, UNKNOWN))
            continue
        closed = not is_open(schedule, d)
        if policy is None:
            out.append(ControlInstance(CLEANING, zone.zone_id, d, None, None, None, None,
                                       NOT_REQUIRED if closed else UNKNOWN))
            continue
        if not _matches_day(policy, d, schedule):
            continue
        # working_days: a non-working day is NOT_REQUIRED even if an exception opens it.
        if policy.frequency_type == "working_days" and d.isoweekday() not in set(schedule.working_days):
            closed = True
        if closed:
            out.append(ControlInstance(CLEANING, zone.zone_id, d, None, None, None, None, NOT_REQUIRED))
            continue
        start, end = opening_window(schedule, d, tz)
        if policy.frequency_type == "every_n_hours":
            n = _int_param(policy.params, "n")
            if n < 1:
                raise ValueError("n must be at least 1")
            bounds, cur, end_u = [], _utc(start), _utc(end)
            while cur < end_u:
                nxt = min(cur + timedelta(hours=n), end_u)
                bounds.append((cur.astimezone(tz), nxt.astimezone(tz)))
                cur = nxt
            windows = [(s, _utc(s), _utc(e) - timedelta(microseconds=1)) for s, e in bounds]
            matched, flagged = _match_in_windows(by_day.get(d, []), d, windows, tz)
            for i, (s, e) in enumerate(bounds):
                rec = matched.get(i)
                if rec is not None:
                    matched_ids.add(rec.id)
                out.append(ControlInstance(
                    CLEANING, zone.zone_id, d, s.strftime("%H:%M"), s, e, e,
                    _status(False, False, rec, now, e, tz),
                    rec.id if rec is not None else None,
                    (WARNING_TIME_NOT_PROVIDED,) if i in flagged else (),
                ))
        else:
            day_recs = sorted(by_day.get(d, []), key=lambda r: str(r.id))
            rec = day_recs[0] if day_recs else None
            if rec is not None:
                matched_ids.add(rec.id)
            out.append(ControlInstance(
                CLEANING, zone.zone_id, d, None, start, end, end,
                _status(False, False, rec, now, end, tz), rec.id if rec is not None else None,
            ))
    return out


def _match_in_windows(records, d, windows, tz):
    """Cleaning windows ``(start, lo, hi)``: containment first, then untimed in order."""
    matched, flagged = {}, set()
    timed, untimed = [], []
    for rec in records:
        inst = _record_instant(rec, d, tz)
        (timed if inst is not None else untimed).append((inst, rec))
    timed.sort(key=lambda p: (_utc(p[0]), str(p[1].id)))
    for inst, rec in timed:
        u = _utc(inst)
        for i, (_s, lo, hi) in enumerate(windows):
            if i not in matched and lo <= u <= hi:
                matched[i] = rec
                break
    for _inst, rec in sorted(untimed, key=lambda p: str(p[1].id)):
        free = [i for i in range(len(windows)) if i not in matched]
        if not free:
            break
        matched[free[0]] = rec
        flagged.add(free[0])
    return matched, flagged


# ------------------------------------------------------------------------------ public

def compute_controls(*, schedule: Optional[Schedule], equipment: Sequence[EquipmentControl],
                     zones: Sequence[ZoneControl], records: Sequence[ControlRecord],
                     start_date: date, end_date: date, now: datetime,
                     timezone_name: Optional[str] = None) -> ScheduleResult:
    """Generate every expected control of ``[start_date, end_date]`` with its status.

    ``schedule`` None means the establishment has no schedule: every control is UNKNOWN.
    A record without a matching instance is reported in ``unmatched_record_ids``.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if end_date < start_date:
        raise ValueError("end_date before start_date")
    tz = resolve_timezone(timezone_name)
    days = list(_daterange(start_date, end_date))
    instances: list = []
    matched_ids: set = set()
    for eq in equipment:
        recs = [r for r in records if r.kind == TEMPERATURE and r.subject_id == eq.equipment_id]
        instances += _temperature_instances(eq, schedule, recs, days, now, tz, matched_ids)
    for zone in zones:
        recs = [r for r in records if r.kind == CLEANING and r.subject_id == zone.zone_id]
        instances += _cleaning_instances(zone, schedule, recs, days, now, tz, matched_ids)
    unmatched = tuple(r.id for r in records if r.id not in matched_ids)
    return ScheduleResult(tuple(instances), unmatched)


def missing_controls(instances: Iterable[ControlInstance]) -> list:
    """OVERDUE, MISSED and UNKNOWN instances (Req 16.8)."""
    return [i for i in instances if i.status in MISSING_STATUSES]
