# SPDX-License-Identifier: AGPL-3.0-only
"""文件改动 diff（2026-10-02）。

要钉住的几件事：

1. diff 来自**文件前后两次快照**，行号和 hunk 是文件里的真位置——不是照着
   Edit 的 old/new_string 拼的。
2. 被拒绝 / 执行失败 / 被打断的工具调用没有 diff。
3. Write 新建 = 全是新增；覆盖 = 正常 diff；二进制、超大、ipynb 各有说法。
4. 敏感文件只报行数，内容**绝不**出现在任何下发的东西里（事件、存库、入参、结果）。
5. 一轮任务结束有一条按文件合并的净改动汇总。
6. 完整 diff 按需取：transcript 里只有摘要，``GET /sessions/{id}/diffs/{diff_id}`` 才给全文。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from task_server import diffs
from task_server.api import ActiveProject, create_app
from task_server.diffs import (
    HIDDEN_TEXT,
    DiffTracker,
    SensitiveRules,
    Snapshot,
    build_diff,
    diff_texts,
    redact_input,
    take_snapshot,
)
from task_server.executor import TaskExecutor
from task_server.policy import ExecutionPolicy
from task_server.runner import Decision, _PermissionBridge
from task_server.store import TaskStore

SECRET = "sk-live-THIS-MUST-NEVER-LEAVE"


def _text(n: int, prefix: str = "line") -> str:
    return "".join(f"{prefix} {i}\n" for i in range(1, n + 1))


def _snap(text: str | None) -> Snapshot:
    if text is None:
        return diffs.MISSING
    data = text.encode()
    return Snapshot(exists=True, data=data, size=len(data))


RULES = SensitiveRules()


# ── 行号与 hunk ─────────────────────────────────────────


class TestLineNumbers:
    def test_middle_edit_has_real_line_numbers(self):
        before = _text(50)
        after = before.replace("line 25\n", "line 25 changed\nline 25b\n")
        body = diff_texts(before, after)
        assert (body.added, body.removed) == (2, 1)
        header = body.rows[0]
        # 三行上下文：从第 22 行开始
        assert header == ["@", 22, 22, ""]
        removed = [r for r in body.rows if r[0] == "-"]
        added = [r for r in body.rows if r[0] == "+"]
        assert removed == [["-", 25, None, "line 25"]]
        assert added == [["+", None, 25, "line 25 changed"], ["+", None, 26, "line 25b"]]
        # 改动之后的上下文：旧第 26 行 = 新第 27 行
        assert [" ", 26, 27, "line 26"] in body.rows

    def test_two_distant_edits_make_two_hunks(self):
        before = _text(100)
        after = before.replace("line 10\n", "ten\n").replace("line 90\n", "ninety\n")
        body = diff_texts(before, after)
        headers = [r for r in body.rows if r[0] == "@"]
        assert [h[2] for h in headers] == [7, 87]

    def test_preview_uses_one_line_of_context_and_counts_the_rest(self):
        before = _text(200)
        after = before
        for i in range(10, 200, 10):
            after = after.replace(f"line {i}\n", f"LINE {i}\n")
        body = diff_texts(before, after)
        assert len(body.preview) == diffs.PREVIEW_ROWS
        # 预览第一段只带一行上下文
        assert body.preview[0] == ["@", 9, 9, ""]
        assert body.preview[1] == [" ", 9, 9, "line 9"]
        shown = sum(1 for r in body.preview if r[0] in "+-")
        assert body.preview_more == body.added + body.removed - shown > 0


# ── 一次改动的几种形状 ──────────────────────────────────


class TestBuildDiff:
    def test_write_creating_a_file_is_all_additions(self, tmp_path):
        diff = build_diff(
            str(tmp_path / "new.py"), _snap(None), _snap("a\nb\nc\n"),
            workdir=tmp_path, rules=RULES, tool="Write",
        )
        s = diff.summary
        assert s["change"] == "created"
        assert (s["added"], s["removed"]) == (3, 0)
        assert all(r[0] in "+@" for r in diff.rows)
        assert [r[2] for r in diff.rows if r[0] == "+"] == [1, 2, 3]

    def test_write_overwriting_is_a_normal_diff(self, tmp_path):
        diff = build_diff(
            str(tmp_path / "x.py"), _snap("a\nb\nc\n"), _snap("a\nB\nc\n"),
            workdir=tmp_path, rules=RULES, tool="Write",
        )
        assert diff.summary["change"] == "modified"
        assert (diff.summary["added"], diff.summary["removed"]) == (1, 1)

    def test_no_change_means_no_diff(self, tmp_path):
        assert build_diff(
            str(tmp_path / "x.py"), _snap("a\n"), _snap("a\n"), workdir=tmp_path, rules=RULES
        ) is None

    def test_path_is_relative_to_the_workdir(self, tmp_path):
        diff = build_diff(
            str(tmp_path / "Sources" / "Shared" / "AudioIO.swift"), _snap("a\n"), _snap("b\n"),
            workdir=tmp_path, rules=RULES,
        )
        s = diff.summary
        assert (s["path"], s["name"], s["dir"]) == (
            "Sources/Shared/AudioIO.swift", "AudioIO.swift", "Sources/Shared/",
        )

    def test_binary_has_no_content(self, tmp_path):
        before = Snapshot(True, b"\x89PNG\x00\x01", 6)
        after = Snapshot(True, b"\x89PNG\x00\x02\x03", 7)
        diff = build_diff(str(tmp_path / "a.png"), before, after, workdir=tmp_path, rules=RULES)
        assert diff.summary["binary"] is True
        assert diff.rows is None and diff.summary["preview"] == []
        assert diff.summary["has_full"] is False

    def test_huge_file_is_not_read(self, tmp_path, monkeypatch):
        monkeypatch.setattr(diffs, "MAX_FILE_BYTES", 100)
        path = tmp_path / "big.log"
        path.write_text("x" * 200)
        before = take_snapshot(path)
        assert before.too_large and before.data is None
        path.write_text("y" * 300)
        diff = build_diff(str(path), before, take_snapshot(path), workdir=tmp_path, rules=RULES)
        assert diff.summary["too_large"] is True
        assert diff.summary["size_after"] == 300
        assert diff.rows is None

    def test_long_diff_is_truncated_and_says_so(self, tmp_path, monkeypatch):
        monkeypatch.setattr(diffs, "MAX_ROWS", 50)
        diff = build_diff(
            str(tmp_path / "x.py"), _snap(None), _snap(_text(500)), workdir=tmp_path, rules=RULES
        )
        assert len(diff.rows) == 50
        assert diff.summary["truncated"] is True
        assert diff.summary["omitted_rows"] == 501 - 50  # 500 行 + 1 个 hunk 头
        assert diff.summary["added"] == 500  # 计数不受截断影响

    def test_very_long_line_is_clipped(self, tmp_path):
        diff = build_diff(
            str(tmp_path / "x.js"), _snap(None), _snap("z" * 5000 + "\n"),
            workdir=tmp_path, rules=RULES,
        )
        assert len(diff.rows[1][3]) == diffs.MAX_LINE_CHARS
        assert len(diff.summary["preview"][1][3]) == diffs.PREVIEW_LINE_CHARS

    def test_notebook_names_the_changed_cell(self, tmp_path):
        def nb(*sources):
            return json.dumps(
                {"cells": [{"cell_type": "code", "source": s} for s in sources]}
            )

        diff = build_diff(
            str(tmp_path / "a.ipynb"),
            _snap(nb("x = 1\n", "print(x)\n")),
            _snap(nb("x = 1\n", "print(x + 1)\n")),
            workdir=tmp_path, rules=RULES, tool="NotebookEdit",
        )
        s = diff.summary
        assert s["notebook"] is True and s["cells"] == ["cell 2"]
        assert (s["added"], s["removed"]) == (1, 1)
        # 行号是 cell 里的第几行，不是 JSON 文件的行号
        assert ["+", None, 1, "print(x + 1)"] in diff.rows
        assert any(r[0] == "@" and r[3] == "cell 2" for r in diff.rows)


# ── 敏感文件 ────────────────────────────────────────────


class TestSensitive:
    @pytest.mark.parametrize(
        "path",
        [
            "/r/.env", "/r/.env.local", "/r/prod.env", "/r/certs/server.pem", "/r/a/api_key.txt",
            "/r/deploy-key.json", "/r/aws_credentials", "/r/client_secret.json",
            "/home/u/.ssh/config", "/r/apps/Configs/Local.xcconfig", "/r/ID_RSA",
        ],
    )
    def test_hidden(self, path):
        assert RULES.matches(path)

    @pytest.mark.parametrize(
        "path",
        ["/r/keyboard.swift", "/r/monkey.py", "/r/README.md", "/r/.env.example",
         "/r/KeyDesk.swift", "/r/environment.py"],
    )
    def test_not_hidden(self, path):
        assert not RULES.matches(path)

    def test_rules_are_configurable(self):
        rules = SensitiveRules.from_config("", "*.sqlite; notes/*")
        assert rules.matches("/r/a.sqlite") and rules.matches("/r/.env")
        only = SensitiveRules.from_config("*.txt")
        assert only.matches("/r/a.txt") and not only.matches("/r/.env")

    def test_diff_reports_counts_only(self, tmp_path):
        diff = build_diff(
            str(tmp_path / ".env"), _snap("A=1\n"), _snap(f"A=1\nKEY={SECRET}\n"),
            workdir=tmp_path, rules=RULES,
        )
        assert diff.summary["sensitive"] is True
        assert diff.summary["added"] == 1
        assert diff.rows is None
        assert SECRET not in json.dumps(diff.summary)

    def test_redact_input(self):
        edit = {"file_path": "/r/.env", "old_string": "A=1", "new_string": SECRET}
        cleaned = redact_input(edit, RULES)
        assert cleaned["file_path"] == "/r/.env"
        assert cleaned["new_string"] == HIDDEN_TEXT and SECRET not in json.dumps(cleaned)
        plain = {"file_path": "/r/a.py", "new_string": "x"}
        assert redact_input(plain, RULES) is plain

    async def test_permission_request_does_not_carry_the_secret(self):
        seen: list[Any] = []

        async def decide(request):
            seen.append(request)
            return Decision(allow=True)

        events: list[tuple[str, dict]] = []
        bridge = _PermissionBridge(decide, lambda k, p: events.append((k, p)))

        class Ctx:
            tool_use_id = "t1"
            description = None
            suggestions = None

        raw = {"file_path": "/r/.env", "content": SECRET}
        result = await bridge("Write", raw, Ctx())
        assert SECRET not in json.dumps(events, ensure_ascii=False)
        assert SECRET not in json.dumps(seen[0].input)
        # 放行时交回 SDK 的还是原样的入参——隐藏只是给人看的那一份
        assert result.updated_input["content"] == SECRET


# ── 一轮里的跟踪与汇总 ─────────────────────────────────


class TestTracker:
    def test_success_gives_a_diff_failure_gives_none(self, tmp_path):
        f = tmp_path / "a.py"
        f.write_text("a\n")
        t = DiffTracker(tmp_path)
        t.before("ok", "Edit", {"file_path": str(f)})
        f.write_text("b\n")
        t.after("ok")
        assert t.settle("ok", ok=True).summary["added"] == 1

        t.before("bad", "Edit", {"file_path": str(f)})
        # 被拒绝：没有 after，结果是 is_error
        assert t.settle("bad", ok=False) is None

    def test_settle_falls_back_when_post_hook_never_came(self, tmp_path):
        f = tmp_path / "a.py"
        t = DiffTracker(tmp_path)
        t.before("x", "Write", {"file_path": str(f)})
        f.write_text("new\n")
        diff = t.settle("x", ok=True)
        assert diff.summary["change"] == "created"

    def test_non_writing_tools_are_ignored(self, tmp_path):
        t = DiffTracker(tmp_path)
        t.before("r", "Read", {"file_path": str(tmp_path / "a.py")})
        assert t.settle("r", ok=True) is None

    def test_summary_merges_repeated_edits_into_the_net_change(self, tmp_path):
        f = tmp_path / "a.py"
        g = tmp_path / "b.py"
        f.write_text(_text(10))
        g.write_text("keep\n")
        t = DiffTracker(tmp_path)
        steps = [
            (f, _text(10) + "extra 1\nextra 2\nextra 3\n"),
            (f, _text(10) + "extra 1\n"),
            (g, "changed\n"),
            (g, "keep\n"),  # 改回原样
        ]
        for n, (path, content) in enumerate(steps):
            t.before(f"t{n}", "Edit", {"file_path": str(path)})
            path.write_text(content)
            t.after(f"t{n}")
            t.settle(f"t{n}", ok=True)
        payload, net = t.summary()
        assert [x["name"] for x in payload["files"]] == ["a.py"]
        entry = payload["files"][0]
        assert (entry["added"], entry["removed"], entry["edits"]) == (1, 0, 2)
        assert (payload["added"], payload["removed"]) == (1, 0)
        assert net[0].diff_id == entry["diff_id"] and net[0].rows

    def test_relative_paths_resolve_against_the_workdir(self, tmp_path):
        (tmp_path / "a.py").write_text("a\n")
        t = DiffTracker(tmp_path)
        t.before("x", "Edit", {"file_path": "a.py"})
        (tmp_path / "a.py").write_text("b\n")
        t.after("x")
        assert t.settle("x", ok=True).summary["path"] == "a.py"


# ── run_task 全链路（假 SDK 客户端）─────────────────────


def _fake_sdk(monkeypatch, script):
    """一个假 ClaudeSDKClient：按 ``script`` 走工具调用，真的去调 options 里的 hook、真的改文件。

    ``script`` 的每一步：``(tool_use_id, tool_name, input, apply, ok)``——
    ``apply`` 是真正改文件的那一下（None = 没执行）。
    """
    import claude_agent_sdk
    from claude_agent_sdk.types import (
        AssistantMessage,
        ResultMessage,
        ToolResultBlock,
        ToolUseBlock,
        UserMessage,
    )

    class _FakeClient:
        def __init__(self, options):
            self.options = options

        async def connect(self):
            pass

        async def query(self, text):
            pass

        async def interrupt(self):
            pass

        async def disconnect(self):
            pass

        async def _hooks(self, event, data, tool_use_id):
            for matcher in self.options.hooks.get(event, []):
                for hook in matcher.hooks:
                    await hook(data, tool_use_id, None)

        async def receive_response(self):
            for tool_use_id, name, tool_input, apply, ok in script:
                yield AssistantMessage(
                    content=[ToolUseBlock(id=tool_use_id, name=name, input=tool_input)],
                    model="fake",
                )
                await self._hooks(
                    "PreToolUse", {"tool_name": name, "tool_input": tool_input}, tool_use_id
                )
                if apply is not None:
                    apply()
                if ok:
                    await self._hooks(
                        "PostToolUse",
                        {"tool_name": name, "tool_input": tool_input, "tool_response": {}},
                        tool_use_id,
                    )
                yield UserMessage(
                    content=[
                        ToolResultBlock(
                            tool_use_id=tool_use_id,
                            content=(
                                f"updated, cat -n: {tool_input.get('new_string', '')}"
                                if ok else "Error: old_string not found"
                            ),
                            is_error=not ok,
                        )
                    ]
                )
            yield ResultMessage(
                subtype="success", duration_ms=10, duration_api_ms=5, is_error=False,
                num_turns=1, session_id="s1", total_cost_usd=0.01, result="改好了",
            )

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", _FakeClient)


async def _run(tmp_path, monkeypatch, script):
    from task_server.runner import run_task

    _fake_sdk(monkeypatch, script)
    events: list[tuple[str, dict]] = []
    saved: dict[str, tuple[dict, list]] = {}

    async def decide(request):
        return Decision(allow=True)

    result = await run_task(
        "改一下",
        ExecutionPolicy(workdir=tmp_path, allowed_dirs=(tmp_path,)),
        decide=decide,
        on_event=lambda k, p: events.append((k, json.loads(json.dumps(p)))),
        save_diff=lambda i, s, r: saved.__setitem__(i, (s, r)),
    )
    return result, events, saved


class TestRunTask:
    async def test_edit_diff_comes_before_its_result_and_is_saved(self, tmp_path, monkeypatch):
        f = tmp_path / "a.py"
        f.write_text(_text(20))
        edit = {"file_path": str(f), "old_string": "line 5", "new_string": "line five"}
        result, events, saved = await _run(
            tmp_path, monkeypatch,
            [("t1", "Edit", edit, lambda: f.write_text(_text(20).replace("line 5\n", "line five\n")), True)],
        )
        assert result.ok
        kinds = [k for k, _ in events]
        assert kinds == ["user_instruction", "tool_use", "file_diff", "tool_result", "result",
                         "change_summary"]
        diff = dict(events)["file_diff"]
        assert diff["tool_use_id"] == "t1" and (diff["added"], diff["removed"]) == (1, 1)
        # 摘要里只有预览，完整行在 save_diff 里
        assert "rows" not in diff
        summary, rows = saved[diff["diff_id"]]
        assert ["-", 5, None, "line 5"] in rows and ["+", None, 5, "line five"] in rows
        net = dict(events)["change_summary"]
        assert net["files"][0]["name"] == "a.py" and net["files"][0]["diff_id"] in saved

    async def test_failed_or_denied_edit_has_no_diff(self, tmp_path, monkeypatch):
        f = tmp_path / "a.py"
        f.write_text("a\n")
        edit = {"file_path": str(f), "old_string": "zzz", "new_string": "y"}
        _, events, saved = await _run(
            tmp_path, monkeypatch, [("t1", "Edit", edit, None, False)]
        )
        kinds = [k for k, _ in events]
        assert "file_diff" not in kinds and "change_summary" not in kinds
        assert saved == {}

    async def test_write_new_and_multiedit(self, tmp_path, monkeypatch):
        new = tmp_path / "pkg" / "new.py"
        old = tmp_path / "old.py"
        old.write_text("a\nb\n")

        def create():
            new.parent.mkdir()
            new.write_text("x\ny\n")

        _, events, _ = await _run(
            tmp_path, monkeypatch,
            [
                ("t1", "Write", {"file_path": str(new), "content": "x\ny\n"}, create, True),
                ("t2", "MultiEdit", {"file_path": str(old), "edits": []},
                 lambda: old.write_text("A\nb\nc\n"), True),
            ],
        )
        diffs_ = [p for k, p in events if k == "file_diff"]
        assert diffs_[0]["change"] == "created" and diffs_[0]["path"] == "pkg/new.py"
        assert (diffs_[1]["added"], diffs_[1]["removed"]) == (2, 1)
        net = [p for k, p in events if k == "change_summary"][0]
        assert (net["added"], net["removed"]) == (4, 1)

    async def test_sensitive_content_never_leaves(self, tmp_path, monkeypatch):
        env = tmp_path / ".env"
        env.write_text("A=1\n")
        edit = {"file_path": str(env), "old_string": "A=1", "new_string": f"A=1\nKEY={SECRET}"}
        read = {"file_path": str(env)}
        _, events, saved = await _run(
            tmp_path, monkeypatch,
            [
                ("t1", "Edit", edit, lambda: env.write_text(f"A=1\nKEY={SECRET}\n"), True),
                ("t2", "Read", read, None, True),
            ],
        )
        everything = json.dumps(events, ensure_ascii=False) + json.dumps(saved, ensure_ascii=False)
        assert SECRET not in everything
        diff = [p for k, p in events if k == "file_diff"][0]
        assert diff["sensitive"] is True and diff["added"] == 1 and diff["preview"] == []
        assert saved == {}  # 完整 diff 一行都没存
        results = [p for k, p in events if k == "tool_result"]
        assert all(r["content"] == HIDDEN_TEXT for r in results)


# ── 存库与按需取 ────────────────────────────────────────


@pytest.fixture
def api(tmp_path, monkeypatch):
    workspace = tmp_path / "projects"
    workspace.mkdir()
    store = TaskStore(tmp_path / "tasks.db")
    executor = TaskExecutor(store, allowed_dirs=[workspace], timeout_seconds=5)

    async def idle():
        await asyncio.Event().wait()

    monkeypatch.setattr(executor, "run_forever", idle)
    monkeypatch.setattr("task_server.api.settings.allowed_dirs", str(workspace), raising=False)
    active = ActiveProject()
    active.set(str(workspace))
    with TestClient(create_app(store, executor, active)) as client:
        yield client, store, executor, workspace


class TestFetchOnDemand:
    def test_transcript_has_the_summary_and_the_endpoint_has_the_rows(self, api):
        client, store, executor, workspace = api
        task = store.create("改一下", str(workspace), "app")
        diff = build_diff(
            str(workspace / "a.py"), _snap(_text(30)), _snap(_text(30).replace("line 3\n", "")),
            workdir=workspace, rules=RULES,
        )
        store.save_diff(task.id, diff.diff_id, diff.summary, diff.rows)
        executor._record(task, "file_diff", diff.summary)

        transcript = client.get(f"/sessions/{task.session_id}/transcript").json()["events"]
        event = transcript[-1]
        assert event["kind"] == "file_diff"
        assert event["payload"]["diff_id"] == diff.diff_id and "rows" not in event["payload"]

        full = client.get(f"/sessions/{task.session_id}/diffs/{diff.diff_id}")
        assert full.status_code == 200
        body = full.json()
        assert body["rows"] == diff.rows and body["removed"] == 1 and body["name"] == "a.py"

    def test_unknown_or_foreign_diff_is_404(self, api):
        client, store, executor, workspace = api
        task = store.create("改一下", str(workspace), "app")
        other = store.create_session(str(workspace))
        diff = build_diff(
            str(workspace / "a.py"), _snap("a\n"), _snap("b\n"), workdir=workspace, rules=RULES
        )
        store.save_diff(task.id, diff.diff_id, diff.summary, diff.rows)
        assert client.get(f"/sessions/{other.id}/diffs/{diff.diff_id}").status_code == 404
        assert client.get(f"/sessions/{task.session_id}/diffs/nope").status_code == 404
