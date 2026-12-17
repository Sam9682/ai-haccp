"""Idempotent writes (Req 11.7, 20.1-20.7).

The key row commits in the same transaction as the business rows. A retry with the
same key therefore finds the first result whichever side of COMMIT the failure fell on.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import uuid
from decimal import Decimal
from typing import Any, Callable, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.engine import Engine

from . import uow as _uow
from .context import TenantContext
from .errors import ErrorCode, ServiceError

__all__ = ["fingerprint", "run_idempotent"]

KEY_FIELD = "idempotency_key"
UNIQUE_VIOLATION = "23505"


def _default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=str)
    raise TypeError(f"cannot serialise {type(value).__name__}")


def _canonical(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=_default
    )


def fingerprint(operation: str, args: Optional[dict]) -> str:
    """SHA-256 hex of the operation and canonical arguments, the idempotency key excluded."""
    body = {k: v for k, v in (args or {}).items() if k != KEY_FIELD}
    payload = _canonical({"operation": operation, "args": body})
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_unique_violation(exc: BaseException) -> bool:
    if not isinstance(exc, IntegrityError):
        return False
    orig = getattr(exc, "orig", None)
    code = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
    return code == UNIQUE_VIOLATION


_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"
_FIND_SQL = (
    'SELECT fingerprint, response FROM idempotency_keys '
    'WHERE organization_id = :org AND operation = :op AND "key" = :key'
)
_INSERT_SQL = (
    'INSERT INTO idempotency_keys (organization_id, operation, "key", fingerprint, response) '
    "VALUES (:org, :op, :key, :fp, CAST(:resp AS JSONB))"
)


def _find(uow, org: int, operation: str, key: str):
    return uow.execute(_FIND_SQL, {"org": org, "op": operation, "key": key}).first()


def _replay(row, fp: str) -> dict:
    stored_fp = str(row[0]).strip()
    if stored_fp != fp:
        raise ServiceError(ErrorCode.IDEMPOTENCY_CONFLICT)
    response = row[1]
    if isinstance(response, (str, bytes)):
        response = json.loads(response)
    _record_hit()
    # A key row exists only when the first attempt committed.
    return {**(response or {}), "persisted": True, "idempotent_replay": True}


def _record_hit() -> None:
    try:
        from remote_mcp import metrics  # type: ignore

        metrics.record_idempotency_hit()
    except Exception:  # noqa: BLE001 - metrics are optional in this layer
        pass


def run_idempotent(
    ctx: TenantContext,
    operation: str,
    key: str,
    args: Optional[dict],
    work: Callable[[Any], dict],
    *,
    engine: Optional[Engine] = None,
) -> dict:
    """Run `work(uow)` once per (tenant, operation, key).

    - Same key and same content after a commit: the stored result with
      `idempotent_replay: true`, nothing written (Req 20.1, 20.6).
    - Same key and different content: IDEMPOTENCY_CONFLICT, nothing written (Req 20.2).
    - Commit failures: DATABASE_UNAVAILABLE or PERSISTENCE_UNKNOWN (Req 20.4, 20.5).
    - `persisted` is set only after `commit()` returned (Req 11.7).
    """
    if not key or not isinstance(key, str):
        raise ServiceError(
            ErrorCode.MISSING_CONFIGURATION,
            "La clé d'idempotence est obligatoire.",
            {"missing": [KEY_FIELD]},
        )
    org = int(ctx.organization_id)
    fp = fingerprint(operation, args)
    lock_key = f"{org}:{operation}:{key}"

    collided = False
    with _uow.unit_of_work(ctx, engine=engine) as uow:
        uow.execute(_LOCK_SQL, {"k": lock_key})
        row = _find(uow, org, operation, key)
        if row is not None:
            return _replay(row, fp)

        result = work(uow)
        # Round-trip through JSON so the first result equals what a replay returns.
        stored = json.loads(_canonical({k: v for k, v in result.items() if k != "persisted"}))
        try:
            uow.execute(
                _INSERT_SQL,
                {"org": org, "op": operation, "key": key, "fp": fp, "resp": _canonical(stored)},
            )
        except IntegrityError as exc:
            if not _is_unique_violation(exc):
                raise
            collided = True
            uow.rollback()
        else:
            uow.commit()  # raises DATABASE_UNAVAILABLE / PERSISTENCE_UNKNOWN
            return {**stored, "persisted": uow.persisted}

    if collided:
        # Another transaction committed the same key between our lookup and insert.
        with _uow.unit_of_work(ctx, read_only=True, engine=engine) as uow:
            row = _find(uow, org, operation, key)
        if row is None:
            raise ServiceError(ErrorCode.PERSISTENCE_UNKNOWN)
        return _replay(row, fp)
    raise AssertionError("unreachable")  # pragma: no cover
