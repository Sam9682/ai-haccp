"""Append-only corrections (Req 18.1 to 18.5, 6.7).

`correct_record` (Manager, Client_Admin) never updates or deletes a row. It inserts a new
governed row that copies the original, applies `corrected_values` and points to the
original through `supersedes_id`. The "effective" views then expose the new row.

Steps, all in the caller's `UnitOfWork` (nothing here commits):
1. A non-blank reason is required (REASON_REQUIRED, Req 18.3).
2. The target must exist in the caller's tenant, be governed and have no row that
   supersedes it. Otherwise ACCESS_DENIED (absent or foreign) or CONFIRMATION_REQUIRED
   with `NOT_EFFECTIVE_RECORD` and the effective record id (Req 18.5).
3. The corrected row is re-evaluated against the policy active now and stores that
   policy version (Req 18.2). Temperatures use the confirmed policy of the equipment,
   cleanings the latest policy of the zone.
4. A `record_corrections` row and an audit event are written (Req 18.2).
5. A non-compliant corrected row opens a new incident. An incident linked to the original
   is left alone (Req 18.4).
"""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any, Mapping, Optional

from .audit import write_event
from .context import check_permission
from .errors import ErrorCode, ServiceError
from .incidents import create_incident
from .policy import evaluate_policy, resolve_active_policy
from .schedule import local_dt
from .temperatures import _parse_date, _timezone_of, parse_measured_time, parse_temperature
from .uow import UnitOfWork

__all__ = [
    "CORRECTABLE_FIELDS",
    "NOT_EFFECTIVE_RECORD",
    "REASON_REQUIRED",
    "correct_record",
]

REASON_REQUIRED = "REASON_REQUIRED"
NOT_EFFECTIVE_RECORD = "NOT_EFFECTIVE_RECORD"
_MAX_REASON = 2000

CORRECTABLE_FIELDS = {
    "temperature": frozenset({"temperature", "unit", "measured_date", "measured_time"}),
    "cleaning": frozenset({"result", "observations", "measured_date", "measured_time"}),
}
# Fixed table names, never built from input.
_TABLES = {"temperature": "temperature_logs", "cleaning": "cleaning_records"}


def _invalid(*problems: tuple) -> ServiceError:
    return ServiceError(
        ErrorCode.CONFIRMATION_REQUIRED,
        "Des informations sont invalides ou manquantes.",
        {"reason": "INVALID_INPUT", "fields": [{"path": p, "problem": m} for p, m in problems]},
    )


def _not_accessible() -> ServiceError:
    return ServiceError(ErrorCode.ACCESS_DENIED, details={"reason": "RESOURCE_NOT_ACCESSIBLE"})


def _validate_inputs(record_type: Any, reason: Any, corrected_values: Any) -> tuple:
    if record_type not in _TABLES:
        raise _invalid(("record_type", "INVALID_VALUE"))
    text = reason.strip() if isinstance(reason, str) else ""
    if not text:
        raise ServiceError(
            ErrorCode.CONFIRMATION_REQUIRED,
            "Un motif est obligatoire pour corriger un enregistrement.",
            {"reason": REASON_REQUIRED, "missing": ["reason"]},
        )
    if len(text) > _MAX_REASON:
        raise _invalid(("reason", "TOO_LONG"))
    if not isinstance(corrected_values, Mapping) or not corrected_values:
        raise _invalid(("corrected_values", "REQUIRED"))
    unknown = sorted(set(corrected_values) - CORRECTABLE_FIELDS[record_type])
    if unknown:
        raise _invalid(*[(f"corrected_values.{k}", "NOT_CORRECTABLE") for k in unknown])
    return text, dict(corrected_values)


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    return value


