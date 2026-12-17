"""Cleaning records (Req 13.1, 13.2, 13.4, 13.5, 13.6, 14.2, 20.1).

- `record_cleaning` resolves the zone by id or by name inside the establishment. An unknown
  or inactive zone raises MISSING_CONFIGURATION with reason `ZONE_NOT_CONFIGURED` and
  writes nothing (Req 13.4).
- `result` is `compliant` or `non_compliant`. A `non_compliant` result opens an incident
  linked to the record through `services/incidents.py`, in the same transaction
  (Req 13.5, 14.2).
- The operator is always `ctx.user_id` (Req 13.6). No argument accepts another one.
- A zone without a policy can still receive records. `policy_id` and `policy_version` are
  then NULL.
- `recorded_at` comes from the database clock. `measured_at` is set only when a time is given.
- Nothing here commits. The dispatch layer wraps the call in `run_idempotent`, so a repeated
  request with the same key creates no second row (Req 20.1).
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .audit import write_event
from .context import check_permission
from .errors import ErrorCode, ServiceError
from .incidents import create_incident
from .uow import UnitOfWork

__all__ = [
    "CLEANING_RESULTS",
    "DEFAULT_TIMEZONE",
    "list_cleaning_records",
    "normalize_zone_name",
    "parse_measured_date",
    "parse_measured_time",
    "record_cleaning",
]

CLEANING_RESULTS = frozenset({"compliant", "non_compliant"})
DEFAULT_TIMEZONE = "Europe/Paris"
_WS = re.compile(r"\s+")
_MAX_OBSERVATIONS = 2000

_RECORD_COLUMNS = (
    "r.id, r.establishment_id, r.zone_id, r.area AS zone_name, r.policy_id, r.policy_version, "
    "r.measured_date, r.measured_time, r.measured_at, r.recorded_at, r.result, r.observations, "
    "r.performed_by AS operator_id, r.source, r.supersedes_id"
)


def _fields_error(*problems: tuple) -> ServiceError:
    return ServiceError(
        ErrorCode.CONFIRMATION_REQUIRED,
        "Des informations sont invalides ou manquantes.",
        {"reason": "INVALID_INPUT", "fields": [{"path": p, "problem": m} for p, m in problems]},
    )


def normalize_zone_name(value: str) -> str:
    """Same normalization as equipment names: NFKD, lower case, whitespace collapsed."""
    import unicodedata

    return _WS.sub(" ", unicodedata.normalize("NFKD", str(value)).lower()).strip()


def _zone_not_configured(**details: Any) -> ServiceError:
    return ServiceError(
        ErrorCode.MISSING_CONFIGURATION,
        "Cette zone de nettoyage n'est pas configurée pour cet établissement.",
        {"reason": "ZONE_NOT_CONFIGURED", **details},
    )


def _timezone(name: Optional[str]) -> ZoneInfo:
    try:
        return ZoneInfo(name or DEFAULT_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_TIMEZONE)


# --------------------------------------------------------------------------- pure parsing


def parse_measured_date(value: Any, tz: ZoneInfo, now: Optional[datetime] = None) -> date:
    """ISO date, `today` or `yesterday`, evaluated in the establishment timezone (Req 21.4)."""
    if isinstance(value, datetime):
        raise _fields_error(("measured_date", "must be a date"))
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        raise _fields_error(("measured_date", "required"))
    text = value.strip().lower()
    if text in ("today", "yesterday"):
        today = (now or datetime.now(tz)).astimezone(tz).date()
        return today if text == "today" else today - timedelta(days=1)
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise _fields_error(("measured_date", "must be YYYY-MM-DD, today or yesterday")) from None


def parse_measured_time(value: Any) -> Optional[time]:
    """`HH:MM` or `HH:MM:SS`. None when no time is given."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, time):
        return value.replace(tzinfo=None, microsecond=0)
    if not isinstance(value, str):
        raise _fields_error(("measured_time", "must be HH:MM"))
    try:
        return time.fromisoformat(value.strip()).replace(tzinfo=None, microsecond=0)
    except ValueError:
        raise _fields_error(("measured_time", "must be HH:MM")) from None


