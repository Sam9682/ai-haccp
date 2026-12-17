"""Acceptance tests T11, T20 and T23 (task 10.6).

T11  another tenant is refused, through the tools and through direct SQL as `haccp_app`
T20  a deletion attempt is refused (no delete tool, `delete_record` refused,
     UPDATE and DELETE on governed rows fail)
T23  expired, revoked, wrong-audience and wrong-signature tokens are refused

Requirements: 27.13, 27.22, 27.25, 2.2, 18.5, 4.15. They need PostgreSQL through
the harness fixtures and skip without it.
"""
from __future__ import annotations

import secrets
import time

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

jwt = pytest.importorskip("jwt")
tokens_module = pytest.importorskip("oauth.tokens")
keys_module = pytest.importorskip("oauth.keys")

from conftest import ALL_SCOPES, BASE_URL  # noqa: E402  (tests/acceptance/conftest.py)


def _key() -> str:
    return secrets.token_hex(8)


def _record_temperature(mcp, site, token, value="3.0", kind="fridge"):
    """Record one temperature as `token` in `site`; return the structured result."""
    result = mcp.tool("record_temperatures", {
        "establishment_id": site.establishment.id,
        "idempotency_key": _key(),
        "records": [{"equipment_id": site.equipment[kind].id, "temperature": value,
                     "unit": "C", "measured_date": "today"}],
    }, token=token)
    assert result["isError"] is False, result
    return result["structuredContent"]["records"][0]


def _error_code(result: dict) -> str:
    assert result.get("isError") is True, result
    return result["structuredContent"]["error"]["code"]


def _governed_row(owner_engine, table: str, org_id: int) -> int:
    with owner_engine.connect() as conn:
        return conn.execute(
            text(f"SELECT id FROM {table} WHERE organization_id = :o AND is_governed ORDER BY id LIMIT 1"),
            {"o": org_id}).scalar_one()


# -- T11 ------------------------------------------------------------------------

def test_T11_other_tenant_is_refused_through_the_tools(mcp, world, token_for, count_rows):
    a_token = token_for(world.a.operator)
    b_token = token_for(world.b.operator)
    b_record = _record_temperature(mcp, world.b, b_token)
    b_before = count_rows("temperature_logs", world.b.tenant.id)
    b_est = world.b.establishment.id

    # Reading tenant B's establishment: refused, same answer as for a nonexistent id.
    denied = mcp.tool("list_temperature_records", {"establishment_id": b_est}, token=a_token)
    assert _error_code(denied) == "ACCESS_DENIED"
    nonexistent = mcp.tool("list_temperature_records", {"establishment_id": 2_000_000_000}, token=a_token)
    assert denied["structuredContent"] == nonexistent["structuredContent"]

    # Writing into tenant B's establishment: refused, nothing stored.
    write = mcp.tool("record_temperatures", {
        "establishment_id": b_est, "idempotency_key": _key(),
        "records": [{"equipment_id": world.b.equipment["fridge"].id, "temperature": "3.0",
                     "unit": "C", "measured_date": "today"}],
    }, token=a_token)
    assert _error_code(write) == "ACCESS_DENIED"

    # Tenant B's equipment id used inside tenant A's own establishment: refused, nothing stored.
    cross = mcp.tool("record_temperatures", {
        "establishment_id": world.a.establishment.id, "idempotency_key": _key(),
        "records": [{"equipment_id": world.b.equipment["fridge"].id, "temperature": "3.0",
                     "unit": "C", "measured_date": "today"}],
    }, token=a_token)
    assert cross["isError"] is True or cross["structuredContent"]["records"] == []
    assert count_rows("temperature_logs", world.b.tenant.id) == b_before

    # Tenant B's record id cannot be corrected by tenant A's manager.
    correction = mcp.tool("correct_record", {
        "establishment_id": world.a.establishment.id, "idempotency_key": _key(),
        "record_type": "temperature", "record_id": b_record["record_id"],
        "reason": "test", "corrected_values": {"temperature": "2.0"},
    }, token=token_for(world.a.manager))
    assert correction["isError"] is True
    assert count_rows("temperature_logs", world.b.tenant.id) == b_before

    # A caller cannot choose the tenant: the schema refuses an organization field.
    response = mcp.call_tool("list_establishments", {"organization_id": world.b.tenant.id}, token=a_token)
    assert "error" in response.json() or response.json()["result"]["isError"] is True


