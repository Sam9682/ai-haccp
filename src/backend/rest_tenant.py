"""Tenant context for the legacy REST API (task 9.1; Req 1.12, 2.5, 3.1, 3.2, 18.6).

When `DATABASE_URL_APP` names a PostgreSQL role (`haccp_app`), REST requests run
under row-level security. `get_db` in `main.py` builds a SQLAlchemy session from the
user in the JWT: `unit_of_work` opens the transaction and sets
`app.tenant_id` / `app.establishment_ids`, and the session is bound to that
connection. Without `DATABASE_URL_APP` nothing here is used and REST keeps its
SQLite / `DATABASE_URL` behavior.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator, Optional

from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from services.context import Membership, Role, TenantContext, default_memberships
from services.uow import get_engine, unit_of_work

GOVERNED_SQLSTATE = "HG001"  # raised by forbid_governed_mutation()
_INFO_KEY = "tenant_context"


def tenant_mode() -> bool:
    """True when a tenant database role is configured for REST."""
    url = os.getenv("DATABASE_URL_APP", "").strip()
    return bool(url) and not url.lower().startswith("sqlite")


def _set_establishments(conn, ctx: TenantContext) -> None:
    ids = ",".join(str(int(e)) for e in sorted(ctx.establishment_ids()))
    conn.execute(text("SELECT set_config('app.establishment_ids', :e, true)"), {"e": ids})


def _set_tenant(conn, ctx: TenantContext) -> None:
    conn.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(int(ctx.organization_id))}
    )
    _set_establishments(conn, ctx)


def load_context(uow, boot: TenantContext) -> TenantContext:
    """Read the user's memberships and the tenant's establishments (tenant-only policies)."""
    est_ids = frozenset(r[0] for r in uow.execute("SELECT id FROM establishments"))
    memberships = []
    rows = uow.execute(
        "SELECT establishment_id, role, can_export, active FROM memberships "
        "WHERE user_id = :u",
        {"u": boot.user_id},
    ).fetchall()
    if not rows:
        # Never given any membership: fall back to the account role (default access).
        legacy = uow.execute("SELECT role FROM users WHERE id = :u", {"u": boot.user_id}).first()
        return TenantContext(
            user_id=boot.user_id,
            organization_id=boot.organization_id,
            memberships=default_memberships(legacy[0] if legacy else None),
            tenant_establishment_ids=est_ids,
            request_id=boot.request_id,
        )
    for establishment_id, role, can_export, active in rows:
        if not active:
            continue
        try:
            memberships.append(Membership(Role(role), establishment_id, bool(can_export)))
        except ValueError:
            continue  # unknown role string: grants nothing
    return TenantContext(
        user_id=boot.user_id,
        organization_id=boot.organization_id,
        memberships=tuple(memberships),
        tenant_establishment_ids=est_ids,
        request_id=boot.request_id,
    )


@contextmanager
def tenant_session(user_id: int, organization_id: int) -> Iterator[Session]:
    """A Session bound to a `unit_of_work` connection for this user.

    The Session controls the transaction (`commit()` really commits, as legacy handlers
    expect). Each new transaction re-applies the tenant settings, because they are
    transaction-local.
    """
    boot = TenantContext(user_id=user_id, organization_id=organization_id)
    with unit_of_work(boot) as uow:
        ctx = load_context(uow, boot)
        uow.ctx = ctx
        _set_establishments(uow.conn, ctx)
        session = Session(bind=uow.conn, autoflush=False, join_transaction_mode="control_fully")
        session.info[_INFO_KEY] = ctx

        @event.listens_for(session, "after_begin")
        def _apply(_session, _transaction, connection):  # noqa: ANN001
            _set_tenant(connection, ctx)

        try:
            yield session
        finally:
            session.close()


@contextmanager
def anonymous_session() -> Iterator[Session]:
    """No tenant settings: row-level security hides every tenant row (fails closed)."""
    session = Session(bind=get_engine(), autoflush=False)
    try:
        yield session
    finally:
        session.close()


def single_establishment_id(db: Session) -> Optional[int]:
    """The caller's establishment id when exactly one is accessible, else None (Req 1.12)."""
    ctx: Optional[TenantContext] = db.info.get(_INFO_KEY)
    if ctx is None:
        return None
    ids = ctx.establishment_ids()
    return next(iter(ids)) if len(ids) == 1 else None


def is_governed_mutation_error(exc: BaseException) -> bool:
    """True when the database refused a mutation of a governed row (SQLSTATE HG001)."""
    if not isinstance(exc, DBAPIError):
        return False
    orig = exc.orig
    code = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
    return code == GOVERNED_SQLSTATE
