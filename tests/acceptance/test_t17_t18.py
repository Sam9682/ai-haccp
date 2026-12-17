"""Acceptance tests T17 and T18 (task 10.9; Req 27.19, 27.20, 20.7).

T17  a fresh client with a new token and no shared state retrieves earlier data through
     `get_daily_status` and `list_temperature_records`. "Fresh" means a new ASGI application
     (new dispatcher, new authenticator), a new HTTP client, and a new grant and access token
     for another user. The only thing shared with the writer is the database.
T18  the data is still present after restarting the `mcp-server` and `postgres` containers.
     The test starts the real `docker-compose.yml` (services postgres, migrate, mcp-server)
     under a private project name, with a test override file that only swaps the WAL-G
     postgres image for the plain one and publishes two loopback ports. The stack and its
     volume are removed at the end. The test is skipped, with a message, when the Docker
     CLI, the Docker daemon or `docker compose` is not available.
"""
from __future__ import annotations

import secrets
import shutil
import socket
import subprocess
import time
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = ROOT / "docker-compose.yml"


def _key() -> str:
    return secrets.token_hex(8)


def _ok(result: dict) -> dict:
    assert not result.get("isError"), result
    return result["structuredContent"]


def _day() -> str:
    return (date.today() - timedelta(days=3)).isoformat()


# ----------------------------------------------------------------------------- scenario


def _seed(mcp, site, manager_token, operator_token, day) -> list[int]:
    """Open every day, two temperature slots, two compliant readings on `day`. Returns record ids."""
    est = site["est"].id
    _ok(mcp.tool("configure_establishment", {
        "establishment_id": est, "idempotency_key": _key(),
        "schedule": {"working_days": [1, 2, 3, 4, 5, 6, 7], "opening_time": "07:00",
                     "closing_time": "22:00", "tolerance_minutes": 30,
                     "temperature_slots": ["08:00", "14:00"]},
    }, token=manager_token))
    ids = []
    for time_, value in (("08:00", "2.0"), ("14:00", "3.5")):
        out = _ok(mcp.tool("record_temperatures", {
            "establishment_id": est, "idempotency_key": _key(),
            "records": [{"equipment_id": site["fridge"].id, "temperature": value,
                         "measured_date": day, "measured_time": time_}],
        }, token=operator_token))
        assert out["persisted"] is True
        ids.append(out["records"][0]["record_id"])
    return ids


def _read(mcp, site, token, day) -> dict:
    est = site["est"].id
    records = _ok(mcp.tool("list_temperature_records", {
        "establishment_id": est, "from": day, "to": day}, token=token))["records"]
    status = _ok(mcp.tool("get_daily_status", {"establishment_id": est, "date": day}, token=token))
    return {"records": records, "status": status}


def _view(snapshot: dict) -> dict:
    """The parts of a read that must be identical before and after."""
    rows = sorted((r["id"], r["measured_time"], str(Decimal(str(r["temperature"]))), r["compliant"])
                  for r in snapshot["records"])
    s = snapshot["status"]
    return {"rows": rows, "date": s["date"], "temperature": s["temperature_controls"],
            "missing": s["missing_controls"]}


def _assert_expected(snapshot: dict, ids: list[int], day: str) -> None:
    assert sorted(r["id"] for r in snapshot["records"]) == sorted(ids)
    assert sorted(Decimal(str(r["temperature"])) for r in snapshot["records"]) == [Decimal("2.0"), Decimal("3.5")]
    status = snapshot["status"]
    assert status["date"] == day
    assert status["temperature_controls"]["expected"] == 2
    assert status["temperature_controls"]["completed"] == 2


# ----------------------------------------------------------------------------- T17


@pytest.fixture
def site(factories):
    tenant = factories.tenant(f"acc-t17-{secrets.token_hex(3)}")
    est = factories.establishment(tenant, "Cuisine T17")
    manager = factories.user(tenant, role="manager")
    factories.membership(manager, role="manager", establishment=est, can_export=True)
    operator = factories.user(tenant, role="operator")
    factories.membership(operator, role="operator", establishment=est)
    fridge = factories.equipment(est, name="frigo t17", type_="fridge")
    factories.threshold(fridge, "fridge", entered_by=manager)
    return {"tenant": tenant, "est": est, "manager": manager, "operator": operator, "fridge": fridge}


