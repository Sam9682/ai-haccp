"""Shared pytest fixtures: migrated PostgreSQL, `haccp_app` connection, factories.

Task 2.9 (Req 2.4, 27.2, 27.27, 27.29).

How the database is built
  1. A PostgreSQL container starts (testcontainers), or an existing server is
     used when TEST_DATABASE_ADMIN_URL is set (a superuser URL of a server
     that tests may create databases on).
  2. A fresh database is created, `haccp_owner` is created and made the owner of
     the database and its public schema.
  3. `scripts/db/migrate.sh` runs: role provisioning, then `alembic upgrade head`
     as `haccp_owner`. This is the same entrypoint production uses.
  4. Tests connect as `haccp_app`. The `app_engine` fixture refuses to hand out
     a connection unless that role is not a superuser, has no BYPASSRLS, and
     owns no table, so an RLS test cannot pass because of a privileged role.

Host requirements: `psql` and `alembic` on PATH (alembic is taken from the
current interpreter's bin directory), plus Docker for the default mode.

Tests that need none of this (for example tests/regression) do not request
these fixtures, so no container starts for them.
"""
from __future__ import annotations

import contextlib
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Engine, make_url

sys.path.insert(0, str(Path(__file__).resolve().parent))
from factories import Factories  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
MIGRATE_SH = ROOT / "scripts" / "db" / "migrate.sh"
POSTGRES_IMAGE = os.environ.get("TEST_POSTGRES_IMAGE", "postgres:16-alpine")
DRIVER = "postgresql+psycopg2"


def _with(url: URL, **changes) -> URL:
    return url.set(drivername=DRIVER, **changes)


def _psql_url(url: URL) -> str:
    """URL in the libpq form psql and migrate.sh expect (no SQLAlchemy driver)."""
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


# -- server -----------------------------------------------------------------

@pytest.fixture(scope="session")
def postgres_admin_url():
    """Superuser URL of a PostgreSQL server (container or TEST_DATABASE_ADMIN_URL)."""
    external = os.environ.get("TEST_DATABASE_ADMIN_URL")
    if external:
        yield make_url(external)
        return
    try:
        from testcontainers.postgres import PostgresContainer
    except ImportError:
        pytest.skip("testcontainers is not installed (pip install -r tests/requirements.txt) "
                    "and TEST_DATABASE_ADMIN_URL is not set")
    container = PostgresContainer(POSTGRES_IMAGE, username="postgres",
                                  password=secrets.token_hex(8), dbname="postgres")
    try:
        container.start()
    except Exception as exc:  # Docker missing or not reachable
        pytest.skip(f"cannot start the PostgreSQL container: {exc}")
    try:
        yield URL.create(
            DRIVER, username=container.username, password=container.password,
            host=container.get_container_host_ip(),
            port=int(container.get_exposed_port(5432)), database=container.dbname)
    finally:
        container.stop()


# -- fresh migrated database -------------------------------------------------

