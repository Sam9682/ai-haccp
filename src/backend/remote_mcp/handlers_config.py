"""Configuration tool handlers (Req 6.5, 6.6, 6.7, 6.9, 8.1, 9.4, 10.1 to 10.6).

Contract (see `dispatch.py`): `handler(uow, ctx, args, establishment_id) -> dict`.

Each handler renames the tool arguments to what `services.configuration` expects and
shapes the result like the registry output schema. Business rules, role checks, audit
events and versioning stay in the service. Handlers never commit.
"""
from __future__ import annotations

from typing import Any, Optional

from services import configuration as svc
from services.errors import ErrorCode, ServiceError


# --------------------------------------------------------------------------- profile tools


def _names(uow, ctx, ids) -> dict:
    ids = sorted(int(i) for i in ids)
    if not ids:
        return {}
    rows = uow.execute(
        "SELECT id, name FROM establishments WHERE organization_id = :o AND id = ANY(:ids) ORDER BY id",
        {"o": ctx.organization_id, "ids": ids},
    ).mappings().all()
    return {r["id"]: r["name"] for r in rows}


def get_user_context(uow, ctx, args: dict, establishment_id: Optional[int]) -> dict:
    ids = sorted(ctx.establishment_ids())
    names = _names(uow, ctx, ids)
    return {
        "user_id": ctx.user_id,
        "organization_id": ctx.organization_id,
        "establishments": [
            {
                "id": i,
                "name": names.get(i),
                "role": ctx.role_for(i).value,
                "can_export": ctx.can_export_for(i),
            }
            for i in ids
            if ctx.role_for(i) is not None
        ],
        "scopes": sorted(ctx.scopes),
    }


def list_establishments(uow, ctx, args: dict, establishment_id: Optional[int]) -> dict:
    ids = sorted(ctx.establishment_ids())
    names = _names(uow, ctx, ids)
    return {"establishments": [{"id": i, "name": names[i]} for i in ids if i in names]}


def create_establishment(uow, ctx, args: dict, establishment_id: Optional[int]) -> dict:
    # `address` is accepted by the schema but the establishments table has no such column.
    created = svc.create_establishment(
        uow, ctx, args["name"], args.get("timezone") or "Europe/Paris"
    )
    return {
        "establishment_id": created["id"],
        "name": created["name"],
        "timezone": created["timezone"],
    }


# --------------------------------------------------------------------------- name lookups


def _resolve_equipment_id(uow, ctx, establishment_id: int, entry: dict, path: str) -> int:
    if entry.get("equipment_id") is not None:
        return entry["equipment_id"]
    name = entry.get("equipment_name")
    if not isinstance(name, str) or not name.strip():
        raise ServiceError(
            ErrorCode.CONFIRMATION_REQUIRED,
            "Précisez l'équipement (equipment_id ou equipment_name).",
            {"reason": "INVALID_INPUT", "fields": [{"path": path, "problem": "equipment required"}]},
        )
    norm = svc.normalize_name(name)
    rows = uow.execute(
        "SELECT id, name FROM equipment WHERE organization_id = :o AND establishment_id = :s "
        "AND active AND name_norm = :n "
        "UNION "
        "SELECT e.id, e.name FROM equipment_aliases a JOIN equipment e "
        "ON e.organization_id = a.organization_id AND e.id = a.equipment_id "
        "WHERE a.organization_id = :o AND a.establishment_id = :s AND e.active AND a.alias_norm = :n",
        {"o": ctx.organization_id, "s": establishment_id, "n": norm},
    ).mappings().all()
    if not rows:
        raise ServiceError(
            ErrorCode.CONFIRMATION_REQUIRED,
            "Équipement inconnu. Précisez equipment_id.",
            {"reason": "UNKNOWN_EQUIPMENT", "fields": [{"path": f"{path}.equipment_name", "problem": "unknown"}]},
        )
    if len(rows) > 1:
        raise ServiceError(
            ErrorCode.AMBIGUOUS_EQUIPMENT,
            "Plusieurs équipements correspondent. Précisez equipment_id.",
            {"reason": "AMBIGUOUS_NAME", "candidates": [{"id": r["id"], "name": r["name"]} for r in rows]},
        )
    return rows[0]["id"]


def _resolve_zone_id(uow, ctx, establishment_id: int, entry: dict, path: str) -> Any:
    if entry.get("zone_id") is not None:
        return entry["zone_id"]
    name = entry.get("zone_name")
    if not isinstance(name, str) or not name.strip():
        raise ServiceError(
            ErrorCode.CONFIRMATION_REQUIRED,
            "Précisez la zone (zone_id ou zone_name).",
            {"reason": "INVALID_INPUT", "fields": [{"path": path, "problem": "zone required"}]},
        )
    rows = uow.execute(
        "SELECT id FROM cleaning_zones WHERE organization_id = :o AND establishment_id = :s AND name = :n",
        {"o": ctx.organization_id, "s": establishment_id, "n": " ".join(name.split())},
    ).mappings().all()
    if len(rows) != 1:
        raise ServiceError(
            ErrorCode.CONFIRMATION_REQUIRED,
            "Zone inconnue. Précisez zone_id.",
            {"reason": "UNKNOWN_ZONE", "fields": [{"path": f"{path}.zone_name", "problem": "unknown"}]},
        )
    return rows[0]["id"]


