# SPDX-License-Identifier: AGPL-3.0-only
"""英文一个都不能漏（2026-12-12）：task-server 这一半的守门测试。

三道门：

1. **目录**：``i18n.MESSAGES`` 的每一条、几张「中文原文 → 英文」的表，英文都要有，
   英文里不能有汉字、全角标点。
2. **源码**：会到用户那里的异常（``ProviderError`` / ``PolicyViolation`` / ``ImageRejected`` /
   ``CliNotFound``）和那几个「回一句中文」的函数里，每一句中文都得能被 ``localize_detail``
   换成英文。新加一句中文忘了英文，这里就红。
3. **出口**：带 ``X-Speech-Lang: en`` 走一遍主要的出错路径和列表，回话里没有汉字。
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

import task_server
from task_server import i18n, models, policy, providers, winshell
from task_server.i18n import (
    EFFORT_EN,
    MESSAGES,
    NAMES_EN,
    RED_LINES_EN,
    _SENTENCES_EN,
    localize_detail,
    localize_model_name,
    localize_models,
    localize_name,
    localize_session,
    t,
)
from task_server.store import TaskStatus, TaskStore

from test_local_cli import agents, lclient  # noqa: F401  （pytest fixture）

EN = {"X-Speech-Lang": "en"}
SRC = Path(task_server.__file__).parent

# 汉字、全角标点和全角字母数字、中文引号和省略号以外的中文标点。
CJK = re.compile(r"[　-〿㐀-鿿＀-￯「」『』《》、。]")


def no_cjk(text: object) -> bool:
    return not CJK.search(text if isinstance(text, str) else json.dumps(text, ensure_ascii=False))


# ── 1. 目录 ──────────────────────────────────────────


class TestCatalogue:
    def test_every_entry_has_english_without_chinese(self):
        missing = [key for key, entry in MESSAGES.items() if not entry.get("en")]
        assert missing == []
        dirty = [
            key for key, entry in MESSAGES.items()
            if not no_cjk(entry["en"]) or not no_cjk(entry.get("en_one", ""))
        ]
        assert dirty == []

    def test_english_has_no_exclamation_marks(self):
        """产品里的话不喊。"""
        assert [key for key, entry in MESSAGES.items() if "!" in entry["en"]] == []

    @pytest.mark.parametrize(
        "table", [NAMES_EN, RED_LINES_EN, _SENTENCES_EN, EFFORT_EN, providers._REASON_EN, providers._REASON_EN_WINDOWS]
    )
    def test_side_tables_are_english(self, table):
        assert [key for key, value in table.items() if not value or not no_cjk(value)] == []

    def test_every_red_line_reason_has_english(self):
        reasons = {reason for _, reason in policy.RED_LINE_PATTERNS}
        # winshell 里每一个带汉字的字符串都是一类红线的名字（文档串不算）。
        tree = ast.parse(Path(winshell.__file__).read_text(encoding="utf-8"))
        docstrings = {
            id(node.body[0].value) for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.ClassDef, ast.Module))
            and node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)
        }
        reasons |= {
            node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and id(node) not in docstrings and CJK.search(node.value)
        }
        assert len(reasons) >= 10
        assert reasons - set(RED_LINES_EN) == set()

    def test_every_effort_has_an_english_name(self):
        assert set(models.EFFORT_LABELS) == set(EFFORT_EN) == set(i18n.EFFORT_ZH)
        assert models.EFFORT_LABELS == i18n.EFFORT_ZH

    def test_every_builtin_model_name_and_provider_label_is_english(self):
        names = [option.name for options in models.BUILTIN.values() for option in options]
        assert any("（" in name for name in names)
        assert [name for name in names if not no_cjk(localize_model_name(name, "en"))] == []
        assert localize_model_name("Opus（最新）", "en") == "Opus (latest)"
        assert localize_model_name("Claude Sonnet（最新，经 OpenRouter）", "en") == "Claude Sonnet (latest, via OpenRouter)"
        assert localize_model_name("DeepSeek Flash（1M 上下文）", "en") == "DeepSeek Flash (1M context)"
        assert localize_model_name("Opus（最新）", "zh") == "Opus（最新）"
        labels = [text for preset in providers.PRESETS for text in (preset.name, preset.hint)]
        assert [text for text in labels if not no_cjk(localize_name(text, "en"))] == []
        assert localize_name("智谱 GLM", "en") == "Zhipu GLM" and localize_name("智谱 GLM", "zh") == "智谱 GLM"
        # 用户自己起的名字不动。
        assert localize_name("我的转发", "en") == "我的转发"

    def test_plural(self):
        assert t("progress_others", "en", count=1) == "One other session is also waiting for you."
        assert t("progress_others", "en", count=3) == "3 other sessions are also waiting for you."
        assert t("changed_many", "en", names="a, b, c", more=1) == "changed a, b, c and one more file"
        assert t("diff_bulk_count", "en", count=1) == "one file"
        assert t("progress_others", "zh", count=1) == "另外还有 1 个别的会话在等你。"

    def test_views(self):
        view = {"models": [{"id": "opus", "name": "Opus（最新）", "efforts": [{"id": "high", "label": "高"}]}]}
        english = localize_models(view, "en")
        assert english["models"][0] == {"id": "opus", "name": "Opus (latest)", "efforts": [{"id": "high", "label": "High"}]}
        assert localize_models(view, "zh") is view
        session = {"provider_name": "通义千问", "effort": None, "effort_label": "极高"}
        assert localize_session(session, "en") == {"provider_name": "Qwen", "effort": None, "effort_label": "Extra high"}
        assert localize_session({"effort": "max", "effort_label": "最高"}, "en")["effort_label"] == "Highest"
        assert localize_session(session, "zh") is session


class TestWindowsWording:
    """同一条目，在 Windows 上不说「Mac」。"""

    def test_no_entry_says_mac_on_windows(self, monkeypatch):
        monkeypatch.setattr(i18n, "WINDOWS", True)
        said = {}
        for key, entry in MESSAGES.items():
            if key.endswith("_windows"):
                continue
            fields = {name: 2 for name in re.findall(r"{(\w+)}", entry["en"] + entry["zh"])}
            for lang in ("en", "zh"):
                said[(key, lang)] = t(key, lang, **fields)
        assert [key for key, text in said.items() if "Mac" in text] == []
        assert t("proj_no_allowed_dirs", "en") == (
            "No folders are allowed on this computer yet. Add one under Allowed folders in the Ahoy window."
        )
        assert t("access_denied", "zh", name="x") == "电脑上拒绝了对 x 的访问"
        # 填进去的值不动：一个叫 Mac 的项目照旧叫 Mac。
        assert t("project_switched", "en", name="Mac tools") == "OK, now working on Mac tools."

    def test_macos_keeps_its_words(self, monkeypatch):
        monkeypatch.setattr(i18n, "WINDOWS", False)
        assert "Mac console" in t("proj_no_allowed_dirs", "en")
        assert "Mac" in t("access_denied", "zh", name="x")

    def test_sentences_from_exceptions(self, monkeypatch):
        monkeypatch.setattr(i18n, "WINDOWS", True)
        text = localize_detail("这台 Mac 上找不到 claude 命令行", "en")
        assert text == "Claude Code isn't installed on this computer."
        assert "Mac" not in providers.failure_reason_en(
            "登录失效了：在 Mac 控制台「…」›「AI 接口」里点 Codex 的「连接」重新登录（或在终端运行 codex login）"
        )


# ── 2. 源码里每一句会到用户那里的中文 ─────────────────

USER_FACING_EXCEPTIONS = {"ProviderError", "PolicyViolation", "ImageRejected", "CliNotFound", "CodexNotFound"}
# (文件, 函数)：函数体里的中文字面量就是回给人看的那一句。
USER_FACING_FUNCTIONS = {
    ("providers.py", "probe"),
    ("codex_runner.py", "probe_codex"),
    ("local_cli.py", "explain_login_failure"),
    ("local_cli.py", "claude_status"),
    ("local_cli.py", "parse_claude_status"),
    ("local_cli.py", "codex_status"),
    ("local_cli.py", "start"),
    ("local_cli.py", "cancel"),
    ("local_cli.py", "_watch"),
    ("agent_images.py", "send"),
    ("agent_images.py", "handle_tool_call"),
}
LOG_METHODS = {"debug", "info", "warning", "error", "exception", "critical"}


def _sample(node: ast.AST) -> str | None:
    """一个字符串字面量 / f-string → 一句样例（填值的地方放个 7 或者 X）。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant):
                parts.append(str(value.value))
            else:
                before = "".join(parts)
                # 「N 秒」「N 毫秒」「N 张」这类位置要数字，别的给个名字。
                rest = ast.get_source_segment(SOURCE[0], node) or ""
                digit = bool(re.search(r"(超过|发了|等了|通（|不通：|，)\s*$", before)) and "毫秒" in rest or "秒没回应" in rest \
                    or "MB" in rest or "张图" in rest or "分钟" in rest
                parts.append("7" if digit else "X")
        return "".join(parts)
    return None


