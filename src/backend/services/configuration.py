"""Establishment configuration services (Req 1.4, 1.5, 9.4, 9.9, 9.12, 10.1-10.6, 6.7, 6.9).

Every function takes the caller's `UnitOfWork` and `TenantContext`. Nothing here commits:
the dispatch layer owns the transaction and wraps write tools in `run_idempotent`.

Rules implemented here:
- Names and aliases are compared in normalized form (NFKD, lower case, whitespace
  collapsed). A name or alias already used by another equipment of the establishment is
  rejected with AMBIGUOUS_EQUIPMENT.
- Temperature policies, cleaning policies and control schedules are versioned. A change
  inserts a new version. Earlier versions are never updated.
- A threshold entry creates a `confirmed` policy version with the user and the time.
- Legacy ranges (`user_temperature_ranges`) are never read to evaluate a record. They are
  only confirmed here, which turns them into `legacy_confirmed` policy versions.
- Operators are refused for thresholds, zones and configuration (role matrix in
  `services.context`). The `operators` section needs Client_Admin.
- "username" is the login identifier, which is the e-mail address (see `auth_find_user`).
- Malformed section content is reported as CONFIRMATION_REQUIRED with `details.fields`,
  because the closed error set has no validation code.
"""
from __future__ import annotations

import json
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from .audit import write_event
from .context import Role, TenantContext, check_permission
from .errors import ErrorCode, ServiceError
from .schedule import FREQUENCY_TYPES
from .uow import UnitOfWork

__all__ = [
    "LEGACY_CATEGORIES",
    "configure_cleaning_zone",
    "configure_establishment",
    "confirm_legacy_ranges",
    "create_establishment",
    "get_config",
    "list_cleaning_zones",
    "list_equipment",
    "normalize_name",
    "register_equipment",
    "update_equipment",
]

LEGACY_CATEGORIES = ("refrigerated", "frozen", "ambient")
_ROLE_VALUES = {r.value for r in Role}
_MAX_ABS = Decimal("999.99")
_WS = re.compile(r"\s+")


# --------------------------------------------------------------------------- helpers


def normalize_name(value: str) -> str:
    """NFKD, lower case, whitespace collapsed and trimmed (Req 10.5)."""
    return _WS.sub(" ", unicodedata.normalize("NFKD", str(value)).lower()).strip()


def _fields_error(*problems: tuple) -> ServiceError:
    return ServiceError(
        ErrorCode.CONFIRMATION_REQUIRED,
        "Des informations sont invalides ou manquantes.",
        {"reason": "INVALID_INPUT", "fields": [{"path": p, "problem": m} for p, m in problems]},
    )


def _not_accessible() -> ServiceError:
    return ServiceError(ErrorCode.ACCESS_DENIED, details={"reason": "RESOURCE_NOT_ACCESSIBLE"})


def _clean_text(value: Any, path: str, *, max_len: int = 255, required: bool = True) -> Optional[str]:
    if value is None:
        if required:
            raise _fields_error((path, "required"))
        return None
    if not isinstance(value, str):
        raise _fields_error((path, "must be a string"))
    cleaned = _WS.sub(" ", value).strip()
    if not cleaned:
        if required:
            raise _fields_error((path, "must not be empty"))
        return None
    if len(cleaned) > max_len:
        raise _fields_error((path, f"at most {max_len} characters"))
    return cleaned


