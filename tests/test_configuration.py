"""Unit tests for services/configuration (task 4.6). No database needed.

A small scripted unit of work answers SQL by substring, so the service logic (permissions,
normalization, versioning, confirmation) runs for real. Req 1.4, 1.5, 9.4, 9.9, 9.12,
10.1-10.6, 6.7, 6.9.
"""
import sys
from pathlib import Path

import pytest
from hypothesis import given, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
from services import configuration as cfg  # noqa: E402
from services.context import Membership, Role, SCOPES, TenantContext  # noqa: E402
from services.errors import ErrorCode, ServiceError  # noqa: E402


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def first(self):
        return self.rows[0] if self.rows else None

    def all(self):
        return list(self.rows)

    def scalar(self):
        if not self.rows:
            return None
        r = self.rows[0]
        return r if not isinstance(r, dict) else next(iter(r.values()))


class FakeUow:
    """rules: list of (sql substring, rows or callable(params) -> rows). First match wins."""

    def __init__(self, rules=()):
        self.rules = list(rules)
        self.calls = []

    def execute(self, statement, params=None):
        sql = str(statement)
        self.calls.append((sql, params or {}))
        for needle, rows in self.rules:
            if needle in sql:
                return _Result(rows(params or {}) if callable(rows) else rows)
        return _Result([])

    def sql_with(self, needle):
        return [(s, p) for s, p in self.calls if needle in s]


def ctx(role, *, wide=True, can_export=False):
    return TenantContext(
        user_id=7, organization_id=1,
        memberships=(Membership(role, None if wide else 10, can_export),),
        scopes=SCOPES, tenant_establishment_ids=frozenset({10}),
    )


EST = ("FROM establishments WHERE id", [{"id": 10, "name": "Resto", "timezone": "Europe/Paris"}])


def test_normalize_nfkd_lower_whitespace():
    assert cfg.normalize_name("Cong\u00e9lateur") == "conge\u0301lateur"  # NFKD keeps the accent as a mark
    assert cfg.normalize_name("  FRIGO   \n Bar ") == "frigo bar"
    assert cfg.normalize_name("\uff26rigo") == "frigo"  # NFKD folds the full-width F


@given(st.text(max_size=40))
def test_normalize_is_idempotent(s):
    once = cfg.normalize_name(s)
    assert cfg.normalize_name(once) == once and "  " not in once


@pytest.mark.parametrize("call", [
    lambda u, c: cfg.register_equipment(u, c, 10, "Frigo"),
    lambda u, c: cfg.configure_establishment(u, c, 10, thresholds=[{"equipment_id": 1, "max_c": "4"}]),
    lambda u, c: cfg.configure_establishment(u, c, 10, schedule={"working_days": [1]}),
    lambda u, c: cfg.configure_cleaning_zone(u, c, 10, name="Cuisine"),
    lambda u, c: cfg.confirm_legacy_ranges(u, c, 10, ["frozen"], True),
    lambda u, c: cfg.create_establishment(u, c, "Autre"),
])
def test_operator_is_refused_before_any_query(call):
    uow = FakeUow()
    with pytest.raises(ServiceError) as e:
        call(uow, ctx(Role.OPERATOR))
    assert e.value.code is ErrorCode.ACCESS_DENIED and uow.calls == []


def test_manager_cannot_use_operators_section_or_create_establishment():
    for call in (
        lambda u: cfg.configure_establishment(u, ctx(Role.MANAGER), 10, operators=[{"username": "a@b.c"}]),
        lambda u: cfg.create_establishment(u, ctx(Role.MANAGER), "Autre"),
    ):
        uow = FakeUow()
        with pytest.raises(ServiceError) as e:
            call(uow)
        assert e.value.code is ErrorCode.ACCESS_DENIED and uow.calls == []


