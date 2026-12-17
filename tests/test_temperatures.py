"""Pure unit tests for services/temperatures (task 4.7). No database needed.
Req 11.1-11.13, 12.2, 12.4, 14.2, 21.1-21.4.
"""
import sys
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
from services import temperatures as T  # noqa: E402
from services.context import Membership, Role, TenantContext  # noqa: E402
from services.errors import ErrorCode, ServiceError  # noqa: E402

SCOPES = frozenset({"haccp.records.write", "haccp.records.read"})
NOW = datetime(2025, 3, 14, 23, 30, tzinfo=timezone.utc)  # 00:30 on 15 March in Paris


def _ctx(role=Role.OPERATOR):
    return TenantContext(
        user_id=41, organization_id=1, memberships=(Membership(role, 12),),
        scopes=SCOPES, tenant_establishment_ids=frozenset({12}),
    )


class _R:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def first(self):
        return self.rows[0] if self.rows else None

    def one(self):
        assert len(self.rows) == 1
        return self.rows[0]

    def all(self):
        return self.rows


class FakeUow:
    EQUIPMENT = [
        {"id": 5, "name": "Congélateur 1"},
        {"id": 6, "name": "Frigo légumes"},
        {"id": 7, "name": "Frigo viande"},
    ]
    ALIASES = [{"equipment_id": 5, "alias": "Grand froid"}]

    def __init__(self, ctx=None, policies=None, tz="Europe/Paris"):
        self.ctx = ctx or _ctx()
        self.tz = tz
        # equipment id -> (min, max)
        self.policies = policies if policies is not None else {
            5: ("-25", "-18"), 6: ("0", "4"), 7: ("0", "4")}
        self.statements = []
        self.inserts = []
        self._ids = {"temperature_logs": 9000, "incidents": 70}

    def execute(self, sql, params=None):
        s = str(sql)
        self.statements.append((s, params))
        if s.startswith("SELECT timezone"):
            return _R([{"timezone": self.tz}])
        if s.startswith("SELECT now()"):
            return _R([(NOW,)])
        if "FROM equipment_aliases" in s:
            return _R(self.ALIASES)
        if "FROM equipment " in s:
            return _R(self.EQUIPMENT)
        if "FROM temperature_policies" in s:
            p = self.policies.get(params["equipment_id"])
            if p is None:
                return _R([])
            return _R([{"id": 100 + params["equipment_id"], "equipment_id": params["equipment_id"],
                        "version": 3, "min_c": Decimal(p[0]), "max_c": Decimal(p[1])}])
        if "pg_advisory_xact_lock" in s:
            return _R([(None,)])
        if "FROM audit_events" in s:
            return _R([])
        if s.startswith("INSERT INTO"):
            table = s.split()[2]
            self.inserts.append((table, params))
            if table in self._ids:
                self._ids[table] += 1
                return _R([(self._ids[table],)])
            return _R([])
        if s.startswith("SELECT id, establishment_id"):
            return _R([])
        raise AssertionError(f"unexpected statement: {s}")

    def table(self, name):
        return [p for t, p in self.inserts if t == name]


def rec(**kw):
    return {"equipment_id": 6, "temperature": "3.5", "unit": "C", **kw}


# ----------------------------------------------------------------- parse_temperature


@pytest.mark.parametrize("bad", ["abc", "NaN", "Infinity", "-Infinity", "1000", "-999.99001",
                                 "1.234", True, [], {}])
def test_parse_temperature_rejects(bad):
    with pytest.raises(ServiceError) as e:
        T.parse_temperature(bad)
    assert e.value.code is ErrorCode.INVALID_TEMPERATURE


def test_parse_temperature_unit_must_be_c():
    with pytest.raises(ServiceError) as e:
        T.parse_temperature(3, "F")
    assert e.value.code is ErrorCode.INVALID_TEMPERATURE


@pytest.mark.parametrize("raw,expected", [("-18", "-18.00"), (4, "4.00"), (3.5, "3.50"),
                                          ("999.99", "999.99"), ("-999.99", "-999.99"),
                                          ("3,5", "3.50"), ("-4.00", "-4.00")])
def test_parse_temperature_accepts(raw, expected):
    assert T.parse_temperature(raw) == Decimal(expected)


@given(st.decimals(min_value=Decimal("-999.99"), max_value=Decimal("999.99"), places=2))
def test_property_two_decimal_values_in_range_are_stored_as_stated(d):
    """**Validates: Requirements 11.9, 12.4**"""
    assert T.parse_temperature(d) == d