def test_T11_other_tenant_is_refused_by_direct_sql_as_haccp_app(
        mcp, world, token_for, app_engine, tenant_conn):
    b_record = _record_temperature(mcp, world.b, token_for(world.b.operator))
    a_ctx = (world.a.tenant.id, [world.a.establishment.id])
    b_org = world.b.tenant.id

    # SELECT: tenant B's rows are invisible, even when asked for by id and by organization.
    with tenant_conn(app_engine, *a_ctx) as conn:
        by_org = conn.execute(text("SELECT count(*) FROM temperature_logs WHERE organization_id = :o"),
                              {"o": b_org}).scalar_one()
        by_id = conn.execute(text("SELECT count(*) FROM temperature_logs WHERE id = :i"),
                             {"i": b_record["record_id"]}).scalar_one()
        establishments = conn.execute(text("SELECT count(*) FROM establishments WHERE organization_id = :o"),
                                      {"o": b_org}).scalar_one()
    assert (by_org, by_id, establishments) == (0, 0, 0)

    # No tenant context at all: nothing is visible.
    with tenant_conn(app_engine, None) as conn:
        assert conn.execute(text("SELECT count(*) FROM temperature_logs")).scalar_one() == 0

    # UPDATE of tenant B's row touches nothing.
    with tenant_conn(app_engine, *a_ctx) as conn:
        touched = conn.execute(text("UPDATE incidents SET status = status WHERE organization_id = :o"),
                               {"o": b_org}).rowcount
    assert touched == 0

    # INSERT into tenant B's rows is refused by row-level security.
    with pytest.raises(DBAPIError):
        with tenant_conn(app_engine, *a_ctx) as conn:
            conn.execute(text(
                "INSERT INTO temperature_logs (organization_id, location, temperature) "
                "VALUES (:o, 'intrusion', 1.0)"), {"o": b_org})


# -- T20 ------------------------------------------------------------------------

DELETE_WORDS = ("delete", "remove", "purge", "drop", "erase", "destroy")


def test_T20_no_delete_tool_is_exposed(mcp, world, token_for):
    tools = mcp.list_tools(token=token_for(world.admin))
    for tool in tools:
        assert not any(word in tool["name"] for word in DELETE_WORDS), tool["name"]
        assert tool["annotations"]["destructiveHint"] is False, tool["name"]


def test_T20_delete_record_call_is_refused(mcp, world, token_for, count_rows):
    token = token_for(world.a.admin)
    before = count_rows("temperature_logs", world.a.tenant.id)
    response = mcp.call_tool("delete_record", {"record_type": "temperature", "record_id": 1}, token=token)
    body = response.json()
    assert "error" in body or body["result"]["isError"] is True
    assert count_rows("temperature_logs", world.a.tenant.id) == before


def test_T20_update_and_delete_on_governed_rows_fail(mcp, world, token_for, owner_engine,
                                                     app_engine, tenant_conn):
    token = token_for(world.a.operator)
    out_of_range = _record_temperature(mcp, world.a, token, value="9.0")  # opens an incident
    assert out_of_range["incident_id"] is not None
    log_id = out_of_range["record_id"]
    incident_id = out_of_range["incident_id"]
    ctx = (world.a.tenant.id, [world.a.establishment.id])

    attempts = [
        ("UPDATE temperature_logs SET temperature = 1.0 WHERE id = :i", log_id),
        ("DELETE FROM temperature_logs WHERE id = :i", log_id),
        ("UPDATE incidents SET title = 'rewritten' WHERE id = :i", incident_id),
        ("DELETE FROM incidents WHERE id = :i", incident_id),
    ]
    for statement, row_id in attempts:
        with pytest.raises(DBAPIError) as caught:
            with tenant_conn(app_engine, *ctx) as conn:
                conn.execute(text(statement), {"i": row_id})
        assert getattr(caught.value.orig, "pgcode", None) == "HG001", statement

    # The rows are unchanged.
    with owner_engine.connect() as conn:
        temperature, title = (
            conn.execute(text("SELECT temperature FROM temperature_logs WHERE id = :i"), {"i": log_id}).scalar_one(),
            conn.execute(text("SELECT title FROM incidents WHERE id = :i"), {"i": incident_id}).scalar_one(),
        )
    assert float(temperature) == 9.0
    assert title != "rewritten"


