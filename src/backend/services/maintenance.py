"""Scheduled maintenance jobs, run with the owner role (Req 19.6, 20.6, 17.5).

- `purge_idempotency_keys`: deletes key rows older than IDEMPOTENCY_RETENTION_DAYS
  (default 30). A retry after that window is outside the idempotency guarantee.
- `purge_expired_exports`: deletes export files past `expires_at`.
- `anchor_audit_chains`: posts the latest `(tenant, seq, hash)` of each tenant to
  AUDIT_ANCHOR_URL. A failure raises a metric and is retried on the next run. It runs
  in its own read-only connection and never takes a lock, so it cannot block writes.

The jobs need the owner role because the application role has no DELETE on these
tables and RLS would hide other tenants' rows. Every job catches its own errors,
counts them in a metric, and returns a result, so a scheduler loop keeps running.
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable, Mapping, Optional

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from . import audit

__all__ = [
    "anchor_audit_chains",
    "idempotency_retention_days",
    "get_owner_engine",
    "purge_expired_exports",
    "purge_idempotency_keys",
    "run_all",
    "start_scheduler",
]

log = logging.getLogger(__name__)

DEFAULT_RETENTION_DAYS = 30


def idempotency_retention_days(environ: Optional[Mapping[str, str]] = None) -> int:
    """IDEMPOTENCY_RETENTION_DAYS, default 30. An invalid or non-positive value falls back."""
    env = os.environ if environ is None else environ
    try:
        value = int(str(env.get("IDEMPOTENCY_RETENTION_DAYS", "")).strip())
    except ValueError:
        return DEFAULT_RETENTION_DAYS
    return value if value > 0 else DEFAULT_RETENTION_DAYS


def get_owner_engine() -> Engine:
    url = os.getenv("DATABASE_URL_OWNER")
    if not url:
        raise RuntimeError("DATABASE_URL_OWNER is not set")
    return create_engine(url, pool_pre_ping=True)


def _metric(name: str, *args: str) -> None:
    try:
        from remote_mcp import metrics  # type: ignore
        getattr(metrics, name)(*args)
    except Exception:  # noqa: BLE001 - metrics are optional in this layer
        pass


def purge_idempotency_keys(
    engine: Engine, *, retention_days: Optional[int] = None, now: Optional[datetime] = None
) -> Optional[int]:
    """Delete key rows older than the retention window. Returns the count, None on failure."""
    days = retention_days if retention_days is not None else idempotency_retention_days()
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    try:
        with engine.begin() as conn:
            result = conn.execute(
                text("DELETE FROM idempotency_keys WHERE created_at < :cutoff"), {"cutoff": cutoff}
            )
            return int(result.rowcount or 0)
    except Exception:  # noqa: BLE001
        log.exception("idempotency key cleanup failed")
        _metric("record_maintenance_failure", "idempotency_cleanup")
        return None


def purge_expired_exports(engine: Engine, *, now: Optional[datetime] = None) -> Optional[int]:
    """Delete export files whose `expires_at` has passed. Returns the count, None on failure."""
    at = now or datetime.now(timezone.utc)
    try:
        with engine.begin() as conn:
            result = conn.execute(
                text("DELETE FROM export_files WHERE expires_at <= :now"), {"now": at}
            )
            return int(result.rowcount or 0)
    except Exception:  # noqa: BLE001
        log.exception("expired export cleanup failed")
        _metric("record_maintenance_failure", "export_cleanup")
        return None


class _ConnUow:
    """Minimal stand-in for UnitOfWork: `anchor_tenant` only calls `execute`."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, statement, params: Optional[dict] = None):
        if isinstance(statement, str):
            statement = text(statement)
        return self._conn.execute(statement, params or {})


def anchor_audit_chains(
    engine: Engine,
    *,
    url: Optional[str] = None,
    poster: Optional[Callable[[str, dict], None]] = None,
) -> int:
    """Anchor every tenant's latest chain head. Returns the number of anchors posted.

    Does nothing without AUDIT_ANCHOR_URL. Each failure increments the anchor metric and
    leaves the tenant to be retried on the next run; it never raises.
    """
    url = url or os.getenv("AUDIT_ANCHOR_URL")
    if not url:
        return 0
    kwargs = {"poster": poster} if poster is not None else {}
    posted = 0
    try:
        with engine.connect() as conn:
            conn = conn.execution_options(postgresql_readonly=True)
            tenants = [r[0] for r in conn.execute(
                text("SELECT DISTINCT organization_id FROM audit_events "
                     "WHERE organization_id IS NOT NULL AND hash IS NOT NULL")
            )]
            uow = _ConnUow(conn)
            for org in tenants:
                ok = audit.anchor_tenant(
                    uow, org, url=url,
                    on_failure=lambda: _metric("record_audit_anchor_failure"),
                    **kwargs,
                )
                if ok:
                    posted += 1
    except Exception:  # noqa: BLE001
        log.exception("audit anchor job failed")
        _metric("record_audit_anchor_failure")
    return posted


def run_all(engine: Optional[Engine] = None) -> dict:
    """Run the three jobs once. Used by the scheduler loop and by a manual run."""
    eng = engine or get_owner_engine()
    return {
        "idempotency_keys_deleted": purge_idempotency_keys(eng),
        "exports_deleted": purge_expired_exports(eng),
        "anchors_posted": anchor_audit_chains(eng),
    }


def start_scheduler(
    *, interval_seconds: float = 3600.0, engine: Optional[Engine] = None
) -> threading.Event:
    """Run `run_all` every `interval_seconds` in a daemon thread. Set the returned event to stop."""
    stop = threading.Event()

    def loop() -> None:
        while not stop.is_set():
            try:
                run_all(engine)
            except Exception:  # noqa: BLE001
                log.exception("maintenance run failed")
                _metric("record_maintenance_failure", "idempotency_cleanup")
            stop.wait(interval_seconds)

    threading.Thread(target=loop, name="haccp-maintenance", daemon=True).start()
    return stop