def test_register_equipment_duplicate_is_ambiguous():
    uow = FakeUow([EST, ("e.name_norm = ANY", [{"id": 5, "name": "Frigo bar"}])])
    with pytest.raises(ServiceError) as e:
        cfg.register_equipment(uow, ctx(Role.MANAGER), 10, "FRIGO  Bar", aliases=["bar"])
    assert e.value.code is ErrorCode.AMBIGUOUS_EQUIPMENT
    assert e.value.details["candidates"] == [{"id": 5, "name": "Frigo bar"}]
    assert not uow.sql_with("INSERT INTO equipment")
    conflict_params = uow.sql_with("ANY(:n)")[0][1]
    assert conflict_params["n"] == ["frigo bar", "bar"]


def test_register_equipment_inserts_normalized_name_and_deduped_aliases():
    uow = FakeUow([EST, ("INSERT INTO equipment (", [{"id": 42}])])
    out = cfg.register_equipment(uow, ctx(Role.MANAGER), 10, "Frigo Bar", type="refrigerated",
                                 aliases=["frigo bar", "Bar", " bar ", "Frigo  Bar"])
    assert out["id"] == 42 and out["aliases"] == ["Bar"]
    assert uow.sql_with("INSERT INTO equipment (")[0][1]["nn"] == "frigo bar"
    assert len(uow.sql_with("INSERT INTO equipment_aliases")) == 1
    assert uow.sql_with("INSERT INTO audit_events")


def test_threshold_entry_creates_new_confirmed_version_with_user():
    uow = FakeUow([
        EST,
        ("FROM equipment WHERE id", [{"id": 3, "establishment_id": 10, "name": "F", "name_norm": "f",
                                       "type": None, "active": True}]),
        ("MAX(version)", [{"v": 2}]),
        ("INSERT INTO temperature_policies", [{"id": 99}]),
    ])
    out = cfg.configure_establishment(
        uow, ctx(Role.MANAGER), 10, thresholds=[{"equipment_id": 3, "min_c": "-25", "max_c": -18}])
    assert out["applied"]["thresholds"] == [{"equipment_id": 3, "policy_id": 99, "version": 3}]
    sql, p = uow.sql_with("INSERT INTO temperature_policies")[0]
    assert "'confirmed'" in sql and "confirmed_by" in sql and "now()" in sql
    assert p["u"] == 7 and str(p["lo"]) == "-25" and str(p["hi"]) == "-18"
    assert not uow.sql_with("UPDATE temperature_policies")


@pytest.mark.parametrize("entry", [
    {"equipment_id": 3, "min_c": "5", "max_c": "4"},
    {"equipment_id": 3},
    {"equipment_id": 3, "max_c": "abc"},
    {"equipment_id": 3, "max_c": "1.234"},
    {"equipment_id": 3, "max_c": "1000"},
    {"equipment_id": 3, "max_c": "NaN"},
])
def test_invalid_threshold_is_rejected_without_write(entry):
    uow = FakeUow([EST])
    with pytest.raises(ServiceError) as e:
        cfg.configure_establishment(uow, ctx(Role.MANAGER), 10, thresholds=[entry])
    assert e.value.code is ErrorCode.INVALID_TEMPERATURE
    assert not uow.sql_with("INSERT INTO temperature_policies")


LEGACY = ("FROM user_temperature_ranges", [{
    "refrigerated_min": "0.00", "refrigerated_max": "4.00", "frozen_min": None, "frozen_max": None,
    "ambient_min": "15.00", "ambient_max": "25.00",
    "refrigerated_unconfirmed": True, "frozen_unconfirmed": False, "ambient_unconfirmed": False}])


def test_confirm_without_flag_requires_confirmation_and_changes_nothing():
    uow = FakeUow([LEGACY])
    with pytest.raises(ServiceError) as e:
        cfg.confirm_legacy_ranges(uow, ctx(Role.MANAGER), 10, ["refrigerated"], confirmed=False)
    assert e.value.code is ErrorCode.CONFIRMATION_REQUIRED
    assert e.value.details["values"] == [{"category": "refrigerated", "min_c": "0.00", "max_c": "4.00"}]
    assert not uow.sql_with("UPDATE") and not uow.sql_with("INSERT")


