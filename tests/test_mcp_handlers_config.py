"""Configuration tool handlers (task 7.5). Fakes only, no database."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))

from remote_mcp import handlers_config as h  # noqa: E402
from remote_mcp.registry import TOOL_REGISTRY  # noqa: E402
from services import configuration as svc  # noqa: E402
from services.context import Membership, Role, SCOPES, TenantContext  # noqa: E402
from services.errors import ErrorCode, ServiceError  # noqa: E402

TOOLS = [
    "get_user_context", "list_establishments", "create_establishment", "get_establishment_config",
    "configure_establishment", "list_equipment", "register_equipment", "update_equipment",
    "list_cleaning_zones", "configure_cleaning_zone",
]


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def all(self):
        return self.rows

    def first(self):
        return self.rows[0] if self.rows else None


class FakeUow:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        return _Result(self.results.pop(0) if self.results else [])


def make_ctx(memberships=(Membership(Role.MANAGER, 1, True), Membership(Role.OPERATOR, 2))):
    return TenantContext(
        user_id=7, organization_id=3, memberships=tuple(memberships),
        scopes=frozenset(SCOPES), tenant_establishment_ids=frozenset({1, 2, 3}),
    )


def test_all_ten_tools_wired_and_resolvable():
    for name in TOOLS:
        spec = TOOL_REGISTRY[name]
        assert spec.handler_ref == f"remote_mcp.handlers_config:{name}"
        assert spec.resolve_handler() is getattr(h, name)


def test_get_user_context_lists_roles_and_scopes():
    uow = FakeUow([{"id": 1, "name": "A"}, {"id": 2, "name": "B"}])
    out = h.get_user_context(uow, make_ctx(), {}, None)
    assert out["user_id"] == 7
    assert out["establishments"] == [
        {"id": 1, "name": "A", "role": "manager", "can_export": True},
        {"id": 2, "name": "B", "role": "operator", "can_export": False},
    ]
    assert "haccp.config.read" in out["scopes"]


def test_list_establishments_only_permitted():
    uow = FakeUow([{"id": 1, "name": "A"}, {"id": 2, "name": "B"}])
    out = h.list_establishments(uow, make_ctx(), {}, None)
    assert out == {"establishments": [{"id": 1, "name": "A"}, {"id": 2, "name": "B"}]}
    assert uow.calls[0][1]["ids"] == [1, 2]


def test_configure_establishment_maps_arguments(monkeypatch):
    seen = {}

    def fake(uow, ctx, est, **kw):
        seen.update(est=est, **kw)
        return {
            "applied": {
                "thresholds": [{"equipment_id": 5, "policy_id": 11, "version": 2}],
                "schedule": {"schedule_id": 4, "version": 1},
                "cleaning_policies": [{"policy_id": 21}],
            },
            "config": {"establishment": {"id": est}},
        }

    monkeypatch.setattr(svc, "configure_establishment", fake)
    uow = FakeUow([{"id": 5, "name": "Frigo"}], [{"id": 9}])  # equipment name lookup, zone lookup
    args = {
        "establishment_id": 1,
        "thresholds": [{"equipment_name": "Frigo", "min": 0, "max": "4"}],
        "schedule": {"working_days": [1, 2], "opening_time": "08:00", "closing_time": "18:00"},
        "cleaning_policies": [{"zone_name": "Cuisine", "policy": {"frequency_type": "every_n_days", "n": 2}}],
        "operators": [{"username_or_email": "a@b.fr", "role": "operator"}],
        "confirm_legacy_ranges": ["frozen"],
        "confirmed": True,
    }
    out = h.configure_establishment(uow, make_ctx(), args, 1)
    assert seen["thresholds"] == [{"equipment_id": 5, "min_c": 0, "max_c": "4"}]
    assert seen["schedule"]["opening_hours"] == [{"open": "08:00", "close": "18:00"}]
    assert "opening_time" not in seen["schedule"]
    assert seen["cleaning_policies"] == [
        {"zone_id": 9, "frequency_type": "every_n_days", "frequency_params": {"n": 2}}
    ]
    assert seen["operators"] == [{"username": "a@b.fr", "role": "operator", "can_export": False}]
    assert seen["confirm_legacy_ranges_categories"] == ["frozen"]
    assert seen["confirmed"] is True
    assert out["policy_version_ids"] == [11]
    assert out["schedule_id"] == 4
    assert out["cleaning_policy_ids"] == [21]
    assert out["configuration"] == {"establishment": {"id": 1}}


def test_threshold_name_matching_two_equipment_is_ambiguous():
    uow = FakeUow([{"id": 1, "name": "Frigo"}, {"id": 2, "name": "Frigo 2"}])
    with pytest.raises(ServiceError) as exc:
        h._thresholds_for_service(uow, make_ctx(), 1, [{"equipment_name": "frigo", "min": 0}])
    assert exc.value.code is ErrorCode.AMBIGUOUS_EQUIPMENT


def test_unknown_zone_name_asks_for_confirmation():
    with pytest.raises(ServiceError) as exc:
        h._resolve_zone_id(FakeUow([]), make_ctx(), 1, {"zone_name": "Nope"}, "p")
    assert exc.value.code is ErrorCode.CONFIRMATION_REQUIRED


def test_register_and_update_equipment_shape(monkeypatch):
    seen = {}

    def reg(uow, ctx, est, name, *, type=None, aliases=None):
        seen["reg"] = (est, name, type, aliases)
        return {"id": 5, "name": name, "type": type, "active": True, "aliases": ["f"]}

    def upd(uow, ctx, eid, *, name=None, type=None, active=None, add_aliases=None):
        seen["upd"] = (eid, name, active, add_aliases)
        return {"id": eid, "name": "N", "type": "t", "active": False, "changed": ["active"]}

    monkeypatch.setattr(svc, "register_equipment", reg)
    monkeypatch.setattr(svc, "update_equipment", upd)
    out = h.register_equipment(None, make_ctx(), {"name": "Frigo", "equipment_type": "refrigerated", "aliases": ["f"]}, 1)
    assert seen["reg"] == (1, "Frigo", "refrigerated", ["f"])
    assert out["equipment_id"] == 5 and out["aliases"] == ["f"]
    out = h.update_equipment(None, make_ctx(), {"equipment_id": 5, "active": False}, 1)
    assert seen["upd"] == (5, None, False, None)
    assert out["equipment_id"] == 5 and out["active"] is False


def test_configure_cleaning_zone_maps_policy(monkeypatch):
    seen = {}

    def fake(uow, ctx, est, *, zone_id=None, name=None, policy=None, **kw):
        seen.update(est=est, zone_id=zone_id, name=name, policy=policy)
        return {"id": 9, "name": name, "active": True, "policy": {"policy_id": 31}}

    monkeypatch.setattr(svc, "configure_cleaning_zone", fake)
    out = h.configure_cleaning_zone(
        None, make_ctx(), {"name": "Cuisine", "policy": {"frequency_type": "weekly", "weekday": 1}}, 1
    )
    assert seen["policy"] == {"frequency_type": "weekly", "frequency_params": {"weekday": 1}}
    assert out == {"zone_id": 9, "name": "Cuisine", "active": True, "policy_version_id": 31}


def test_create_establishment_defaults_timezone(monkeypatch):
    seen = {}

    def fake(uow, ctx, name, timezone="Europe/Paris"):
        seen.update(name=name, tz=timezone)
        return {"id": 4, "name": name, "timezone": timezone}

    monkeypatch.setattr(svc, "create_establishment", fake)
    out = h.create_establishment(None, make_ctx(), {"name": "Site", "address": "x"}, None)
    assert seen == {"name": "Site", "tz": "Europe/Paris"}
    assert out["establishment_id"] == 4


def test_read_handlers_return_wrapped_lists(monkeypatch):
    monkeypatch.setattr(svc, "list_equipment", lambda uow, ctx, est: [{"id": 1}])
    monkeypatch.setattr(svc, "list_cleaning_zones", lambda uow, ctx, est: [{"id": 2}])
    monkeypatch.setattr(svc, "get_config", lambda uow, ctx, est: {"establishment": {"id": est}})
    assert h.list_equipment(None, make_ctx(), {}, 1) == {"equipment": [{"id": 1}]}
    assert h.list_cleaning_zones(None, make_ctx(), {}, 1) == {"cleaning_zones": [{"id": 2}]}
    assert h.get_establishment_config(None, make_ctx(), {}, 1) == {"establishment": {"id": 1}}


def test_schedule_exceptions_translate_open_to_closed():
    from datetime import date
    from services.schedule import Schedule, is_open

    out = h._schedule_for_service({
        "working_days": [1, 2, 3, 4, 5],
        "exceptions": [
            {"date": "2025-01-04", "open": True, "note": "event"},
            {"date": "2025-01-06", "open": False},
        ],
    })
    assert out["exceptions"][0] == {"date": "2025-01-04", "note": "event", "closed": False}
    assert out["exceptions"][1] == {"date": "2025-01-06", "closed": True}
    sched = Schedule(working_days=[1, 2, 3, 4, 5], exceptions=out["exceptions"])
    assert is_open(sched, date(2025, 1, 4)) is True   # Saturday opened
    assert is_open(sched, date(2025, 1, 6)) is False  # Monday closed
