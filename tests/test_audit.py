"""Pure unit tests for services/audit (task 4.4). No database needed.

Req 19.1, 19.3, 19.4, 19.5, 19.6.
"""
import copy
import sys
from datetime import datetime, timezone
from pathlib import Path

from hypothesis import given, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))

from services.audit import (  # noqa: E402
    ACTION_DETAIL_WHITELIST, anchor_tenant, build_details, compute_hash, verify_events,
)


def _make_chain(n, actions=("record_temperatures", "close_incident")):
    events, prev = [], None
    for i in range(1, n + 1):
        ev = {
            "organization_id": 1, "establishment_id": 2, "seq": i, "actor_user_id": 3,
            "client_id": "c", "action": actions[i % len(actions)], "resource_type": "r",
            "resource_id": str(i), "request_id": f"req{i}", "result": "success",
            "details": {"count": i},
            "occurred_at": datetime(2026, 1, 1, 12, 0, i % 60, tzinfo=timezone.utc),
            "prev_hash": prev,
        }
        ev["hash"] = compute_hash(prev, ev)
        prev = ev["hash"]
        events.append(ev)
    return events


def test_hash_is_sha256_hex_and_deterministic():
    ev = _make_chain(1)[0]
    assert len(ev["hash"]) == 64 and ev["hash"] == compute_hash(None, ev)


def test_hash_depends_on_prev_hash():
    ev = _make_chain(1)[0]
    assert compute_hash("a" * 64, ev) != compute_hash(None, ev)


def test_whitelist_drops_unlisted_and_credential_keys():
    out = build_details("record_temperatures", {
        "count": 2, "password": "x", "token": "t", "arbitrary": 1, "reason": "ok"})
    assert out == {"count": 2, "reason": "ok"}


def test_unknown_action_has_no_details():
    assert build_details("nope", {"count": 1}) == {}


def test_no_whitelist_key_looks_like_a_credential():
    from services.audit import _key_is_forbidden
    for keys in ACTION_DETAIL_WHITELIST.values():
        assert not any(_key_is_forbidden(k) for k in keys)


def test_valid_chain_verifies():
    r = verify_events(_make_chain(5))
    assert r.ok and r.checked == 5


@given(n=st.integers(2, 8), data=st.data())
def test_alteration_removal_reorder_detected(n, data):
    """Validates: Requirements 19.5"""
    chain = _make_chain(n)
    i = data.draw(st.integers(0, n - 1))
    altered = copy.deepcopy(chain)
    altered[i]["result"] = "tampered"
    r = verify_events(altered)
    assert not r.ok and r.first_break_seq == i + 1

    if i < n - 1:  # removing a non-last event
        removed = chain[:i] + chain[i + 1:]
        r = verify_events(removed)
        assert not r.ok and r.first_break_seq == (chain[i + 1]["seq"])

        swapped = copy.deepcopy(chain)
        swapped[i], swapped[i + 1] = swapped[i + 1], swapped[i]
        assert not verify_events(swapped).ok


class _FakeUow:
    def __init__(self, row):
        self.row = row

    def execute(self, *a, **k):
        class R:
            def first(_s):
                return self.row
        return R()


def test_anchor_noop_without_url(monkeypatch):
    monkeypatch.delenv("AUDIT_ANCHOR_URL", raising=False)
    assert anchor_tenant(_FakeUow((1, "h")), 901) is False


def test_anchor_posts_once_and_failure_never_raises():
    posted = []
    assert anchor_tenant(_FakeUow((4, "h" * 64)), 902, url="http://x",
                         poster=lambda u, p: posted.append(p)) is True
    assert posted == [{"organization_id": 902, "seq": 4, "hash": "h" * 64}]
    assert anchor_tenant(_FakeUow((4, "h" * 64)), 902, url="http://x",
                         poster=lambda u, p: posted.append(p)) is False  # nothing new

    failures = []

    def boom(u, p):
        raise OSError("down")
    assert anchor_tenant(_FakeUow((1, "h")), 903, url="http://x", poster=boom,
                         on_failure=lambda: failures.append(1)) is False
    assert failures == [1]
