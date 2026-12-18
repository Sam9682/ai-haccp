"""Provider fixture for the contract tests.

Default: the in-memory reference provider (tests/provider_contract/reference_provider.py).
Set SSO_PROVIDER_BASE_URL to run the same tests against another provider
(the stub of task 7.1 or the Agentic AI Platform). See provider_api.HttpProvider.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from provider_api import HttpProvider, ProvisioningUnavailable  # noqa: E402
from provider_constants import *  # noqa: E402,F401,F403
from reference_provider import ReferenceProvider  # noqa: E402



@pytest.fixture
def provider():
    base_url = os.environ.get("SSO_PROVIDER_BASE_URL")
    p = HttpProvider(base_url) if base_url else ReferenceProvider()
    try:
        p.register_app(APP, CREDENTIAL, [RETURN_URI])
        p.register_app(OTHER_APP, OTHER_CREDENTIAL, [OTHER_URI])
        p.add_user("u_1")
        p.add_user("u_2")
    except ProvisioningUnavailable as exc:
        pytest.skip(str(exc))
    return p
