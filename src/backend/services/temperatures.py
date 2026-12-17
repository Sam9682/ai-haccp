"""Temperature recording and reading (Req 11.1-11.13, 12.1, 12.2, 12.4, 14.2, 21.1-21.4).

`record_temperatures` runs in the caller's `UnitOfWork` and never commits. Every row of
a call, its incidents and its single audit event belong to that one transaction, so the
dispatch layer commits them all or none (Req 11.13). Steps 1 to 6 of the design (role,
equipment, date, value, skipped entries, active policy) finish before the first INSERT,
so a hard error leaves nothing behind.

- Equipment: `equipment_id` or `equipment_name`, exactly one per entry. A name is matched
  on its normalized form (exact on name or alias first, then word subset).
- Dates: ISO date, "today" or "yesterday", in the establishment timezone (Req 21.4).
- Values: finite `Decimal`, at most two decimals, absolute value at most 999.99, unit "C".
  A stated unusual value is stored as stated (Req 12.4).
- `recorded_at` is the database clock. `measured_at` is set only when a time is given.
- The result has `persisted: False`. Only the caller knows that COMMIT returned, and it
  sets the flag with `mark_persisted` afterwards (Req 11.7).
"""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping, Optional, Sequence

from .audit import write_event
from .configuration import normalize_name
from .context import TenantContext, check_permission
from .errors import ErrorCode, ServiceError
from .incidents import create_incident
from .policy import ActivePolicy, evaluate_policy, resolve_active_policy
from .schedule import local_dt, resolve_relative_date, resolve_timezone
from .uow import UnitOfWork

__all__ = [
    "MEASUREMENT_TIME_NOT_PROVIDED",
    "TEMPERATURE_MISSING",
    "list_temperature_records",
    "mark_persisted",
    "parse_measured_time",
    "parse_temperature",
    "record_temperatures",
    "resolve_equipment",
]

MEASUREMENT_TIME_NOT_PROVIDED = "MEASUREMENT_TIME_NOT_PROVIDED"
TEMPERATURE_MISSING = "TEMPERATURE_MISSING"
_MAX_ABS = Decimal("999.99")
_CENTS = Decimal("0.01")


# --------------------------------------------------------------------------- errors


def _invalid_input(*problems: tuple) -> ServiceError:
    return ServiceError(
        ErrorCode.CONFIRMATION_REQUIRED,
        "Des informations sont invalides ou manquantes.",
        {"reason": "INVALID_INPUT", "fields": [{"path": p, "problem": m} for p, m in problems]},
    )


def _invalid_temperature(path: str, problem: str) -> ServiceError:
    return ServiceError(
        ErrorCode.INVALID_TEMPERATURE,
        details={"fields": [{"path": path, "problem": problem}]},
    )


# --------------------------------------------------------------------------- pure rules


def _is_missing(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def parse_temperature(value: Any, unit: Any = "C", path: str = "temperature") -> Decimal:
    """Validate one temperature (Req 11.9). Raises INVALID_TEMPERATURE."""
    if unit is not None and unit != "C":
        raise _invalid_temperature(path, "UNIT_MUST_BE_C")
    if isinstance(value, bool):
        raise _invalid_temperature(path, "NOT_A_NUMBER")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, (int, float, str)):
        raw = str(value).strip().replace(",", ".") if isinstance(value, str) else str(value)
        try:
            d = Decimal(raw)
        except InvalidOperation:
            raise _invalid_temperature(path, "NOT_A_NUMBER") from None
    else:
        raise _invalid_temperature(path, "NOT_A_NUMBER")
    if not d.is_finite():
        raise _invalid_temperature(path, "NOT_FINITE")
    if abs(d) > _MAX_ABS:
        raise _invalid_temperature(path, "OUT_OF_RANGE")
    if d != d.quantize(_CENTS):
        raise _invalid_temperature(path, "TOO_MANY_DECIMALS")
    return d.quantize(_CENTS)


def parse_measured_time(value: Any, path: str = "measured_time") -> Optional[time]:
    """`HH:MM` or `HH:MM:SS`, or None when no time was given (Req 21.2)."""
    if _is_missing(value):
        return None
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    try:
        return time.fromisoformat(str(value).strip()).replace(tzinfo=None)
    except ValueError:
        raise _invalid_input((path, "INVALID_TIME")) from None