def _observations(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _fields_error(("observations", "must be a string"))
    text = value.strip()
    if len(text) > _MAX_OBSERVATIONS:
        raise _fields_error(("observations", f"at most {_MAX_OBSERVATIONS} characters"))
    return text or None


# --------------------------------------------------------------------------- recording


def _resolve_zone(
    uow: UnitOfWork, establishment_id: int, zone_id: Optional[int], zone_name: Optional[str]
) -> Mapping[str, Any]:
    if (zone_id is None) == (zone_name is None):
        raise _fields_error(("zone_id|zone_name", "exactly one is required"))
    ctx = uow.ctx
    rows = uow.execute(
        "SELECT id, name FROM cleaning_zones WHERE organization_id = :o "
        "AND establishment_id = :e AND active ORDER BY id",
        {"o": ctx.organization_id, "e": establishment_id},
    ).mappings().all()
    if zone_id is not None:
        if isinstance(zone_id, bool) or not isinstance(zone_id, int):
            raise _fields_error(("zone_id", "must be an integer"))
        match = [r for r in rows if r["id"] == zone_id]
    else:
        if not isinstance(zone_name, str) or not zone_name.strip():
            raise _fields_error(("zone_name", "must not be empty"))
        wanted = normalize_zone_name(zone_name)
        match = [r for r in rows if normalize_zone_name(r["name"]) == wanted]
    if not match:
        raise _zone_not_configured()
    return match[0]


def record_cleaning(
    uow: UnitOfWork,
    establishment_id: int,
    *,
    measured_date: Any,
    result: str,
    zone_id: Optional[int] = None,
    zone_name: Optional[str] = None,
    measured_time: Any = None,
    observations: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Record one cleaning and, for a non-compliant result, open its incident."""
    ctx = uow.ctx
    check_permission(ctx, "record_cleaning", establishment_id)

    if result not in CLEANING_RESULTS:
        raise _fields_error(("result", "must be compliant or non_compliant"))
    obs = _observations(observations)

    est = uow.execute(
        "SELECT timezone FROM establishments WHERE id = :e AND organization_id = :o",
        {"e": establishment_id, "o": ctx.organization_id},
    ).mappings().first()
    if est is None:
        raise ServiceError(ErrorCode.ACCESS_DENIED, details={"reason": "RESOURCE_NOT_ACCESSIBLE"})
    tz = _timezone(est["timezone"])
    day = parse_measured_date(measured_date, tz, now)
    at_time = parse_measured_time(measured_time)
    measured_at = datetime.combine(day, at_time, tzinfo=tz) if at_time else None

    zone = _resolve_zone(uow, establishment_id, zone_id, zone_name)

    policy = uow.execute(
        "SELECT id, version FROM cleaning_policies WHERE organization_id = :o AND zone_id = :z "
        "ORDER BY version DESC LIMIT 1",
        {"o": ctx.organization_id, "z": zone["id"]},
    ).mappings().first()

    record_id = uow.execute(
        "INSERT INTO cleaning_records (organization_id, establishment_id, zone_id, policy_id, "
        "policy_version, area, measured_date, measured_time, measured_at, recorded_at, result, "
        "observations, performed_by, source, is_governed) "
        "VALUES (:o, :e, :z, :p, :pv, :area, :d, :t, :at, now(), :res, :obs, :u, 'mcp', true) "
        "RETURNING id",
        {
            "o": ctx.organization_id, "e": establishment_id, "z": zone["id"],
            "p": policy["id"] if policy else None,
            "pv": policy["version"] if policy else None,
            "area": zone["name"], "d": day, "t": at_time, "at": measured_at,
            "res": result, "obs": obs, "u": ctx.user_id,
        },
    ).one()[0]

    incident_id = None
    if result == "non_compliant":
        incident_id = create_incident(
            uow,
            establishment_id=establishment_id,
            source_record_type="cleaning",
            source_record_id=record_id,
            title=f"Nettoyage non conforme : {zone['name']}",
            description=obs,
            category="cleaning",
        )

    write_event(
        uow, ctx, "record_cleaning", result="success", establishment_id=establishment_id,
        resource_type="cleaning_record", resource_id=record_id,
        details={
            "result": result, "measured_date": day.isoformat(),
            "incident_created": incident_id is not None,
        },
    )

    warnings = []
    if at_time is None:
        warnings.append({"code": "MEASUREMENT_TIME_NOT_PROVIDED", "zone_id": zone["id"]})
    return {
        "status": "committed",
        "persisted": True,
        "establishment_id": establishment_id,
        "operator_id": ctx.user_id,
        "record": {
            "record_id": record_id,
            "zone": {"id": zone["id"], "name": zone["name"]},
            "measured_date": day.isoformat(),
            "measured_time": at_time.isoformat() if at_time else None,
            "result": result,
            "policy_version": policy["version"] if policy else None,
            "incident_id": incident_id,
            "corrective_action_required": incident_id is not None,
        },
        "warnings": warnings,
    }


# --------------------------------------------------------------------------- reading


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, (datetime, date, time)) else value


def list_cleaning_records(
    uow: UnitOfWork,
    establishment_id: int,
    *,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    zone_id: Optional[int] = None,
    include_history: bool = False,
) -> list:
    """Cleaning records of one establishment, newest first, with inclusive date bounds.

    By default only effective rows are returned (no later row supersedes them).
    `include_history` returns every row, including superseded ones (Req 18.4).
    """
    ctx = uow.ctx
    check_permission(ctx, "list_cleaning_records", establishment_id)
    if start_date and end_date and start_date > end_date:
        raise _fields_error(("start_date", "must not be after end_date"))
    source = "cleaning_records" if include_history else "cleaning_records_effective"
    sql = [
        f"SELECT {_RECORD_COLUMNS} FROM {source} r "
        "WHERE r.organization_id = :o AND r.establishment_id = :e AND r.is_governed IS TRUE"
    ]
    params: dict = {"o": ctx.organization_id, "e": establishment_id}
    if start_date:
        sql.append("AND r.measured_date >= :d0")
        params["d0"] = start_date
    if end_date:
        sql.append("AND r.measured_date <= :d1")
        params["d1"] = end_date
    if zone_id is not None:
        sql.append("AND r.zone_id = :z")
        params["z"] = zone_id
    sql.append("ORDER BY r.measured_date DESC, r.measured_time DESC NULLS LAST, r.id DESC")
    rows = uow.execute(" ".join(sql), params).mappings().all()
    return [{k: _iso(v) for k, v in dict(r).items()} for r in rows]
