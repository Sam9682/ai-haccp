"""Unit of work: tenant context, commit classification, fault injection, startup guard.

Req 2.4, 2.5 (tenant context before any query, unprivileged database role),
Req 20.4, 20.5 (commit outcomes), Req 22.1, 22.2 (closed error set), 8.10.
"""
from __future__ import annotations

import enum
import os
import threading
from contextlib import contextmanager
from typing import Any, Iterator, Optional

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

from .context import TenantContext
from .errors import ErrorCode, ServiceError

__all__ = [
    "CommitOutcome",
    "FaultInjector",
    "FaultsNotAllowed",
    "StartupGuardError",
    "UnitOfWork",
    "check_role_safety",
    "classify_commit_exception",
    "configure_engine",
    "evaluate_role_report",
    "fault_injector",
    "get_engine",
    "unit_of_work",
    "validate_fault_configuration",
]

ISOLATION_LEVELS = frozenset({"READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE"})


# --------------------------------------------------------------------------- engine

_engine: Optional[Engine] = None
_engine_lock = threading.Lock()


def configure_engine(engine: Optional[Engine]) -> None:
    """Install the engine used by `unit_of_work` (None resets it). Used by tests and startup."""
    global _engine
    with _engine_lock:
        _engine = engine


def get_engine() -> Engine:
    """The application engine. Built lazily from DATABASE_URL_APP (fallback DATABASE_URL)."""
    global _engine
    with _engine_lock:
        if _engine is None:
            url = os.getenv("DATABASE_URL_APP") or os.getenv("DATABASE_URL")
            if not url:
                raise ServiceError(ErrorCode.DATABASE_UNAVAILABLE)
            _engine = create_engine(url, pool_pre_ping=True)
        return _engine


# --------------------------------------------------------------------------- fault injection


class FaultsNotAllowed(RuntimeError):
    """HACCP_TEST_FAULTS is set while ENVIRONMENT=production."""


def validate_fault_configuration(environ: Optional[dict] = None) -> bool:
    """Return True when fault injection is enabled. Raise when it is set in production.

    Call this at startup of `api` and `mcp-server`.
    """
    env = os.environ if environ is None else environ

    def flag(name: str) -> bool:
        return str(env.get(name, "")).strip().lower() in {"1", "true", "yes", "on"}

    enabled = flag("HACCP_TEST_FAULTS")
    if enabled and str(env.get("ENVIRONMENT", "")).strip().lower() == "production":
        raise FaultsNotAllowed(
            "HACCP_TEST_FAULTS is set while ENVIRONMENT=production. Refusing to start."
        )
    return enabled


class _InjectedConnectionError(OperationalError):
    """Looks like a lost connection (no pgcode) to the classifier."""


class FaultInjector:
    """Test hooks for T10 and T24. Does nothing unless HACCP_TEST_FAULTS=1.

    - `before_commit`: raise a connection error before COMMIT is sent. Nothing commits.
    - `after_commit`: let COMMIT succeed, then report PERSISTENCE_UNKNOWN as if the
      response had been lost.
    Each armed fault fires once.
    """

    POINTS = ("before_commit", "after_commit")

    def __init__(self, environ: Optional[dict] = None):
        self._environ = environ
        self._armed: set[str] = set()
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return validate_fault_configuration(self._environ)

    def arm(self, point: str) -> None:
        if point not in self.POINTS:
            raise ValueError(f"unknown fault point: {point}")
        if not self.enabled:
            raise FaultsNotAllowed("fault injection is disabled (HACCP_TEST_FAULTS is not 1)")
        with self._lock:
            self._armed.add(point)

    def disarm(self) -> None:
        with self._lock:
            self._armed.clear()

    def _consume(self, point: str) -> bool:
        if not self._armed:  # fast path, also the production path
            return False
        if not self.enabled:
            return False
        with self._lock:
            if point in self._armed:
                self._armed.discard(point)
                return True
        return False

    def before_commit(self) -> None:
        if self._consume("before_commit"):
            raise _InjectedConnectionError("COMMIT", {}, Exception("injected connection loss"))

    def after_commit(self) -> bool:
        """True when the response must be dropped after a real commit."""
        return self._consume("after_commit")