def correct_record(
    uow: UnitOfWork,
    record_type: str,
    record_id: int,
    reason: str,
    corrected_values: Mapping[str, Any],
    *,
    now: Optional[datetime] = None,
) -> dict:
    """Append a corrected row that supersedes `record_id`. The original is not touched."""
    ctx = uow.ctx
    reason, values = _validate_inputs(record_type, reason, corrected_values)
    if isinstance(record_id, bool) or not isinstance(record_id, int):
        raise _invalid(("record_id", "INVALID_VALUE"))
    table = _TABLES[record_type]

    original = uow.execute(
        f"SELECT * FROM {table} WHERE id = :i AND organization_id = :o FOR UPDATE",
        {"i": record_id, "o": ctx.organization_id},
    ).mappings().first()
    if original is None or original["establishment_id"] is None:
        raise _not_accessible()
    original = dict(original)
    establishment_id = original["establishment_id"]
    check_permission(ctx, "correct_record", establishment_id)
    if not original.get("is_governed"):
        raise ServiceError(
            ErrorCode.CONFIRMATION_REQUIRED,
            "Cet enregistrement ne peut pas être corrigé.",
            {"reason": NOT_EFFECTIVE_RECORD},
        )

    head = _effective_head(uow, table, record_id)
    if head != record_id:
        raise ServiceError(
            ErrorCode.CONFIRMATION_REQUIRED,
            "Cet enregistrement a déjà été corrigé. Corrigez la version en vigueur.",
            {"reason": NOT_EFFECTIVE_RECORD, "effective_record_id": head},
        )

    if record_type == "temperature":
        new_id, compliant, incident_id, policy_version = _correct_temperature(
            uow, original, values, record_id, now
        )
    else:
        new_id, compliant, incident_id, policy_version = _correct_cleaning(
            uow, original, values, record_id, now
        )

    correction_id = uow.execute(
        "INSERT INTO record_corrections (organization_id, establishment_id, record_type, "
        "original_id, correction_id, reason, corrected_by) "
        "VALUES (:o, :e, :t, :orig, :new, :r, :u) RETURNING id",
        {"o": ctx.organization_id, "e": establishment_id, "t": record_type,
         "orig": record_id, "new": new_id, "r": reason, "u": ctx.user_id},
    ).one()[0]

    write_event(
        uow, ctx, "correct_record", result="success", establishment_id=establishment_id,
        resource_type=f"{record_type}_record", resource_id=new_id,
        details={"record_type": record_type, "reason_given": True},
    )
    return {
        "status": "committed",
        "persisted": True,
        "establishment_id": establishment_id,
        "correction_id": correction_id,
        "original_record_id": record_id,
        "record": {
            "record_id": new_id,
            "record_type": record_type,
            "supersedes_id": record_id,
            "compliant": compliant,
            "policy_version": policy_version,
            "incident_id": incident_id,
            "corrective_action_required": not compliant,
        },
    }


def _effective_head(uow: UnitOfWork, table: str, record_id: int) -> int:
    """Follow `supersedes_id` links from `record_id` to the row nothing supersedes."""
    current = record_id
    for _ in range(1000):  # chains are short, the bound only guards against a cycle
        row = uow.execute(
            f"SELECT id FROM {table} WHERE supersedes_id = :i AND organization_id = :o "
            "ORDER BY id DESC LIMIT 1",
            {"i": current, "o": uow.ctx.organization_id},
        ).first()
        if row is None:
            return current
        current = row[0]
    return current


def _when(uow: UnitOfWork, original: Mapping[str, Any], values: Mapping[str, Any],
          establishment_id: int, now: Optional[datetime]) -> tuple:
    """Return (measured_date, measured_time, measured_at) after applying the corrections."""
    tz = _timezone_of(uow, establishment_id)
    day, at_time = original["measured_date"], original["measured_time"]
    changed = False
    if "measured_date" in values:
        day = _parse_date(values["measured_date"], now or datetime.now(timezone.utc), tz,
                          "corrected_values.measured_date")
        changed = True
    if "measured_time" in values:
        at_time = parse_measured_time(values["measured_time"], "corrected_values.measured_time")
        changed = True
    if not changed:
        return day, at_time, original.get("measured_at")
    if day is None:
        raise _invalid(("corrected_values.measured_date", "REQUIRED"))
    measured_at = local_dt(day, at_time, tz).astimezone(timezone.utc) if at_time else None
    return day, at_time, measured_at