def _limit(value: Any, path: str) -> Optional[Decimal]:
    """A temperature limit: finite, at most two decimals, absolute value at most 999.99."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ServiceError(ErrorCode.INVALID_TEMPERATURE, details={"fields": [{"path": path, "problem": "invalid"}]})
    try:
        d = Decimal(str(value).strip().replace(",", ".")) if not isinstance(value, Decimal) else value
    except (InvalidOperation, ValueError):
        d = None
    if d is None or not d.is_finite() or abs(d) > _MAX_ABS or d != d.quantize(Decimal("0.01")):
        raise ServiceError(
            ErrorCode.INVALID_TEMPERATURE, details={"fields": [{"path": path, "problem": "invalid"}]}
        )
    return d


def _scalar(row: Any, key: str) -> Any:
    return None if row is None else row[key]


def _establishment_row(uow: UnitOfWork, ctx: TenantContext, establishment_id: int) -> Mapping:
    row = uow.execute(
        "SELECT id, name, timezone FROM establishments WHERE id = :e AND organization_id = :o",
        {"e": establishment_id, "o": ctx.organization_id},
    ).mappings().first()
    if row is None:
        raise _not_accessible()
    return row


def _equipment_row(uow: UnitOfWork, ctx: TenantContext, equipment_id: int, *, lock: bool = False):
    row = uow.execute(
        "SELECT id, establishment_id, name, name_norm, type, active FROM equipment "
        "WHERE id = :i AND organization_id = :o" + (" FOR UPDATE" if lock else ""),
        {"i": equipment_id, "o": ctx.organization_id},
    ).mappings().first()
    if row is None:
        raise _not_accessible()
    return row


def _find_name_conflicts(
    uow: UnitOfWork, ctx: TenantContext, establishment_id: int, norms: Sequence[str],
    *, self_id: Optional[int] = None,
) -> list:
    """Other equipment of the establishment whose name or alias normalizes to one of `norms`."""
    if not norms:
        return []
    rows = uow.execute(
        "SELECT e.id, e.name FROM equipment e "
        "WHERE e.organization_id = :o AND e.establishment_id = :s AND e.name_norm = ANY(:n) "
        "AND e.id <> COALESCE(CAST(:self AS integer), -1) "
        "UNION "
        "SELECT e.id, e.name FROM equipment_aliases a "
        "JOIN equipment e ON e.organization_id = a.organization_id AND e.id = a.equipment_id "
        "WHERE a.organization_id = :o AND a.establishment_id = :s AND a.alias_norm = ANY(:n) "
        "AND e.id <> COALESCE(CAST(:self AS integer), -1)",
        {"o": ctx.organization_id, "s": establishment_id, "n": list(norms), "self": self_id},
    ).mappings().all()
    return [{"id": r["id"], "name": r["name"]} for r in rows]


def _ambiguous(conflicts: list) -> ServiceError:
    return ServiceError(
        ErrorCode.AMBIGUOUS_EQUIPMENT,
        "Ce nom ou cet alias est déjà utilisé par un autre équipement.",
        {"reason": "NAME_ALREADY_USED", "candidates": conflicts},
    )


def _unique_aliases(aliases: Optional[Iterable[Any]], own_norm: Optional[str]) -> list:
    """[(alias, alias_norm)] without empty, repeated, or equal-to-own-name entries."""
    out: list = []
    seen = {own_norm} if own_norm else set()
    for i, raw in enumerate(aliases or ()):
        alias = _clean_text(raw, f"aliases[{i}]")
        norm = normalize_name(alias)
        if norm and norm not in seen:
            seen.add(norm)
            out.append((alias, norm))
    return out


def _audit(uow, ctx, action, *, establishment_id, resource_type, resource_id, details=None):
    write_event(
        uow, ctx, action, result="success", establishment_id=establishment_id,
        resource_type=resource_type, resource_id=resource_id, details=details,
    )


# --------------------------------------------------------------------------- establishments


def create_establishment(
    uow: UnitOfWork, ctx: TenantContext, name: str, timezone: str = "Europe/Paris"
) -> dict:
    """Create an establishment. Client_Admin only, with a tenant-wide membership (Req 1.4, 10.1)."""
    if "haccp.config.write" not in ctx.scopes:
        raise ServiceError(
            ErrorCode.ACCESS_DENIED,
            "Accès refusé : la permission « haccp.config.write » est requise.",
            {"reason": "SCOPE_MISSING", "scope": "haccp.config.write"},
        )
    if not any(m.role is Role.CLIENT_ADMIN and m.establishment_id is None for m in ctx.memberships):
        raise ServiceError(ErrorCode.ACCESS_DENIED, details={"reason": "ROLE_NOT_PERMITTED"})
    name = _clean_text(name, "name")
    tz = _clean_text(timezone, "timezone", max_len=64)
    try:
        ZoneInfo(tz)
    except Exception:  # noqa: BLE001 - unknown key, bad format, or missing tzdata
        raise _fields_error(("timezone", "unknown IANA time zone")) from None

    new_id = uow.execute(
        "INSERT INTO establishments (organization_id, name, timezone) VALUES (:o, :n, :tz) "
        "RETURNING id",
        {"o": ctx.organization_id, "n": name, "tz": tz},
    ).scalar()
    # The tenant-wide admin gains the new establishment now, so row-level security lets
    # the audit event (and any follow-up write in this transaction) through.
    ids = sorted(set(ctx.establishment_ids()) | {new_id})
    uow.execute(
        "SELECT set_config('app.establishment_ids', :e, true)",
        {"e": ",".join(str(int(i)) for i in ids)},
    )
    _audit(uow, ctx, "create_establishment", establishment_id=new_id,
           resource_type="establishment", resource_id=new_id)
    return {"id": new_id, "name": name, "timezone": tz}


# --------------------------------------------------------------------------- equipment


def register_equipment(
    uow: UnitOfWork, ctx: TenantContext, establishment_id: int, name: str,
    *, type: Optional[str] = None, aliases: Optional[Iterable[Any]] = None,
) -> dict:
    """Register equipment and aliases (Req 10.4, 10.5)."""
    check_permission(ctx, "register_equipment", establishment_id)
    _establishment_row(uow, ctx, establishment_id)
    name = _clean_text(name, "name")
    name_norm = normalize_name(name)
    eq_type = _clean_text(type, "type", max_len=50, required=False)
    alias_pairs = _unique_aliases(aliases, name_norm)

    conflicts = _find_name_conflicts(
        uow, ctx, establishment_id, [name_norm] + [n for _, n in alias_pairs]
    )
    if conflicts:
        raise _ambiguous(conflicts)

    eq_id = uow.execute(
        "INSERT INTO equipment (organization_id, establishment_id, name, name_norm, type) "
        "VALUES (:o, :s, :n, :nn, :t) RETURNING id",
        {"o": ctx.organization_id, "s": establishment_id, "n": name, "nn": name_norm, "t": eq_type},
    ).scalar()
    for alias, norm in alias_pairs:
        uow.execute(
            "INSERT INTO equipment_aliases (organization_id, establishment_id, equipment_id, alias, alias_norm) "
            "VALUES (:o, :s, :e, :a, :an)",
            {"o": ctx.organization_id, "s": establishment_id, "e": eq_id, "a": alias, "an": norm},
        )
    _audit(uow, ctx, "register_equipment", establishment_id=establishment_id,
           resource_type="equipment", resource_id=eq_id)
    return {
        "id": eq_id, "establishment_id": establishment_id, "name": name, "type": eq_type,
        "active": True, "aliases": [a for a, _ in alias_pairs],
    }


def update_equipment(
    uow: UnitOfWork, ctx: TenantContext, equipment_id: int,
    *, name: Optional[str] = None, type: Optional[str] = None,
    active: Optional[bool] = None, add_aliases: Optional[Iterable[Any]] = None,
) -> dict:
    """Rename, retype, (de)activate, or add aliases. Manager and Client_Admin (Req 10.4, 10.6)."""
    eq = _equipment_row(uow, ctx, equipment_id, lock=True)
    est = eq["establishment_id"]
    check_permission(ctx, "update_equipment", est)

    changed: list = []
    new_name, new_norm = eq["name"], eq["name_norm"]
    if name is not None:
        new_name = _clean_text(name, "name")
        new_norm = normalize_name(new_name)
        if new_norm != eq["name_norm"]:
            changed.append("name")
    new_type = eq["type"]
    if type is not None:
        new_type = _clean_text(type, "type", max_len=50)
        if new_type != eq["type"]:
            changed.append("type")
    if active is not None:
        if not isinstance(active, bool):
            raise _fields_error(("active", "must be a boolean"))
        if active != eq["active"]:
            changed.append("active")
    new_active = eq["active"] if active is None else active

    existing = {
        r[0] for r in uow.execute(
            "SELECT alias_norm FROM equipment_aliases WHERE organization_id = :o AND equipment_id = :e",
            {"o": ctx.organization_id, "e": equipment_id},
        ).all()
    }
    alias_pairs = [(a, n) for a, n in _unique_aliases(add_aliases, new_norm) if n not in existing]
    if alias_pairs:
        changed.append("aliases")

    check = ([new_norm] if "name" in changed else []) + [n for _, n in alias_pairs]
    conflicts = _find_name_conflicts(uow, ctx, est, check, self_id=equipment_id)
    if conflicts:
        raise _ambiguous(conflicts)

    if {"name", "type", "active"} & set(changed):
        uow.execute(
            "UPDATE equipment SET name = :n, name_norm = :nn, type = :t, active = :a "
            "WHERE id = :i AND organization_id = :o",
            {"n": new_name, "nn": new_norm, "t": new_type, "a": new_active,
             "i": equipment_id, "o": ctx.organization_id},
        )
    for alias, norm in alias_pairs:
        uow.execute(
            "INSERT INTO equipment_aliases (organization_id, establishment_id, equipment_id, alias, alias_norm) "
            "VALUES (:o, :s, :e, :a, :an)",
            {"o": ctx.organization_id, "s": est, "e": equipment_id, "a": alias, "an": norm},
        )
    if changed:
        _audit(uow, ctx, "update_equipment", establishment_id=est, resource_type="equipment",
               resource_id=equipment_id, details={"fields": changed})
    return {"id": equipment_id, "establishment_id": est, "name": new_name, "type": new_type,
            "active": new_active, "changed": changed}


def list_equipment(
    uow: UnitOfWork, ctx: TenantContext, establishment_id: int, *, include_inactive: bool = False
) -> list:
    check_permission(ctx, "list_equipment", establishment_id)
    return _equipment_with_policies(uow, ctx, establishment_id, include_inactive)


def _equipment_with_policies(uow, ctx, establishment_id: int, include_inactive: bool) -> list:
    eq_rows = uow.execute(
        "SELECT id, name, type, active FROM equipment WHERE organization_id = :o AND establishment_id = :s "
        + ("" if include_inactive else "AND active ")
        + "ORDER BY name_norm, id",
        {"o": ctx.organization_id, "s": establishment_id},
    ).mappings().all()
    alias_rows = uow.execute(
        "SELECT equipment_id, alias FROM equipment_aliases "
        "WHERE organization_id = :o AND establishment_id = :s ORDER BY alias_norm",
        {"o": ctx.organization_id, "s": establishment_id},
    ).mappings().all()
    # Latest confirmed version per equipment (Req 9.8: unconfirmed versions never count).
    policy_rows = uow.execute(
        "SELECT DISTINCT ON (equipment_id) equipment_id, id, version, min_c, max_c, unit, source, "
        "confirmed_by, confirmed_at FROM temperature_policies "
        "WHERE organization_id = :o AND establishment_id = :s AND status = 'confirmed' "
        "ORDER BY equipment_id, version DESC",
        {"o": ctx.organization_id, "s": establishment_id},
    ).mappings().all()
    aliases: dict = {}
    for r in alias_rows:
        aliases.setdefault(r["equipment_id"], []).append(r["alias"])
    policies = {r["equipment_id"]: r for r in policy_rows}
    out = []
    for r in eq_rows:
        p = policies.get(r["id"])
        out.append({
            "id": r["id"], "name": r["name"], "type": r["type"], "active": r["active"],
            "aliases": aliases.get(r["id"], []),
            "active_policy": None if p is None else {
                "version": p["version"], "min_c": _num(p["min_c"]), "max_c": _num(p["max_c"]),
                "unit": p["unit"], "source": p["source"],
                "confirmed_by": p["confirmed_by"], "confirmed_at": p["confirmed_at"],
            },
        })
    return out


def _num(value: Any) -> Any:
    return None if value is None else str(value)


# --------------------------------------------------------------------------- temperature policies


def _set_temperature_policies(uow, ctx, establishment_id: int, entries: Any) -> list:
    """New confirmed policy version per entry, with the user and the time (Req 9.4, 9.12)."""
    if not isinstance(entries, (list, tuple)) or not entries:
        raise _fields_error(("thresholds", "must be a non-empty list"))
    created = []
    for i, entry in enumerate(entries):
        path = f"thresholds[{i}]"
        if not isinstance(entry, Mapping) or "equipment_id" not in entry:
            raise _fields_error((path, "equipment_id required"))
        lo = _limit(entry.get("min_c"), f"{path}.min_c")
        hi = _limit(entry.get("max_c"), f"{path}.max_c")
        if lo is None and hi is None:
            raise ServiceError(
                ErrorCode.INVALID_TEMPERATURE,
                details={"fields": [{"path": path, "problem": "at least one limit required"}]},
            )
        if lo is not None and hi is not None and lo > hi:
            raise ServiceError(
                ErrorCode.INVALID_TEMPERATURE,
                details={"fields": [{"path": path, "problem": "min_c above max_c"}]},
            )
        eq = _equipment_row(uow, ctx, entry["equipment_id"], lock=True)
        if eq["establishment_id"] != establishment_id:
            raise _not_accessible()
        version = _next_version(uow, ctx, "temperature_policies", "equipment_id", eq["id"])
        pid = uow.execute(
            "INSERT INTO temperature_policies (organization_id, establishment_id, equipment_id, "
            "version, min_c, max_c, unit, status, source, entered_by, entered_at, confirmed_by, confirmed_at) "
            "VALUES (:o, :s, :e, :v, :lo, :hi, 'C', 'confirmed', 'user', :u, now(), :u, now()) RETURNING id",
            {"o": ctx.organization_id, "s": establishment_id, "e": eq["id"], "v": version,
             "lo": lo, "hi": hi, "u": ctx.user_id},
        ).scalar()
        created.append({"equipment_id": eq["id"], "policy_id": pid, "version": version})
    return created


def _next_version(uow, ctx, table: str, key_col: str, key: int) -> int:
    # `table` and `key_col` are module constants, never caller input.
    cur = uow.execute(
        f"SELECT COALESCE(MAX(version), 0) FROM {table} WHERE organization_id = :o AND {key_col} = :k",
        {"o": ctx.organization_id, "k": key},
    ).scalar()
    return int(cur or 0) + 1


# --------------------------------------------------------------------------- cleaning zones


def _validate_cleaning_policy(policy: Any, path: str) -> tuple:
    if not isinstance(policy, Mapping):
        raise _fields_error((path, "must be an object"))
    ft = policy.get("frequency_type")
    if ft not in FREQUENCY_TYPES:
        raise _fields_error((f"{path}.frequency_type", "one of " + ", ".join(FREQUENCY_TYPES)))
    params = policy.get("frequency_params")
    if params is not None and not isinstance(params, Mapping):
        raise _fields_error((f"{path}.frequency_params", "must be an object"))
    protocol = _clean_text(policy.get("protocol"), f"{path}.protocol", max_len=10000, required=False)
    return ft, dict(params) if params is not None else None, protocol


def _new_cleaning_policy(uow, ctx, establishment_id: int, zone_id: int, policy: Any, path: str) -> dict:
    ft, params, protocol = _validate_cleaning_policy(policy, path)
    version = _next_version(uow, ctx, "cleaning_policies", "zone_id", zone_id)
    pid = uow.execute(
        "INSERT INTO cleaning_policies (organization_id, establishment_id, zone_id, version, "
        "frequency_type, frequency_params, protocol, entered_by, entered_at) "
        "VALUES (:o, :s, :z, :v, :ft, CAST(:fp AS jsonb), :pr, :u, now()) RETURNING id",
        {"o": ctx.organization_id, "s": establishment_id, "z": zone_id, "v": version, "ft": ft,
         "fp": None if params is None else json.dumps(params, sort_keys=True), "pr": protocol,
         "u": ctx.user_id},
    ).scalar()
    return {"policy_id": pid, "zone_id": zone_id, "version": version, "frequency_type": ft}


def configure_cleaning_zone(
    uow: UnitOfWork, ctx: TenantContext, establishment_id: int, *,
    zone_id: Optional[int] = None, name: Optional[str] = None,
    description: Optional[str] = None, active: Optional[bool] = None,
    policy: Optional[Mapping] = None,
) -> dict:
    """Create a zone (or update one by id) and optionally add a policy version (Req 10.4)."""
    check_permission(ctx, "configure_cleaning_zone", establishment_id)
    _establishment_row(uow, ctx, establishment_id)
    if active is not None and not isinstance(active, bool):
        raise _fields_error(("active", "must be a boolean"))
    if policy is not None:
        _validate_cleaning_policy(policy, "policy")  # fail before any write

    if zone_id is None:
        name = _clean_text(name, "name")
        desc = _clean_text(description, "description", max_len=2000, required=False)
        dup = uow.execute(
            "SELECT id FROM cleaning_zones WHERE organization_id = :o AND establishment_id = :s AND name = :n",
            {"o": ctx.organization_id, "s": establishment_id, "n": name},
        ).first()
        if dup is not None:
            raise ServiceError(
                ErrorCode.CONFIRMATION_REQUIRED, "Une zone porte déjà ce nom.",
                {"reason": "ZONE_ALREADY_EXISTS"},
            )
        zone_id = uow.execute(
            "INSERT INTO cleaning_zones (organization_id, establishment_id, name, description, active) "
            "VALUES (:o, :s, :n, :d, :a) RETURNING id",
            {"o": ctx.organization_id, "s": establishment_id, "n": name, "d": desc,
             "a": True if active is None else active},
        ).scalar()
        zone = {"id": zone_id, "name": name, "description": desc,
                "active": True if active is None else active}
    else:
        row = uow.execute(
            "SELECT id, name, description, active FROM cleaning_zones "
            "WHERE id = :z AND organization_id = :o AND establishment_id = :s FOR UPDATE",
            {"z": zone_id, "o": ctx.organization_id, "s": establishment_id},
        ).mappings().first()
        if row is None:
            raise _not_accessible()
        new_name = row["name"] if name is None else _clean_text(name, "name")
        new_desc = row["description"] if description is None else _clean_text(
            description, "description", max_len=2000, required=False)
        new_active = row["active"] if active is None else active
        if (new_name, new_desc, new_active) != (row["name"], row["description"], row["active"]):
            uow.execute(
                "UPDATE cleaning_zones SET name = :n, description = :d, active = :a "
                "WHERE id = :z AND organization_id = :o",
                {"n": new_name, "d": new_desc, "a": new_active, "z": zone_id, "o": ctx.organization_id},
            )
        zone = {"id": zone_id, "name": new_name, "description": new_desc, "active": new_active}

    if policy is not None:
        zone["policy"] = _new_cleaning_policy(uow, ctx, establishment_id, zone_id, policy, "policy")
    _audit(uow, ctx, "configure_cleaning_zone", establishment_id=establishment_id,
           resource_type="cleaning_zone", resource_id=zone_id)
    return zone


def list_cleaning_zones(
    uow: UnitOfWork, ctx: TenantContext, establishment_id: int, *, include_inactive: bool = False
) -> list:
    check_permission(ctx, "list_cleaning_zones", establishment_id)
    return _zones_with_policies(uow, ctx, establishment_id, include_inactive)


def _zones_with_policies(uow, ctx, establishment_id: int, include_inactive: bool) -> list:
    zones = uow.execute(
        "SELECT id, name, description, active FROM cleaning_zones "
        "WHERE organization_id = :o AND establishment_id = :s " + ("" if include_inactive else "AND active ")
        + "ORDER BY name, id",
        {"o": ctx.organization_id, "s": establishment_id},
    ).mappings().all()
    pols = uow.execute(
        "SELECT DISTINCT ON (zone_id) zone_id, version, frequency_type, frequency_params, protocol, "
        "entered_by, entered_at FROM cleaning_policies "
        "WHERE organization_id = :o AND establishment_id = :s ORDER BY zone_id, version DESC",
        {"o": ctx.organization_id, "s": establishment_id},
    ).mappings().all()
    by_zone = {p["zone_id"]: p for p in pols}
    out = []
    for z in zones:
        p = by_zone.get(z["id"])
        out.append({
            "id": z["id"], "name": z["name"], "description": z["description"], "active": z["active"],
            "active_policy": None if p is None else {
                "version": p["version"], "frequency_type": p["frequency_type"],
                "frequency_params": p["frequency_params"], "protocol": p["protocol"],
                "entered_by": p["entered_by"], "entered_at": p["entered_at"],
            },
        })
    return out


# --------------------------------------------------------------------------- schedule


def _set_schedule(uow, ctx, establishment_id: int, schedule: Any) -> dict:
    if not isinstance(schedule, Mapping):
        raise _fields_error(("schedule", "must be an object"))
    days = schedule.get("working_days")
    if days is not None:
        if not isinstance(days, (list, tuple)) or any(
            isinstance(d, bool) or not isinstance(d, int) or not 1 <= d <= 7 for d in days
        ):
            raise _fields_error(("schedule.working_days", "list of ISO weekdays 1 to 7"))
        days = sorted(set(days))
    tol = schedule.get("tolerance_minutes")
    if tol is not None and (isinstance(tol, bool) or not isinstance(tol, int) or tol < 0):
        raise _fields_error(("schedule.tolerance_minutes", "integer >= 0"))
    for key in ("opening_hours", "exceptions", "temperature_slots"):
        v = schedule.get(key)
        if v is not None and not isinstance(v, (list, dict)):
            raise _fields_error((f"schedule.{key}", "must be a list or an object"))
    # Serialize concurrent versions of the same establishment.
    uow.execute(
        "SELECT id FROM establishments WHERE id = :s AND organization_id = :o FOR UPDATE",
        {"s": establishment_id, "o": ctx.organization_id},
    )
    version = int(uow.execute(
        "SELECT COALESCE(MAX(version), 0) FROM control_schedules "
        "WHERE organization_id = :o AND establishment_id = :s",
        {"o": ctx.organization_id, "s": establishment_id},
    ).scalar() or 0) + 1

    def js(key):
        v = schedule.get(key)
        return None if v is None else json.dumps(v, sort_keys=True, ensure_ascii=False)

    sid = uow.execute(
        "INSERT INTO control_schedules (organization_id, establishment_id, version, working_days, "
        "opening_hours, exceptions, temperature_slots, tolerance_minutes, entered_by, entered_at) "
        "VALUES (:o, :s, :v, CAST(:wd AS smallint[]), CAST(:oh AS jsonb), CAST(:ex AS jsonb), "
        "CAST(:ts AS jsonb), :tol, :u, now()) RETURNING id",
        {"o": ctx.organization_id, "s": establishment_id, "v": version, "wd": days,
         "oh": js("opening_hours"), "ex": js("exceptions"), "ts": js("temperature_slots"),
         "tol": tol, "u": ctx.user_id},
    ).scalar()
    return {"schedule_id": sid, "version": version}


# --------------------------------------------------------------------------- operators


def _set_operators(uow, ctx, establishment_id: int, entries: Any) -> list:
    """Attach existing users of the tenant by username (e-mail) or e-mail (Req 10.1, 6.7).

    Never creates an account or a password. Client_Admin only (checked by the caller).
    """
    if not isinstance(entries, (list, tuple)) or not entries:
        raise _fields_error(("operators", "must be a non-empty list"))
    done = []
    for i, entry in enumerate(entries):
        path = f"operators[{i}]"
        if not isinstance(entry, Mapping):
            raise _fields_error((path, "must be an object"))
        ident = entry.get("username") or entry.get("email")
        ident = _clean_text(ident, f"{path}.username")
        role = entry.get("role", Role.OPERATOR.value)
        if role not in _ROLE_VALUES:
            raise _fields_error((f"{path}.role", "one of " + ", ".join(sorted(_ROLE_VALUES))))
        can_export = entry.get("can_export", False)
        if not isinstance(can_export, bool):
            raise _fields_error((f"{path}.can_export", "must be a boolean"))
        user = uow.execute(
            "SELECT id FROM users WHERE organization_id = :o AND lower(email) = lower(:i) "
            "AND COALESCE(is_active, true)",
            {"o": ctx.organization_id, "i": ident},
        ).mappings().first()
        if user is None:
            raise _not_accessible()
        uid = user["id"]
        existing = uow.execute(
            "SELECT id FROM memberships WHERE organization_id = :o AND user_id = :u "
            "AND establishment_id = :s",
            {"o": ctx.organization_id, "u": uid, "s": establishment_id},
        ).mappings().first()
        params = {"o": ctx.organization_id, "u": uid, "s": establishment_id, "r": role,
                  "x": can_export, "by": ctx.user_id}
        if existing is None:
            uow.execute(
                "INSERT INTO memberships (organization_id, user_id, establishment_id, role, can_export, "
                "active, created_by) VALUES (:o, :u, :s, :r, :x, true, :by)", params)
        else:
            uow.execute(
                "UPDATE memberships SET role = :r, can_export = :x, active = true "
                "WHERE id = :m AND organization_id = :o", {**params, "m": existing["id"]})
        done.append({"user_id": uid, "role": role, "can_export": can_export})
    return done


# --------------------------------------------------------------------------- legacy ranges


def _legacy_row(uow, ctx):
    return uow.execute(
        "SELECT refrigerated_min, refrigerated_max, frozen_min, frozen_max, ambient_min, ambient_max, "
        "refrigerated_unconfirmed, frozen_unconfirmed, ambient_unconfirmed "
        "FROM user_temperature_ranges WHERE user_id = :u AND organization_id = :o",
        {"u": ctx.user_id, "o": ctx.organization_id},
    ).mappings().first()


def _pending_legacy(row: Optional[Mapping]) -> list:
    if row is None:
        return []
    return [
        {"category": c, "min_c": _num(row[f"{c}_min"]), "max_c": _num(row[f"{c}_max"])}
        for c in LEGACY_CATEGORIES
        if row[f"{c}_unconfirmed"] and (row[f"{c}_min"] is not None or row[f"{c}_max"] is not None)
    ]


def confirm_legacy_ranges(
    uow: UnitOfWork, ctx: TenantContext, establishment_id: int,
    categories: Iterable[str], confirmed: bool = False,
) -> dict:
    """Confirm the caller's own legacy ranges (Req 9.9). Manager and Client_Admin.

    Without `confirmed=True` nothing changes and CONFIRMATION_REQUIRED lists the values.
    With it, each category is flagged confirmed (user and time stored), and equipment of
    the establishment whose `type` equals the category and that has no confirmed policy
    gets a `legacy_confirmed` policy version.
    """
    check_permission(ctx, "configure_establishment", establishment_id)
    cats = list(dict.fromkeys(categories or ()))
    bad = [c for c in cats if c not in LEGACY_CATEGORIES]
    if not cats or bad:
        raise _fields_error(("confirm_legacy_ranges", "values among " + ", ".join(LEGACY_CATEGORIES)))
    row = _legacy_row(uow, ctx)
    if row is None:
        raise ServiceError(ErrorCode.MISSING_CONFIGURATION, details={"reason": "NO_LEGACY_RANGES"})
    pending = {p["category"]: p for p in _pending_legacy(row)}
    todo = [c for c in cats if c in pending]
    if not todo:
        return {"confirmed_categories": [], "policies_created": []}
    if confirmed is not True:
        raise ServiceError(
            ErrorCode.CONFIRMATION_REQUIRED,
            "Confirmez-vous ces seuils ? Rappelez l'appel avec confirmed=true.",
            {"reason": "LEGACY_RANGES_CONFIRMATION", "values": [pending[c] for c in todo]},
        )
    created = []
    for c in todo:
        # `c` comes from LEGACY_CATEGORIES, so the column name is safe to format.
        uow.execute(
            f"UPDATE user_temperature_ranges SET {c}_unconfirmed = false, confirmed_by = :u, "
            "confirmed_at = now() WHERE user_id = :u AND organization_id = :o",
            {"u": ctx.user_id, "o": ctx.organization_id},
        )
        lo, hi = pending[c]["min_c"], pending[c]["max_c"]
        eq_rows = uow.execute(
            "SELECT e.id FROM equipment e WHERE e.organization_id = :o AND e.establishment_id = :s "
            "AND e.active AND e.type = :t AND NOT EXISTS (SELECT 1 FROM temperature_policies p "
            "WHERE p.organization_id = e.organization_id AND p.equipment_id = e.id "
            "AND p.status = 'confirmed') ORDER BY e.id FOR UPDATE",
            {"o": ctx.organization_id, "s": establishment_id, "t": c},
        ).mappings().all()
        for eq in eq_rows:
            pid = uow.execute(
                "INSERT INTO temperature_policies (organization_id, establishment_id, equipment_id, "
                "version, min_c, max_c, unit, status, source, entered_by, entered_at, confirmed_by, "
                "confirmed_at) VALUES (:o, :s, :e, :v, :lo, :hi, 'C', 'confirmed', 'legacy_confirmed', "
                ":u, now(), :u, now()) RETURNING id",
                {"o": ctx.organization_id, "s": establishment_id, "e": eq["id"],
                 "v": _next_version(uow, ctx, "temperature_policies", "equipment_id", eq["id"]),
                 "lo": lo, "hi": hi, "u": ctx.user_id},
            ).scalar()
            created.append({"equipment_id": eq["id"], "policy_id": pid, "category": c})
    _audit(uow, ctx, "confirm_legacy_ranges", establishment_id=establishment_id,
           resource_type="user_temperature_ranges", resource_id=ctx.user_id,
           details={"categories": todo})
    return {"confirmed_categories": todo, "policies_created": created}


# --------------------------------------------------------------------------- establishment config


def configure_establishment(
    uow: UnitOfWork, ctx: TenantContext, establishment_id: int, *,
    thresholds: Any = None, schedule: Any = None, cleaning_policies: Any = None,
    operators: Any = None, confirm_legacy_ranges_categories: Any = None,
    confirmed: bool = False,
) -> dict:
    """Apply every present section in this transaction and return the stored configuration.

    Manager and Client_Admin, except `operators` (Client_Admin only). Operators are refused
    for every section (Req 10.2, 10.6, 6.7, 6.9).
    """
    sections = [
        name for name, value in (
            ("thresholds", thresholds), ("schedule", schedule),
            ("cleaning_policies", cleaning_policies), ("operators", operators),
            ("confirm_legacy_ranges", confirm_legacy_ranges_categories),
        ) if value is not None
    ]
    check_permission(ctx, "configure_establishment", establishment_id, sections=sections)
    _establishment_row(uow, ctx, establishment_id)
    if not sections:
        raise ServiceError(
            ErrorCode.CONFIRMATION_REQUIRED, "Aucune section à configurer.",
            {"reason": "NO_SECTION", "missing": ["section"]},
        )

    applied: dict = {}
    if thresholds is not None:
        applied["thresholds"] = _set_temperature_policies(uow, ctx, establishment_id, thresholds)
    if schedule is not None:
        applied["schedule"] = _set_schedule(uow, ctx, establishment_id, schedule)
    if cleaning_policies is not None:
        if not isinstance(cleaning_policies, (list, tuple)) or not cleaning_policies:
            raise _fields_error(("cleaning_policies", "must be a non-empty list"))
        out = []
        for i, entry in enumerate(cleaning_policies):
            path = f"cleaning_policies[{i}]"
            if not isinstance(entry, Mapping) or "zone_id" not in entry:
                raise _fields_error((path, "zone_id required"))
            zone = uow.execute(
                "SELECT id FROM cleaning_zones WHERE id = :z AND organization_id = :o "
                "AND establishment_id = :s FOR UPDATE",
                {"z": entry["zone_id"], "o": ctx.organization_id, "s": establishment_id},
            ).first()
            if zone is None:
                raise _not_accessible()
            out.append(_new_cleaning_policy(uow, ctx, establishment_id, entry["zone_id"], entry, path))
        applied["cleaning_policies"] = out
    if operators is not None:
        applied["operators"] = _set_operators(uow, ctx, establishment_id, operators)
    if confirm_legacy_ranges_categories is not None:
        applied["confirm_legacy_ranges"] = confirm_legacy_ranges(
            uow, ctx, establishment_id, confirm_legacy_ranges_categories, confirmed)

    _audit(uow, ctx, "configure_establishment", establishment_id=establishment_id,
           resource_type="establishment", resource_id=establishment_id,
           details={"sections": sections})
    return {"applied": applied, "config": get_config(uow, ctx, establishment_id, _checked=True)}


def get_config(
    uow: UnitOfWork, ctx: TenantContext, establishment_id: int, *, _checked: bool = False
) -> dict:
    """Stored configuration of an establishment (Req 10.3).

    Memberships are returned to Manager and above only. `legacy_ranges_pending_confirmation`
    lists the caller's own unconfirmed legacy categories.
    """
    role = (ctx.role_for(establishment_id) if _checked
            else check_permission(ctx, "get_establishment_config", establishment_id))
    est = _establishment_row(uow, ctx, establishment_id)
    sched = uow.execute(
        "SELECT id, version, working_days, opening_hours, exceptions, temperature_slots, "
        "tolerance_minutes, entered_by, entered_at FROM control_schedules "
        "WHERE organization_id = :o AND establishment_id = :s ORDER BY version DESC LIMIT 1",
        {"o": ctx.organization_id, "s": establishment_id},
    ).mappings().first()
    config: dict = {
        "establishment": {"id": est["id"], "name": est["name"], "timezone": est["timezone"]},
        "equipment": _equipment_with_policies(uow, ctx, establishment_id, include_inactive=False),
        "cleaning_zones": _zones_with_policies(uow, ctx, establishment_id, include_inactive=False),
        "schedule": None if sched is None else dict(sched),
        "legacy_ranges_pending_confirmation": _pending_legacy(_legacy_row(uow, ctx)),
    }
    if role is not None and role.rank >= Role.MANAGER.rank:
        rows = uow.execute(
            "SELECT user_id, establishment_id, role, can_export, active FROM memberships "
            "WHERE organization_id = :o AND (establishment_id = :s OR establishment_id IS NULL) "
            "ORDER BY user_id",
            {"o": ctx.organization_id, "s": establishment_id},
        ).mappings().all()
        config["memberships"] = [dict(r) for r in rows]
    return config
