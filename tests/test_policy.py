"""Pure unit tests for services/policy (task 4.2). No database needed.
Req 9.1, 9.2, 9.3, 9.8, 11.8, 14.3, 14.5, 22.3.
"""
import sys
from decimal import Decimal as D
from pathlib import Path

import pytest
from hypothesis import given, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
from services.errors import ErrorCode, ServiceError  # noqa: E402
from services.policy import (  # noqa: E402
    ACTIVE_POLICY_SQL, evaluate_range, select_active_policy,
)


def test_inclusive_limits_and_zero_deviation():
    for v in (D("-25"), D("-20"), D("-18")):
        e = evaluate_range(v, D("-25"), D("-18"))
        assert e.compliant and e.deviation == 0 and e.violated_limit is None


def test_out_of_range_reports_distance_and_side():
    e = evaluate_range(D("-4"), D("-25"), D("-18"))
    assert (e.compliant, e.deviation, e.violated_limit) == (False, D("14.00"), "max")
    e = evaluate_range(D("-30.5"), D("-25"), D("-18"))
    assert (e.compliant, e.deviation, e.violated_limit) == (False, D("5.50"), "min")


def test_one_sided_policies():
    assert evaluate_range(D("-100"), None, D("5")).compliant
    assert evaluate_range(D("6"), None, D("5")).violated_limit == "max"
    assert evaluate_range(D("100"), D("2"), None).compliant
    assert evaluate_range(D("1"), D("2"), None).violated_limit == "min"


def test_no_limit_is_missing_configuration():
    with pytest.raises(ServiceError) as ei:
        evaluate_range(D("3"), None, None)
    assert ei.value.code == ErrorCode.MISSING_CONFIGURATION


def test_active_policy_ignores_unconfirmed_and_takes_highest_confirmed():
    rows = [
        {"id": 1, "version": 1, "status": "confirmed", "min_c": -25, "max_c": -18},
        {"id": 2, "version": 2, "status": "confirmed", "min_c": -24, "max_c": -17},
        {"id": 3, "version": 3, "status": "unconfirmed_default", "min_c": 0, "max_c": 4},
    ]
    p = select_active_policy(rows)
    assert p.version == 2 and p.min_c == D("-24") and p.max_c == D("-17")
    assert select_active_policy(rows[2:]) is None
    assert select_active_policy([]) is None


def test_resolution_sql_reads_only_confirmed_policies():
    sql = str(ACTIVE_POLICY_SQL).lower()
    assert "temperature_policies" in sql and "status = 'confirmed'" in sql
    assert "user_temperature_ranges" not in sql and "configuration" not in sql


def test_policy_module_does_not_reference_legacy_sources():
    src = (Path(__file__).resolve().parents[1] / "src/backend/services/policy.py").read_text().lower()
    code = src.split('"""', 2)[2]
    assert "user_temperature_ranges" not in code.replace("never reads `user_temperature_ranges`", "")
    assert "from configuration" not in code


_d = st.decimals(min_value=D("-999.99"), max_value=D("999.99"), places=2)


@given(_d, _d, _d)
def test_property_evaluation(v, a, b):
    lo, hi = min(a, b), max(a, b)
    e = evaluate_range(v, lo, hi)
    assert e.compliant == (lo <= v <= hi)
    if e.compliant:
        assert e.deviation == 0 and e.violated_limit is None
    else:
        assert e.deviation > 0
        assert e.deviation == (lo - v if e.violated_limit == "min" else v - hi)
