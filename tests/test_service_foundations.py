"""Pure unit tests for services/errors, context, and uow helpers (task 4.1).

Need no database. Req 2.4, 2.5, 8.10, 20.4, 20.5, 22.1, 22.2.
"""
import sys
from pathlib import Path

import pytest
from hypothesis import given, strategies as st
from sqlalchemy.exc import OperationalError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))

from services.context import (  # noqa: E402
    PERMISSIONS, Membership, Role, SCOPES, TenantContext, check_permission,
)
from services.errors import ALLOWED_DETAIL_KEYS, ErrorCode, ServiceError  # noqa: E402
from services.uow import (  # noqa: E402
    CommitOutcome, FaultInjector, FaultsNotAllowed, classify_commit_exception,
    evaluate_role_report, validate_fault_configuration,
)


def test_error_codes_are_the_closed_ten():
    assert len(ErrorCode) == 10
    with pytest.raises(ValueError):
        ServiceError("SOMETHING_ELSE")


@given(st.dictionaries(st.text(max_size=12), st.integers(), max_size=6))
def test_details_only_whitelisted_keys(details):
    err = ServiceError(ErrorCode.ACCESS_DENIED, details=details)
    assert set(err.details) <= ALLOWED_DETAIL_KEYS


def test_permissions_cover_22_tools_with_known_scopes():
    assert len(PERMISSIONS) == 22
    assert {p.scope for p in PERMISSIONS.values()} == SCOPES


def _ctx(role, can_export=False, est=1, scopes=SCOPES):
    return TenantContext(
        user_id=1, organization_id=1, memberships=(Membership(role, est, can_export),),
        scopes=frozenset(scopes), tenant_establishment_ids=frozenset({1, 2}),
    )


def test_role_matrix_examples():
    assert check_permission(_ctx(Role.MANAGER), "close_incident", 1) is Role.MANAGER
    with pytest.raises(ServiceError) as e:
        check_permission(_ctx(Role.OPERATOR), "close_incident", 1)
    assert e.value.code is ErrorCode.ACCESS_DENIED
    with pytest.raises(ServiceError):
        check_permission(_ctx(Role.OPERATOR), "export_register", 1)
    check_permission(_ctx(Role.OPERATOR, can_export=True), "export_register", 1)
    with pytest.raises(ServiceError):  # other establishment
        check_permission(_ctx(Role.CLIENT_ADMIN), "list_equipment", 2)
    with pytest.raises(ServiceError) as e:  # missing scope names it
        check_permission(_ctx(Role.MANAGER, scopes=()), "list_equipment", 1)
    assert e.value.details["scope"] == "haccp.config.read"
    with pytest.raises(ServiceError):  # operators section is admin-only
        check_permission(_ctx(Role.MANAGER), "configure_establishment", 1, sections=["operators"])


def test_tenant_wide_membership_expands_to_all_establishments():
    ctx = TenantContext(1, 1, (Membership(Role.MANAGER),), tenant_establishment_ids=frozenset({3, 4}))
    assert ctx.establishment_ids() == frozenset({3, 4})


def test_role_report_flags_each_unsafe_property():
    assert evaluate_role_report("haccp_app", False, False, []) == []
    assert len(evaluate_role_report("x", True, True, ["t"])) == 3


def test_faults_rejected_in_production_and_off_by_default():
    assert validate_fault_configuration({}) is False
    assert validate_fault_configuration({"HACCP_TEST_FAULTS": "1", "ENVIRONMENT": "dev"}) is True
    with pytest.raises(FaultsNotAllowed):
        validate_fault_configuration({"HACCP_TEST_FAULTS": "1", "ENVIRONMENT": "production"})
    with pytest.raises(FaultsNotAllowed):
        FaultInjector({}).arm("before_commit")


def test_fault_injector_fires_once_and_classifies_as_unknown():
    fi = FaultInjector({"HACCP_TEST_FAULTS": "1"})
    fi.arm("before_commit")
    with pytest.raises(OperationalError) as e:
        fi.before_commit()
    assert classify_commit_exception(e.value) is CommitOutcome.UNKNOWN
    fi.before_commit()  # consumed
    fi.arm("after_commit")
    assert fi.after_commit() is True and fi.after_commit() is False


def test_commit_classification_by_sqlstate():
    class Orig(Exception):
        def __init__(self, code):
            self.pgcode = code

    assert classify_commit_exception(OperationalError("COMMIT", {}, Orig("40001"))) is CommitOutcome.NOT_COMMITTED
    assert classify_commit_exception(OperationalError("COMMIT", {}, Orig("08006"))) is CommitOutcome.UNKNOWN
    assert classify_commit_exception(OperationalError("COMMIT", {}, Orig(None))) is CommitOutcome.UNKNOWN
