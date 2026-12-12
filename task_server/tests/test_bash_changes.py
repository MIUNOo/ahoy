# SPDX-License-Identifier: AGPL-3.0-only
"""Bash 改的文件也要显示出来（2026-10-03）。

用户原话：「显示改动的功能，删除文件没有显示，这是要修复的」——agent 用 ``rm``
删了文件，transcript 和「本次改动」里都没有。要钉住的：

1. ``rm`` 一个 / 多个文件 → ``change=deleted`` 的 diff，全是删除行；内容来自
   缓存或 git index，都拿不到就只报字节数。
2. ``sed -i`` → 正常 diff；``echo >`` → 新建；``mv`` → 重命名。
3. 工作目录太大：降级成只看命令里点名的路径；一次改太多：合成一行。
4. ``.git``、``node_modules``、``__pycache__`` 这些不看。
5. 敏感文件删了只报行数，内容不出现在任何帧里。
6. 被拒绝 / 被打断的不报；退出码非 0 但真改了的照实报。
7. 「本次改动」汇总里有这些。
8. 每次 Bash 多花的时间有上限。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from task_server import tree_snapshot as ts
from task_server.diffs import DiffTracker
from task_server.policy import ExecutionPolicy
from task_server.runner import Decision

SECRET = "sk-live-BASH-MUST-NEVER-LEAVE"


def _text(n: int, prefix: str = "line") -> str:
    return "".join(f"{prefix} {i}\n" for i in range(1, n + 1))


def _bash(t: DiffTracker, use_id: str, command: str, apply, ok: bool = True, content: str = ""):
    """不经过 SDK：直接按 hook 的顺序调 tracker。"""
    t.bash_before(use_id, command)
    apply()
    t.bash_after(use_id)
    return t.settle_bash(use_id, ok=ok, content=content)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd, check=True, capture_output=True,
    )


# ── 删除 ────────────────────────────────────────────────


class TestDelete:
    def test_rm_one_file_shows_every_line_removed(self, tmp_path):
        f = tmp_path / "hello_world.txt"
        f.write_text("hello\nworld\n")
        t = DiffTracker(tmp_path)
        diffs = _bash(t, "b1", "rm hello_world.txt", f.unlink)
        assert len(diffs) == 1
        s = diffs[0].summary
        assert s["change"] == "deleted" and s["name"] == "hello_world.txt"
        assert (s["added"], s["removed"]) == (0, 2)
        assert s["tool"] == "Bash" and s["tool_use_id"] is None and s["via_tool_use_id"] == "b1"
        assert [r[0] for r in diffs[0].rows if r[0] != "@"] == ["-", "-"]
        assert ["-", 1, None, "hello"] in diffs[0].rows
        assert s["has_full"] is True

    def test_rm_several_files_with_a_glob_and_a_dir(self, tmp_path):
        (tmp_path / "a.txt").write_text("a\n")
        (tmp_path / "b.txt").write_text("b1\nb2\n")
        sub = tmp_path / "old"
        sub.mkdir()
        (sub / "c.py").write_text("c\n")
        keep = tmp_path / "keep.md"
        keep.write_text("keep\n")
        t = DiffTracker(tmp_path)

        def apply():
            (tmp_path / "a.txt").unlink()
            (tmp_path / "b.txt").unlink()
            (sub / "c.py").unlink()
            sub.rmdir()

        diffs = _bash(t, "b1", "rm *.txt && rm -rf old/", apply)
        got = {d.summary["path"]: (d.summary["change"], d.summary["removed"]) for d in diffs}
        assert got == {"a.txt": ("deleted", 1), "b.txt": ("deleted", 2), "old/c.py": ("deleted", 1)}

    def test_unnamed_delete_in_git_gets_content_from_the_index(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ts, "SWEEP_BUDGET_BYTES", 0)  # 不让「顺手读」把内容先存下
        # write_bytes：Windows 上 write_text 会写成 \r\n，和 git 存进去的那份就不是同样的字节了。
        (tmp_path / "x.tmp").write_bytes(b"one\ntwo\nthree\n")
        _git(tmp_path, "init", "-q")
        _git(tmp_path, "add", ".")
        _git(tmp_path, "commit", "-qm", "init")
        t = DiffTracker(tmp_path)
        # 命令里没点名（点了名的话命令跑之前就读过了，用不上 git）
        diffs = _bash(t, "b1", "python cleanup.py", lambda: (tmp_path / "x.tmp").unlink())
        s = diffs[0].summary
        assert s["change"] == "deleted" and s["removed"] == 3 and s["has_full"]
        assert "content_unavailable" not in s

    def test_dirty_file_does_not_borrow_stale_git_content(self, tmp_path, monkeypatch):
        """改过没提交的文件：index 里那份不是它删之前的样子，不能拿来充数。"""
        monkeypatch.setattr(ts, "SWEEP_BUDGET_BYTES", 0)
        f = tmp_path / "x.tmp"
        f.write_text("committed\n")
        _git(tmp_path, "init", "-q")
        _git(tmp_path, "add", ".")
        _git(tmp_path, "commit", "-qm", "init")
        # write_bytes：Windows 上 write_text 会把 \n 写成 \r\n，下面按字节数对。
        f.write_bytes(b"edited but not committed, longer\n")
        t = DiffTracker(tmp_path)
        diffs = _bash(t, "b1", "python cleanup.py", f.unlink)
        s = diffs[0].summary
        assert s["change"] == "deleted" and s["content_unavailable"] is True
        assert s["size_before"] == len("edited but not committed, longer\n")
        assert s["preview"] == [] and diffs[0].rows is None

    def test_no_cache_no_git_reports_only_the_size(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ts, "SWEEP_BUDGET_BYTES", 0)
        f = tmp_path / "data.bin.txt"
        f.write_bytes(b"12345678901\n")
        t = DiffTracker(tmp_path)
        diffs = _bash(t, "b1", "python cleanup.py", f.unlink)
        s = diffs[0].summary
        assert s["change"] == "deleted" and s["content_unavailable"] and s["size_before"] == 12

    def test_small_files_swept_before_the_command_keep_their_content(self, tmp_path):
        """没点名、不在 git 里，但工作目录小：命令跑之前已经顺手读过了。"""
        f = tmp_path / "notes.txt"
        f.write_text("a\nb\n")
        t = DiffTracker(tmp_path)
        diffs = _bash(t, "b1", "python cleanup.py", f.unlink)
        assert diffs[0].summary["removed"] == 2


# ── 修改 / 新建 / 重命名 ───────────────────────────────


class TestModifyCreateRename:
    def test_sed_in_place_is_a_real_diff(self, tmp_path):
        f = tmp_path / "conf.py"
        f.write_text(_text(30))
        t = DiffTracker(tmp_path)
        diffs = _bash(
            t, "b1", "sed -i '' 's/line 12/LINE TWELVE/' conf.py",
            lambda: f.write_text(_text(30).replace("line 12\n", "LINE TWELVE\n")),
        )
        s = diffs[0].summary
        assert s["change"] == "modified" and (s["added"], s["removed"]) == (1, 1)
        assert ["-", 12, None, "line 12"] in diffs[0].rows
        assert ["+", None, 12, "LINE TWELVE"] in diffs[0].rows

    def test_echo_redirect_creates_a_file(self, tmp_path):
        t = DiffTracker(tmp_path)
        diffs = _bash(
            t, "b1", "echo hi >new.txt", lambda: (tmp_path / "new.txt").write_text("hi\n")
        )
        s = diffs[0].summary
        assert (s["change"], s["added"], s["removed"]) == ("created", 1, 0)

    def test_mv_is_a_rename(self, tmp_path):
        (tmp_path / "old.py").write_text("x = 1\n")
        t = DiffTracker(tmp_path)
        diffs = _bash(
            t, "b1", "mv old.py new.py",
            lambda: (tmp_path / "old.py").rename(tmp_path / "new.py"),
        )
        assert len(diffs) == 1
        s = diffs[0].summary
        assert s["change"] == "renamed" and s["old_path"] == "old.py" and s["path"] == "new.py"
        assert (s["added"], s["removed"]) == (0, 0)
        payload, _ = t.summary()
        assert [(f["change"], f["old_path"], f["path"]) for f in payload["files"]] == [
            ("renamed", "old.py", "new.py")
        ]

    def test_copy_then_overwrite_is_one_delete_and_one_create(self, tmp_path):
        """不是 mv（inode 变了）：照实是一删一增。"""
        (tmp_path / "a.txt").write_text("same\n")
        t = DiffTracker(tmp_path)

        def apply():
            (tmp_path / "b.txt").write_text("same\n")
            (tmp_path / "a.txt").unlink()

        diffs = _bash(t, "b1", "cp a.txt b.txt && rm a.txt", apply)
        assert sorted(d.summary["change"] for d in diffs) == ["created", "deleted"]

    def test_touch_without_content_change_is_not_reported(self, tmp_path):
        f = tmp_path / "a.txt"
        f.write_text("x\n")
        t = DiffTracker(tmp_path)

        def apply():
            os.utime(f, ns=(time.time_ns() + 10**9, time.time_ns() + 10**9))

        assert _bash(t, "b1", "touch a.txt", apply) == []

    def test_touch_creating_an_empty_file_is_reported(self, tmp_path):
        """之前不在、之后在，就是新建——哪怕是空文件（2026-10-03 真机：新建 myfile 没显示）。"""
        t = DiffTracker(tmp_path)
        diffs = _bash(
            t, "b1", "ls -la myfile 2>/dev/null || (touch myfile && ls -la myfile)",
            lambda: (tmp_path / "myfile").touch(),
        )
        assert len(diffs) == 1
        s = diffs[0].summary
        assert (s["change"], s["name"], s["added"], s["removed"]) == ("created", "myfile", 0, 0)
        assert s["empty"] is True
        assert s["size_after"] == 0
        payload, _ = t.summary()
        assert [(f["change"], f["path"]) for f in payload["files"]] == [("created", "myfile")]

    def test_creating_a_file_with_content_still_shows_all_lines(self, tmp_path):
        t = DiffTracker(tmp_path)
        diffs = _bash(
            t, "b1", "printf 'a\\nb\\n' > myfile",
            lambda: (tmp_path / "myfile").write_text("a\nb\n"),
        )
        s = diffs[0].summary
        assert (s["change"], s["added"], s["removed"]) == ("created", 2, 0)
        assert "empty" not in s

    def test_touch_on_an_existing_empty_file_is_not_reported(self, tmp_path):
        f = tmp_path / "empty"
        f.touch()
        t = DiffTracker(tmp_path)

        def apply():
            os.utime(f, ns=(time.time_ns() + 10**9, time.time_ns() + 10**9))

        assert _bash(t, "b1", "touch empty", apply) == []

    def test_outside_the_workdir_is_ignored(self, tmp_path):
        work = tmp_path / "work"
        work.mkdir()
        other = tmp_path / "other.txt"
        other.write_text("x\n")
        t = DiffTracker(work)
        assert _bash(t, "b1", f"rm {other}", other.unlink) == []


# ── 跳过的目录、上限与降级 ─────────────────────────────


class TestLimits:
    def test_skipped_dirs_are_not_reported(self, tmp_path):
        t = DiffTracker(tmp_path)

        def apply():
            for d in (".git", "node_modules/pkg", "__pycache__", ".venv/lib"):
                (tmp_path / d).mkdir(parents=True)
                (tmp_path / d / "f.txt").write_text("x\n")
            (tmp_path / "m.pyc").write_bytes(b"\0")

        assert _bash(t, "b1", "npm install && python -m pytest", apply) == []

    def test_big_workdir_degrades_to_named_paths(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ts, "MAX_SCAN_FILES", 50)
        for i in range(80):
            (tmp_path / f"f{i}.txt").write_text(f"{i}\n")
        t = DiffTracker(tmp_path)

        def apply():
            (tmp_path / "f3.txt").unlink()
            (tmp_path / "f4.txt").write_text("changed silently\n")  # 没点名，看不到

        diffs = _bash(t, "b1", "rm f3.txt", apply)
        assert [(d.summary["path"], d.summary["change"]) for d in diffs] == [("f3.txt", "deleted")]
        assert diffs[0].summary["removed"] == 1
        # 后面的 Bash 不再整棵树白走一遍，直接看点名的
        assert t._too_big
        diffs = _bash(t, "b2", "sed -i '' s/5/five/ f5.txt", lambda: (tmp_path / "f5.txt").write_text("five\n"))
        assert [(d.summary["path"], d.summary["added"]) for d in diffs] == [("f5.txt", 1)]

    def test_many_changes_become_one_bulk_line(self, tmp_path, monkeypatch):
        monkeypatch.setattr("task_server.diffs.MAX_BASH_FILES", 5)
        t = DiffTracker(tmp_path)

        def apply():
            for i in range(9):
                (tmp_path / f"gen{i}.txt").write_text("x\n")

        diffs = _bash(t, "b1", "python gen.py", apply)
        assert len(diffs) == 1
        s = diffs[0].summary
        assert s["change"] == "bulk" and s["count"] == 9 and s["counts"]["created"] == 9
        assert len(s["samples"]) == 9 and s["has_full"] is False
        payload, _ = t.summary()
        assert payload["unlisted"] == 9 and payload["files"] == []

    def test_explosion_past_the_scan_limit_is_reported(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ts, "MAX_SCAN_FILES", 20)
        t = DiffTracker(tmp_path)

        def apply():
            for i in range(40):
                (tmp_path / f"v{i}.txt").write_text("x\n")

        diffs = _bash(t, "b1", "tar xf vendor.tar", apply)
        assert diffs[0].summary["change"] == "bulk" and diffs[0].summary["exploded"] is True

    def test_scan_time_stays_bounded(self, tmp_path):
        """5000 个文件、几层目录：前后两张快照 + 比对的实测耗时。"""
        for d in range(50):
            sub = tmp_path / f"pkg{d}" / "mod"
            sub.mkdir(parents=True)
            for i in range(100):
                (sub / f"f{i}.py").write_text("x = 1\n")
        t = DiffTracker(tmp_path)
        started = time.perf_counter()
        t.bash_before("b1", "ls")
        t.bash_after("b1")
        elapsed = time.perf_counter() - started
        assert t.settle_bash("b1", ok=True) == []
        print(f"\n5000 个文件：一次 Bash 额外耗时 {elapsed * 1000:.0f}ms")
        # 第一次带「顺手读」4MB 预算；上限是两次扫描各 0.4s + 读 0.1s
        assert elapsed < 1.5

    def test_scan_gives_up_after_its_time_budget(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ts, "MAX_SCAN_SECONDS", 0.0)
        for d in range(5):
            (tmp_path / f"d{d}").mkdir()
            (tmp_path / f"d{d}" / "f").write_text("x")
        snap = ts.scan_tree(tmp_path, [str(tmp_path / "d1" / "f")], max_seconds=0.0)
        assert snap.complete is False
        assert list(snap.entries) == [str(tmp_path / "d1" / "f")]


# ── 敏感文件 ────────────────────────────────────────────


class TestSensitive:
    def test_deleting_env_reports_counts_only(self, tmp_path):
        env = tmp_path / ".env"
        env.write_text(f"A=1\nKEY={SECRET}\n")
        t = DiffTracker(tmp_path)
        diffs = _bash(t, "b1", "rm .env", env.unlink)
        s = diffs[0].summary
        assert s["change"] == "deleted" and s["sensitive"] and s["removed"] == 2
        assert s["preview"] == [] and diffs[0].rows is None
        payload, net = t.summary()
        everything = json.dumps([d.summary for d in diffs], ensure_ascii=False)
        everything += json.dumps(payload, ensure_ascii=False)
        everything += json.dumps([n.summary for n in net], ensure_ascii=False)
        assert SECRET not in everything


# ── 跟别的调用的关系 ───────────────────────────────────


class TestWindows:
    def test_failed_command_that_changed_files_is_reported(self, tmp_path):
        (tmp_path / "a.txt").write_text("a\n")
        t = DiffTracker(tmp_path)
        diffs = _bash(
            t, "b1", "rm a.txt && false", (tmp_path / "a.txt").unlink,
            ok=False, content="Exit code 1",
        )
        assert [d.summary["change"] for d in diffs] == ["deleted"]

    def test_interrupted_or_denied_reports_nothing(self, tmp_path):
        (tmp_path / "a.txt").write_text("a\n")
        (tmp_path / "b.txt").write_text("b\n")
        t = DiffTracker(tmp_path)
        # 被打断：PostToolUseFailure 带 is_interrupt
        t.bash_before("b1", "rm a.txt")
        (tmp_path / "a.txt").unlink()
        t.bash_discard("b1")
        assert t.settle_bash("b1", ok=False, content="[Request interrupted by user]") == []
        # 被拒绝：没有任何 post hook，结果不是 Exit code
        t.bash_before("b2", "rm b.txt")
        assert t.settle_bash("b2", ok=False, content="用户拒绝了这个操作") == []
        assert t.summary() is None

    def test_edit_inside_a_bash_window_is_not_reported_twice(self, tmp_path):
        f = tmp_path / "a.py"
        f.write_text("a\n")
        t = DiffTracker(tmp_path)
        t.bash_before("b1", "sleep 5")
        t.before("e1", "Edit", {"file_path": str(f)})
        f.write_text("b\n")
        t.after("e1")
        assert t.settle("e1", ok=True) is not None
        t.bash_after("b1")
        assert t.settle_bash("b1", ok=True) == []

    def test_refresh_after_permission_forgets_changes_made_while_waiting(self, tmp_path):
        f = tmp_path / "mine.txt"
        f.write_text("x\n")
        t = DiffTracker(tmp_path)
        t.bash_before("b1", "rm other.txt")
        f.write_text("user edited this while the button was pending\n")
        t.bash_refresh("b1")
        t.bash_after("b1")
        assert t.settle_bash("b1", ok=True) == []

    def test_post_hook_missing_falls_back_on_success(self, tmp_path):
        (tmp_path / "a.txt").write_text("a\n")
        t = DiffTracker(tmp_path)
        t.bash_before("b1", "rm a.txt")
        (tmp_path / "a.txt").unlink()
        assert [d.summary["change"] for d in t.settle_bash("b1", ok=True)] == ["deleted"]

    def test_file_created_by_one_bash_and_deleted_by_the_next_keeps_content(self, tmp_path):
        t = DiffTracker(tmp_path)
        _bash(t, "b1", "./gen.sh", lambda: (tmp_path / "gen.txt").write_text("1\n2\n3\n"))
        diffs = _bash(t, "b2", "./clean.sh", (tmp_path / "gen.txt").unlink)
        assert diffs[0].summary["removed"] == 3
        # 一轮里建了又删：净改动为零，不进汇总
        assert t.summary() is None


class TestSummary:
    def test_summary_counts_deleted_lines(self, tmp_path):
        (tmp_path / "test_x.py").write_text(_text(10))
        (tmp_path / "hello.txt").write_text("hello world\n")
        (tmp_path / "keep.py").write_text("a\n")
        t = DiffTracker(tmp_path)
        t.before("e1", "Edit", {"file_path": str(tmp_path / "keep.py")})
        (tmp_path / "keep.py").write_text("a\nb\n")
        t.after("e1")
        t.settle("e1", ok=True)

        def apply():
            (tmp_path / "test_x.py").unlink()
            (tmp_path / "hello.txt").unlink()

        _bash(t, "b1", "rm test_x.py hello.txt", apply)
        payload, net = t.summary()
        got = {f["name"]: (f["change"], f["added"], f["removed"]) for f in payload["files"]}
        assert got == {
            "keep.py": ("modified", 1, 0),
            "test_x.py": ("deleted", 0, 10),
            "hello.txt": ("deleted", 0, 1),
        }
        assert (payload["added"], payload["removed"]) == (1, 11)
        assert all(n.rows for n in net)


# ── 命令里的路径 ────────────────────────────────────────


class TestNamedPaths:
    def test_tokens(self, tmp_path):
        (tmp_path / "a.txt").write_text("")
        (tmp_path / "b.log").write_text("")
        got = ts.named_paths(
            "rm -f a.txt 'with space.md' *.log >out.txt 2>err.txt; FOO=1 cat ../x /etc/passwd",
            tmp_path,
        )
        rel = {os.path.relpath(p, tmp_path) for p in got}
        assert {"a.txt", "b.log", "err.txt", "out.txt", "with space.md"} <= rel
        # 工作目录外的、选项、VAR=value、重定向的文件描述符号都不算
        assert not {"../x", "-f", "FOO=1", "2"} & rel
        assert all(p.startswith(str(tmp_path) + os.sep) for p in got)

    def test_unbalanced_quotes_do_not_crash(self, tmp_path):
        assert ts.named_paths("echo 'oops > a.txt", tmp_path) is not None


# ── run_task 全链路（假 SDK 客户端）─────────────────────


def _fake_sdk(monkeypatch, script):
    """按 ``script`` 走 Bash 调用，真的调 options 里的 hook、真的改文件。

    每一步 ``(tool_use_id, input, apply, outcome)``，``outcome``：
    ``ok`` / ``fail``（退出码非 0）/ ``denied`` / ``interrupt``。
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
            for use_id, tool_input, apply, outcome in script:
                yield AssistantMessage(
                    content=[ToolUseBlock(id=use_id, name="Bash", input=tool_input)],
                    model="fake",
                )
                base = {"tool_name": "Bash", "tool_input": tool_input}
                await self._hooks("PreToolUse", base, use_id)
                if outcome != "denied":
                    apply()
                if outcome == "ok":
                    await self._hooks("PostToolUse", {**base, "tool_response": {}}, use_id)
                    content = "done"
                elif outcome == "fail":
                    await self._hooks(
                        "PostToolUseFailure", {**base, "error": "Exit code 1"}, use_id
                    )
                    content = "Exit code 1\nrm: b.txt: No such file"
                elif outcome == "interrupt":
                    await self._hooks(
                        "PostToolUseFailure",
                        {**base, "error": "interrupted", "is_interrupt": True},
                        use_id,
                    )
                    content = "[Request interrupted by user for tool use]"
                else:
                    content = "Permission to use Bash has been denied."
                yield UserMessage(
                    content=[
                        ToolResultBlock(
                            tool_use_id=use_id, content=content, is_error=outcome != "ok"
                        )
                    ]
                )
            yield ResultMessage(
                subtype="success", duration_ms=10, duration_api_ms=5, is_error=False,
                num_turns=1, session_id="s1", total_cost_usd=0.01, result="删好了",
            )

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", _FakeClient)