fault_injector = FaultInjector()


# --------------------------------------------------------------------------- commit classification


class CommitOutcome(str, enum.Enum):
    NOT_COMMITTED = "not_committed"
    COMMITTED = "committed"
    UNKNOWN = "unknown"


# SQLSTATE classes that mean the connection or server went away (outcome unknown).
_CONNECTION_SQLSTATE_PREFIXES = ("08",)
_CONNECTION_SQLSTATES = frozenset({"57P01", "57P02", "57P03", "53300", "58030"})


def classify_commit_exception(exc: BaseException) -> CommitOutcome:
    """Classify a failure raised while COMMIT was in flight.

    A server-reported error (serialization failure, deferred constraint) means the
    server rolled the transaction back: NOT_COMMITTED. A lost connection, timeout, or
    any failure without a server answer leaves the outcome UNKNOWN.
    """
    if isinstance(exc, _InjectedConnectionError):
        return CommitOutcome.UNKNOWN
    if isinstance(exc, DBAPIError):
        if exc.connection_invalidated or isinstance(exc, InterfaceError):
            return CommitOutcome.UNKNOWN
        pgcode = getattr(exc.orig, "pgcode", None)
        if pgcode:
            if pgcode.startswith(_CONNECTION_SQLSTATE_PREFIXES) or pgcode in _CONNECTION_SQLSTATES:
                return CommitOutcome.UNKNOWN
            return CommitOutcome.NOT_COMMITTED
        return CommitOutcome.UNKNOWN
    return CommitOutcome.UNKNOWN


def _is_connection_failure(exc: BaseException) -> bool:
    if not isinstance(exc, DBAPIError):
        return False
    if exc.connection_invalidated or isinstance(exc, InterfaceError):
        return True
    pgcode = getattr(exc.orig, "pgcode", None)
    if pgcode:
        return pgcode.startswith(_CONNECTION_SQLSTATE_PREFIXES) or pgcode in _CONNECTION_SQLSTATES
    return isinstance(exc, OperationalError)


# --------------------------------------------------------------------------- unit of work


class UnitOfWork:
    """A transaction bound to one tenant context. Commit only through `commit()`."""

    def __init__(self, conn: Connection, tx, ctx: TenantContext, read_only: bool = False):
        self.conn = conn
        self.ctx = ctx
        self.read_only = read_only
        self._tx = tx
        self.outcome: Optional[CommitOutcome] = None

    @property
    def persisted(self) -> bool:
        """True only after COMMIT returned normally (Req 11.7, 20.4, 20.5)."""
        return self.outcome is CommitOutcome.COMMITTED

    def execute(self, statement, params: Optional[dict] = None):
        if self.outcome is not None:
            raise RuntimeError("unit of work already finished")
        if isinstance(statement, str):
            statement = text(statement)
        return self.conn.execute(statement, params or {})

    def rollback(self) -> None:
        if self.outcome is None:
            try:
                self._tx.rollback()
            finally:
                self.outcome = CommitOutcome.NOT_COMMITTED

    def commit(self) -> CommitOutcome:
        """Commit and classify. Returns COMMITTED, or raises ServiceError.

        - not committed: rollback, DATABASE_UNAVAILABLE for connection failures, otherwise
          the original exception is re-raised so the caller can map it.
        - committed: returns COMMITTED, and `persisted` becomes true.
        - unknown: PERSISTENCE_UNKNOWN. `persisted` stays false.
        """
        if self.outcome is not None:
            raise RuntimeError("unit of work already finished")
        if self.read_only:
            self.rollback()  # nothing to persist
            return CommitOutcome.NOT_COMMITTED
        try:
            fault_injector.before_commit()
            self._tx.commit()
        except BaseException as exc:  # noqa: BLE001 - classified below, then re-raised
            if not isinstance(exc, Exception):
                raise
            kind = classify_commit_exception(exc)
            if kind is CommitOutcome.UNKNOWN:
                self.outcome = CommitOutcome.UNKNOWN
                raise ServiceError(ErrorCode.PERSISTENCE_UNKNOWN) from exc
            self.outcome = CommitOutcome.NOT_COMMITTED
            try:
                self._tx.rollback()
            except Exception:  # noqa: BLE001 - the server already aborted it
                pass
            raise
        self.outcome = CommitOutcome.COMMITTED
        if fault_injector.after_commit():
            # The commit is real, but the caller must behave as if the response was lost.
            self.outcome = CommitOutcome.UNKNOWN
            raise ServiceError(ErrorCode.PERSISTENCE_UNKNOWN)
        return CommitOutcome.COMMITTED


