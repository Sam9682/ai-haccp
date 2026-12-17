"""Record tool handlers (task 7.6; Req 8.1, 8.7, 11.1, 11.5, 11.6, 13.1, 13.2).

Each handler follows the dispatch contract `handler(uow, ctx, args, establishment_id) -> dict`
and only forwards to the services, which do the role check, validation and writes.
List tools return `{"records": [...], "next_cursor": str | None}`. The cursor is an opaque
offset into the services' ordered result.
"""
from __future__ import annotations

from datetime import date
from typing import Any, Optional

from services import cleanings as _cleanings
from services import temperatures as _temperatures
from services.errors import ErrorCode, ServiceError

PAGE_SIZE = 100


def _invalid(path: str, problem: str) -> ServiceError:
    return ServiceError(
        ErrorCode.CONFIRMATION_REQUIRED,
        "Des informations sont invalides ou manquantes.",
        {"reason": "INVALID_INPUT", "fields": [{"path": path, "problem": problem}]},
    )


def _date_arg(args: dict, key: str) -> Optional[date]:
    value = args.get(key)
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise _invalid(key, "INVALID_VALUE") from None


def _offset(cursor: Optional[str]) -> int:
    if cursor is None:
        return 0
    prefix, _, number = str(cursor).partition(":")
    if prefix != "o" or not number.isdigit():
        raise _invalid("cursor", "INVALID_VALUE")
    return int(number)


def _page(rows: list, cursor: Optional[str]) -> dict:
    start = _offset(cursor)
    end = start + PAGE_SIZE
    return {
        "records": rows[start:end],
        "next_cursor": f"o:{end}" if end < len(rows) else None,
    }


def record_temperatures(uow, ctx, args: dict, establishment_id: int) -> dict:
    return _temperatures.record_temperatures(uow, establishment_id, args["records"])


def record_cleaning(uow, ctx, args: dict, establishment_id: int) -> dict:
    return _cleanings.record_cleaning(
        uow,
        establishment_id,
        measured_date=args["measured_date"],
        result=args["result"],
        zone_id=args.get("zone_id"),
        zone_name=args.get("zone_name"),
        measured_time=args.get("measured_time"),
        observations=args.get("observations"),
    )


def list_temperature_records(uow, ctx, args: dict, establishment_id: int) -> dict:
    rows = _temperatures.list_temperature_records(
        uow,
        establishment_id,
        start_date=_date_arg(args, "from"),
        end_date=_date_arg(args, "to"),
        equipment_id=args.get("equipment_id"),
        include_superseded=bool(args.get("include_history", False)),
    )
    return _page(rows, args.get("cursor"))


def list_cleaning_records(uow, ctx, args: dict, establishment_id: int) -> dict:
    rows = _cleanings.list_cleaning_records(
        uow,
        establishment_id,
        start_date=_date_arg(args, "from"),
        end_date=_date_arg(args, "to"),
        zone_id=args.get("zone_id"),
        include_history=bool(args.get("include_history", False)),
    )
    return _page(rows, args.get("cursor"))
