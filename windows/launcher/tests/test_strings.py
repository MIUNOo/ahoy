# SPDX-License-Identifier: AGPL-3.0-only
"""The texts of the window: both languages complete, and the page asks only for texts that exist."""

from __future__ import annotations

import re
from pathlib import Path

from ahoy_launcher import control, strings, uiserver
from task_server import allowlist

SCRIPT = (Path(uiserver.__file__).parent / "ui" / "app.js").read_text(encoding="utf-8")
# Product and program names stay as they are in Chinese.
SAME_IN_BOTH = {"about_tagline", "agents_title"}


def placeholders(text: str) -> set[str]:
    return set(re.findall(r"\{([a-z]+)\}", text))


def test_both_languages_have_the_same_texts():
    assert set(strings.EN) == set(strings.ZH)
    for key in strings.EN:
        assert strings.EN[key].strip() and strings.ZH[key].strip(), key
        assert placeholders(strings.EN[key]) == placeholders(strings.ZH[key]), key


def test_the_chinese_texts_are_chinese():
    for key, text in strings.ZH.items():
        if key in SAME_IN_BOTH:
            assert text == strings.EN[key]
            continue
        assert re.search(r"[一-鿿]", text), f"{key} is not translated: {text}"
        assert text != strings.EN[key], key


def test_the_english_texts_are_english():
    """No Chinese, no full-width punctuation, and nothing shouted (the tagline is the product's own)."""
    wide = re.compile(r"[\u3000-\u303f\u3400-\u9fff\uff00-\uffef「」『』《》]")
    assert [key for key, text in strings.EN.items() if wide.search(text)] == []
    assert [key for key, text in strings.EN.items() if "!" in text and key != "about_tagline"] == []
    # The words the iPhone app uses for the same things (its English strings): one name each.
    everything = " ".join(strings.EN.values())
    for avoided in ("task server", "connection secret", "Re-check", "licence"):
        assert avoided not in everything, avoided


def test_every_text_the_page_asks_for_exists():
    asked = set(re.findall(r"""\bt\("([a-z_\-]+)\"""", SCRIPT))
    asked |= set(re.findall(r"""(?:words|hint) = "([a-z_]+)\"""", SCRIPT))
    asked |= set(re.findall(r""": "((?:notice|agent|phone)_[a-z_]+)\"""", SCRIPT))
    assert len(asked) > 60
    missing = sorted(key for key in asked if key not in strings.EN and not key.endswith("_"))
    assert missing == []
    # Texts that are put together from a prefix and a value the launcher sends.
    for phase in control.PHASES:
        assert f"status_{phase}" in strings.EN and f"sub_{phase}" in strings.EN
    for service in ("task-server", "ws-gateway"):
        assert f"service_{service}" in strings.EN
    for code in (allowlist.CODE_NOT_FOUND, allowlist.CODE_NOT_DIR, allowlist.CODE_NO_ACCESS, allowlist.CODE_ROOT,
                 allowlist.CODE_HOME, allowlist.CODE_SYSTEM, allowlist.CODE_SENSITIVE, allowlist.CODE_AHOY, "not_storable", "unknown"):
        assert f"reason_{code}" in strings.EN, code
    for error in ("stopped", "address", "settings"):
        assert f"pair_error_{error}" in strings.EN


def test_no_text_is_left_unused():
    used_elsewhere = {"dialog_title", "console_running", "crash_body", "close_notice_title", "close_notice_body",
                      "expired_title", "expired_body", "tray_open", "tray_quit", "tray_running", "tray_starting",
                      "tray_stopped", "tray_failed", "notify_title", "notify_title_choice", "notify_body",
                      "notify_body_plan", "notify_body_choice"}
    prefixes = tuple(re.findall(r"""\"([a-z_]+_)\" \+""", SCRIPT))  # "status_" + phase and the like
    assert {"status_", "sub_", "service_", "reason_", "pair_error_"} <= set(prefixes)
    for key in strings.EN:
        assert key in used_elsewhere or f'"{key}"' in SCRIPT or key.startswith(prefixes), key


def test_the_language_follows_the_windows_display_language(monkeypatch):
    monkeypatch.setattr(strings, "_windows_ui_langid", lambda: None)
    assert strings.detect_language({}, langid=0x0804) == "zh"  # zh-CN
    assert strings.detect_language({}, langid=0x1004) == "zh"  # zh-SG
    assert strings.detect_language({}, langid=0x0409) == "en"  # en-US
    assert strings.detect_language({}, langid=0x0404) == "en"  # zh-TW: traditional, falls back to English
    assert strings.detect_language({}, langid=0x0411) == "en"  # ja-JP
    assert strings.detect_language({"AHOY_LANG": "zh"}, langid=0x0409) == "zh"
    assert strings.detect_language({"AHOY_LANG": "en"}, langid=0x0804) == "en"
    assert strings.detect_language({"AHOY_LANG": "fr"}, langid=0x0804) == "zh"  # unknown override: ignored
    assert strings.detect_language({"LANG": "zh_CN.UTF-8"}) == "zh"
    assert strings.detect_language({"LANG": "zh_TW.UTF-8"}) == "en"
    assert strings.detect_language({"LANG": "de_DE.UTF-8"}) == "en"
    assert strings.detect_language({}) == "en"


def test_filling_in_values():
    assert strings.text("en", "fail_port", port=8091, service="task service").startswith("Port 8091, which the task service")
    assert "8091" in strings.text("zh", "fail_port", port=8091, service="任务服务")
    assert strings.text("xx", "btn_stop") == "Stop"
    assert strings.text("en", "no_such_key") == "no_such_key"
