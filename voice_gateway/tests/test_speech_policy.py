# SPDX-License-Identifier: AGPL-3.0-only
"""通话里只报三类事：要你批准、出错了、做完了。"""

from __future__ import annotations

import pytest

from voice_gateway.speech_policy import APPROVAL, DONE, ERROR, report_category


@pytest.mark.parametrize(
    ("status", "category"),
    [
        ("needs_confirm", APPROVAL),
        ("needs_plan", APPROVAL),
        ("needs_choice", APPROVAL),
        ("failed", ERROR),
        ("done", DONE),
        ("cancelled", None),
        ("running", None),
        ("queued", None),
        ("", None),
        (None, None),
    ],
)
def test_category(status, category):
    assert report_category(status) == category
