"""T22: dictation followed by send on a real Android device (manual record)."""
from __future__ import annotations

import pytest


@pytest.mark.skip(
    reason="T22 is a manual test: perform step G6 in docs/feasibility/android-gate.md "
    "on a real Android device and record the outcome there."
)
def test_T22_android_dictation_then_send_is_recorded_manually():
    pass
