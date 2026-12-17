"""Smoke tests for the test infrastructure itself (task 2.9)."""
from sqlalchemy import text


def test_app_role_is_unprivileged(app_role_checked):
    assert app_role_checked["role"] == "haccp_app"


def test_factories_build_a_tenant_and_rls_isolates_it(factories, app_engine, tenant_conn):
    a = factories.tenant()
    b = factories.tenant()
    est_a = factories.establishment(a)
    est_b = factories.establishment(b)
    user = factories.user(a, role="manager")
    factories.membership(user, role="manager", establishment=est_a)
    eq = factories.equipment(est_a, "Congélateur 1")
    policy = factories.threshold(eq, "freezer")
    assert policy.max_c is not None and policy.min_c is None

    with tenant_conn(app_engine, a.id, [est_a.id]) as conn:
        names = {r[0] for r in conn.execute(text("SELECT name FROM establishments"))}
        assert names == {est_a.name}
        assert conn.execute(text("SELECT count(*) FROM temperature_policies")).scalar() == 1

    with tenant_conn(app_engine, b.id, [est_b.id]) as conn:
        assert conn.execute(text("SELECT count(*) FROM temperature_policies")).scalar() == 0

    # No tenant context: fail closed.
    with tenant_conn(app_engine, None) as conn:
        assert conn.execute(text("SELECT count(*) FROM establishments")).scalar() == 0