@pytest.fixture(scope="session")
def migrated_database(postgres_admin_url):
    """Create a fresh database and apply the migrations. Returns connection info."""
    for tool in ("psql", "bash"):
        if shutil.which(tool) is None:
            pytest.skip(f"{tool} not found on PATH; migrate.sh needs it")

    suffix = secrets.token_hex(4)
    dbname = f"haccp_test_{suffix}"
    passwords = {k: secrets.token_urlsafe(18) for k in ("owner", "app", "auth")}

    admin = create_engine(postgres_admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{dbname}"'))
    db_admin_url = _with(postgres_admin_url, database=dbname)

    # haccp_owner must exist and own the database before Alembic runs as it.
    # Roles are cluster-wide: reuse an existing one and reset its password.
    with admin.connect() as conn:
        exists = conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = 'haccp_owner'")).scalar()
        verb = "ALTER" if exists else "CREATE"
        conn.execute(text(
            f"{verb} ROLE haccp_owner LOGIN NOSUPERUSER NOBYPASSRLS CREATEROLE "
            f"PASSWORD '{passwords['owner']}'"))
        conn.execute(text(f'ALTER DATABASE "{dbname}" OWNER TO haccp_owner'))
    db_engine = create_engine(db_admin_url, isolation_level="AUTOCOMMIT")
    with db_engine.connect() as conn:
        conn.execute(text("ALTER SCHEMA public OWNER TO haccp_owner"))
    db_engine.dispose()

    owner_url = _with(postgres_admin_url, database=dbname,
                      username="haccp_owner", password=passwords["owner"])
    env = {
        **os.environ,
        "DATABASE_URL_OWNER": _psql_url(owner_url),
        "PROVISION_DATABASE_URL": _psql_url(db_admin_url),
        "HACCP_OWNER_PASSWORD": passwords["owner"],
        "HACCP_APP_PASSWORD": passwords["app"],
        "HACCP_AUTH_PASSWORD": passwords["auth"],
        # Use the alembic of the interpreter running the tests.
        "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""),
    }
    result = subprocess.run(["bash", str(MIGRATE_SH)], env=env, cwd=ROOT,
                            capture_output=True, text=True, timeout=600)
    if result.returncode != 0:
        pytest.fail(f"migrate.sh failed ({result.returncode})\n{result.stdout}\n{result.stderr}",
                    pytrace=False)

    info = {
        "name": dbname,
        "owner_url": owner_url,
        "app_url": _with(postgres_admin_url, database=dbname,
                         username="haccp_app", password=passwords["app"]),
        "auth_url": _with(postgres_admin_url, database=dbname,
                          username="haccp_auth", password=passwords["auth"]),
        "env": {k: env[k] for k in ("DATABASE_URL_OWNER", "HACCP_APP_PASSWORD", "HACCP_AUTH_PASSWORD")},
    }
    try:
        yield info
    finally:
        # Drop the database when the server outlives the run (external server).
        with contextlib.suppress(Exception):
            with admin.connect() as conn:
                conn.execute(text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :d AND pid <> pg_backend_pid()"), {"d": dbname})
                conn.execute(text(f'DROP DATABASE IF EXISTS "{dbname}"'))
        admin.dispose()


# -- engines -----------------------------------------------------------------

@pytest.fixture(scope="session")
def owner_engine(migrated_database) -> Engine:
    """Owner connection. For factories and teardown only, never for code under test."""
    engine = create_engine(migrated_database["owner_url"], pool_pre_ping=True)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def app_role_checked(migrated_database) -> dict:
    """Assert `haccp_app` is neither superuser nor BYPASSRLS and owns no table (Req 2.4)."""
    engine = create_engine(migrated_database["app_url"])
    try:
        with engine.connect() as conn:
            current, rolsuper, bypass = conn.execute(text(
                "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles "
                "WHERE rolname = current_user")).one()
            owned = [r[0] for r in conn.execute(text(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm') "
                "  AND c.relowner = (SELECT oid FROM pg_roles WHERE rolname = current_user) "
                "ORDER BY 1"))]
    finally:
        engine.dispose()
    assert current == "haccp_app"
    assert rolsuper is False, "haccp_app must not be a superuser"
    assert bypass is False, "haccp_app must not have BYPASSRLS"
    assert owned == [], f"haccp_app must not own business tables: {owned}"
    return {"role": current, "superuser": rolsuper, "bypassrls": bypass, "owned_tables": owned}


@pytest.fixture(scope="session")
def app_engine(migrated_database, app_role_checked) -> Engine:
    """Engine connected as `haccp_app`. Depends on the role check, so tests cannot skip it."""
    engine = create_engine(migrated_database["app_url"], pool_pre_ping=True)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def auth_engine(migrated_database) -> Engine:
    """Engine connected as `haccp_auth` (OAuth server tests)."""
    engine = create_engine(migrated_database["auth_url"], pool_pre_ping=True)
    yield engine
    engine.dispose()


@contextlib.contextmanager
def tenant_connection(engine: Engine, tenant_id: int | None,
                      establishment_ids: list[int] | tuple[int, ...] = ()):
    """Yield a connection in a transaction with the tenant context set.

    Uses `set_config(..., true)` (transaction-local), as `unit_of_work` will.
    The transaction commits on success and rolls back on error.
    """
    with engine.connect() as conn:
        with conn.begin():
            conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"),
                         {"t": "" if tenant_id is None else str(tenant_id)})
            conn.execute(text("SELECT set_config('app.establishment_ids', :e, true)"),
                         {"e": ",".join(str(i) for i in establishment_ids)})
            yield conn


@pytest.fixture
def tenant_conn():
    """Factory fixture: `with tenant_conn(engine, tenant_id, [est_ids]) as conn:`."""
    return tenant_connection


# -- factories and teardown --------------------------------------------------

@pytest.fixture(scope="session")
def factories(owner_engine, migrated_database) -> Factories:
    """Factories bound to the owner connection. Everything they create is removed
    at the end of the run."""
    f = Factories(owner_engine, run_id=secrets.token_hex(3))
    try:
        yield f
    finally:
        f.purge()
