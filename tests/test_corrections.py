"""Pure unit tests for services/corrections (task 4.10). No database needed.
Req 18.1 to 18.5, 6.7.
"""
import sys
from datetime import date, time
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
from services import corrections as co  # noqa: E402
from services.context import Membership, Role, TenantContext  # noqa: E402
from services.errors import ErrorCode, ServiceError  # noqa: E402

SCOPES = frozenset({"haccp.records.correct", "haccp.records.read", "haccp.records.write"})


def _ctx(role=Role.MANAGER, scopes=SCOPES):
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


TEMP = {
    "id": 10, "establishment_id": 5, "location": "Frigo 1", "temperature": Decimal("3.00"),
    "equipment_id": "2", "equipment_ref_id": 2, "is_governed": True,
    "measured_date": date(2024, 5, 2), "measured_time": time(9, 0), "measured_at": None,
}
CLEAN = {
    "id": 20, "establishment_id": 5, "zone_id": 3, "area": "Plonge", "result": "non_compliant",
    "observations": "sale", "is_governed": True,
    "measured_date": date(2024, 5, 2), "measured_time": None, "measured_at": None,
}


class _Uow:
    def __init__(self, ctx, original, superseded_by=None, policy=(0, 4, 3)):
        self.ctx, self.original, self.superseded_by, self.policy = ctx, original, superseded_by, policy
        self.log = []

    def execute(self, sql, params=None):
        sql = str(getattr(sql, "text", sql))
        self.log.append((sql.split("(")[0].strip(), params))
        if sql.startswith("SELECT * FROM"):
            return _Result([self.original] if self.original else [])
        if sql.startswith("SELECT id FROM") and "supersedes_id" in sql:
            if self.superseded_by and params["i"] == self.original["id"]:
                return _Result([(self.superseded_by,)])
            return _Result([])
        if sql.startswith("SELECT timezone"):
            return _Result([{"timezone": "Europe/Paris"}])
        if "FROM temperature_policies" in sql:
            lo, hi, v = self.policy
            return _Result([{"id": 6, "equipment_id": 2, "version": v,
                             "min_c": Decimal(lo), "max_c": Decimal(hi)}])
        if "FROM cleaning_policies" in sql:
            return _Result([{"id": 8, "version": 4}])
        if sql.startswith("INSERT INTO temperature_logs") or sql.startswith("INSERT INTO cleaning_records"):
            return _Result([(900,)])
        if sql.startswith("INSERT INTO incidents"):
            return _Result([(77,)])
        if sql.startswith("INSERT INTO record_corrections"):
            return _Result([(5,)])
        raise AssertionError(f"unexpected statement: {sql}")

    def tables_written(self):
        return [name for name, _ in self.log if name.startswith("INSERT")]

    def params_of(self, prefix):
        return next(p for n, p in self.log if n.startswith(prefix))


@pytest.fixture(autouse=True)
def _no_audit(monkeypatch):
    calls = []
    monkeypatch.setattr(co, "write_event", lambda *a, **k: calls.append((a, k)))
    return calls


def test_temperature_correction_links_and_reevaluates_with_current_policy(_no_audit):
    uow = _Uow(_ctx(), TEMP, policy=(0, 4, 3))
    out = co.correct_record(uow, "temperature", 10, " erreur de saisie ", {"temperature": "7.5"})
    ins = uow.params_of("INSERT INTO temperature_logs")
    assert ins["sup"] == 10 and ins["pv"] == 3 and ins["ok"] is False and ins["t"] == Decimal("7.50")
    assert ins["u"] == 41
    corr = uow.params_of("INSERT INTO record_corrections")
    assert corr["orig"] == 10 and corr["new"] == 900 and corr["r"] == "erreur de saisie"
    assert out["record"]["incident_id"] == 77 and out["record"]["supersedes_id"] == 10
    assert _no_audit[0][0][2] == "correct_record"
    assert _no_audit[0][1]["details"] == {"record_type": "temperature", "reason_given": True}