# --------------------------------------------------------------------------- argument mapping


def _policy_for_service(policy: dict) -> dict:
    """Registry cleaning policy (flat parameters) to the service shape."""
    params = {k: v for k, v in policy.items() if k not in ("frequency_type", "protocol")}
    out = {"frequency_type": policy.get("frequency_type"), "frequency_params": params or None}
    if "protocol" in policy:
        out["protocol"] = policy["protocol"]
    return out


def _schedule_for_service(schedule: dict) -> dict:
    out = {k: v for k, v in schedule.items() if k not in ("opening_time", "closing_time")}
    if "opening_time" in schedule or "closing_time" in schedule:
        out["opening_hours"] = [
            {"open": schedule.get("opening_time"), "close": schedule.get("closing_time")}
        ]
    if "exceptions" in schedule:
        out["exceptions"] = [_exception_for_service(e) for e in schedule["exceptions"] or []]
    return out


def _exception_for_service(exc: dict) -> dict:
    """Registry form {date, open, note} -> service form {date, closed, note}.

    ``open: true`` opens a normally closed day, ``open: false`` closes it.
    """
    out = {k: v for k, v in exc.items() if k != "open"}
    out["closed"] = not bool(exc.get("open", False))
    return out


def _thresholds_for_service(uow, ctx, establishment_id: int, entries: list) -> list:
    out = []
    for i, e in enumerate(entries):
        out.append({
            "equipment_id": _resolve_equipment_id(uow, ctx, establishment_id, e, f"thresholds[{i}]"),
            "min_c": e.get("min"),
            "max_c": e.get("max"),
        })
    return out


# --------------------------------------------------------------------------- configuration tools


def get_establishment_config(uow, ctx, args: dict, establishment_id: int) -> dict:
    return svc.get_config(uow, ctx, establishment_id)


def configure_establishment(uow, ctx, args: dict, establishment_id: int) -> dict:
    thresholds = args.get("thresholds")
    if thresholds is not None:
        thresholds = _thresholds_for_service(uow, ctx, establishment_id, thresholds)

    schedule = args.get("schedule")
    if schedule is not None:
        schedule = _schedule_for_service(schedule)

    policies = args.get("cleaning_policies")
    if policies is not None:
        mapped = []
        for i, e in enumerate(policies):
            zone_id = _resolve_zone_id(uow, ctx, establishment_id, e, f"cleaning_policies[{i}]")
            mapped.append({"zone_id": zone_id, **_policy_for_service(e["policy"])})
        policies = mapped

    operators = args.get("operators")
    if operators is not None:
        operators = [
            {"username": o["username_or_email"], "role": o["role"], "can_export": o.get("can_export", False)}
            for o in operators
        ]

    result = svc.configure_establishment(
        uow, ctx, establishment_id,
        thresholds=thresholds,
        schedule=schedule,
        cleaning_policies=policies,
        operators=operators,
        confirm_legacy_ranges_categories=args.get("confirm_legacy_ranges"),
        confirmed=args.get("confirmed", False),
    )
    applied = result["applied"]
    return {
        "establishment_id": establishment_id,
        "policy_version_ids": [t["policy_id"] for t in applied.get("thresholds", [])]
        + [p["policy_id"] for p in applied.get("confirm_legacy_ranges", {}).get("policies_created", [])],
        "schedule_id": applied.get("schedule", {}).get("schedule_id"),
        "cleaning_policy_ids": [p["policy_id"] for p in applied.get("cleaning_policies", [])],
        "applied": applied,
        "configuration": result["config"],
    }


# --------------------------------------------------------------------------- equipment


def list_equipment(uow, ctx, args: dict, establishment_id: int) -> dict:
    return {"equipment": svc.list_equipment(uow, ctx, establishment_id)}


def register_equipment(uow, ctx, args: dict, establishment_id: int) -> dict:
    r = svc.register_equipment(
        uow, ctx, establishment_id, args["name"],
        type=args.get("equipment_type"), aliases=args.get("aliases"),
    )
    return {
        "equipment_id": r["id"], "name": r["name"], "type": r["type"],
        "aliases": r["aliases"], "active": r["active"],
    }


def update_equipment(uow, ctx, args: dict, establishment_id: Optional[int]) -> dict:
    r = svc.update_equipment(
        uow, ctx, args["equipment_id"],
        name=args.get("name"), active=args.get("active"), add_aliases=args.get("add_aliases"),
    )
    return {
        "equipment_id": r["id"], "name": r["name"], "type": r["type"],
        "active": r["active"], "changed": r["changed"],
    }


# --------------------------------------------------------------------------- cleaning zones


def list_cleaning_zones(uow, ctx, args: dict, establishment_id: int) -> dict:
    return {"cleaning_zones": svc.list_cleaning_zones(uow, ctx, establishment_id)}


def configure_cleaning_zone(uow, ctx, args: dict, establishment_id: int) -> dict:
    policy = args.get("policy")
    zone = svc.configure_cleaning_zone(
        uow, ctx, establishment_id,
        zone_id=args.get("zone_id"), name=args.get("name"),
        policy=None if policy is None else _policy_for_service(policy),
    )
    return {
        "zone_id": zone["id"],
        "name": zone["name"],
        "active": zone["active"],
        "policy_version_id": zone.get("policy", {}).get("policy_id"),
    }