SOURCE = [""]


def _user_facing_literals() -> list[tuple[str, int, str]]:
    found = []
    for path in sorted(SRC.glob("*.py")):
        SOURCE[0] = path.read_text(encoding="utf-8")
        tree = ast.parse(SOURCE[0])
        logged: set[int] = set()
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in LOG_METHODS):
                logged |= {id(child) for child in ast.walk(node)}
        docstrings = {
            id(node.body[0].value) for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module))
            and node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)
        }

        def collect(scope: ast.AST) -> None:
            inside_fstring = {id(v) for n in ast.walk(scope) if isinstance(n, ast.JoinedStr) for v in ast.walk(n) if v is not n}
            for node in ast.walk(scope):
                if id(node) in logged or id(node) in docstrings or id(node) in inside_fstring:
                    continue
                text = _sample(node)
                if text and CJK.search(text):
                    found.append((path.name, node.lineno, text))

        for node in ast.walk(tree):
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                name = getattr(node.exc.func, "id", getattr(node.exc.func, "attr", ""))
                if name in USER_FACING_EXCEPTIONS:
                    collect(node.exc)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (path.name, node.name) in USER_FACING_FUNCTIONS:
                collect(node)
    return found


def test_every_chinese_sentence_that_reaches_a_user_has_english():
    literals = _user_facing_literals()
    # 这张网真的捞到了东西（表名、函数名改了要跟着改这里）。
    assert len(literals) > 60, len(literals)
    assert {name for name, _, _ in literals} >= {"providers.py", "policy.py", "images.py", "local_cli.py", "agent_images.py"}
    left = []
    for name, line, text in literals:
        english = localize_detail(text, "en")
        if not no_cjk(english) and text.startswith("X"):
            english = localize_detail("图片" + text[1:], "en")   # images.py：X 是「图片 / 缩略图」
        # 半句（「，可以改成 X」「（X 毫秒」）是拼进整句里的：整句另有样例，这里只查能独立成句的。
        if not no_cjk(english) and not _is_fragment(text):
            left.append(f"{name}:{line}: {text} -> {english}")
    assert left == []