def test_T17_fresh_client_with_new_token_retrieves_earlier_data(
        mcp, site, token_for, app_engine, token_service):
    from starlette.testclient import TestClient
    from remote_mcp.app import create_app

    day = _day()
    writer_manager = token_for(site["manager"])
    ids = _seed(mcp, site, writer_manager, token_for(site["operator"]), day)
    before = _read(mcp, site, writer_manager, day)
    _assert_expected(before, ids, day)

    # Nothing is shared with the writer except the database: new application object,
    # new HTTP client, and a new grant and token of the operator (a different user).
    app = create_app({"PUBLIC_BASE_URL": "https://haccp.acceptance.test", "CORS_ALLOWED_ORIGINS": "", "METRICS_TOKEN": "t17"},
                     engine=app_engine, tokens=token_service)
    fresh_token = token_for(site["manager"])
    assert fresh_token != writer_manager
    with TestClient(app) as http:
        after = _read(type(mcp)(http), site, fresh_token, day)

    _assert_expected(after, ids, day)
    assert _view(after) == _view(before)


# ----------------------------------------------------------------------------- T18


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run(cmd: list[str], *, env=None, timeout=120) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, env=env, cwd=ROOT, capture_output=True, text=True, timeout=timeout)


def _require_docker() -> None:
    if shutil.which("docker") is None:
        pytest.skip("T18 needs Docker: the docker CLI is not installed")
    try:
        info = _run(["docker", "info"], timeout=30)
        compose = _run(["docker", "compose", "version"], timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        pytest.skip(f"T18 needs Docker: cannot run the docker CLI ({exc})")
    if info.returncode != 0:
        pytest.skip("T18 needs Docker: the Docker daemon is not reachable")
    if compose.returncode != 0:
        pytest.skip("T18 needs Docker: the `docker compose` plugin is not available")


OVERRIDE = """\
services:
  postgres:
    image: postgres:16-alpine
    build: !reset null
    command: ["postgres"]
    ports:
      - "127.0.0.1:{pg_port}:5432"
  mcp-server:
    ports:
      - "127.0.0.1:{mcp_port}:8001"
"""


class _Client:
    """JSON-RPC client over a real HTTP connection (same wire format as the harness McpClient)."""

    def __init__(self, http):
        self.http, self._id = http, 0

    def tool(self, name: str, arguments: dict, *, token: str) -> dict:
        self._id += 1
        body = self.http.post("/mcp", headers={
            "Accept": "application/json, text/event-stream", "Authorization": f"Bearer {token}"},
            json={"jsonrpc": "2.0", "id": self._id, "method": "tools/call",
                  "params": {"name": name, "arguments": arguments}}).json()
        return body.get("result", body.get("error", body))


class Stack:
    def __init__(self, project: str, override: Path, env: dict, pg_url: str, base_url: str):
        self.project, self.override, self.env = project, override, env
        self.pg_url, self.base_url = pg_url, base_url

    def compose(self, *args: str, timeout=120) -> subprocess.CompletedProcess:
        return _run(["docker", "compose", "-p", self.project, "-f", str(COMPOSE_FILE),
                     "-f", str(self.override), *args], env=self.env, timeout=timeout)

    def logs(self) -> str:
        return self.compose("logs", "--no-color", "--tail", "60").stdout

    def wait_ready(self, timeout=240) -> None:
        import httpx
        deadline = time.time() + timeout
        last = ""
        while time.time() < deadline:
            try:
                if httpx.get(self.base_url + "/health", timeout=3).status_code == 200:
                    engine = create_engine(self.pg_url)
                    try:
                        with engine.connect() as conn:
                            conn.execute(text("SELECT 1"))
                        return
                    finally:
                        engine.dispose()
            except Exception as exc:  # not up yet
                last = repr(exc)
            time.sleep(2)
        pytest.fail(f"stack not ready after {timeout}s ({last})\n{self.logs()}", pytrace=False)


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    _require_docker()
    from oauth.keys import generate_private_key_pem

    pg_port, mcp_port = _free_port(), _free_port()
    pw = {k: secrets.token_urlsafe(12) for k in ("admin", "owner", "app", "auth")}
    base_url = f"http://127.0.0.1:{mcp_port}"
    signing_pem = generate_private_key_pem()
    override = tmp_path_factory.mktemp("t18") / "override.yml"
    override.write_text(OVERRIDE.format(pg_port=pg_port, mcp_port=mcp_port), encoding="utf-8")
    import os
    env = {
        **os.environ,
        "POSTGRES_ADMIN_PASSWORD": pw["admin"], "HACCP_OWNER_PASSWORD": pw["owner"],
        "HACCP_APP_PASSWORD": pw["app"], "HACCP_AUTH_PASSWORD": pw["auth"],
        "PUBLIC_BASE_URL": base_url, "OAUTH_SIGNING_KEYS": signing_pem,
        "OAUTH_COOKIE_SECRET": secrets.token_hex(16), "METRICS_TOKEN": secrets.token_hex(8),
        # Required by the compose interpolation; archiving is disabled by the override.
        "BACKUP_STORAGE_URL": "s3://unused/haccp", "WALG_LIBSODIUM_KEY": "0" * 64,
    }
    pg_url = f"postgresql+psycopg2://haccp_owner:{pw['owner']}@127.0.0.1:{pg_port}/haccp"
    st = Stack(f"t18{secrets.token_hex(3)}", override, env, pg_url, base_url)
    st.signing_pem = signing_pem
    try:
        up = st.compose("up", "-d", "--build", "postgres", "mcp-server", timeout=1500)
        if up.returncode != 0:
            pytest.fail(f"docker compose up failed\n{up.stdout}\n{up.stderr}", pytrace=False)
        st.wait_ready()
        yield st
    finally:
        st.compose("down", "-v", "--remove-orphans", timeout=300)


def test_T18_data_survives_restart_of_mcp_server_and_postgres(stack):
    import httpx
    from oauth.settings import SUPPORTED_SCOPES
    from factories import Factories
    from oauth.keys import KeySet
    from oauth.tokens import TokenService
    scopes = tuple(SUPPORTED_SCOPES)

    owner = create_engine(stack.pg_url)
    tokens = TokenService(KeySet.from_pem(stack.signing_pem), stack.base_url, stack.base_url + "/mcp", 900)

    def token(user) -> str:
        with owner.begin() as conn:
            grant = conn.execute(text(
                "INSERT INTO oauth_grants (organization_id, user_id, client_id, scopes) "
                "VALUES (:o, :u, 'acceptance-client', :s) RETURNING id"),
                {"o": user.organization_id, "u": user.id, "s": " ".join(scopes)}).scalar_one()
        return tokens.issue_access_token(
            user_id=user.id, organization_id=user.organization_id,
            scopes=scopes, grant_id=str(grant))

    try:
        f = Factories(owner, run_id=secrets.token_hex(3))
        tenant = f.tenant("acc-t18")
        est = f.establishment(tenant, "Cuisine T18")
        manager = f.user(tenant, role="manager")
        f.membership(manager, role="manager", establishment=est, can_export=True)
        operator = f.user(tenant, role="operator")
        f.membership(operator, role="operator", establishment=est)
        fridge = f.equipment(est, name="frigo t18", type_="fridge")
        f.threshold(fridge, "fridge", entered_by=manager)
        site = {"tenant": tenant, "est": est, "fridge": fridge}
        day = _day()

        with httpx.Client(base_url=stack.base_url, timeout=30) as http:
            ids = _seed(_Client(http), site, token(manager), token(operator), day)
            before = _read(_Client(http), site, token(manager), day)
        _assert_expected(before, ids, day)

        restart = stack.compose("restart", "postgres", "mcp-server", timeout=300)
        assert restart.returncode == 0, restart.stdout + restart.stderr
        stack.wait_ready()

        # A new client and a new token after the restart.
        with httpx.Client(base_url=stack.base_url, timeout=30) as http:
            after = _read(_Client(http), site, token(manager), day)
        _assert_expected(after, ids, day)
        assert _view(after) == _view(before)

        with owner.connect() as conn:
            stored = conn.execute(text(
                "SELECT count(*) FROM temperature_logs WHERE organization_id = :o"),
                {"o": tenant.id}).scalar_one()
        assert stored == len(ids)
    finally:
        owner.dispose()
