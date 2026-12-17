"""Incidents and corrective actions (Req 14.2, 14.4, 14.6, 15.1 to 15.6).

- `create_incident` runs in the caller's record transaction (Req 14.2). It is the only
  place an incident is opened. A later compliant record never touches an open incident
  (Req 14.6): nothing in this module reacts to records, only `close_incident` closes.
- `list_incidents` filters by establishment, status and period (Req 14.4).
- `record_corrective_action` stores the action and sets `has_corrective_action`
  (Req 15.1, 15.2). `product_disposition` is free text, the server imposes no sanitary rule.
- `close_incident` (Manager, Client_Admin) needs an action, a non-empty disposition and a
  verification record of the same establishment recorded at or after the incident.
  Otherwise the incident stays open and the call raises CONFIRMATION_REQUIRED with
  `details.missing` (Req 15.3 to 15.6).

Every function works inside the caller's `UnitOfWork` and never commits. The caller
(tool layer) commits and writes failure audit events.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Iterable, Mapping, Optional, Sequence

from .audit import write_event
from .context import check_permission
from .errors import ErrorCode, ServiceError
from .uow import UnitOfWork

__all__ = [
    "INCIDENT_STATUSES",
    "MISSING_ACTION",
    "MISSING_DISPOSITION",
    "MISSING_VERIFICATION",
    "close_incident",
    "closure_missing",
    "create_incident",
    "list_incidents",
    "record_corrective_action",
]

INCIDENT_STATUSES = frozenset({"open", "closed"})
SOURCE_TYPES = frozenset({"temperature", "cleaning"})
# Fixed table names, never built from input.
_RECORD_TABLES = {"temperature": "temperature_logs", "cleaning": "cleaning_records"}

MISSING_ACTION = "corrective_action"
MISSING_DISPOSITION = "product_disposition"
MISSING_VERIFICATION = "verification_record"

_INCIDENT_COLUMNS = (
    "id, establishment_id, source_record_type, source_record_id, title, description, severity, "
    "category, status, deviation, has_corrective_action, closed_by, closed_at, "
    "closure_treatment, created_at"
)


def _not_accessible() -> ServiceError:
    # Same answer for "absent" and "other tenant" (Req 2.8).
    return ServiceError(
        ErrorCode.ACCESS_DENIED, details={"reason": "RESOURCE_NOT_ACCESSIBLE"}
    )


def _text(value: Optional[str]) -> str:
    return (value or "").strip()


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, (datetime, date)) else value


def _incident_dict(row: Mapping[str, Any]) -> dict:
    d = {k: _iso(v) for k, v in dict(row).items()}
    d["has_corrective_action"] = bool(d.get("has_corrective_action"))
    return d


# --------------------------------------------------------------------------- pure rules


def closure_missing(
    actions: Iterable[Mapping[str, Any]], verification_valid: bool
) -> list:
    """Return the missing prerequisites for closing, in a stable order. Empty means closable."""
    actions = list(actions)
    missing = []
    if not actions:
        missing.append(MISSING_ACTION)
    if not any(_text(a.get("product_disposition")) for a in actions):
        missing.append(MISSING_DISPOSITION)
    if not verification_valid:
        missing.append(MISSING_VERIFICATION)
    return missing


# --------------------------------------------------------------------------- creation


def create_incident(
    uow: UnitOfWork,
    *,
    establishment_id: int,
    source_record_type: str,
    source_record_id: int,
    title: str,
    description: Optional[str] = None,
    severity: Optional[str] = None,
    category: Optional[str] = None,
    deviation: Optional[Any] = None,
) -> int:
    """Insert an open incident linked to its source record. Returns the incident id.

    Call it in the same transaction as the record insert (Req 14.2). Permission was
    already checked by the record tool.
    """
    if source_record_type not in SOURCE_TYPES:
        raise ValueError(f"unsupported source_record_type: {source_record_type}")
    ctx = uow.ctx
    row = uow.execute(
        "INSERT INTO incidents (organization_id, establishment_id, source_record_type, "
        "source_record_id, title, description, severity, category, status, deviation, "
        "reported_by, has_corrective_action, is_governed) "
        "VALUES (:o, :e, :t, :r, :title, :descr, :sev, :cat, 'open', :dev, :u, false, true) "
        "RETURNING id",
        {
            "o": ctx.organization_id, "e": establishment_id, "t": source_record_type,
            "r": source_record_id, "title": title, "descr": description, "sev": severity,
            "cat": category, "dev": deviation, "u": ctx.user_id,
        },
    ).one()
    return row[0]


# --------------------------------------------------------------------------- reading


def list_incidents(
    uow: UnitOfWork,
    establishment_id: int,
    *,
    status: Optional[str] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
) -> list:
    """Incidents of one establishment, newest first. `start_date`/`end_date` are inclusive."""
    ctx = uow.ctx
    check_permission(ctx, "list_incidents", establishment_id)
    if status is not None and status not in INCIDENT_STATUSES:
        raise ServiceError(
            ErrorCode.MISSING_CONFIGURATION,
            "Statut invalide. Valeurs possibles : open, closed.",
            {"fields": [{"path": "status", "problem": "INVALID_VALUE"}]},
        )
    if start_date and end_date and start_date > end_date:
        raise ServiceError(
            ErrorCode.MISSING_CONFIGURATION,
            "La date de début doit précéder la date de fin.",
            {"fields": [{"path": "start_date", "problem": "AFTER_END_DATE"}]},
        )
    sql = [f"SELECT {_INCIDENT_COLUMNS} FROM incidents WHERE organization_id = :o "
           "AND establishment_id = :e"]
    params: dict = {"o": ctx.organization_id, "e": establishment_id}
    if status:
        sql.append("AND status = :s")
        params["s"] = status
    if start_date:
        sql.append("AND created_at >= :d0")
        params["d0"] = start_date
    if end_date:
        sql.append("AND created_at < CAST(:d1 AS date) + 1")
        params["d1"] = end_date
    sql.append("ORDER BY created_at DESC, id DESC")
    rows = uow.execute(" ".join(sql), params).mappings().all()
    return [_incident_dict(r) for r in rows]


def _load_incident(uow: UnitOfWork, incident_id: int, *, lock: bool = False) -> dict:
    row = uow.execute(
        f"SELECT {_INCIDENT_COLUMNS} FROM incidents WHERE id = :i AND organization_id = :o"
        + (" FOR UPDATE" if lock else ""),
        {"i": incident_id, "o": uow.ctx.organization_id},
    ).mappings().first()
    if row is None or row["establishment_id"] is None:
        raise _not_accessible()
    return dict(row)


# --------------------------------------------------------------------------- corrective action


def _verification_exists(
    uow: UnitOfWork, incident: Mapping[str, Any], record_type: str, record_id: int
) -> bool:
    """A governed record of the incident's establishment, recorded at or after the incident."""
    table = _RECORD_TABLES.get(record_type)
    if table is None:
        return False
    row = uow.execute(
        f"SELECT 1 FROM {table} r WHERE r.id = :r AND r.organization_id = :o "
        "AND r.establishment_id = :e AND r.is_governed IS TRUE "
        "AND r.recorded_at >= (SELECT i.created_at FROM incidents i "
        "WHERE i.id = :i AND i.organization_id = :o)",
        {"r": record_id, "o": uow.ctx.organization_id, "e": incident["establishment_id"],
         "i": incident["id"]},
    ).first()
    return row is not None