def _tenant_settings(ctx: TenantContext) -> tuple[str, str]:
    tenant = str(int(ctx.organization_id))
    establishments = ",".join(str(int(e)) for e in sorted(ctx.establishment_ids()))
    return tenant, establishments


@contextmanager
def unit_of_work(
    ctx: TenantContext,
    *,
    read_only: bool = False,
    isolation: str = "READ COMMITTED",
    engine: Optional[Engine] = None,
) -> Iterator[UnitOfWork]:
    """Open a transaction, set the tenant context, and yield a UnitOfWork.

    `set_config(..., true)` makes both settings transaction-local, and they are the
    first statements of the transaction (Req 2.5). Leaving the block without a commit
    rolls back. Connection failures become DATABASE_UNAVAILABLE.
    """
    if isolation not in ISOLATION_LEVELS:
        raise ValueError(f"unsupported isolation level: {isolation}")
    tenant, establishments = _tenant_settings(ctx)
    eng = engine or get_engine()

    try:
        conn = eng.connect()
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, ServiceError):
            raise
        raise ServiceError(ErrorCode.DATABASE_UNAVAILABLE) from exc

    uow: Optional[UnitOfWork] = None
    try:
        conn = conn.execution_options(isolation_level=isolation, postgresql_readonly=read_only)
        tx = conn.begin()
        uow = UnitOfWork(conn, tx, ctx, read_only)
        conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant})
        conn.execute(
            text("SELECT set_config('app.establishment_ids', :e, true)"), {"e": establishments}
        )
        yield uow
    except ServiceError:
        raise
    except Exception as exc:  # noqa: BLE001
        if uow is not None and uow.outcome is None:
            try:
                uow.rollback()
            except Exception:  # noqa: BLE001
                pass
        if _is_connection_failure(exc):
            raise ServiceError(ErrorCode.DATABASE_UNAVAILABLE) from exc
        raise
    finally:
        try:
            if uow is not None and uow.outcome is None:
                uow.rollback()
        except Exception:  # noqa: BLE001
            pass
        conn.close()


# --------------------------------------------------------------------------- startup guard


class StartupGuardError(RuntimeError):
    """The database role is not safe for RLS (Req 2.4)."""


def evaluate_role_report(
    role: str, rolsuper: bool, rolbypassrls: bool, owned_tables: list[str]
) -> list[str]:
    """Return the list of problems for a role report. Empty means the role is safe."""
    problems = []
    if rolsuper:
        problems.append(f"role {role!r} is a superuser")
    if rolbypassrls:
        problems.append(f"role {role!r} has BYPASSRLS")
    if owned_tables:
        problems.append(f"role {role!r} owns business tables: {', '.join(sorted(owned_tables))}")
    return problems


_ROLE_QUERY = (
    "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
)
_OWNED_QUERY = (
    "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm') "
    "AND c.relowner = (SELECT oid FROM pg_roles WHERE rolname = current_user) ORDER BY 1"
)


def check_role_safety(engine: Optional[Engine] = None) -> dict[str, Any]:
    """Refuse to start when the connected role is a superuser, has BYPASSRLS, or owns a table.

    Call once at startup of `api` and `mcp-server`. Raises StartupGuardError.
    Also validates the fault-injection flag (rejected in production).
    """
    validate_fault_configuration()
    eng = engine or get_engine()
    with eng.connect() as conn:
        role, rolsuper, bypass = conn.execute(text(_ROLE_QUERY)).one()
        owned = [r[0] for r in conn.execute(text(_OWNED_QUERY))]
        conn.rollback()
    problems = evaluate_role_report(role, bool(rolsuper), bool(bypass), owned)
    if problems:
        raise StartupGuardError("; ".join(problems))
    return {"role": role, "superuser": False, "bypassrls": False, "owned_tables": []}