def _parse_date(token: Any, now: datetime, tz, path: str = "measured_date") -> date:
    if _is_missing(token):
        token = "today"
    if isinstance(token, datetime):
        raise _invalid_input((path, "INVALID_DATE"))
    if isinstance(token, date):
        return token
    try:
        return resolve_relative_date(str(token), now, tz)
    except (ValueError, TypeError):
        raise _invalid_input((path, "INVALID_DATE")) from None


def _candidate_summary(items: Iterable[Mapping[str, Any]]) -> list:
    return [{"id": c["id"], "name": c["name"]} for c in items]


def resolve_equipment(
    candidates: Sequence[Mapping[str, Any]],
    equipment_id: Any = None,
    equipment_name: Any = None,
    path: str = "records",
) -> Mapping[str, Any]:
    """Pick one equipment among `candidates` (dicts with id, name, aliases, all active).

    By id: it must be among the candidates. By name: a normalized exact match on name or
    alias first. If none, a word-subset match: every word of the query appears in the
    name or in one alias. Several matches raise AMBIGUOUS_EQUIPMENT (Req 12.2), none
    raises EQUIPMENT_NOT_FOUND (Req 11.11).
    """
    has_id, has_name = not _is_missing(equipment_id), not _is_missing(equipment_name)
    if has_id == has_name:
        raise _invalid_input((path, "EXACTLY_ONE_OF_EQUIPMENT_ID_OR_EQUIPMENT_NAME"))
    if has_id:
        if isinstance(equipment_id, bool) or not isinstance(equipment_id, (int, str)):
            raise _invalid_input((f"{path}.equipment_id", "INVALID_VALUE"))
        try:
            wanted = int(equipment_id)
        except ValueError:
            raise _invalid_input((f"{path}.equipment_id", "INVALID_VALUE")) from None
        for c in candidates:
            if c["id"] == wanted:
                return c
        raise ServiceError(ErrorCode.EQUIPMENT_NOT_FOUND, details={"equipment": str(equipment_id)})

    query = normalize_name(str(equipment_name))
    names = {c["id"]: [normalize_name(c["name"])] + [normalize_name(a) for a in c.get("aliases", [])]
             for c in candidates}
    exact = [c for c in candidates if query in names[c["id"]]]
    if not exact:
        words = set(query.split())
        exact = [c for c in candidates
                 if words and any(words <= set(n.split()) for n in names[c["id"]])]
    if len(exact) == 1:
        return exact[0]
    if not exact:
        raise ServiceError(ErrorCode.EQUIPMENT_NOT_FOUND, details={"equipment": str(equipment_name)})
    raise ServiceError(
        ErrorCode.AMBIGUOUS_EQUIPMENT,
        details={"equipment": str(equipment_name), "candidates": _candidate_summary(exact)},
    )


def mark_persisted(result: dict) -> dict:
    """Set `persisted: true` once COMMIT returned normally (Req 11.7). Not for not_recorded."""
    if result.get("status") == "committed":
        return {**result, "persisted": True}
    return result


# --------------------------------------------------------------------------- data access


def _timezone_of(uow: UnitOfWork, establishment_id: int):
    row = uow.execute(
        "SELECT timezone FROM establishments WHERE id = :e AND organization_id = :o",
        {"e": establishment_id, "o": uow.ctx.organization_id},
    ).mappings().first()
    if row is None:
        raise ServiceError(ErrorCode.ACCESS_DENIED, details={"reason": "RESOURCE_NOT_ACCESSIBLE"})
    try:
        return resolve_timezone(row["timezone"])
    except ValueError:
        return resolve_timezone(None)


def _load_equipment(uow: UnitOfWork, establishment_id: int) -> list:
    ctx = uow.ctx
    params = {"o": ctx.organization_id, "s": establishment_id}
    eq = uow.execute(
        "SELECT id, name FROM equipment WHERE organization_id = :o AND establishment_id = :s "
        "AND active ORDER BY id", params,
    ).mappings().all()
    al = uow.execute(
        "SELECT equipment_id, alias FROM equipment_aliases "
        "WHERE organization_id = :o AND establishment_id = :s", params,
    ).mappings().all()
    aliases: dict = {}
    for r in al:
        aliases.setdefault(r["equipment_id"], []).append(r["alias"])
    return [{"id": r["id"], "name": r["name"], "aliases": aliases.get(r["id"], [])} for r in eq]