def record_corrective_action(
    uow: UnitOfWork,
    incident_id: int,
    description: str,
    product_disposition: str,
    performed_at: Optional[datetime] = None,
    *,
    verification_record_id: Optional[int] = None,
    verification_record_type: Optional[str] = None,
) -> dict:
    """Store a corrective action and mark the incident as having one (Req 15.1, 15.2).

    `product_disposition` is free text. The verification record type defaults to the
    incident's source record type when only an id is given.
    """
    ctx = uow.ctx
    incident = _load_incident(uow, incident_id, lock=True)
    check_permission(ctx, "record_corrective_action", incident["establishment_id"])

    description = _text(description)
    problems = []
    if not description:
        problems.append({"path": "description", "problem": "REQUIRED"})
    if verification_record_type is not None and verification_record_type not in SOURCE_TYPES:
        problems.append({"path": "verification_record_type", "problem": "INVALID_VALUE"})
    if verification_record_type and verification_record_id is None:
        problems.append({"path": "verification_record_id", "problem": "REQUIRED"})
    if problems:
        raise ServiceError(ErrorCode.MISSING_CONFIGURATION, details={"fields": problems})

    v_id = verification_record_id
    v_type = None
    if v_id is not None:
        v_type = verification_record_type or incident["source_record_type"]
        if v_type not in SOURCE_TYPES:
            raise ServiceError(
                ErrorCode.MISSING_CONFIGURATION,
                details={"fields": [{"path": "verification_record_type", "problem": "REQUIRED"}]},
            )
    if performed_at is not None and performed_at.tzinfo is None:
        performed_at = performed_at.replace(tzinfo=timezone.utc)

    action_id = uow.execute(
        "INSERT INTO corrective_actions (organization_id, establishment_id, incident_id, "
        "description, product_disposition, verification_record_type, verification_record_id, "
        "performed_at, declared_by) VALUES (:o, :e, :i, :d, :p, :vt, :vi, :pa, :u) RETURNING id",
        {"o": ctx.organization_id, "e": incident["establishment_id"], "i": incident_id,
         "d": description, "p": _text(product_disposition) or None, "vt": v_type, "vi": v_id,
         "pa": performed_at, "u": ctx.user_id},
    ).one()[0]
    uow.execute(
        "UPDATE incidents SET has_corrective_action = true WHERE id = :i AND organization_id = :o",
        {"i": incident_id, "o": ctx.organization_id},
    )
    write_event(
        uow, ctx, "record_corrective_action", result="success",
        resource_type="incident", resource_id=incident_id,
        establishment_id=incident["establishment_id"],
        details={"has_product_disposition": bool(_text(product_disposition))},
    )
    return {
        "corrective_action_id": action_id,
        "incident_id": incident_id,
        "has_corrective_action": True,
        "status": incident["status"],
    }


