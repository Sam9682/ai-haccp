"""Data factories for the PostgreSQL test suite (task 2.9).

Factories write as the owner role (`haccp_owner`). The owner has an
`owner_access` RLS policy on every table (revision 0006), which lets test setup
create tenants without a tenant context. The code under test never uses this
connection: it always connects as `haccp_app`.

Every row is created for a tenant the factory knows about, so `purge()` can
remove all of it at the end of the run.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

# Threshold fixtures (Req 27.2). These values exist only in the tests. They are
# never defaults of the application: every policy row is created explicitly.
# (min_c, max_c); None means the policy has no limit on that side.
THRESHOLD_FIXTURES: dict[str, tuple[Decimal | None, Decimal | None]] = {
    "freezer": (None, Decimal("-18.00")),
    "fridge": (Decimal("0.00"), Decimal("4.00")),
    "vegetable_fridge": (Decimal("2.00"), Decimal("8.00")),
}

GOVERNED_TABLES = ("temperature_logs", "cleaning_records", "incidents")
GOVERNED_TRIGGER = "trg_forbid_governed_mutation"


@dataclass(frozen=True)
class Tenant:
    id: int
    name: str


@dataclass(frozen=True)
class Establishment:
    id: int
    organization_id: int
    name: str


@dataclass(frozen=True)
class User:
    id: int
    organization_id: int
    email: str
    role: str


@dataclass(frozen=True)
class Membership:
    id: int
    organization_id: int
    user_id: int
    establishment_id: int | None
    role: str


@dataclass(frozen=True)
class Equipment:
    id: int
    organization_id: int
    establishment_id: int
    name: str


@dataclass(frozen=True)
class TemperaturePolicy:
    id: int
    organization_id: int
    establishment_id: int
    equipment_id: int
    version: int
    min_c: Decimal | None
    max_c: Decimal | None


class Factories:
    """Creates tenants and their dependants, and removes them in `purge()`."""

    def __init__(self, owner_engine: Engine, run_id: str):
        self._engine = owner_engine
        self._run = run_id
        self._counter = itertools.count(1)
        self._org_ids: list[int] = []

    def _n(self) -> int:
        return next(self._counter)

    # -- creation -----------------------------------------------------------

    def tenant(self, name: str | None = None, type_: str = "restaurant") -> Tenant:
        name = name or f"test-tenant-{self._run}-{self._n()}"
        with self._engine.begin() as conn:
            org_id = conn.execute(
                text("INSERT INTO organizations (name, type) VALUES (:n, :t) RETURNING id"),
                {"n": name, "t": type_},
            ).scalar_one()
        self._org_ids.append(org_id)
        return Tenant(org_id, name)

    def establishment(self, tenant: Tenant, name: str | None = None,
                      timezone: str = "Europe/Paris") -> Establishment:
        name = name or f"test-establishment-{self._n()}"
        with self._engine.begin() as conn:
            est_id = conn.execute(
                text("INSERT INTO establishments (organization_id, name, timezone) "
                     "VALUES (:o, :n, :tz) RETURNING id"),
                {"o": tenant.id, "n": name, "tz": timezone},
            ).scalar_one()
        return Establishment(est_id, tenant.id, name)

    def user(self, tenant: Tenant, role: str = "operator", email: str | None = None,
             active: bool = True) -> User:
        """Create a user row. `role` is the legacy role column (admin, manager, ...).

        No membership is created: the migration backfill only runs once, so
        tests add memberships explicitly with `membership()`.
        """
        email = email or f"user{self._n()}-{self._run}@example.test"
        with self._engine.begin() as conn:
            user_id = conn.execute(
                text("INSERT INTO users (email, password_hash, name, role, organization_id, is_active) "
                     "VALUES (:e, :p, :n, :r, :o, :a) RETURNING id"),
                {"e": email, "p": "!not-a-real-hash", "n": email.split("@")[0],
                 "r": role, "o": tenant.id, "a": active},
            ).scalar_one()
        return User(user_id, tenant.id, email, role)

    def membership(self, user: User, role: str = "operator",
                   establishment: Establishment | None = None,
                   can_export: bool = False, active: bool = True) -> Membership:
        """`role` is one of client_admin, manager, operator.

        `establishment=None` creates a tenant-wide membership.
        """
        if establishment is not None and establishment.organization_id != user.organization_id:
            raise ValueError("establishment and user belong to different tenants")
        est_id = establishment.id if establishment else None
        with self._engine.begin() as conn:
            membership_id = conn.execute(
                text("INSERT INTO memberships (organization_id, user_id, establishment_id, role, "
                     "can_export, active) VALUES (:o, :u, :e, :r, :x, :a) RETURNING id"),
                {"o": user.organization_id, "u": user.id, "e": est_id, "r": role,
                 "x": can_export, "a": active},
            ).scalar_one()
        return Membership(membership_id, user.organization_id, user.id, est_id, role)

    def equipment(self, establishment: Establishment, name: str | None = None,
                  type_: str | None = None) -> Equipment:
        name = name or f"test-equipment-{self._n()}"
        norm = " ".join(name.lower().split())
        with self._engine.begin() as conn:
            eq_id = conn.execute(
                text("INSERT INTO equipment (organization_id, establishment_id, name, name_norm, type) "
                     "VALUES (:o, :e, :n, :nn, :t) RETURNING id"),
                {"o": establishment.organization_id, "e": establishment.id,
                 "n": name, "nn": norm, "t": type_},
            ).scalar_one()
        return Equipment(eq_id, establishment.organization_id, establishment.id, name)

    def threshold(self, equipment: Equipment, kind: str | None = None, *,
                  min_c: Decimal | float | str | None = None,
                  max_c: Decimal | float | str | None = None,
                  version: int = 1, entered_by: User | None = None) -> TemperaturePolicy:
        """Create a confirmed temperature policy version for `equipment`.

        Pass `kind` ("freezer", "fridge", "vegetable_fridge") to use the test
        fixture limits, or give `min_c` / `max_c` explicitly.
        """
        if kind is not None:
            if min_c is not None or max_c is not None:
                raise ValueError("give either kind or explicit limits, not both")
            min_c, max_c = THRESHOLD_FIXTURES[kind]
        lo = Decimal(str(min_c)) if min_c is not None else None
        hi = Decimal(str(max_c)) if max_c is not None else None
        user_id = entered_by.id if entered_by else None
        with self._engine.begin() as conn:
            policy_id = conn.execute(
                text("INSERT INTO temperature_policies (organization_id, establishment_id, "
                     "equipment_id, version, min_c, max_c, unit, status, source, entered_by, "
                     "confirmed_by, confirmed_at) VALUES (:o, :e, :q, :v, :lo, :hi, 'C', "
                     "'confirmed', 'user', :u, :u, now()) RETURNING id"),
                {"o": equipment.organization_id, "e": equipment.establishment_id,
                 "q": equipment.id, "v": version, "lo": lo, "hi": hi, "u": user_id},
            ).scalar_one()
        return TemperaturePolicy(policy_id, equipment.organization_id, equipment.establishment_id,
                                 equipment.id, version, lo, hi)

    # -- teardown -----------------------------------------------------------

    @property
    def tenant_ids(self) -> list[int]:
        return list(self._org_ids)

    def purge(self) -> None:
        """Delete every row of every tenant created by this factory.

        Governed tables refuse DELETE through a trigger, so the trigger is
        disabled for the duration of the purge (owner only) and re-enabled in
        `finally`. Tables are deleted in repeated passes: a delete that fails on a
        foreign key is retried after the other tables were emptied.
        """
        if not self._org_ids:
            return
        ids = list(self._org_ids)
        with self._engine.begin() as conn:
            tables = [r[0] for r in conn.execute(text(
                "SELECT c.table_name FROM information_schema.columns c "
                "JOIN information_schema.tables t "
                "  ON t.table_schema = c.table_schema AND t.table_name = c.table_name "
                "WHERE c.table_schema = current_schema() AND c.column_name = 'organization_id' "
                "  AND t.table_type = 'BASE TABLE' ORDER BY c.table_name"))]
            for table in GOVERNED_TABLES:
                conn.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER {GOVERNED_TRIGGER}"))
            try:
                pending = list(tables)
                last_error: Exception | None = None
                for _ in range(len(tables) + 2):
                    still: list[str] = []
                    for table in pending:
                        try:
                            with conn.begin_nested():
                                conn.execute(text(f"DELETE FROM {table} WHERE organization_id = ANY(:ids)"),
                                             {"ids": ids})
                        except DBAPIError as exc:  # foreign key still referenced
                            last_error = exc
                            still.append(table)
                    pending = still
                    if not pending:
                        break
                if pending:
                    raise RuntimeError(f"purge could not empty {pending}") from last_error
                conn.execute(text("DELETE FROM organizations WHERE id = ANY(:ids)"), {"ids": ids})
            finally:
                for table in GOVERNED_TABLES:
                    conn.execute(text(
                        f"ALTER TABLE {table} ENABLE ALWAYS TRIGGER {GOVERNED_TRIGGER}"))
        self._org_ids.clear()