@given(st.decimals(min_value=Decimal("1000"), max_value=Decimal("1e9"), places=2),
       st.sampled_from([1, -1]))
def test_property_values_above_limit_rejected(d, sign):
    """**Validates: Requirements 11.9**"""
    with pytest.raises(ServiceError):
        T.parse_temperature(d * sign)


# ----------------------------------------------------------------- equipment resolution


def test_resolve_by_id_unknown():
    with pytest.raises(ServiceError) as e:
        T.resolve_equipment(FakeUow.EQUIPMENT, equipment_id=99)
    assert e.value.code is ErrorCode.EQUIPMENT_NOT_FOUND


def test_resolve_exact_name_beats_subset():
    eq = [{"id": 1, "name": "Frigo", "aliases": []}, {"id": 2, "name": "Frigo légumes", "aliases": []}]
    assert T.resolve_equipment(eq, equipment_name="frigo")["id"] == 1


def test_resolve_alias_exact():
    eq = [dict(c, aliases=["Grand froid"] if c["id"] == 5 else []) for c in FakeUow.EQUIPMENT]
    assert T.resolve_equipment(eq, equipment_name="GRAND  froid")["id"] == 5


def test_resolve_word_subset_ambiguous():
    with pytest.raises(ServiceError) as e:
        T.resolve_equipment(FakeUow.EQUIPMENT, equipment_name="frigo")
    assert e.value.code is ErrorCode.AMBIGUOUS_EQUIPMENT
    assert {c["id"] for c in e.value.details["candidates"]} == {6, 7}


def test_resolve_word_subset_unique_and_not_found():
    assert T.resolve_equipment(FakeUow.EQUIPMENT, equipment_name="frigo viande")["id"] == 7
    with pytest.raises(ServiceError) as e:
        T.resolve_equipment(FakeUow.EQUIPMENT, equipment_name="four")
    assert e.value.code is ErrorCode.EQUIPMENT_NOT_FOUND


def test_resolve_needs_exactly_one_reference():
    for kw in ({}, {"equipment_id": 5, "equipment_name": "x"}):
        with pytest.raises(ServiceError) as e:
            T.resolve_equipment(FakeUow.EQUIPMENT, **kw)
        assert e.value.code is ErrorCode.CONFIRMATION_REQUIRED


# ----------------------------------------------------------------- record_temperatures


def test_compliant_record_with_time():
    uow = FakeUow()
    out = T.record_temperatures(uow, 12, [rec(measured_date="2025-03-14", measured_time="08:30")])
    r = out["records"][0]
    assert out["status"] == "committed" and out["persisted"] is False
    assert out["operator_id"] == 41
    assert r["compliant"] is True and r["deviation"] == 0.0 and r["incident_id"] is None
    assert out["warnings"] == []
    row = uow.table("temperature_logs")[0]
    assert row["ma"] == datetime(2025, 3, 14, 7, 30, tzinfo=timezone.utc)  # Paris is UTC+1
    assert row["mt"] == time(8, 30) and row["u"] == 41 and row["pv"] == 3
    assert uow.table("incidents") == []
    assert len(uow.table("audit_events")) == 1
    assert any("now()" in s and "INSERT INTO temperature_logs" in s for s, _ in uow.statements)


def test_missing_time_leaves_measured_at_null_with_warning():
    uow = FakeUow()
    out = T.record_temperatures(uow, 12, [rec()])
    row = uow.table("temperature_logs")[0]
    assert row["mt"] is None and row["ma"] is None
    assert out["warnings"] == [{"code": "MEASUREMENT_TIME_NOT_PROVIDED", "equipment_id": 6}]


def test_today_and_yesterday_use_establishment_timezone():
    uow = FakeUow()
    T.record_temperatures(uow, 12, [rec(measured_date="today"), rec(measured_date="yesterday")])
    assert [p["md"] for p in uow.table("temperature_logs")] == [date(2025, 3, 15), date(2025, 3, 14)]
    uow = FakeUow(tz="UTC")
    T.record_temperatures(uow, 12, [rec(measured_date="today")])
    assert uow.table("temperature_logs")[0]["md"] == date(2025, 3, 14)


def test_non_compliant_creates_incident_in_same_call():
    uow = FakeUow()
    out = T.record_temperatures(uow, 12, [
        {"equipment_name": "congélateur 1", "temperature": -4, "unit": "C"}])
    r = out["records"][0]
    assert r["compliant"] is False and r["violated_limit"] == "max" and r["deviation"] == 14.0
    assert r["incident_id"] == 71 and r["corrective_action_required"] is True
    inc = uow.table("incidents")[0]
    assert inc["t"] == "temperature" and inc["r"] == 9001 and inc["dev"] == Decimal("14.00")
    audit = uow.table("audit_events")[0]
    assert '"incident_count": 1' in audit["details"]