def test_confirm_with_flag_updates_row_and_creates_legacy_policies():
    uow = FakeUow([
        LEGACY,
        ("SELECT e.id FROM equipment e", [{"id": 3}]),
        ("MAX(version)", [{"v": 0}]),
        ("INSERT INTO temperature_policies", [{"id": 50}]),
    ])
    out = cfg.confirm_legacy_ranges(uow, ctx(Role.CLIENT_ADMIN), 10, ["refrigerated", "frozen"], True)
    assert out["confirmed_categories"] == ["refrigerated"]  # frozen is not pending
    assert out["policies_created"] == [{"equipment_id": 3, "policy_id": 50, "category": "refrigerated"}]
    upd, p = uow.sql_with("UPDATE user_temperature_ranges")[0]
    assert "refrigerated_unconfirmed = false" in upd and "confirmed_at = now()" in upd and p["u"] == 7
    assert "legacy_confirmed" in uow.sql_with("INSERT INTO temperature_policies")[0][0]


def test_operators_section_attaches_existing_user_only():
    uow = FakeUow([EST, ("FROM users WHERE", [{"id": 21}])])
    out = cfg.configure_establishment(
        uow, ctx(Role.CLIENT_ADMIN), 10, operators=[{"email": "Cook@Resto.fr", "role": "operator"}])
    assert out["applied"]["operators"] == [{"user_id": 21, "role": "operator", "can_export": False}]
    assert not uow.sql_with("INSERT INTO users")
    assert uow.sql_with("INSERT INTO memberships")

    missing = FakeUow([EST])
    with pytest.raises(ServiceError) as e:
        cfg.configure_establishment(missing, ctx(Role.CLIENT_ADMIN), 10, operators=[{"username": "x@y.z"}])
    assert e.value.code is ErrorCode.ACCESS_DENIED


def test_get_config_lists_pending_legacy_and_hides_memberships_from_operator():
    rules = [EST, LEGACY]
    mgr = cfg.get_config(FakeUow(rules), ctx(Role.MANAGER), 10)
    assert [p["category"] for p in mgr["legacy_ranges_pending_confirmation"]] == ["refrigerated"]
    assert "memberships" in mgr
    op = cfg.get_config(FakeUow(rules), ctx(Role.OPERATOR), 10)
    assert "memberships" not in op


def test_create_establishment_checks_timezone_and_extends_rls_setting():
    with pytest.raises(ServiceError):
        cfg.create_establishment(FakeUow(), ctx(Role.CLIENT_ADMIN), "X", "Mars/Base")
    uow = FakeUow([("INSERT INTO establishments", [{"id": 11}])])
    out = cfg.create_establishment(uow, ctx(Role.CLIENT_ADMIN), "Nouveau")
    assert out == {"id": 11, "name": "Nouveau", "timezone": "Europe/Paris"}
    setting = uow.sql_with("set_config('app.establishment_ids'")[0][1]["e"]
    assert setting == "10,11"


def test_cleaning_zone_policy_is_a_new_version_and_type_is_checked():
    uow = FakeUow([EST, ("INSERT INTO cleaning_zones", [{"id": 8}]), ("MAX(version)", [{"v": 0}]),
                   ("INSERT INTO cleaning_policies", [{"id": 4}])])
    out = cfg.configure_cleaning_zone(uow, ctx(Role.MANAGER), 10, name="Cuisine",
                                      policy={"frequency_type": "daily"})
    assert out["policy"]["version"] == 1
    with pytest.raises(ServiceError):
        cfg.configure_cleaning_zone(FakeUow([EST]), ctx(Role.MANAGER), 10, name="Z",
                                    policy={"frequency_type": "hourly-ish"})
