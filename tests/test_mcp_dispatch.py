"""Dispatch pipeline of the remote MCP server (task 7.4). Fakes only, no database."""
import dataclasses
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))

from remote_mcp import metrics  # noqa: E402
from remote_mcp.dispatch import Dispatcher, JsonRpcError, validate_arguments  # noqa: E402
from remote_mcp.registry import TOOL_REGISTRY  # noqa: E402
from services.context import Membership, Role, SCOPES, TenantContext  # noqa: E402
from services.errors import ErrorCode, ServiceError  # noqa: E402


class FakeUow:
    pass


@contextmanager
def fake_uow(ctx, *, read_only=False, engine=None, **_):
    yield FakeUow()


def fake_idempotent(ctx, operation, key, args, work, *, engine=None):
    return {**work(FakeUow()), "persisted": True}


def make_ctx(scopes=SCOPES, memberships=None, estabs=(1,)):
    memberships = memberships if memberships is not None else (Membership(Role.MANAGER),)
    return TenantContext(
        user_id=7, organization_id=3, memberships=tuple(memberships),
        scopes=frozenset(scopes), tenant_establishment_ids=frozenset(estabs),
    )


def make(handlers=None, usage=None, **kw):
    handlers = handlers or {}
    registry = {n: dataclasses.replace(s, handler=handlers.get(n)) for n, s in TOOL_REGISTRY.items()}
    usage = usage if usage is not None else []
    return Dispatcher(
        registry, unit_of_work=fake_uow, run_idempotent=fake_idempotent,
        usage_logger=lambda ctx, action, t: usage.append(action),
        name_lookup=lambda ctx, ids: {i: f"Site {i}" for i in ids}, **kw,
    ), usage


def count(tool, outcome):
    return metrics.mcp_requests.labels(tool, outcome)._value.get()


def test_read_tool_returns_structured_content_and_summary_and_logs_usage():
    seen = {}

    def handler(uow, ctx, args, est):
        seen.update(args=args, est=est)
        return {"records": [{"record_id": 1}], "next_cursor": None}

    d, usage = make({"list_temperature_records": handler})
    before = count("list_temperature_records", "ok")
    res = d.call_tool(make_ctx(), "list_temperature_records", {})
    assert res["isError"] is False
    assert res["structuredContent"]["records"] == [{"record_id": 1}]
    assert res["content"][0]["text"].endswith("1 résultat(s).")
    assert seen["est"] == 1 and seen["args"]["establishment_id"] == 1
    assert usage == ["mcp_list_temperature_records"]
    assert count("list_temperature_records", "ok") == before + 1


def test_missing_scope_is_denied_naming_scope_and_handler_not_run():
    ran = []
    d, usage = make({"list_temperature_records": lambda *a: ran.append(1) or {}})
    ctx = make_ctx(scopes={"haccp.profile.read"})
    before = count("list_temperature_records", "denied")
    res = d.call_tool(ctx, "list_temperature_records", {})
    err = res["structuredContent"]["error"]
    assert res["isError"] and err["code"] == "ACCESS_DENIED"
    assert err["details"]["scope"] == "haccp.records.read"
    assert not ran and not usage
    assert count("list_temperature_records", "denied") == before + 1


def test_schema_violation_is_jsonrpc_32602_with_field_list_and_no_values_echoed():
    d, _ = make({"record_cleaning": lambda *a: {}})
    with pytest.raises(JsonRpcError) as e:
        d.call_tool(make_ctx(), "record_cleaning", {"organization_id": 99, "secret": "x"})
    assert e.value.code == -32602
    fields = {(f["path"], f["problem"]) for f in e.value.data["fields"]}
    assert ("organization_id", "UNKNOWN_FIELD") in fields
    assert ("idempotency_key", "REQUIRED") in fields
    assert "99" not in str(e.value.to_dict())


def test_unknown_tool_is_32602():
    d, _ = make()
    with pytest.raises(JsonRpcError) as e:
        d.call_tool(make_ctx(), "drop_tables", {})
    assert e.value.code == -32602


def test_establishment_required_lists_permitted_establishments():
    d, _ = make({"list_equipment": lambda *a: {"equipment": []}})
    res = d.call_tool(make_ctx(estabs=(1, 2)), "list_equipment", {})
    err = res["structuredContent"]["error"]
    assert err["code"] == "ACCESS_DENIED"
    assert err["details"]["reason"] == "ESTABLISHMENT_REQUIRED"
    assert err["details"]["permitted_establishments"] == [
        {"id": 1, "name": "Site 1"}, {"id": 2, "name": "Site 2"}]


