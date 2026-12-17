"""Handlers for the incident, status, correction, export and audit tools (task 7.7).

Req 8.1, 14.4, 15.1, 15.3, 16.6, 16.8, 17.1, 18.2, 19.2.

Contract (see dispatch.py): `handler(uow, ctx, args, establishment_id) -> dict`.
The services check roles themselves, so a handler only maps arguments and shapes output.
Cursors are opaque base64 strings. Pages hold at most `MAX_PAGE_SIZE` (200) items.
"""
from __future__ import annotations

import base64
import binascii
import json
from datetime import date, datetime
from typing import Any, Optional

from services import audit as _audit  # noqa: F401  (documents the audit_events source)
from services import corrections as _corrections
from services import exports as _exports
from services import incidents as _incidents
from services import status as _status
from services.context import check_permission
from services.errors import ErrorCode, ServiceError

MAX_PAGE_SIZE = 200
DEFAULT_PAGE_SIZE = 200


# --------------------------------------------------------------------------- helpers
def _invalid(path: str, problem: str = "INVALID_VALUE") -> ServiceError:
    return ServiceError(
        ErrorCode.MISSING_CONFIGURATION,
        details={"fields": [{"path": path, "problem": problem}]},
    )


def _parse_date(value: Any, path: str) -> Optional[date]:
    if value is None:
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise _invalid(path) from None


def _parse_datetime(value: Any, path: str) -> datetime:
    try:
        text = str(value).strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        return datetime.fromisoformat(text)
    except ValueError:
        raise _invalid(path) from None


def page_size(args: dict) -> int:
    """Requested page size clamped to 1..MAX_PAGE_SIZE."""
    raw = args.get("limit")
    if raw is None:
        return DEFAULT_PAGE_SIZE
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise _invalid("limit", "WRONG_TYPE")
    return max(1, min(raw, MAX_PAGE_SIZE))


def encode_cursor(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: Optional[str]) -> Optional[dict]:
    if cursor is None:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise _invalid("cursor") from None
    if not isinstance(data, dict):
        raise _invalid("cursor")
    return data


def _offset(cursor: Optional[str]) -> int:
    data = decode_cursor(cursor)
    if data is None:
        return 0
    off = data.get("o")
    if isinstance(off, bool) or not isinstance(off, int) or off < 0:
        raise _invalid("cursor")
    return off


# --------------------------------------------------------------------------- incidents
def list_incidents(uow, ctx, args: dict, establishment_id: int) -> dict:
    """Incidents newest first, one page per call (Req 14.4)."""
    start, size = _offset(args.get("cursor")), page_size(args)
    rows = _incidents.list_incidents(
        uow,
        establishment_id,
        status=args.get("status"),
        start_date=_parse_date(args.get("from"), "from"),
        end_date=_parse_date(args.get("to"), "to"),
    )
    page = rows[start:start + size]
    more = start + size < len(rows)
    return {
        "incidents": page,
        "next_cursor": encode_cursor({"o": start + size}) if more else None,
    }


def record_corrective_action(uow, ctx, args: dict, establishment_id: int) -> dict:
    """Add a corrective action to an incident (Req 15.1)."""
    result = _incidents.record_corrective_action(
        uow,
        args["incident_id"],
        args["description"],
        args["product_disposition"],
        _parse_datetime(args["performed_at"], "performed_at"),
        verification_record_id=args.get("verification_record_id"),
    )
    return {"persisted": True, **result}


def close_incident(uow, ctx, args: dict, establishment_id: int) -> dict:
    """Close an incident when its prerequisites hold (Req 15.3)."""
    row = _incidents.close_incident(
        uow,
        args["incident_id"],
        args.get("closure_treatment"),
        verification_record_id=args.get("verification_record_id"),
    )
    return {"persisted": True, "incident_id": row.get("id"), **row}


# --------------------------------------------------------------------------- status
def get_daily_status(uow, ctx, args: dict, establishment_id: int) -> dict:
    """Controls expected, done and missing for one local day (Req 16.6)."""
    return _status.get_daily_status(uow, ctx, establishment_id, args.get("date") or "today")


def get_missing_controls(uow, ctx, args: dict, establishment_id: int) -> dict:
    """Overdue, missed and unknown controls over a period (Req 16.8)."""
    return _status.get_missing_controls(
        uow, ctx, establishment_id, args["from"], args["to"]
    )


# --------------------------------------------------------------------------- correction
def correct_record(uow, ctx, args: dict, establishment_id: int) -> dict:
    """Append a correction linked to the original record (Req 17.1)."""
    result = _corrections.correct_record(
        uow,
        args["record_type"],
        args["record_id"],
        args["reason"],
        args["corrected_values"],
    )
    return {"persisted": True, **result}


# --------------------------------------------------------------------------- export
def export_register(uow, ctx, args: dict, establishment_id: int) -> dict:
    """Export a register (Req 18.2).

    `services.exports.export_register` opens its own transactions (a read snapshot, then a
    write for the audit event). The dispatcher's read-only unit of work is only used to
    find the engine, so the export never runs inside it.
    """
    start = _parse_date(args["start_date"], "start_date")
    end = _parse_date(args["end_date"], "end_date")
    conn = getattr(uow, "conn", None)
    engine = getattr(conn, "engine", None)
    return _exports.export_register(
        ctx,
        establishment_id,
        args["register_type"],
        start,
        end,
        args["format"],
        engine=engine,
    )


# --------------------------------------------------------------------------- audit
_AUDIT_COLUMNS = (
    "seq, establishment_id, actor_user_id, client_id, action, resource_type, resource_id, "
    "request_id, result, details, occurred_at"
)


def get_audit_history(uow, ctx, args: dict, establishment_id: int) -> dict:
    """Audit events of one establishment, newest first, cursor-paginated (Req 19.2)."""
    check_permission(ctx, "get_audit_history", establishment_id)
    start = _parse_date(args.get("from"), "from")
    end = _parse_date(args.get("to"), "to")
    if start and end and start > end:
        raise _invalid("from", "AFTER_END_DATE")
    size = page_size(args)
    cursor = decode_cursor(args.get("cursor"))
    sql = [
        f"SELECT {_AUDIT_COLUMNS} FROM audit_events "
        "WHERE organization_id = :o AND establishment_id = :e"
    ]
    params: dict = {"o": ctx.organization_id, "e": establishment_id, "n": size + 1}
    if args.get("resource"):
        sql.append("AND resource_type = :r")
        params["r"] = args["resource"]
    if start:
        sql.append("AND occurred_at >= :d0")
        params["d0"] = start
    if end:
        sql.append("AND occurred_at < CAST(:d1 AS date) + 1")
        params["d1"] = end
    if cursor is not None:
        seq = cursor.get("s")
        if isinstance(seq, bool) or not isinstance(seq, int):
            raise _invalid("cursor")
        sql.append("AND seq < :s")
        params["s"] = seq
    sql.append("ORDER BY seq DESC LIMIT :n")
    rows = [dict(r) for r in uow.execute(" ".join(sql), params).mappings().all()]
    more = len(rows) > size
    rows = rows[:size]
    for row in rows:
        if isinstance(row.get("occurred_at"), (datetime, date)):
            row["occurred_at"] = row["occurred_at"].isoformat()
    return {
        "events": rows,
        "next_cursor": encode_cursor({"s": rows[-1]["seq"]}) if more and rows else None,
    }
