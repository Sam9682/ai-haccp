"""Daily status and missing controls (Req 16.1, 16.2, 16.3, 16.6 to 16.9).

Thin database layer on top of the pure `schedule.compute_controls`. Reads the effective
records through the views `temperature_records_effective` and
`cleaning_records_effective`, so a corrected record never counts twice.

Counts (design.md, "Missing-control computation"):

- `expected`: every instance except NOT_REQUIRED.
- `completed`: COMPLETED and NON_COMPLIANT (the control was done).
- `compliant`: COMPLETED only.

A control without a matching record is never COMPLETED (Req 16.3).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Optional, Sequence

from . import schedule as sch
from .configuration import _establishment_row, _equipment_with_policies, _zones_with_policies
from .context import TenantContext, check_permission
from .errors import ErrorCode, ServiceError
from .uow import UnitOfWork

__all__ = [
    "MAX_PERIOD_DAYS",
    "daily_counts",
    "get_daily_status",
    "get_missing_controls",
    "missing_items",
]

MAX_PERIOD_DAYS = 92


def _invalid(path: str, problem: str) -> ServiceError:
    return ServiceError(
        ErrorCode.MISSING_CONFIGURATION,
        "Période invalide.",
        {"fields": [{"path": path, "problem": problem}]},
    )


# --------------------------------------------------------------------------- pure part


def daily_counts(instances: Iterable[sch.ControlInstance], kind: str) -> dict:
    """Counts for one kind of control, from the instances of one day."""
    items = [i for i in instances if i.kind == kind and i.status != sch.NOT_REQUIRED]
    done = [i for i in items if i.status in (sch.COMPLETED, sch.NON_COMPLIANT)]
    if kind == sch.TEMPERATURE:
        return {
            "expected": len(items),
            "completed": len(done),
            "compliant": sum(1 for i in items if i.status == sch.COMPLETED),
            "non_compliant": sum(1 for i in items if i.status == sch.NON_COMPLIANT),
        }
    return {
        "expected": len(items),
        "completed": len(done),
        "pending": sum(1 for i in items if i.status == sch.PENDING),
        "schedule_unknown": sum(1 for i in items if i.status == sch.UNKNOWN),
    }


def missing_items(
    instances: Iterable[sch.ControlInstance],
    equipment_names: Mapping[Any, str],
    zone_names: Mapping[Any, str],
) -> list:
    """OVERDUE, MISSED and UNKNOWN instances as tool output, ordered by date then name."""
    out = []
    for i in sch.missing_controls(instances):
        names = equipment_names if i.kind == sch.TEMPERATURE else zone_names
        out.append({
            "type": i.kind,
            "date": i.local_date.isoformat(),
            ("equipment" if i.kind == sch.TEMPERATURE else "zone"): names.get(i.subject_id),
            "slot": i.slot,
            "status": i.status,
        })
    out.sort(key=lambda m: (m["date"], m["type"], str(m.get("equipment") or m.get("zone")),
                            m["slot"] or ""))
    return out


def _warnings(instances: Iterable[sch.ControlInstance]) -> list:
    return sorted({w for i in instances for w in i.warnings})


def _schedule_from_row(row: Optional[Mapping[str, Any]]) -> Optional[sch.Schedule]:
    if row is None:
        return None
    return sch.Schedule(
        working_days=tuple(row.get("working_days") or ()),
        opening_hours=row.get("opening_hours"),
        exceptions=tuple(row.get("exceptions") or ()),
        temperature_slots=tuple(row.get("temperature_slots") or ()),
        tolerance_minutes=int(row.get("tolerance_minutes") or 0),
    )


# ----------------------------------------------------------------------------- loading


def _load_snapshot(uow: UnitOfWork, ctx: TenantContext, establishment_id: int,
                   start: date, end: date) -> dict:
    est = _establishment_row(uow, ctx, establishment_id)
    sched_row = uow.execute(
        "SELECT working_days, opening_hours, exceptions, temperature_slots, tolerance_minutes "
        "FROM control_schedules WHERE organization_id = :o AND establishment_id = :s "
        "ORDER BY version DESC LIMIT 1",
        {"o": ctx.organization_id, "s": establishment_id},
    ).mappings().first()
    equipment = _equipment_with_policies(uow, ctx, establishment_id, include_inactive=False)
    zones = _zones_with_policies(uow, ctx, establishment_id, include_inactive=False)

    params = {"o": ctx.organization_id, "s": establishment_id, "d0": start, "d1": end,
              "tz": est["timezone"] or sch.DEFAULT_TIMEZONE}
    window = (
        "organization_id = :o AND establishment_id = :s AND ("
        "(measured_date BETWEEN :d0 AND :d1) OR (measured_date IS NULL AND measured_at IS NOT NULL "
        "AND (measured_at AT TIME ZONE :tz)::date BETWEEN :d0 AND :d1))"
    )
    temps = uow.execute(
        "SELECT id, equipment_ref_id AS subject_id, measured_date, measured_time, measured_at, "
        f"compliant FROM temperature_records_effective WHERE equipment_ref_id IS NOT NULL AND {window}",
        params,
    ).mappings().all()
    cleans = uow.execute(
        "SELECT id, zone_id AS subject_id, measured_date, measured_time, measured_at, result "
        f"FROM cleaning_records_effective WHERE zone_id IS NOT NULL AND {window}",
        params,
    ).mappings().all()

    records = [
        sch.ControlRecord(r["id"], sch.TEMPERATURE, r["subject_id"], r["measured_date"],
                          r["measured_time"], r["measured_at"],
                          None if r["compliant"] is None else bool(r["compliant"]))
        for r in temps
    ] + [
        sch.ControlRecord(r["id"], sch.CLEANING, r["subject_id"], r["measured_date"],
                          r["measured_time"], r["measured_at"],
                          None if r["result"] is None else r["result"] == "compliant")
        for r in cleans
    ]
    return _snapshot(est["timezone"], sched_row, equipment, zones, records)


def _snapshot(timezone_name, sched_row, equipment: Sequence[Mapping], zones: Sequence[Mapping],
              records: Sequence[sch.ControlRecord]) -> dict:
    return {
        "timezone": timezone_name or sch.DEFAULT_TIMEZONE,
        "schedule": _schedule_from_row(sched_row),
        "equipment": [sch.EquipmentControl(e["id"], e.get("active_policy") is not None)
                      for e in equipment],
        "zones": [
            sch.ZoneControl(z["id"], None if z.get("active_policy") is None else sch.CleaningPolicy(
                z["active_policy"]["frequency_type"],
                dict(z["active_policy"].get("frequency_params") or {})))
            for z in zones
        ],
        "records": list(records),
        "equipment_names": {e["id"]: e["name"] for e in equipment},
        "zone_names": {z["id"]: z["name"] for z in zones},
    }


def _compute(snap: dict, start: date, end: date, now: datetime) -> sch.ScheduleResult:
    try:
        return sch.compute_controls(
            schedule=snap["schedule"], equipment=snap["equipment"], zones=snap["zones"],
            records=snap["records"], start_date=start, end_date=end, now=now,
            timezone_name=snap["timezone"],
        )
    except ValueError as exc:
        # Invalid stored configuration (e.g. missing frequency parameter).
        raise ServiceError(
            ErrorCode.MISSING_CONFIGURATION,
            "La configuration des contrôles est incomplète ou invalide.",
        ) from exc


def _now(now: Optional[datetime]) -> datetime:
    return now if now is not None else datetime.now(timezone.utc)


def _resolve(value: Any, now: datetime, tz, path: str) -> date:
    if isinstance(value, datetime):
        raise _invalid(path, "INVALID_DATE")
    if isinstance(value, date):
        return value
    try:
        return sch.resolve_relative_date(str(value), now, tz)
    except (ValueError, TypeError):
        raise _invalid(path, "INVALID_DATE") from None


def _open_incidents(uow: UnitOfWork, ctx: TenantContext, establishment_id: int) -> list:
    rows = uow.execute(
        "SELECT i.id, i.status, i.has_corrective_action, "
        "COALESCE(e.name, z.name) AS subject "
        "FROM incidents i "
        "LEFT JOIN temperature_logs t ON i.source_record_type = 'temperature' "
        "AND t.id = i.source_record_id AND t.organization_id = i.organization_id "
        "LEFT JOIN equipment e ON e.id = t.equipment_ref_id AND e.organization_id = i.organization_id "
        "LEFT JOIN cleaning_records c ON i.source_record_type = 'cleaning' "
        "AND c.id = i.source_record_id AND c.organization_id = i.organization_id "
        "LEFT JOIN cleaning_zones z ON z.id = c.zone_id AND z.organization_id = i.organization_id "
        "WHERE i.organization_id = :o AND i.establishment_id = :s AND i.status = 'open' "
        "ORDER BY i.id",
        {"o": ctx.organization_id, "s": establishment_id},
    ).mappings().all()
    return [{"id": r["id"], "equipment": r["subject"], "status": r["status"],
             "has_corrective_action": bool(r["has_corrective_action"])} for r in rows]


# ------------------------------------------------------------------------------ public


def get_daily_status(
    uow: UnitOfWork,
    ctx: TenantContext,
    establishment_id: int,
    day: Any = "today",
    *,
    now: Optional[datetime] = None,
) -> dict:
    """Status of one local day: counts, open incidents, missing controls (Req 16.1, 16.2)."""
    check_permission(ctx, "get_daily_status", establishment_id)
    now = _now(now)
    est = _establishment_row(uow, ctx, establishment_id)
    tz = sch.resolve_timezone(est["timezone"])
    d = _resolve(day, now, tz, "date")
    snap = _load_snapshot(uow, ctx, establishment_id, d, d)
    result = _compute(snap, d, d, now)
    return {
        "date": d.isoformat(),
        "establishment_id": establishment_id,
        "timezone": snap["timezone"],
        "temperature_controls": daily_counts(result.instances, sch.TEMPERATURE),
        "cleaning_controls": daily_counts(result.instances, sch.CLEANING),
        "open_incidents": _open_incidents(uow, ctx, establishment_id),
        "missing_controls": missing_items(result.instances, snap["equipment_names"],
                                          snap["zone_names"]),
        "warnings": _warnings(result.instances),
    }


def get_missing_controls(
    uow: UnitOfWork,
    ctx: TenantContext,
    establishment_id: int,
    start_date: Any = "today",
    end_date: Any = None,
    *,
    now: Optional[datetime] = None,
) -> dict:
    """OVERDUE, MISSED and UNKNOWN controls of ``[start_date, end_date]`` (Req 16.8, 16.9)."""
    check_permission(ctx, "get_missing_controls", establishment_id)
    now = _now(now)
    est = _establishment_row(uow, ctx, establishment_id)
    tz = sch.resolve_timezone(est["timezone"])
    d0 = _resolve(start_date, now, tz, "start_date")
    d1 = d0 if end_date is None else _resolve(end_date, now, tz, "end_date")
    if d1 < d0:
        raise _invalid("start_date", "AFTER_END_DATE")
    if (d1 - d0) > timedelta(days=MAX_PERIOD_DAYS):
        raise _invalid("end_date", "PERIOD_TOO_LONG")
    snap = _load_snapshot(uow, ctx, establishment_id, d0, d1)
    result = _compute(snap, d0, d1, now)
    return {
        "start_date": d0.isoformat(),
        "end_date": d1.isoformat(),
        "establishment_id": establishment_id,
        "timezone": snap["timezone"],
        "missing_controls": missing_items(result.instances, snap["equipment_names"],
                                          snap["zone_names"]),
        "warnings": _warnings(result.instances),
    }