async def _run(tmp_path, monkeypatch, script):
    from task_server.runner import run_task

    _fake_sdk(monkeypatch, script)
    events: list[tuple[str, dict]] = []
    saved: dict[str, tuple[dict, list]] = {}

    async def decide(request):
        return Decision(allow=True)

    await run_task(
        "删掉 test 文件和 hello world 文件",
        ExecutionPolicy(workdir=tmp_path, allowed_dirs=(tmp_path,)),
        decide=decide,
        on_event=lambda k, p: events.append((k, json.loads(json.dumps(p)))),
        save_diff=lambda i, s, r: saved.__setitem__(i, (s, r)),
    )
    return events, saved


class TestRunTask:
    async def test_the_users_case(self, tmp_path, monkeypatch):
        """「删除这个 test 文件以及 hello world 文件」——agent 用 rm 删的。"""
        (tmp_path / "test_demo.py").write_text("def test_x():\n    assert True\n")
        (tmp_path / "hello_world.py").write_text('print("hello world")\n')
        env = tmp_path / ".env"
        env.write_text(f"KEY={SECRET}\n")

        def rm():
            (tmp_path / "test_demo.py").unlink()
            (tmp_path / "hello_world.py").unlink()

        events, saved = await _run(
            tmp_path, monkeypatch,
            [
                ("b1", {"command": "rm test_demo.py hello_world.py"}, rm, "ok"),
                ("b2", {"command": "rm .env"}, env.unlink, "ok"),
            ],
        )
        kinds = [k for k, _ in events]
        assert kinds == [
            "user_instruction",
            "tool_use", "tool_result", "file_diff", "file_diff",
            "tool_use", "tool_result", "file_diff",
            "result", "change_summary",
        ]
        diffs_ = [p for k, p in events if k == "file_diff"]
        assert [(d["name"], d["change"], d["removed"]) for d in diffs_] == [
            ("hello_world.py", "deleted", 1),
            ("test_demo.py", "deleted", 2),
            (".env", "deleted", 1),
        ]
        # 不顶替 Bash 那一行
        assert all(d["tool_use_id"] is None and d["via_tool_use_id"] for d in diffs_)
        assert saved[diffs_[0]["diff_id"]][1][-1] == ["-", 1, None, 'print("hello world")']
        net = dict(events)["change_summary"]
        assert {f["name"] for f in net["files"]} == {"hello_world.py", "test_demo.py", ".env"}
        assert net["removed"] == 4
        everything = json.dumps(events, ensure_ascii=False) + json.dumps(saved, ensure_ascii=False)
        assert SECRET not in everything

    async def test_denied_interrupted_and_failed(self, tmp_path, monkeypatch):
        for name in ("a.txt", "b.txt", "c.txt"):
            (tmp_path / name).write_text(f"{name}\n")
        events, _ = await _run(
            tmp_path, monkeypatch,
            [
                ("b1", {"command": "rm a.txt"}, lambda: (tmp_path / "a.txt").unlink(), "denied"),
                ("b2", {"command": "rm b.txt"}, lambda: (tmp_path / "b.txt").unlink(), "interrupt"),
                ("b3", {"command": "rm c.txt b.txt"}, lambda: (tmp_path / "c.txt").unlink(), "fail"),
            ],
        )
        diffs_ = [p for k, p in events if k == "file_diff"]
        assert [(d["name"], d["via_tool_use_id"]) for d in diffs_] == [("c.txt", "b3")]


async def test_permission_bridge_refreshes_the_bash_snapshot_after_allow():
    from types import SimpleNamespace

    from task_server.runner import _PermissionBridge

    calls = []

    async def decide(request):
        return Decision(allow=True)

    async def on_allow(name, use_id):
        calls.append((name, use_id))

    bridge = _PermissionBridge(decide, None)
    bridge.on_allow = on_allow
    ctx = SimpleNamespace(tool_use_id="b1", suggestions=None, description="")
    await bridge("Bash", {"command": "rm a.txt"}, ctx)
    assert calls == [("Bash", "b1")]