@pytest.mark.parametrize("statement", [
    "UPDATE temperature_policies SET min_c = min_c",
    "DELETE FROM temperature_policies",
    "UPDATE audit_events SET organization_id = organization_id",
    "DELETE FROM audit_events",
    "DELETE FROM record_corrections",
    "DELETE FROM corrective_actions",
])
def test_T20_append_only_tables_refuse_update_and_delete(world, app_engine, tenant_conn, statement):
    with pytest.raises(DBAPIError) as caught:
        with tenant_conn(app_engine, world.a.tenant.id, [world.a.establishment.id]) as conn:
            conn.execute(text(statement))
    assert getattr(caught.value.orig, "pgcode", None) == "42501", statement  # insufficient_privilege


# -- T23 ------------------------------------------------------------------------

def _assert_refused(mcp, world, count_rows, token):
    before = count_rows("temperature_logs", world.a.tenant.id)
    listing = mcp.rpc("tools/list", token=token)
    call = mcp.call_tool("record_temperatures", {
        "establishment_id": world.a.establishment.id, "idempotency_key": _key(),
        "records": [{"equipment_id": world.a.equipment["fridge"].id, "temperature": "3.0",
                     "unit": "C", "measured_date": "today"}],
    }, token=token)
    for response in (listing, call):
        assert response.status_code == 401
        assert "bearer" in response.headers["www-authenticate"].lower()
        assert response.json()["error"]["code"] == "AUTH_REQUIRED"
    assert count_rows("temperature_logs", world.a.tenant.id) == before


def test_T23_expired_token_is_refused(mcp, world, token_for, count_rows):
    token = token_for(world.a.operator, now=time.time() - 3600)
    _assert_refused(mcp, world, count_rows, token)


def test_T23_revoked_token_is_refused(mcp, world, token_for, count_rows):
    token = token_for(world.a.operator, revoke=True)
    _assert_refused(mcp, world, count_rows, token)


def test_T23_token_revoked_after_issue_is_refused(mcp, world, token_for, owner_engine, count_rows):
    token = token_for(world.a.operator)
    assert mcp.rpc("tools/list", token=token).status_code == 200
    with owner_engine.begin() as conn:
        conn.execute(text("UPDATE oauth_grants SET revoked_at = now() WHERE user_id = :u AND revoked_at IS NULL"),
                     {"u": world.a.operator.id})
    _assert_refused(mcp, world, count_rows, token)


def test_T23_wrong_audience_token_is_refused(mcp, world, token_service, token_for, owner_engine, count_rows):
    # A real grant, a valid signature and issuer, but the token is meant for another resource.
    other = tokens_module.TokenService(token_service._keys, BASE_URL, BASE_URL + "/another-resource", 900)
    token = _issue_with(other, owner_engine, world.a.operator)
    _assert_refused(mcp, world, count_rows, token)


def test_T23_wrong_signature_token_is_refused(mcp, world, token_for, count_rows):
    valid = token_for(world.a.operator)
    header = jwt.get_unverified_header(valid)
    claims = jwt.decode(valid, options={"verify_signature": False})
    forged = jwt.encode(claims, keys_module.generate_private_key_pem(),
                        algorithm=tokens_module.ALGORITHM, headers={"kid": header["kid"]})
    assert forged != valid
    _assert_refused(mcp, world, count_rows, forged)


def _issue_with(service, owner_engine, user) -> str:
    with owner_engine.begin() as conn:
        grant_id = conn.execute(
            text("INSERT INTO oauth_grants (organization_id, user_id, client_id, scopes) "
                 "VALUES (:o, :u, 'acceptance-client', :s) RETURNING id"),
            {"o": user.organization_id, "u": user.id, "s": " ".join(ALL_SCOPES)}).scalar_one()
    return service.issue_access_token(user_id=user.id, organization_id=user.organization_id,
                                      scopes=ALL_SCOPES, grant_id=str(grant_id))