FRAGMENTS = (
    "，可以改成 X",        # probe_codex：拼进「不通：这个账号用不了模型 …」
    "跟随 Codex 默认",     # probe_codex：拼进「通（…，模型 …）」，NAMES_EN 里有
    "ChatGPT 账号",        # 同上
    "X 账号",              # local_cli：账号名，NAMES 的规则认
    "Console 账号",
    "已登录",
    "：",                  # 「已连接：X」里的冒号
    "已连接X",             # 「已连接：Max 账号」，样例在下面
    "它不认这个模型名",    # providers.probe 里拿来比较的那个原因
    "它不认模型名 X",      # 拼进「不通：它不认模型名 X」
)


def _is_fragment(text: str) -> bool:
    return text in FRAGMENTS or no_cjk(localize_name(text, "en"))


def test_samples_of_whole_sentences():
    """拼起来的整句（上面只查得到零件的那些）。"""
    cases = {
        "不通：这个账号用不了模型 gpt-9，可以改成 gpt-6.1-sol": "Not working: this account can't use the model gpt-9. Try gpt-6.1-sol instead.",
        "通（ChatGPT 账号，321 毫秒，模型 跟随 Codex 默认）": "Working (ChatGPT account, 321 ms, model Codex default)",
        "通（45 毫秒，模型 deepseek-flash[1m]）": "Working (45 ms, model deepseek-flash[1m])",
        "不通：Key 不对或者已经失效": "Not working: The key is wrong or has expired.",
        "不通：HTTP 500": "Not working: HTTP 500",
        "不通：它不认模型名 m1": "Not working: it doesn't recognize the model name m1.",
        "已连接": "Connected",
        "已连接：Max 账号": "Connected: Max account",
        "通：本机登录（Pro 账号）": "Working: signed in on this Mac (Pro account)",
        "智谱 GLM 没有「极高」这一档": "Zhipu GLM has no Extra high effort level.",
        "通义千问 不支持调强度": "Qwen has no effort setting.",
        "发不了：这是敏感文件，不发": "The image can't be sent. This is a sensitive file, so it won't be sent.",
        "这是不允许自动执行的操作（磁盘级操作、关机或重启）":
            "This kind of action is never run from Ahoy (a disk-level operation, shutting down or restarting the computer).",
    }
    if i18n.WINDOWS:
        cases = {zh: en.replace("this Mac", "this computer") for zh, en in cases.items()}
    for chinese, english in cases.items():
        assert localize_detail(chinese, "en") == english, chinese
        assert localize_detail(chinese, "zh") == chinese