def test_inaccessible_and_nonexistent_establishment_give_identical_responses():
    d, _ = make({"list_equipment": lambda *a: {"equipment": []}})
    ctx = make_ctx(memberships=(Membership(Role.MANAGER, 1),), estabs=(1, 2))
    other_tenant = d.call_tool(ctx, "list_equipment", {"establishment_id": 2})
    missing = d.call_tool(ctx, "list_equipment", {"establishment_id": 999999})
    assert other_tenant == missing
    assert other_tenant["structuredContent"]["error"]["details"] == {"reason": "RESOURCE_NOT_ACCESSIBLE"}


def test_service_not_found_vs_inaccessible_are_normalised():
    def deny(*a):
        raise ServiceError(ErrorCode.ACCESS_DENIED, "Zone 42 de l'org 9 interdite", {"reason": "RESOURCE_NOT_ACCESSIBLE"})

    d, _ = make({"list_equipment": deny})
    res = d.call_tool(make_ctx(), "list_equipment", {})
    assert "42" not in res["content"][0]["text"]
    assert res["structuredContent"]["error"]["message"] == "Accès refusé."


def test_role_check_blocks_operator_on_manager_tool():
    ran = []
    d, _ = make({"get_audit_history": lambda *a: ran.append(1) or {"events": []}})
    ctx = make_ctx(memberships=(Membership(Role.OPERATOR),))
    res = d.call_tool(ctx, "get_audit_history", {})
    assert res["structuredContent"]["error"]["details"]["reason"] == "ROLE_NOT_PERMITTED"
    assert not ran


def test_create_establishment_needs_client_admin_without_establishment_argument():
    d, _ = make({"create_establishment": lambda uow, ctx, args, est: {"establishment_id": 5}})
    args = {"idempotency_key": "k1", "name": "Nouveau"}
    denied = d.call_tool(make_ctx(), "create_establishment", args)
    assert denied["structuredContent"]["error"]["details"]["reason"] == "ROLE_NOT_PERMITTED"
    ok = d.call_tool(make_ctx(memberships=(Membership(Role.CLIENT_ADMIN),)), "create_establishment", args)
    assert ok["structuredContent"]["persisted"] is True


def test_profile_tool_open_to_user_without_membership():
    d, _ = make({"list_establishments": lambda *a: {"establishments": []}})
    res = d.call_tool(make_ctx(memberships=(), estabs=()), "list_establishments", {})
    assert res["isError"] is False


def test_write_tool_goes_through_idempotency_and_gets_persisted():
    d, _ = make({"record_cleaning": lambda uow, ctx, args, est: {"record_id": 4, "result": "done"}})
    res = d.call_tool(make_ctx(), "record_cleaning", {
        "idempotency_key": "k", "measured_date": "today", "result": "compliant"})
    assert res["structuredContent"]["persisted"] is True
    assert res["isError"] is False


def test_temperatures_not_recorded_is_not_marked_persisted():
    out = {"status": "not_recorded", "records": [], "skipped": []}
    d, _ = make({"record_temperatures": lambda *a: dict(out)})
    args = {"idempotency_key": "k", "records": [{"equipment_id": 1, "temperature": 3}]}
    res = d.call_tool(make_ctx(), "record_temperatures", args)
    data = res["structuredContent"]
    assert "persisted" not in data
    assert "rien n'a été enregistré" in res["content"][0]["text"]


def test_temperatures_committed_marked_persisted_and_metrics_counted():
    rec = {"record_id": 1, "compliant": False}
    d, _ = make({"record_temperatures": lambda *a: {"status": "committed", "records": [rec], "skipped": []}})
    before = metrics.temperature_records.labels("false")._value.get()
    res = d.call_tool(make_ctx(), "record_temperatures", {"idempotency_key": "k", "records": [{"equipment_id": 1, "temperature": 3}]})
    assert res["structuredContent"]["persisted"] is True
    assert metrics.temperature_records.labels("false")._value.get() == before + 1


def test_connection_failure_maps_to_database_unavailable_without_sql():
    def boom(*a):
        raise OperationalError("SELECT secret FROM users", {}, Exception("password=hunter2"))

    d, usage = make({"list_equipment": boom})
    res = d.call_tool(make_ctx(), "list_equipment", {})
    text = str(res)
    assert res["structuredContent"]["error"]["code"] == "DATABASE_UNAVAILABLE"
    assert "SELECT" not in text and "hunter2" not in text
    assert not usage


def test_persistence_unknown_service_error_passes_through():
    def unknown(*a):
        raise ServiceError(ErrorCode.PERSISTENCE_UNKNOWN)

    d, _ = make({"record_cleaning": unknown})
    before = metrics.database_errors.labels("persistence_unknown")._value.get()
    res = d.call_tool(make_ctx(), "record_cleaning", {"idempotency_key": "k", "measured_date": "today", "result": "compliant"})
    assert res["structuredContent"]["error"]["code"] == "PERSISTENCE_UNKNOWN"
    assert metrics.database_errors.labels("persistence_unknown")._value.get() == before + 1