def _db_now(uow: UnitOfWork) -> datetime:
    value = uow.execute("SELECT now()").one()[0]
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- recording


def record_temperatures(
    uow: UnitOfWork, establishment_id: int, records: Sequence[Mapping[str, Any]]
) -> dict:
    """Record temperature readings for one establishment (Req 11).

    Each entry: `equipment_id` or `equipment_name`, `temperature`, `unit` ("C"),
    optional `measured_date` (default "today") and `measured_time`. No field accepts an
    operator: the author is always the authenticated user (Req 11.4).
    """
    ctx: TenantContext = uow.ctx
    check_permission(ctx, "record_temperatures", establishment_id)
    if not isinstance(records, (list, tuple)) or not records:
        raise _invalid_input(("records", "REQUIRED"))

    tz = _timezone_of(uow, establishment_id)
    now = _db_now(uow)
    candidates = _load_equipment(uow, establishment_id)

    # Steps 2 to 5: resolve and validate every entry before any write.
    prepared: list = []
    skipped: list = []
    for i, entry in enumerate(records):
        path = f"records[{i}]"
        if not isinstance(entry, Mapping):
            raise _invalid_input((path, "INVALID_VALUE"))
        if "operator_id" in entry or "recorded_by" in entry:
            raise _invalid_input((path, "OPERATOR_NOT_ACCEPTED"))
        if _is_missing(entry.get("temperature")):
            ref = {k: entry[k] for k in ("equipment_id", "equipment_name") if not _is_missing(entry.get(k))}
            skipped.append({"index": i, **ref, "reason": TEMPERATURE_MISSING})
            continue
        equipment = resolve_equipment(
            candidates, entry.get("equipment_id"), entry.get("equipment_name"), path
        )
        measured_date = _parse_date(entry.get("measured_date"), now, tz, f"{path}.measured_date")
        measured_time = parse_measured_time(entry.get("measured_time"), f"{path}.measured_time")
        value = parse_temperature(entry["temperature"], entry.get("unit", "C"), f"{path}.temperature")
        prepared.append((equipment, measured_date, measured_time, value))

    if not prepared:
        return {
            "status": "not_recorded", "persisted": False,
            "establishment_id": establishment_id, "operator_id": ctx.user_id,
            "records": [], "skipped": skipped, "warnings": [],
        }

    # Step 6: active confirmed policy per equipment.
    policies: dict = {}
    for equipment, *_ in prepared:
        if equipment["id"] not in policies:
            try:
                policies[equipment["id"]] = resolve_active_policy(uow, equipment["id"])
            except ServiceError as exc:
                if exc.code is ErrorCode.MISSING_CONFIGURATION:
                    raise ServiceError(
                        exc.code, exc.message, {**exc.details, "equipment": equipment["name"]}
                    ) from exc
                raise

    # Step 7: evaluate, insert, open incidents.
    out_records: list = []
    warnings: list = []
    incident_count = 0
    for equipment, measured_date, measured_time, value in prepared:
        policy: ActivePolicy = policies[equipment["id"]]
        ev = evaluate_policy(value, policy)
        measured_at = None
        if measured_time is not None:
            measured_at = local_dt(measured_date, measured_time, tz).astimezone(timezone.utc)
        else:
            warnings.append({"code": MEASUREMENT_TIME_NOT_PROVIDED, "equipment_id": equipment["id"]})
        record_id = uow.execute(
            "INSERT INTO temperature_logs (organization_id, establishment_id, location, "
            "temperature, recorded_by, equipment_id, equipment_ref_id, is_within_limits, "
            "policy_id, policy_version, measured_date, measured_time, measured_at, recorded_at, "
            "source, compliant, threshold_min, threshold_max, deviation, is_governed) "
            "VALUES (:o, :e, :loc, :t, :u, :eq_s, :eq, :ok, :pid, :pv, :md, :mt, :ma, now(), "
            "'mcp', :ok, :tmin, :tmax, :dev, true) RETURNING id",
            {
                "o": ctx.organization_id, "e": establishment_id, "loc": equipment["name"],
                "t": value, "u": ctx.user_id, "eq_s": str(equipment["id"]), "eq": equipment["id"],
                "ok": ev.compliant, "pid": policy.id, "pv": policy.version, "md": measured_date,
                "mt": measured_time, "ma": measured_at, "tmin": policy.min_c, "tmax": policy.max_c,
                "dev": ev.deviation,
            },
        ).one()[0]
        incident_id = None
        if not ev.compliant:
            incident_id = create_incident(
                uow,
                establishment_id=establishment_id,
                source_record_type="temperature",
                source_record_id=record_id,
                title=f"Température hors seuil : {equipment['name']}",
                description=(
                    f"{value} °C relevé pour {equipment['name']}, "
                    f"limites {policy.min_c} à {policy.max_c} °C (version {policy.version})."
                ),
                deviation=ev.deviation,
            )
            incident_count += 1
        out_records.append({
            "record_id": record_id,
            "equipment": {"id": equipment["id"], "name": equipment["name"]},
            "measured_date": measured_date.isoformat(),
            "temperature": float(value),
            "threshold_min": None if policy.min_c is None else float(policy.min_c),
            "threshold_max": None if policy.max_c is None else float(policy.max_c),
            "policy_version": policy.version,
            "compliant": ev.compliant,
            "deviation": float(ev.deviation),
            "violated_limit": ev.violated_limit,
            "incident_id": incident_id,
            "corrective_action_required": not ev.compliant,
        })

    dates = {r["measured_date"] for r in out_records}
    write_event(
        uow, ctx, "record_temperatures", result="success", resource_type="temperature_record",
        establishment_id=establishment_id,
        details={
            "count": len(records), "recorded_count": len(out_records),
            "skipped_count": len(skipped), "incident_count": incident_count,
            "non_compliant_count": incident_count,
            **({"measured_date": next(iter(dates))} if len(dates) == 1 else {}),
        },
    )
    return {
        "status": "committed", "persisted": False,
        "establishment_id": establishment_id, "operator_id": ctx.user_id,
        "records": out_records, "skipped": skipped, "warnings": warnings,
    }