def test_compliant_correction_opens_no_incident_and_original_untouched():
    uow = _Uow(_ctx(), TEMP)
    out = co.correct_record(uow, "temperature", 10, "relecture", {"temperature": 2})
    assert out["record"]["compliant"] is True and out["record"]["incident_id"] is None
    assert not any(n.startswith(("UPDATE", "DELETE")) for n, _ in uow.log)
    assert uow.tables_written() == ["INSERT INTO temperature_logs", "INSERT INTO record_corrections"]


def test_cleaning_correction_to_non_compliant_opens_incident():
    uow = _Uow(_ctx(), {**CLEAN, "result": "compliant"})
    out = co.correct_record(uow, "cleaning", 20, "oubli", {"result": "non_compliant"})
    assert uow.params_of("INSERT INTO cleaning_records")["sup"] == 20
    assert uow.params_of("INSERT INTO cleaning_records")["pv"] == 4
    assert uow.params_of("INSERT INTO incidents")["t"] == "cleaning"
    assert out["record"]["incident_id"] == 77


@pytest.mark.parametrize("reason", [None, "", "   ", 5])
def test_reason_required_writes_nothing(reason):
    uow = _Uow(_ctx(), TEMP)
    with pytest.raises(ServiceError) as e:
        co.correct_record(uow, "temperature", 10, reason, {"temperature": 2})
    assert e.value.code is ErrorCode.CONFIRMATION_REQUIRED
    assert e.value.details["reason"] == "REASON_REQUIRED"
    assert uow.log == []


def test_superseded_record_is_not_effective_and_names_the_head():
    uow = _Uow(_ctx(), TEMP, superseded_by=11)
    with pytest.raises(ServiceError) as e:
        co.correct_record(uow, "temperature", 10, "x", {"temperature": 2})
    assert e.value.code is ErrorCode.CONFIRMATION_REQUIRED
    assert e.value.details["reason"] == "NOT_EFFECTIVE_RECORD"
    assert e.value.details["effective_record_id"] == 11
    assert uow.tables_written() == []


def test_ungoverned_record_cannot_be_corrected():
    uow = _Uow(_ctx(), {**TEMP, "is_governed": False})
    with pytest.raises(ServiceError) as e:
        co.correct_record(uow, "temperature", 10, "x", {"temperature": 2})
    assert e.value.details["reason"] == "NOT_EFFECTIVE_RECORD" and uow.tables_written() == []


def test_unknown_record_and_operator_role_are_refused():
    with pytest.raises(ServiceError) as e:
        co.correct_record(_Uow(_ctx(), None), "temperature", 10, "x", {"temperature": 2})
    assert e.value.code is ErrorCode.ACCESS_DENIED
    uow = _Uow(_ctx(Role.OPERATOR), TEMP)
    with pytest.raises(ServiceError) as e:
        co.correct_record(uow, "temperature", 10, "x", {"temperature": 2})
    assert e.value.code is ErrorCode.ACCESS_DENIED and uow.tables_written() == []


@pytest.mark.parametrize("values", [{}, {"location": "x"}, {"temperature": "abc"}])
def test_invalid_corrected_values_write_nothing(values):
    uow = _Uow(_ctx(), TEMP)
    with pytest.raises(ServiceError):
        co.correct_record(uow, "temperature", 10, "x", values)
    assert uow.tables_written() == []


@given(st.decimals(min_value=Decimal("-50"), max_value=Decimal("50"), places=2))
def test_incident_iff_corrected_value_outside_policy(value):
    uow = _Uow(_ctx(), TEMP, policy=(0, 4, 3))
    out = co.correct_record(uow, "temperature", 10, "x", {"temperature": value})
    assert (out["record"]["incident_id"] is not None) == (not (0 <= value <= 4))
    assert uow.params_of("INSERT INTO temperature_logs")["sup"] == 10