def test_unknown_text_is_left_alone():
    assert localize_detail("某个项目的名字", "en") == "某个项目的名字"
    assert localize_detail("plain English", "en") == "plain English"


# ── 3. 出口：英文请求拿不到汉字 ───────────────────────


class TestEnglishAtTheApi:
    def test_provider_list_models_and_test(self, lclient):
        listing = lclient.get("/providers", headers=EN).json()
        assert no_cjk(listing), [row for row in listing["providers"] if not no_cjk(row)]
        names = {row["id"]: row["name"] for row in listing["providers"]}
        assert names["glm"] == "Zhipu GLM" and names["custom"] == "Custom"
        assert "智谱 GLM" in json.dumps(lclient.get("/providers").json(), ensure_ascii=False)
        assert no_cjk(lclient.get("/providers?available=true", headers=EN).json())
        for provider in ("claude", "deepseek", "openrouter", "codex", "glm"):
            view = lclient.get(f"/providers/{provider}/models", headers=EN).json()
            assert no_cjk(view), provider
        claude = lclient.get("/providers/claude/models", headers=EN).json()
        assert {"id": "high", "label": "High"} in claude["models"][0]["efforts"]
        assert no_cjk(lclient.post("/providers/claude/test", headers=EN).json())
        assert no_cjk(lclient.post("/providers/deepseek/test", headers=EN).json())

    def test_provider_errors(self, lclient):
        for method, path, body in (
            ("put", "/providers/deepseek", {"model": "bad model name"}),
            ("put", "/providers/deepseek", {"base_url": "https://x.example"}),
            ("put", "/providers/custom", {"base_url": "ftp://x"}),
            ("put", "/providers/custom", {"base_url": "http://example.com"}),
            ("put", "/providers/nope", {"model": "m"}),
            ("post", "/providers/default", {"provider": "deepseek"}),
            ("post", "/providers/deepseek/login", None),
            ("get", "/providers/nope/models", None),
            ("post", "/providers/nope/test", None),
        ):
            response = getattr(lclient, method)(path, headers=EN, **({"json": body} if body is not None else {}))
            assert response.status_code >= 400, path
            assert no_cjk(response.json()), (path, response.json())

    def test_session_errors(self, lclient, workspace):
        response = lclient.post("/sessions", json={"provider": "deepseek"}, headers=EN)
        assert response.status_code == 422 and no_cjk(response.json()), response.json()
        assert CJK.search(lclient.post("/sessions", json={"provider": "deepseek"}).json()["detail"])
        session = lclient.post("/sessions", json={}, headers=EN).json()
        for body in ({"effort": "bogus"}, {"effort": "!!"}, {"model": "bad model"}):
            response = lclient.put(f"/sessions/{session['id']}/model", json=body, headers=EN)
            assert response.status_code == 422 and no_cjk(response.json()), response.json()
        outside = lclient.post("/project", json={"path": str(workspace.parent)}, headers=EN)
        assert outside.status_code == 403 and no_cjk(outside.json()), outside.json()
        for path in ("/sessions/nope", "/tasks/nope/approve", "/permissions/nope", "/sessions/nope/reports/seen"):
            response = lclient.post(path, json={"decision": "allow", "upto_seq": 1}, headers=EN) \
                if path != "/sessions/nope" else lclient.get(path, headers=EN)
            assert response.status_code in (404, 409) and no_cjk(response.json()), (path, response.json())

    def test_session_view_names(self, lclient, store, workspace):
        session = store.create_session(str(workspace), provider="glm", effort="max")
        english = lclient.get(f"/sessions/{session.id}", headers=EN).json()
        assert english["provider_name"] == "Zhipu GLM" and english["effort_label"] == "Highest"
        chinese = lclient.get(f"/sessions/{session.id}").json()
        assert chinese["provider_name"] == "智谱 GLM" and chinese["effort_label"] == "最高"
        assert no_cjk([row for row in lclient.get("/sessions", headers=EN).json() if row["id"] == session.id])


