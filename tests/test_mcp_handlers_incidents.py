"""Unit tests for remote_mcp.handlers_incidents (task 7.7). Fakes only, no database.

Req 8.1, 14.4, 15.1, 15.3, 16.6, 16.8, 17.1, 18.2, 19.2.
"""
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from hypothesis import given, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))

from remote_mcp import handlers_incidents as h  # noqa: E402
from remote_mcp.registry import TOOL_REGISTRY  # noqa: E402
from services.context import Membership, Role, TenantContext  # noqa: E402
from services.errors import ErrorCode, ServiceError  # noqa: E402

CTX = TenantContext(
    user_id=1, organization_id=1, memberships=(Membership(Role.MANAGER, 5),),
    scopes=frozenset({"haccp.audit.read"}), tenant_establishment_ids=frozenset({5}),
)
TOOLS = ["list_incidents", "record_corrective_action", "close_incident", "get_daily_status",
         "get_missing_controls", "correct_record", "export_register", "get_audit_history"]


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def all(self):
        return self.rows


class _Uow:
    def __init__(self, rows=()):
        self.ctx = CTX
        self.rows = list(rows)
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        n = params["n"]
        s = params.get("s")
        rows = [r for r in self.rows if s is None or r["seq"] < s]
        return _Result(rows[:n])


def _events(n):
    return [{"seq": i, "action": "x", "occurred_at": datetime(2025, 1, 1, tzinfo=timezone.utc)}
            for i in range(n, 0, -1)]


def test_all_eight_tools_wired_and_resolvable():
    for name in TOOLS:
        assert callable(TOOL_REGISTRY[name].resolve_handler())


def test_list_incidents_paginates(monkeypatch):
    rows = [{"id": i} for i in range(450)]
    monkeypatch.setattr(h._incidents, "list_incidents", lambda uow, e, **kw: rows)
    first = h.list_incidents(None, CTX, {}, 5)
    assert len(first["incidents"]) == 200 and first["next_cursor"]
    second = h.list_incidents(None, CTX, {"cursor": first["next_cursor"]}, 5)
    third = h.list_incidents(None, CTX, {"cursor": second["next_cursor"]}, 5)
    assert third["incidents"][0]["id"] == 400 and len(third["incidents"]) == 50
    assert third["next_cursor"] is None


def test_page_size_capped_at_200():
    assert h.page_size({"limit": 5000}) == 200
    assert h.page_size({"limit": 0}) == 1


def test_bad_cursor_rejected():
    with pytest.raises(ServiceError) as e:
        h.list_incidents(None, CTX, {"cursor": "!!notbase64"}, 5)
    assert e.value.code is ErrorCode.MISSING_CONFIGURATION


def test_audit_history_cursor_pages_without_overlap():
    uow = _Uow(_events(250))
    p1 = h.get_audit_history(uow, CTX, {}, 5)
    assert len(p1["events"]) == 200 and p1["next_cursor"]
    p2 = h.get_audit_history(uow, CTX, {"cursor": p1["next_cursor"]}, 5)
    assert [e["seq"] for e in p2["events"]] == list(range(50, 0, -1))
    assert p2["next_cursor"] is None


def test_audit_history_denied_for_operator():
    ctx = TenantContext(
        user_id=2, organization_id=1, memberships=(Membership(Role.OPERATOR, 5),),
        scopes=frozenset({"haccp.audit.read"}), tenant_establishment_ids=frozenset({5}),
    )
    with pytest.raises(ServiceError) as e:
        h.get_audit_history(_Uow(), ctx, {}, 5)
    assert e.value.code is ErrorCode.ACCESS_DENIED


def test_corrective_action_parses_timestamp(monkeypatch):
    seen = {}

    def fake(uow, iid, desc, disp, at, **kw):
        seen.update(iid=iid, at=at, kw=kw)
        return {"corrective_action_id": 9, "incident_id": iid}

    monkeypatch.setattr(h._incidents, "record_corrective_action", fake)
    out = h.record_corrective_action(None, CTX, {
        "incident_id": 3, "description": "d", "product_disposition": "DISCARDED",
        "performed_at": "2025-03-14T10:00:00Z"}, 5)
    assert out["corrective_action_id"] == 9 and seen["at"].tzinfo is not None


def test_close_incident_adds_incident_id(monkeypatch):
    monkeypatch.setattr(h._incidents, "close_incident",
                        lambda uow, iid, t, **kw: {"id": iid, "status": "closed"})
    out = h.close_incident(None, CTX, {"incident_id": 4, "verification_record_id": 1}, 5)
    assert out["incident_id"] == 4 and out["status"] == "closed"


def test_export_uses_own_transactions(monkeypatch):
    seen = {}

    def fake(ctx, est, rt, s, e, fmt, **kw):
        seen.update(est=est, s=s, e=e, fmt=fmt)
        return {"delivery": "inline", "format": fmt}

    monkeypatch.setattr(h._exports, "export_register", fake)
    out = h.export_register(_Uow(), CTX, {"register_type": "incidents", "start_date": "2025-01-01",
                                          "end_date": "2025-01-31", "format": "csv"}, 5)
    assert out["delivery"] == "inline" and seen["s"].isoformat() == "2025-01-01"


def test_export_bad_date():
    with pytest.raises(ServiceError):
        h.export_register(_Uow(), CTX, {"register_type": "incidents", "start_date": "nope",
                                        "end_date": "2025-01-31", "format": "csv"}, 5)


@given(st.dictionaries(st.sampled_from(["o", "s"]), st.integers(min_value=0, max_value=10**9)))
def test_cursor_roundtrip(payload):
    assert h.decode_cursor(h.encode_cursor(payload)) == payload
