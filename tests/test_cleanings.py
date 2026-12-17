"""Pure unit tests for services/cleanings (task 4.8). No database needed.
Req 13.1, 13.2, 13.4, 13.5, 13.6, 14.2, 20.1.
"""
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
from services import cleanings as cl  # noqa: E402
from services.context import Membership, Role, TenantContext  # noqa: E402
from services.errors import ErrorCode, ServiceError  # noqa: E402

SCOPES = frozenset({"haccp.records.write", "haccp.records.read"})


def _ctx(role=Role.OPERATOR, scopes=SCOPES):
    return TenantContext(
        user_id=41, organization_id=1, memberships=(Membership(role, 5),),
        scopes=scopes, tenant_establishment_ids=frozenset({5}),
    )


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def first(self):
        return self.rows[0] if self.rows else None

    def all(self):
        return self.rows

    def one(self):
        return self.rows[0]


class _Uow:
    def __init__(self, ctx, zones, policy=None, tz="Europe/Paris"):
        self.ctx, self.zones, self.policy, self.tz = ctx, zones, policy, tz
        self.inserts = []

    def execute(self, sql, params=None):
        if sql.startswith("SELECT timezone"):
            return _Result([{"timezone": self.tz}])
        if "FROM cleaning_zones" in sql:
            return _Result(self.zones)
        if "FROM cleaning_policies" in sql:
            return _Result([self.policy] if self.policy else [])
        if sql.startswith("INSERT INTO cleaning_records"):
            self.inserts.append(("cleaning_records", params))
            return _Result([(900,)])
        if sql.startswith("INSERT INTO incidents"):
            self.inserts.append(("incidents", params))
            return _Result([(77,)])
        raise AssertionError(f"unexpected statement: {sql}")


@pytest.fixture(autouse=True)
def _no_audit(monkeypatch):
    calls = []
    monkeypatch.setattr(cl, "write_event", lambda *a, **k: calls.append((a, k)))
    return calls


ZONES = [{"id": 3, "name": "Cuisine chaude"}, {"id": 4, "name": "Plonge"}]


def test_compliant_by_name_creates_no_incident():
    uow = _Uow(_ctx(), ZONES, policy={"id": 8, "version": 2})
    out = cl.record_cleaning(
        uow, 5, zone_name="  cuisine   CHAUDE ", measured_date="2024-05-02",
        measured_time="14:30", result="compliant",
    )
    assert [t for t, _ in uow.inserts] == ["cleaning_records"]
    params = uow.inserts[0][1]
    assert params["u"] == 41 and params["z"] == 3 and params["pv"] == 2
    assert params["at"] == datetime(2024, 5, 2, 14, 30, tzinfo=ZoneInfo("Europe/Paris"))
    assert out["persisted"] is True and out["operator_id"] == 41
    assert out["record"]["incident_id"] is None and out["warnings"] == []


def test_non_compliant_creates_linked_incident_same_uow():
    uow = _Uow(_ctx(), ZONES)
    out = cl.record_cleaning(uow, 5, zone_id=4, measured_date="2024-05-02", result="non_compliant")
    assert [t for t, _ in uow.inserts] == ["cleaning_records", "incidents"]
    inc = uow.inserts[1][1]
    assert inc["t"] == "cleaning" and inc["r"] == 900 and inc["e"] == 5
    assert out["record"]["incident_id"] == 77 and out["record"]["corrective_action_required"]
    assert out["record"]["policy_version"] is None
    assert out["warnings"][0]["code"] == "MEASUREMENT_TIME_NOT_PROVIDED"
    assert uow.inserts[0][1]["at"] is None and uow.inserts[0][1]["t"] is None


@pytest.mark.parametrize("kw", [{"zone_id": 99}, {"zone_name": "Chambre froide"}])
def test_unknown_zone_is_not_configured_and_writes_nothing(kw):
    uow = _Uow(_ctx(), ZONES)
    with pytest.raises(ServiceError) as e:
        cl.record_cleaning(uow, 5, measured_date="2024-05-02", result="compliant", **kw)
    assert e.value.code is ErrorCode.MISSING_CONFIGURATION
    assert e.value.details["reason"] == "ZONE_NOT_CONFIGURED"
    assert uow.inserts == []


@pytest.mark.parametrize(
    "kw",
    [
        {"result": "ok", "zone_id": 3},
        {"result": "compliant"},
        {"result": "compliant", "zone_id": 3, "zone_name": "Plonge"},
        {"result": "compliant", "zone_id": 3, "measured_time": "25:99"},
    ],
)
def test_invalid_input_writes_nothing(kw):
    uow = _Uow(_ctx(), ZONES)
    with pytest.raises(ServiceError):
        cl.record_cleaning(uow, 5, measured_date="2024-05-02", **kw)
    assert uow.inserts == []


def test_missing_scope_is_refused():
    uow = _Uow(_ctx(scopes=frozenset({"haccp.records.read"})), ZONES)
    with pytest.raises(ServiceError) as e:
        cl.record_cleaning(uow, 5, zone_id=3, measured_date="2024-05-02", result="compliant")
    assert e.value.code is ErrorCode.ACCESS_DENIED and uow.inserts == []


def test_today_and_yesterday_use_establishment_timezone():
    tz = ZoneInfo("Europe/Paris")
    now = datetime(2024, 5, 1, 23, 30, tzinfo=ZoneInfo("UTC"))  # already May 2 in Paris
    assert cl.parse_measured_date("today", tz, now) == date(2024, 5, 2)
    assert cl.parse_measured_date("yesterday", tz, now) == date(2024, 5, 1)


class _ListUow:
    def __init__(self, ctx):
        self.ctx, self.sql, self.params = ctx, None, None

    def execute(self, sql, params=None):
        self.sql, self.params = sql, params
        return _Result([{"id": 1, "measured_date": date(2024, 5, 2), "result": "compliant"}])


def test_list_uses_effective_view_and_tenant_filter():
    uow = _ListUow(_ctx())
    rows = cl.list_cleaning_records(uow, 5, start_date=date(2024, 5, 1), end_date=date(2024, 5, 31), zone_id=3)
    assert "cleaning_records_effective" in uow.sql and "r.zone_id = :z" in uow.sql
    assert uow.params["o"] == 1 and uow.params["e"] == 5
    assert rows[0]["measured_date"] == "2024-05-02"


def test_list_history_and_bad_period():
    uow = _ListUow(_ctx())
    cl.list_cleaning_records(uow, 5, include_history=True)
    assert "cleaning_records_effective" not in uow.sql
    with pytest.raises(ServiceError):
        cl.list_cleaning_records(uow, 5, start_date=date(2024, 6, 1), end_date=date(2024, 5, 1))


@given(st.sampled_from(["compliant", "non_compliant"]), st.sampled_from([3, 4]))
def test_incident_iff_non_compliant(result, zone_id):
    uow = _Uow(_ctx(), ZONES)
    cl.record_cleaning(uow, 5, zone_id=zone_id, measured_date="2024-05-02", result=result)
    assert ("incidents" in [t for t, _ in uow.inserts]) == (result == "non_compliant")
