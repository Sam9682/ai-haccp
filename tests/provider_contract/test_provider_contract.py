"""Reusable Identity_Provider contract tests (docs/sso-provider-contract.md).

Run against the reference provider by default, or against another provider with
SSO_PROVIDER_BASE_URL (see conftest.py). Run these against the Agentic AI
Platform before enabling SSO_MODE=strict.
"""
from __future__ import annotations

import pytest
from provider_constants import APP, CREDENTIAL, OTHER_APP, OTHER_CREDENTIAL, OTHER_URI, RETURN_URI
from provider_api import ProvisioningUnavailable

INVALID = {"valid": False}


def issue(provider, sub="u_1", app=APP, uri=RETURN_URI, state="s"):
    result = provider.authorize(app, uri, state, sub)
    assert result.redirected and result.token
    return result


def test_successful_flow_returns_state_and_valid_user(provider):
    result = issue(provider, state="abc123")
    assert result.state == "abc123"
    body = provider.validate(result.token, APP, CREDENTIAL)
    assert body["valid"] is True
    assert body["user"]["sub"] == "u_1"
    assert "amr" in body["user"]


# Req 3.3
@pytest.mark.parametrize("app_id", [None, "", "unknown-app"])
def test_missing_or_unknown_app_does_not_redirect(provider, app_id):
    result = provider.authorize(app_id, RETURN_URI, "s", "u_1")
    assert not result.redirected
    assert result.token is None


# Req 3.2
@pytest.mark.parametrize(
    "uri",
    [
        RETURN_URI + "/",
        RETURN_URI + "?x=1",
        RETURN_URI + "/extra",
        RETURN_URI[:-1],
        RETURN_URI.upper(),
        "https://evil.example.test/login/sso/callback",
        OTHER_URI,  # registered, but for another application
    ],
)
def test_return_uri_must_match_exactly(provider, uri):
    result = provider.authorize(APP, uri, "s", "u_1")
    assert not result.redirected
    assert result.token is None


# Req 4.3
def test_ticket_for_another_app_id_is_invalid(provider):
    token = issue(provider).token
    assert provider.validate(token, OTHER_APP, OTHER_CREDENTIAL) == INVALID


def test_wrong_credential_is_invalid(provider):
    token = issue(provider).token
    assert provider.validate(token, APP, OTHER_CREDENTIAL) == INVALID
    assert provider.validate(token, APP, "wrong") == INVALID


def test_other_app_cannot_use_token_with_claimed_app_id(provider):
    token = issue(provider).token
    assert provider.validate(token, APP, OTHER_CREDENTIAL) == INVALID


def test_failed_attempts_do_not_consume_the_ticket(provider):
    token = issue(provider).token
    assert provider.validate(token, OTHER_APP, OTHER_CREDENTIAL) == INVALID
    assert provider.validate(token, APP, CREDENTIAL)["valid"] is True


# Req 4.5
def test_consumed_ticket_cannot_be_replayed(provider):
    token = issue(provider).token
    assert provider.validate(token, APP, CREDENTIAL)["valid"] is True
    assert provider.validate(token, APP, CREDENTIAL) == INVALID


def test_unknown_token_is_invalid(provider):
    assert provider.validate("not-a-token", APP, CREDENTIAL) == INVALID


# Req 8.2
def test_user_suspended_after_issue_is_invalid(provider):
    token = issue(provider).token
    try:
        provider.suspend_user("u_1")
    except ProvisioningUnavailable as exc:
        pytest.skip(str(exc))
    assert provider.validate(token, APP, CREDENTIAL) == INVALID


# Req 5.1
def test_tickets_for_other_applications_stay_valid(provider):
    haccp_token = issue(provider).token
    issue(provider, app=OTHER_APP, uri=OTHER_URI)
    assert provider.validate(haccp_token, APP, CREDENTIAL)["valid"] is True


# Req 5.2
def test_tickets_for_same_user_and_app_are_independent(provider):
    first = issue(provider).token
    second = issue(provider).token
    third = issue(provider).token
    assert len({first, second, third}) == 3
    assert provider.validate(second, APP, CREDENTIAL)["valid"] is True
    assert provider.validate(first, APP, CREDENTIAL)["valid"] is True
    assert provider.validate(third, APP, CREDENTIAL)["valid"] is True


def test_tickets_for_other_users_stay_valid(provider):
    first = issue(provider, sub="u_1").token
    issue(provider, sub="u_2")
    assert provider.validate(first, APP, CREDENTIAL)["valid"] is True
