"""Smoke test of the acceptance harness itself (task 10.1)."""
import pytest

from factories import THRESHOLD_FIXTURES


def test_world_has_fixture_thresholds(world):
    assert set(world.a.policies) == set(THRESHOLD_FIXTURES)
    for kind, policy in world.a.policies.items():
        assert (policy.min_c, policy.max_c) == THRESHOLD_FIXTURES[kind]
    assert world.a.tenant.id != world.b.tenant.id


def test_real_token_is_accepted_by_the_app(mcp, world, token_for):
    token = token_for(world.a.operator)
    assert any(t["name"] == "get_user_context" for t in mcp.list_tools(token=token))


def test_missing_token_is_rejected(mcp):
    assert mcp.rpc("tools/list").status_code == 401


def test_revoked_grant_is_rejected(mcp, world, token_for):
    assert mcp.rpc("tools/list", token=token_for(world.a.operator, revoke=True)).status_code == 401


def test_fault_controls_are_armed_and_cleared(faults):
    faults.arm("before_commit")
    faults.disarm()
    with pytest.raises(ValueError):
        faults.arm("nowhere")