# --------------------------------------------------------------------------- closure


def close_incident(
    uow: UnitOfWork,
    incident_id: int,
    closure_treatment: Optional[str] = None,
    *,
    verification_record_id: Optional[int] = None,
    verification_record_type: Optional[str] = None,
) -> dict:
    """Close an incident (Manager, Client_Admin). Nothing else ever closes one (Req 15.6).

    A verification given here takes precedence over the ones stored on corrective actions.
    On missing prerequisites the incident is left untouched and CONFIRMATION_REQUIRED
    carries `details.missing` (Req 15.4, 15.5).
    """
    ctx = uow.ctx
    incident = _load_incident(uow, incident_id, lock=True)
    check_permission(ctx, "close_incident", incident["establishment_id"])

    if incident["status"] == "closed":
        return {**_incident_dict(incident), "already_closed": True}

    actions = uow.execute(
        "SELECT id, product_disposition, verification_record_type, verification_record_id "
        "FROM corrective_actions WHERE incident_id = :i AND organization_id = :o "
        "ORDER BY id DESC",
        {"i": incident_id, "o": ctx.organization_id},
    ).mappings().all()

    candidates: list = []  # (type, id), most specific first
    if verification_record_id is not None:
        candidates.append(
            (verification_record_type or incident["source_record_type"], verification_record_id)
        )
    else:
        candidates.extend(
            (a["verification_record_type"], a["verification_record_id"])
            for a in actions if a["verification_record_id"] is not None
        )
    valid = any(
        t is not None and _verification_exists(uow, incident, t, rid) for t, rid in candidates
    )

    missing = closure_missing(actions, valid)
    if missing:
        raise ServiceError(
            ErrorCode.CONFIRMATION_REQUIRED,
            "Clôture impossible : des éléments sont manquants.",
            {"reason": "CLOSURE_PREREQUISITES_MISSING", "missing": missing},
        )

    treatment = _text(closure_treatment)
    if not treatment:
        # Default to the recorded dispositions so the closure always states a treatment.
        treatment = "; ".join(
            dict.fromkeys(_text(a["product_disposition"]) for a in actions
                          if _text(a["product_disposition"]))
        )
    row = uow.execute(
        "UPDATE incidents SET status = 'closed', closed_by = :u, closed_at = now(), "
        "resolved_at = now(), closure_treatment = :t "
        f"WHERE id = :i AND organization_id = :o AND status <> 'closed' RETURNING {_INCIDENT_COLUMNS}",
        {"u": ctx.user_id, "t": treatment, "i": incident_id, "o": ctx.organization_id},
    ).mappings().first()
    if row is None:  # closed concurrently
        return {**_incident_dict(_load_incident(uow, incident_id)), "already_closed": True}
    write_event(
        uow, ctx, "close_incident", result="success", resource_type="incident",
        resource_id=incident_id, establishment_id=incident["establishment_id"],
    )
    return _incident_dict(row)
