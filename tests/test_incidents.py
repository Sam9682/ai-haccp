"""Pure unit tests for services/incidents (task 4.9). No database needed.
Req 14.6, 15.3, 15.4, 15.5, 15.6.
"""
import sys
from pathlib import Path

import pytest
from hypothesis import given, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
from services import incidents as inc  # noqa: E402
from services.context import Membership, Role, TenantContext  # noqa: E402
from services.errors import ErrorCode, ServiceError  # noqa: E402

ALL = {"haccp.incidents.read", "haccp.incidents.write"}


def _ctx(role):
    return TenantContext(
        user_id=1, organization_id=1, memberships=(Membership(role, 5),),
        scopes=frozenset(ALL), tenant_establishment_ids=frozenset({5}),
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


class _ScriptedUow:
    """Answers SELECTs from fixed data and records every statement."""

    def __init__(self, ctx, incident, actions, verification_ok):
        self.ctx, self.incident, self.actions = ctx, incident, actions
        self.verification_ok = verification_ok
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append(sql)
        if sql.startswith("SELECT 1 FROM"):
            return _Result([(1,)] if self.verification_ok else [])
        if "FROM corrective_actions" in sql:
            return _Result(self.actions)
        if "FROM incidents" in sql:
            return _Result([self.incident])
        raise AssertionError(f"unexpected statement: {sql}")


INCIDENT = {"id": 7, "establishment_id": 5, "source_record_type": "temperature",
            "status": "open"}
ACTION = {"id": 1, "product_disposition": "DISCARDED",
          "verification_record_type": "temperature", "verification_record_id": 9}


def test_operator_cannot_close():
    uow = _ScriptedUow(_ctx(Role.OPERATOR), INCIDENT, [ACTION], True)
    with pytest.raises(ServiceError) as e:
        inc.close_incident(uow, 7)
    assert e.value.code is ErrorCode.ACCESS_DENIED
    assert not any(s.startswith("UPDATE") for s in uow.statements)


@pytest.mark.parametrize(
    "actions,ok,missing",
    [
        ([], False, ["corrective_action", "product_disposition", "verification_record"]),
        ([{**ACTION, "product_disposition": "  "}], True, ["product_disposition"]),
        ([ACTION], False, ["verification_record"]),
    ],
)
def test_close_reports_missing_and_stays_open(actions, ok, missing):
    uow = _ScriptedUow(_ctx(Role.MANAGER), INCIDENT, actions, ok)
    with pytest.raises(ServiceError) as e:
        inc.close_incident(uow, 7)
    assert e.value.code is ErrorCode.CONFIRMATION_REQUIRED
    assert e.value.details["missing"] == missing
    assert not any(s.startswith("UPDATE") for s in uow.statements)


def test_unknown_incident_is_not_accessible():
    uow = _ScriptedUow(_ctx(Role.MANAGER), None, [], False)
    uow.incident = None
    uow.execute = lambda sql, params=None: _Result([])
    with pytest.raises(ServiceError) as e:
        inc.close_incident(uow, 99)
    assert e.value.details["reason"] == "RESOURCE_NOT_ACCESSIBLE"


def test_closed_incident_is_returned_unchanged():
    uow = _ScriptedUow(_ctx(Role.MANAGER), {**INCIDENT, "status": "closed"}, [], False)
    assert inc.close_incident(uow, 7)["already_closed"] is True


@given(
    dispositions=st.lists(st.one_of(st.none(), st.text(max_size=5)), max_size=4),
    verified=st.booleans(),
)
def test_closure_missing_empty_iff_all_prerequisites(dispositions, verified):
    actions = [{"product_disposition": d} for d in dispositions]
    has_disp = any((d or "").strip() for d in dispositions)
    assert (inc.closure_missing(actions, verified) == []) == (has_disp and verified)