def test_skipped_entry_and_all_skipped():
    uow = FakeUow()
    out = T.record_temperatures(uow, 12, [rec(), {"equipment_id": 5, "temperature": None}])
    assert len(out["records"]) == 1
    assert out["skipped"] == [{"index": 1, "equipment_id": 5, "reason": "TEMPERATURE_MISSING"}]

    uow = FakeUow()
    out = T.record_temperatures(uow, 12, [{"equipment_id": 5, "temperature": ""}])
    assert out["status"] == "not_recorded" and out["persisted"] is False
    assert uow.inserts == []


def test_missing_policy_aborts_with_nothing_written():
    uow = FakeUow(policies={6: ("0", "4")})
    with pytest.raises(ServiceError) as e:
        T.record_temperatures(uow, 12, [rec(), {"equipment_id": 5, "temperature": -20}])
    assert e.value.code is ErrorCode.MISSING_CONFIGURATION
    assert e.value.details["equipment"] == "Congélateur 1"
    assert uow.inserts == []


def test_one_invalid_entry_aborts_whole_call():
    uow = FakeUow()
    with pytest.raises(ServiceError) as e:
        T.record_temperatures(uow, 12, [rec(), rec(temperature="NaN")])
    assert e.value.code is ErrorCode.INVALID_TEMPERATURE
    assert uow.inserts == []


def test_ambiguous_name_writes_nothing():
    uow = FakeUow()
    with pytest.raises(ServiceError) as e:
        T.record_temperatures(uow, 12, [{"equipment_name": "frigo", "temperature": 3}])
    assert e.value.code is ErrorCode.AMBIGUOUS_EQUIPMENT
    assert uow.inserts == []


def test_operator_field_rejected_and_scope_enforced():
    with pytest.raises(ServiceError):
        T.record_temperatures(FakeUow(), 12, [rec(operator_id=3)])
    ctx = TenantContext(user_id=1, organization_id=1, memberships=(Membership(Role.OPERATOR, 12),),
                        scopes=frozenset(), tenant_establishment_ids=frozenset({12}))
    with pytest.raises(ServiceError) as e:
        T.record_temperatures(FakeUow(ctx), 12, [rec()])
    assert e.value.code is ErrorCode.ACCESS_DENIED


def test_mark_persisted():
    assert T.mark_persisted({"status": "committed", "persisted": False})["persisted"] is True
    assert T.mark_persisted({"status": "not_recorded", "persisted": False})["persisted"] is False


@settings(max_examples=50)
@given(st.decimals(min_value=Decimal("-999.99"), max_value=Decimal("999.99"), places=2))
def test_property_compliance_matches_inclusive_limits(d):
    """**Validates: Requirements 11.8, 12.4, 14.2**"""
    uow = FakeUow()
    out = T.record_temperatures(uow, 12, [{"equipment_id": 6, "temperature": d}])
    r = out["records"][0]
    assert r["temperature"] == float(d)
    assert r["compliant"] == (Decimal("0") <= d <= Decimal("4"))
    assert (r["incident_id"] is not None) == (not r["compliant"])
    assert len(uow.table("audit_events")) == 1


# ----------------------------------------------------------------- list_temperature_records


def test_list_filters_by_period_and_equipment():
    uow = FakeUow()
    uow.execute_orig = uow.execute

    def execute(sql, params=None):
        s = str(sql)
        if s.startswith("SELECT id, establishment_id, equipment_ref_id"):
            uow.statements.append((s, params))
            return _R([{"id": 1, "temperature": Decimal("3.50"), "measured_date": date(2025, 3, 14)}])
        return uow.execute_orig(sql, params)

    uow.execute = execute
    out = T.list_temperature_records(uow, 12, start_date=date(2025, 3, 1), end_date=date(2025, 3, 31),
                                     equipment_name="frigo légumes")
    sql, params = uow.statements[-1]
    assert "temperature_records_effective" in sql
    assert "measured_date >= :d0" in sql and "measured_date <= :d1" in sql
    assert params["q"] == 6 and params["d0"] == date(2025, 3, 1)
    assert out == [{"id": 1, "temperature": 3.5, "measured_date": "2025-03-14"}]


def test_list_rejects_reversed_period():
    with pytest.raises(ServiceError):
        T.list_temperature_records(FakeUow(), 12, start_date=date(2025, 3, 2), end_date=date(2025, 3, 1))
