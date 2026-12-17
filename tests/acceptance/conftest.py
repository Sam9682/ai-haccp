"""Acceptance harness (task 10.1, Req 27.2, 27.29).

What it gives the T01..T24 tests:

* `world`: two tenants with establishments, users with memberships, and the
  three equipment kinds (freezer, fridge, vegetable fridge) with their threshold
  fixtures from `tests/factories.py`. The limits exist only in test fixtures.
* `token_for(user, ...)`: access tokens issued by the real `TokenService`, backed
  by a real `oauth_grants` row so the real `SqlAuthStore` accepts them.
* `mcp`: an HTTP client against the ASGI app built by `remote_mcp.app.create_app`
  with the real dispatcher, the real startup role guard, and the real database
  (connected as `haccp_app`).
* `faults`: the `services.uow.fault_injector` with `HACCP_TEST_FAULTS=1` for the
  test, disarmed afterwards.

Everything that needs PostgreSQL goes through the root `tests/conftest.py`
fixtures, which skip when neither Docker nor TEST_DATABASE_ADMIN_URL is available.
"""
from __future__ import annotations

import secrets
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import pytest
from sqlalchemy import text

BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from factories import THRESHOLD_FIXTURES  # noqa: E402

try:
    from starlette.testclient import TestClient
    from oauth.keys import KeySet, generate_private_key_pem
    from oauth.settings import SUPPORTED_SCOPES
    from oauth.tokens import TokenService
    from remote_mcp.app import create_app
    from services import uow as uow_module
    MISSING_DEPENDENCY = None
except ImportError as exc:  # fixtures skip instead of failing collection
    MISSING_DEPENDENCY = str(exc)
    SUPPORTED_SCOPES = ()
    TestClient = TokenService = KeySet = None  # type: ignore[assignment,misc]


def _require_stack():
    if MISSING_DEPENDENCY:
        pytest.skip(f"application dependencies missing: {MISSING_DEPENDENCY}")

BASE_URL = "https://haccp.acceptance.test"
ALL_SCOPES = tuple(SUPPORTED_SCOPES)
EQUIPMENT_KINDS = tuple(THRESHOLD_FIXTURES)  # freezer, fridge, vegetable_fridge
MCP_ACCEPT = "application/json, text/event-stream"


# -- data ---------------------------------------------------------------------

@dataclass
class Site:
    """One tenant with one establishment, its people, and its equipment."""
    tenant: Any
    establishment: Any
    users: dict = field(default_factory=dict)       # role -> User
    equipment: dict = field(default_factory=dict)   # kind -> Equipment
    policies: dict = field(default_factory=dict)    # kind -> TemperaturePolicy

    @property
    def operator(self):
        return self.users["operator"]

    @property
    def manager(self):
        return self.users["manager"]

    @property
    def admin(self):
        return self.users["client_admin"]


@dataclass
class World:
    a: Site
    b: Site  # second tenant, used by isolation tests


def _build_site(factories, label: str) -> Site:
    tenant = factories.tenant(f"acceptance-{label}-{secrets.token_hex(3)}")
    est = factories.establishment(tenant, f"Cuisine {label}")
    site = Site(tenant=tenant, establishment=est)
    for role in ("client_admin", "manager", "operator"):
        user = factories.user(tenant, role="admin" if role == "client_admin" else role)
        factories.membership(
            user, role=role,
            establishment=None if role == "client_admin" else est,
            can_export=role != "operator",
        )
        site.users[role] = user
    for kind in EQUIPMENT_KINDS:
        eq = factories.equipment(est, name=kind.replace("_", " "), type_=kind)
        site.equipment[kind] = eq
        site.policies[kind] = factories.threshold(eq, kind, entered_by=site.manager)
    return site


@pytest.fixture(scope="session")
def world(factories) -> World:
    return World(a=_build_site(factories, "a"), b=_build_site(factories, "b"))


# -- tokens -------------------------------------------------------------------

@pytest.fixture(scope="session")
def token_service() -> TokenService:
    _require_stack()
    return TokenService(KeySet.from_pem(generate_private_key_pem()),
                        BASE_URL, BASE_URL + "/mcp", 900)