def _correct_temperature(uow, original, values, record_id, now) -> tuple:
    ctx = uow.ctx
    e = original["establishment_id"]
    equipment_id = original.get("equipment_ref_id")
    if equipment_id is None:
        raise ServiceError(ErrorCode.MISSING_CONFIGURATION, details={"threshold": "temperature"})
    if "temperature" in values:
        value = parse_temperature(values["temperature"], values.get("unit", "C"),
                                  "corrected_values.temperature")
    else:
        value = original["temperature"]
    day, at_time, measured_at = _when(uow, original, values, e, now)
    policy = resolve_active_policy(uow, equipment_id)
    ev = evaluate_policy(value, policy)
    new_id = uow.execute(
        "INSERT INTO temperature_logs (organization_id, establishment_id, location, "
        "temperature, recorded_by, equipment_id, equipment_ref_id, is_within_limits, "
        "policy_id, policy_version, measured_date, measured_time, measured_at, recorded_at, "
        "source, compliant, threshold_min, threshold_max, deviation, supersedes_id, is_governed) "
        "VALUES (:o, :e, :loc, :t, :u, :eq_s, :eq, :ok, :pid, :pv, :md, :mt, :ma, now(), "
        "'mcp', :ok, :tmin, :tmax, :dev, :sup, true) RETURNING id",
        {
            "o": ctx.organization_id, "e": e, "loc": original["location"], "t": value,
            "u": ctx.user_id, "eq_s": original.get("equipment_id"), "eq": equipment_id,
            "ok": ev.compliant, "pid": policy.id, "pv": policy.version, "md": day,
            "mt": at_time, "ma": measured_at, "tmin": policy.min_c, "tmax": policy.max_c,
            "dev": ev.deviation, "sup": record_id,
        },
    ).one()[0]
    incident_id = None
    if not ev.compliant:
        incident_id = create_incident(
            uow,
            establishment_id=e,
            source_record_type="temperature",
            source_record_id=new_id,
            title=f"Température hors seuil : {original['location']}",
            description=(
                f"{value} °C après correction pour {original['location']}, "
                f"limites {policy.min_c} à {policy.max_c} °C (version {policy.version})."
            ),
            deviation=ev.deviation,
        )
    return new_id, ev.compliant, incident_id, policy.version


def _correct_cleaning(uow, original, values, record_id, now) -> tuple:
    ctx = uow.ctx
    e = original["establishment_id"]
    result = values.get("result", original["result"])
    if result not in ("compliant", "non_compliant"):
        raise _invalid(("corrected_values.result", "must be compliant or non_compliant"))
    observations = original.get("observations")
    if "observations" in values:
        obs = values["observations"]
        if obs is not None and not isinstance(obs, str):
            raise _invalid(("corrected_values.observations", "must be a string"))
        observations = (obs or "").strip() or None
    day, at_time, measured_at = _when(uow, original, values, e, now)
    policy = None
    if original.get("zone_id") is not None:
        policy = uow.execute(
            "SELECT id, version FROM cleaning_policies WHERE organization_id = :o "
            "AND zone_id = :z ORDER BY version DESC LIMIT 1",
            {"o": ctx.organization_id, "z": original["zone_id"]},
        ).mappings().first()
    new_id = uow.execute(
        "INSERT INTO cleaning_records (organization_id, establishment_id, zone_id, policy_id, "
        "policy_version, area, measured_date, measured_time, measured_at, recorded_at, result, "
        "observations, performed_by, source, supersedes_id, is_governed) "
        "VALUES (:o, :e, :z, :p, :pv, :area, :d, :t, :at, now(), :res, :obs, :u, 'mcp', :sup, true) "
        "RETURNING id",
        {
            "o": ctx.organization_id, "e": e, "z": original.get("zone_id"),
            "p": policy["id"] if policy else None,
            "pv": policy["version"] if policy else None,
            "area": original.get("area"), "d": day, "t": at_time, "at": measured_at,
            "res": result, "obs": observations, "u": ctx.user_id, "sup": record_id,
        },
    ).one()[0]
    compliant = result == "compliant"
    incident_id = None
    if not compliant:
        incident_id = create_incident(
            uow,
            establishment_id=e,
            source_record_type="cleaning",
            source_record_id=new_id,
            title=f"Nettoyage non conforme : {original.get('area')}",
            description=observations,
            category="cleaning",
        )
    return new_id, compliant, incident_id, policy["version"] if policy else None