class TestEnglishFromTheExecutor:
    async def test_a_folder_that_is_not_allowed(self, executor, store, tmp_path):
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        task = store.create("Do it", str(outside), "1000", lang="en")
        await executor.run_once()
        failed = store.get(task.id)
        assert failed.status is TaskStatus.FAILED
        assert no_cjk(failed.error) and no_cjk(failed.announcement), failed.error
        assert failed.error.startswith("This folder can't be used.") and "allowed folders" in failed.error

    async def test_the_same_in_chinese_is_unchanged(self, executor, store, tmp_path):
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        task = store.create("做吧", str(outside), "1000")
        await executor.run_once()
        assert store.get(task.id).error.startswith("工作目录不被允许：")

    def test_restart_recovery_speaks_the_task_language(self, tmp_path):
        store = TaskStore(tmp_path / "t.db")
        english = store.create("Fix it", str(tmp_path), "1000", lang="en")
        chinese = store.create("修一下", str(tmp_path), "1000")
        for task in (english, chinese):
            store.transition(task.id, TaskStatus.RUNNING)
        store.recover_orphans()
        assert store.get(english.id).announcement == t("restart_announcement", "en")
        assert no_cjk(store.get(english.id).error)
        assert store.get(chinese.id).error == "服务重启，任务被中断"

    def test_runner_sentences(self):
        from task_server.codex_runner import error_text
        from task_server.diffs import DiffTracker, hidden_text
        from task_server.runner import _truncate, red_line_text, timeout_text

        assert timeout_text(3600, "en") == "The task ran for more than 60 minutes, so I stopped it."
        assert timeout_text(3600, "zh") == "任务执行超过 3600 秒，已中止"
        assert red_line_text(["磁盘级操作"], "zh") == "这是不允许自动执行的操作（磁盘级操作）"
        assert no_cjk(red_line_text(["磁盘级操作", "发布软件包"], "en"))
        assert _truncate("x" * 100_000, "en")[0].endswith("… (truncated)")
        assert _truncate("x" * 100_000)[0].endswith("…（已截断）")
        assert hidden_text("en") == "(sensitive file, contents hidden)"
        assert error_text({"message": "boom", "codexErrorInfo": {"usageLimitExceeded": {}}}, "en") == "boom (usageLimitExceeded)"
        assert error_text({"message": "boom", "codexErrorInfo": {"usageLimitExceeded": {}}}) == "boom（usageLimitExceeded）"
        assert DiffTracker(None, lang="en")._bulk_name(12) == "12 files"
        assert DiffTracker(None)._bulk_name(12) == "12 个文件"