@pytest.fixture(scope="session")
def token_for(token_service, owner_engine):
    """`token_for(user, scopes=ALL_SCOPES)` -> bearer token from the real TokenService.

    A grant row is inserted (as owner) so grant and user status checks pass.
    Pass `revoke=True` to get a token whose grant is already revoked.
    """
    def issue(user, scopes=ALL_SCOPES, *, revoke: bool = False, now: Optional[float] = None) -> str:
        with owner_engine.begin() as conn:
            grant_id = conn.execute(
                text("INSERT INTO oauth_grants (organization_id, user_id, client_id, scopes, "
                     "revoked_at) VALUES (:o, :u, :c, :s, "
                     "CASE WHEN :r THEN now() ELSE NULL END) RETURNING id"),
                {"o": user.organization_id, "u": user.id, "c": "acceptance-client",
                 "s": " ".join(scopes), "r": revoke},
            ).scalar_one()
        return token_service.issue_access_token(
            user_id=user.id, organization_id=user.organization_id,
            scopes=scopes, grant_id=str(grant_id), now=now)
    return issue


# -- HTTP client --------------------------------------------------------------

class McpClient:
    """Thin JSON-RPC client over the Streamable HTTP endpoint."""

    def __init__(self, http: TestClient):
        self.http = http
        self._id = 0

    def rpc(self, method: str, params: Optional[dict] = None, *, token: Optional[str] = None):
        self._id += 1
        headers = {"Accept": MCP_ACCEPT}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return self.http.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}})

    def call_tool(self, name: str, arguments: Optional[dict] = None, *, token: str):
        """Raw HTTP response of `tools/call`."""
        return self.rpc("tools/call", {"name": name, "arguments": arguments or {}}, token=token)

    def tool(self, name: str, arguments: Optional[dict] = None, *, token: str) -> dict:
        """`tools/call` and return the JSON-RPC `result` (or `error`) object."""
        body = self.call_tool(name, arguments, token=token).json()
        return body.get("result", body.get("error", body))

    def list_tools(self, *, token: str) -> list[dict]:
        return self.rpc("tools/list", token=token).json()["result"]["tools"]

    def get(self, path: str, **kw):
        return self.http.get(path, **kw)


@pytest.fixture(scope="session")
def asgi_app(app_engine, token_service):
    _require_stack()
    """The real application: real dispatcher, real role guard, `haccp_app` engine."""
    uow_module.configure_engine(app_engine)
    app = create_app(
        {"PUBLIC_BASE_URL": BASE_URL, "CORS_ALLOWED_ORIGINS": "", "METRICS_TOKEN": "acceptance"},
        engine=app_engine, tokens=token_service)
    yield app
    uow_module.configure_engine(None)


@pytest.fixture(scope="session")
def mcp(asgi_app) -> McpClient:
    with TestClient(asgi_app) as http:  # runs the lifespan that starts the SDK manager
        yield McpClient(http)


# -- fault injection ----------------------------------------------------------

@pytest.fixture
def faults(monkeypatch):
    """`services.uow.fault_injector` enabled for one test: `faults.arm("before_commit")`.

    T10 arms `before_commit` (nothing commits). T24 arms `after_commit` (the commit
    is real and the response is reported lost). Armed faults are cleared at teardown.
    """
    monkeypatch.setenv("HACCP_TEST_FAULTS", "1")
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    _require_stack()
    uow_module.fault_injector.disarm()
    yield uow_module.fault_injector
    uow_module.fault_injector.disarm()


# -- assertions helpers -------------------------------------------------------

@pytest.fixture
def count_rows(owner_engine):
    """`count_rows("temperature_logs", organization_id)` -> int, read as owner."""
    def count(table: str, organization_id: int) -> int:
        with owner_engine.connect() as conn:
            return conn.execute(
                text(f"SELECT count(*) FROM {table} WHERE organization_id = :o"),
                {"o": organization_id}).scalar_one()
    return count