def test_unexpected_exception_is_hidden_behind_32603():
    def bug(*a):
        raise RuntimeError("Traceback /srv/app/secret.py line 3 org_id=3")

    d, _ = make({"list_equipment": bug})
    with pytest.raises(JsonRpcError) as e:
        d.call_tool(make_ctx(), "list_equipment", {})
    assert e.value.code == -32603
    assert "secret" not in str(e.value.to_dict())


def test_unwired_handler_is_internal_error():
    d, _ = make()
    with pytest.raises(JsonRpcError) as e:
        d.call_tool(make_ctx(), "list_equipment", {})
    assert e.value.code == -32603


def test_usage_logger_failure_does_not_fail_the_call():
    d, _ = make({"list_equipment": lambda *a: {"equipment": []}})
    d._usage_logger = lambda *a: (_ for _ in ()).throw(RuntimeError("db down"))
    assert d.call_tool(make_ctx(), "list_equipment", {})["isError"] is False


def test_tools_list_is_filtered_by_scope():
    d, _ = make()
    names = {t["name"] for t in d.list_tools({"haccp.profile.read", "haccp.export"})}
    assert names == {"get_user_context", "list_establishments", "export_register"}
    assert d.list_tools(set()) == []


def test_validate_arguments_nested_path():
    fields = validate_arguments(TOOL_REGISTRY["record_temperatures"].input_schema,
                                {"idempotency_key": "k", "records": [{"temperature": []}]})
    assert fields and all(set(f) == {"path", "problem"} for f in fields)


# ------------------------------------------------------------ establishment resolution errors


def test_no_membership_gives_structured_membership_error_not_bare_denial():
    ran = []
    d, _ = make({"list_temperature_records": lambda *a: ran.append(1) or {}})
    res = d.call_tool(make_ctx(memberships=(), estabs=(1,)), "list_temperature_records", {})
    err = res["structuredContent"]["error"]
    assert res["isError"] and err["code"] == "ACCESS_DENIED"
    assert err["details"]["reason"] == "NO_ESTABLISHMENT_MEMBERSHIP"
    assert err["details"]["required_scope"] == "haccp.records.read"
    assert err["details"]["request_id"]
    assert err["message"] != "Accès refusé."
    assert not ran


def test_membership_but_no_establishment_in_tenant_is_explained():
    d, _ = make({"list_temperature_records": lambda *a: {"records": []}})
    res = d.call_tool(make_ctx(estabs=()), "list_temperature_records", {})
    err = res["structuredContent"]["error"]
    assert err["details"]["reason"] == "NO_ESTABLISHMENT_MEMBERSHIP"
    assert "Aucun établissement" in err["message"]


def test_tenant_wide_membership_never_reaches_other_tenant_establishments():
    # tenant_establishment_ids only holds this tenant's ids, so 99 is not accessible.
    d, _ = make({"list_temperature_records": lambda *a: {"records": []}})
    res = d.call_tool(make_ctx(estabs=(1,)), "list_temperature_records", {"establishment_id": 99})
    assert res["structuredContent"]["error"]["details"] == {"reason": "RESOURCE_NOT_ACCESSIBLE"}


def test_authorized_establishment_without_records_returns_empty_success():
    d, _ = make({"list_temperature_records": lambda *a: {"records": [], "next_cursor": None}})
    res = d.call_tool(make_ctx(), "list_temperature_records", {})
    assert res["isError"] is False
    assert res["structuredContent"] == {"records": [], "next_cursor": None}


def test_scope_and_role_denials_carry_required_scope_and_request_id():
    d, _ = make({"get_audit_history": lambda *a: {"events": []}})
    missing = d.call_tool(make_ctx(scopes={"haccp.profile.read"}), "get_audit_history", {})
    det = missing["structuredContent"]["error"]["details"]
    assert det["reason"] == "SCOPE_MISSING" and det["required_scope"] == "haccp.audit.read"
    assert det["request_id"]
    role = d.call_tool(make_ctx(memberships=(Membership(Role.OPERATOR),)), "get_audit_history", {})
    det = role["structuredContent"]["error"]["details"]
    assert det["reason"] == "ROLE_NOT_PERMITTED" and det["request_id"]


def test_denial_is_logged_with_correlation_id_and_no_secrets(caplog):
    d, _ = make({"list_temperature_records": lambda *a: {"records": []}})
    ctx = make_ctx(memberships=(), estabs=(1,))
    with caplog.at_level("WARNING", logger="remote_mcp.dispatch"):
        d.call_tool(ctx, "list_temperature_records", {})
    line = next(r.getMessage() for r in caplog.records if "mcp.authorization.denied" in r.getMessage())
    assert ctx.request_id in line and "NO_ESTABLISHMENT_MEMBERSHIP" in line
    assert "list_temperature_records" in line and "haccp.records.read" in line