# --------------------------------------------------------------------------- reading

_LIST_COLUMNS = (
    "id, establishment_id, equipment_ref_id, location, temperature, recorded_by, "
    "measured_date, measured_time, measured_at, recorded_at, compliant, policy_version, "
    "threshold_min, threshold_max, deviation, supersedes_id, source"
)


def _json(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    return value


def list_temperature_records(
    uow: UnitOfWork,
    establishment_id: int,
    *,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    equipment_id: Optional[int] = None,
    equipment_name: Optional[str] = None,
    include_superseded: bool = False,
) -> list:
    """Records of one establishment by `measured_date`, both bounds inclusive (Req 11, 18.4).

    By default only the effective rows are returned (no later row supersedes them).
    Equipment is resolved like in `record_temperatures`, so a name can be ambiguous.
    """
    ctx = uow.ctx
    check_permission(ctx, "list_temperature_records", establishment_id)
    if start_date and end_date and start_date > end_date:
        raise ServiceError(
            ErrorCode.CONFIRMATION_REQUIRED,
            "La date de début doit précéder la date de fin.",
            {"reason": "INVALID_INPUT", "fields": [{"path": "start_date", "problem": "AFTER_END_DATE"}]},
        )
    sql = [f"SELECT {_LIST_COLUMNS} FROM "
           + ("temperature_logs" if include_superseded else "temperature_records_effective")
           + " WHERE organization_id = :o AND establishment_id = :e AND is_governed IS TRUE"]
    params: dict = {"o": ctx.organization_id, "e": establishment_id}
    if not _is_missing(equipment_id) or not _is_missing(equipment_name):
        equipment = resolve_equipment(
            _load_equipment(uow, establishment_id), equipment_id, equipment_name, "equipment"
        )
        sql.append("AND equipment_ref_id = :q")
        params["q"] = equipment["id"]
    if start_date:
        sql.append("AND measured_date >= :d0")
        params["d0"] = start_date
    if end_date:
        sql.append("AND measured_date <= :d1")
        params["d1"] = end_date
    sql.append("ORDER BY measured_date DESC, recorded_at DESC, id DESC")
    rows = uow.execute(" ".join(sql), params).mappings().all()
    return [{k: _json(v) for k, v in dict(r).items()} for r in rows]
