# SPDX-License-Identifier: AGPL-3.0-only
"""英文支持（2026-11-28，docs/2026-11-28-英文支持.md）：task-server 这一半。

- 语言从哪来：``POST /tasks`` 的 ``lang`` 存进任务；别的请求看 ``X-Speech-Lang`` 头；
- 按任务的语言：播报稿、权限描述、系统提示（要模型用英文口语总结）、失败原因；
- 按请求的语言：回话、按 3 进度、4xx 的 detail；
- 中文（不带头、不带 lang）和以前逐字一样。
"""

from __future__ import annotations

import string

import pytest
from fastapi.testclient import TestClient

from task_server.api import create_app, describe_active
from task_server.executor import (
    CANCEL_ANNOUNCEMENT,
    DENY_ANNOUNCEMENT,
    DENY_CONFIRM_MESSAGE,
    INTERRUPTED_PREFACE,
    TIMEOUT_ANNOUNCEMENT,
    _EN_KEYS,
    _local,
)
from task_server.i18n import MESSAGES, localize_detail, normalize_lang, t
from task_server.policy import EXTRA_SYSTEM_PROMPT, EXTRA_SYSTEM_PROMPT_EN, system_prompt_for
from task_server.progress import describe_session_progress, spoken_duration
from task_server.providers import (
    KIND_CODEX,
    Provider,
    _CODEX_FAILURE_RULES,
    _FAILURE_RULES,
    _REASON_EN,
    describe_failure,
    localize_provider_error,
)
from task_server.runner import describe_request
from task_server.store import TaskStatus, TaskStore
from task_server.summarize import (
    CODE_PLACEHOLDER,
    DEFAULT_MAX_CHARS_EN,
    build_announcement,
    clean_for_speech,
    describe_changes,
    reply_to_speech,
    to_speech,
)

from conftest import confirm_request, wait_status
from test_codex_runner import fake_codex, policy, project  # noqa: F401  （pytest fixture）

EN = {"X-Speech-Lang": "en"}


class TestCatalog:
    def test_every_entry_has_english(self):
        assert [k for k, v in MESSAGES.items() if not v.get("en")] == []

    def test_placeholders_match(self):
        fmt = string.Formatter()
        for key, entry in MESSAGES.items():
            zh = {n for _, n, _, _ in fmt.parse(entry["zh"]) if n}
            en = {n for _, n, _, _ in fmt.parse(entry["en"]) if n}
            if key == "changed_many":
                # 中文说总数（「等 5 个文件」），英文说「还有几个」。
                zh, en = zh - {"count"}, en - {"more"}
            if key == "task_timeout":
                # 中文说秒，英文说分钟（这句会被念出来）。
                zh, en = zh - {"seconds"}, en - {"minutes"}
            # 英文可以少说一个值（任务、会话的编号是给程序看的，不念给人听），不能多出一个。
            assert en <= zh, key
            if key not in ("task_not_found", "session_not_found"):
                assert zh == en, key
            one = {n for _, n, _, _ in fmt.parse(entry.get("en_one", "")) if n}
            assert one <= en, key

    @pytest.mark.parametrize("raw,lang", [("en", "en"), ("en-US", "en"), (None, "zh"), ("zh", "zh"), ("de", "zh")])
    def test_normalize(self, raw, lang):
        assert normalize_lang(raw) == lang

    def test_executor_constants_match_the_catalog(self):
        """常量照旧是中文原文（老测试按原文断言），必须和目录里的中文逐字相同。"""
        for text, key in _EN_KEYS.items():
            assert t(key, "zh") == text, key
            assert _local(text, "en") == t(key, "en")
            assert _local(text, "zh") == text

    def test_every_failure_reason_has_english(self):
        reasons = {reason for _, reason in (*_FAILURE_RULES, *_CODEX_FAILURE_RULES)}
        assert reasons - set(_REASON_EN) == set()


class TestSummarizeEn:
    def test_placeholders_and_links(self):
        text = "Done.\n\n```py\nprint(1)\n```\n\nSee https://example.com/x?y=1 for details"
        cleaned = clean_for_speech(text, lang="en")
        assert "(code omitted, see the screen)" in cleaned
        assert "a link" in cleaned
        assert "代码" not in cleaned and "链接" not in cleaned

    def test_lines_end_with_a_period_not_a_chinese_one(self):
        cleaned = clean_for_speech("- updated api.py\n- fixed 中文 docs", lang="en")
        assert cleaned == "updated api.py. fixed 中文 docs."
        # 中文那套不变：含汉字的行补「。」
        assert clean_for_speech("- 改了 api.py\n- 修了文档") == "改了 api.py。 修了文档。"

    def test_english_cap_is_wider(self):
        sentence = "This is a reasonably long English sentence about the change. "
        text = sentence * 20
        spoken = to_speech(text, lang="en")
        assert 180 < len(spoken) <= DEFAULT_MAX_CHARS_EN
        assert spoken.endswith(".")
        # 同一段，中文默认上限 180 截得短得多
        assert len(to_speech(text)) <= 180

    def test_does_not_cut_inside_a_file_name(self):
        """英文句号得跟空白或到结尾：``api.py`` 里的点不是句子边界。"""
        head = "I changed the handler. " + "x" * 10
        text = head + " and also touched api.py which " + "y" * 400
        spoken = to_speech(text, max_chars=60, lang="en")
        assert spoken == "I changed the handler."

    def test_reply_says_there_is_more(self):
        text = "Step one is done. " * 300
        spoken = reply_to_speech(text, lang="en")
        assert spoken.endswith("There's more. See the screen.")

    def test_describe_changes(self):
        assert describe_changes(["/a/b/api.py"], lang="en") == "changed api.py"
        assert describe_changes(["a.py", "b.py"], lang="en") == "changed a.py and b.py"
        assert describe_changes(["a", "b", "c", "d", "e"], lang="en") == "changed a, b, c and 2 more files"
        assert describe_changes(["a", "b", "c", "d", "e"]) == "改了 a、b、c 等 5 个文件"

    def test_announcements(self):
        assert build_announcement(
            instruction="x", ok=False, pending_action="run the command rm -rf build", lang="en"
        ) == "The task needs your approval. The agent wants to run the command rm -rf build. Shall I go ahead?"
        assert build_announcement(instruction="x", ok=False, error="boom", lang="en") == (
            "The task couldn't be finished. boom"
        )
        assert build_announcement(instruction="x", ok=True, changed_files=["a.py"], lang="en") == (
            "Task done, changed a.py."
        )
        assert build_announcement(instruction="fix it", ok=True, lang="en") == "Task done: fix it"

    def test_chinese_defaults_are_unchanged(self):
        assert CODE_PLACEHOLDER == "（代码略，看屏幕）"
        assert build_announcement(instruction="x", ok=False, pending_action="执行命令 rm") == (
            "任务需要你确认才能继续。执行命令 rm。要我继续吗？"
        )


class TestDescribeRequestEn:
    def test_bash_with_hosts(self):
        text = describe_request("Bash", {"command": "curl -sS https://example.com/a"}, lang="en")
        assert text == "run the command curl -sS https://example.com/a, which reaches example.com"

    def test_web_write_plan_fallback(self):
        assert describe_request("WebFetch", {"url": "https://docs.python.org/3/"}, lang="en") == (
            "open the web page docs.python.org"
        )
        assert describe_request("Write", {"file_path": "/p/a.py"}, lang="en") == "change the file /p/a.py"
        assert describe_request("ExitPlanMode", {}, lang="en") == "carry out the plan"
        assert describe_request("Mystery", {}, "does a thing", lang="en") == "use Mystery: does a thing"

    def test_chinese_is_unchanged(self):
        assert describe_request("Bash", {"command": "ls"}) == "执行命令 ls"


class TestPromptsEn:
    def test_english_prompt_asks_for_a_spoken_english_summary(self):
        assert system_prompt_for("en") is EXTRA_SYSTEM_PROMPT_EN
        assert "plain spoken English" in EXTRA_SYSTEM_PROMPT_EN
        assert "Write / Edit" in EXTRA_SYSTEM_PROMPT_EN
        assert system_prompt_for("zh") is EXTRA_SYSTEM_PROMPT

    def test_codex_prompt(self):
        from task_server.codex_runner import CODEX_SYSTEM_PROMPT_EN

        assert "apply_patch" in CODEX_SYSTEM_PROMPT_EN
        assert "English" in CODEX_SYSTEM_PROMPT_EN


class TestProgressEn:
    def test_idle(self):
        assert describe_session_progress([], lang="en").spoken == "Nothing is in progress right now."

    def test_running_and_duration(self, tmp_path):
        from datetime import datetime, timedelta, timezone

        store = TaskStore(tmp_path / "t.db")
        task = store.create("Fix the flaky test", str(tmp_path), "1000", lang="en")
        store.transition(task.id, TaskStatus.RUNNING)
        running = store.get(task.id)
        started = datetime.fromisoformat(running.started_at)
        started = started if started.tzinfo else started.replace(tzinfo=timezone.utc)
        progress = describe_session_progress(
            [running], now=started + timedelta(minutes=3), lang="en"
        )
        assert progress.spoken == "Working on: Fix the flaky test. Running for 3 minutes."
        assert spoken_duration(30, "en") == "less than a minute"
        assert spoken_duration(60, "en") == "one minute"
        assert spoken_duration(3600, "en") == "one hour"
        assert spoken_duration(3720, "en") == "one hour 2 minutes"
        assert spoken_duration(7500, "en") == "2 hours 5 minutes"


class TestProvidersEn:
    def _provider(self, kind="anthropic"):
        return Provider(
            id="deepseek", name="DeepSeek", kind=kind, base_url="https://x", model="m1",
            small_model="", vision=False, configured=True,
        )

    def test_known_reason(self):
        assert describe_failure(self._provider(), "401 Unauthorized", "en") == (
            "DeepSeek reported a problem: the key is wrong or has expired"
        )
        assert describe_failure(self._provider(), "401 Unauthorized") == "DeepSeek 出错了：Key 不对或者已经失效"

    def test_bad_model_and_unknown(self):
        assert describe_failure(self._provider(), "model not found", "en") == (
            "DeepSeek reported a problem: it doesn't recognize the model name m1"
        )
        assert describe_failure(self._provider(), "", "en") == (
            "DeepSeek reported a problem: There are no further details."
        )
        # 认不出来的原文照样给，前面有一句人话领着。
        assert describe_failure(self._provider(), "E_WEIRD 12", "en") == "DeepSeek reported a problem: E_WEIRD 12"

    def test_codex(self):
        assert describe_failure(self._provider(KIND_CODEX), "usageLimitExceeded", "en").startswith(
            "DeepSeek reported a problem: the Codex usage limit of the ChatGPT plan is reached"
        )

    def test_launch_errors(self):
        assert localize_provider_error("DeepSeek 的 Key 没填：在 Mac 控制台「…」›「AI 接口」里填", "en") == (
            "DeepSeek has no key yet. Enter one under AI Providers in the Mac console."
        )
        assert localize_provider_error("DeepSeek 的 Key 没填：x", "zh") == "DeepSeek 的 Key 没填：x"

    def test_image_details(self):
        assert localize_detail("一次最多带 4 张图", "en") == "You can attach at most 4 images at a time."
        assert localize_detail("缩略图太大了", "en") == "The thumbnail is too large."
        assert localize_detail("缩略图太大了", "zh") == "缩略图太大了"


class TestStoreLang:
    def test_english_is_stored_and_chinese_stays_null(self, tmp_path):
        store = TaskStore(tmp_path / "t.db")
        en_task = store.create("Fix it", str(tmp_path), "1000", lang="en")
        zh_task = store.create("修一下", str(tmp_path), "1000")
        store.close()
        reopened = TaskStore(tmp_path / "t.db")
        assert reopened.get(en_task.id).lang == "en"
        assert reopened.get(zh_task.id).lang == "zh"
        raw = reopened._conn.execute("SELECT lang FROM tasks WHERE id = ?", (zh_task.id,)).fetchone()
        assert raw["lang"] is None

    def test_old_database_gets_the_column(self, tmp_path):
        import sqlite3

        path = tmp_path / "old.db"
        conn = sqlite3.connect(path)
        conn.executescript(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, instruction TEXT NOT NULL, workdir TEXT NOT NULL,"
            " caller_id TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT,"
            " finished_at TEXT, result_text TEXT, announcement TEXT, error TEXT, session_id TEXT,"
            " pending_action TEXT, announced INTEGER NOT NULL DEFAULT 0, changed_files TEXT NOT NULL DEFAULT '[]');"
            "INSERT INTO tasks (id, instruction, workdir, caller_id, status, created_at)"
            " VALUES ('old1', '老活', '/w', '1000', 'done', '2026-01-01T00:00:00');"
        )
        conn.commit()
        conn.close()
        store = TaskStore(path)
        assert store.get("old1").lang == "zh"


class TestExecutorEn:
    async def test_english_task_reaches_the_runner_in_english(self, executor, store, workdir, fake_agent):
        task = store.create("Fix the README", workdir, "1000", lang="en")
        fake_agent.result = None
        await executor.run_once()
        assert fake_agent.langs == ["en"]
        assert store.get(task.id).status is TaskStatus.DONE

    async def test_chinese_task_does_not_pass_lang(self, executor, store, workdir, fake_agent):
        store.create("补全 README", workdir, "1000")
        await executor.run_once()
        assert fake_agent.langs == [None]

    async def test_english_permission_announcement(self, executor, store, workdir, fake_agent):
        import asyncio

        fake_agent.requests = [confirm_request("run the command curl https://example.com")]
        task = store.create("Fetch it", workdir, "1000", lang="en")
        runner = asyncio.create_task(executor.run_once())
        paused = await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        assert paused.announcement.startswith("The task needs your approval. The agent wants to run the command curl")
        denied = await executor.deny(task.id)
        assert denied.announcement == t("deny_announcement", "en")
        await runner
        assert fake_agent.decisions[-1].message == t("deny_confirm_model", "en")

    async def test_chinese_deny_is_unchanged(self, executor, store, workdir, fake_agent):
        import asyncio

        fake_agent.requests = [confirm_request()]
        task = store.create("看看", workdir, "1000")
        runner = asyncio.create_task(executor.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        denied = await executor.deny(task.id)
        assert denied.announcement == DENY_ANNOUNCEMENT
        await runner
        assert fake_agent.decisions[-1].message == DENY_CONFIRM_MESSAGE

    def test_constants_are_still_chinese(self):
        assert CANCEL_ANNOUNCEMENT == "好的，停下了。"
        assert TIMEOUT_ANNOUNCEMENT.startswith("等你批准")
        assert INTERRUPTED_PREFACE.startswith("（上一条指令")


@pytest.fixture
def api(tmp_path, monkeypatch):
    from task_server.api import ActiveProject
    from task_server.executor import TaskExecutor

    root = tmp_path / "projects"
    root.mkdir()
    monkeypatch.setattr("task_server.api.settings.allowed_dirs", str(root), raising=False)
    store = TaskStore(tmp_path / "tasks.db")
    executor = TaskExecutor(store, allowed_dirs=[root], timeout_seconds=5)
    active = ActiveProject()
    active.set(str(root))

    async def idle():
        import asyncio

        await asyncio.Event().wait()

    monkeypatch.setattr(executor, "run_forever", idle)
    with TestClient(create_app(store, executor, active)) as client:
        yield client, store


class TestApiEn:
    def test_capability(self, api):
        client, _ = api
        assert "lang_en" in client.get("/health").json()["capabilities"]

    def test_dispatch_in_english_stores_the_language(self, api):
        client, store = api
        reply = client.post("/tasks", json={"instruction": "Fix the tests", "lang": "en"}).json()
        assert reply["spoken"] == "Got it, I'm on it. I'll call you back when it's done."
        assert store.get(reply["task_id"]).lang == "en"
        assert client.get(f"/tasks/{reply['task_id']}").json()["lang"] == "en"

    def test_header_alone_also_counts(self, api):
        client, store = api
        reply = client.post("/tasks", json={"instruction": "Fix it"}, headers=EN).json()
        assert store.get(reply["task_id"]).lang == "en"

    def test_chinese_dispatch_is_unchanged(self, api):
        client, store = api
        reply = client.post("/tasks", json={"instruction": "修测试"}).json()
        assert reply["spoken"] == "收到，我这就去办，完成之后回拨给你。"
        assert store.get(reply["task_id"]).lang == "zh"

    def test_status_auto_plan_follow_the_header(self, api):
        client, _ = api
        assert client.get("/status", headers=EN).json()["spoken"] == "No tasks are running right now."
        assert client.get("/status").json()["spoken"] == "现在没有在跑的任务。"
        assert client.post("/auto", json={}, headers=EN).json()["spoken"].startswith("Auto-approve is on.")
        assert client.post("/auto", json={}, headers=EN).json()["spoken"].startswith("Auto-approve is off.")
        assert client.post("/plan", json={}, headers=EN).json()["spoken"].startswith("Plan mode is on.")

    def test_progress_and_404_follow_the_header(self, api):
        client, store = api
        session = store.create_session(str(store.db_path.parent / "projects"))
        assert client.get(f"/sessions/{session.id}/progress", headers=EN).json()["spoken"] == (
            "Nothing is in progress right now."
        )
        assert client.get("/sessions/nope/progress", headers=EN).json()["detail"] == (
            "That session no longer exists."
        )
        assert client.get("/sessions/nope/progress").json()["detail"] == "没有编号为 nope 的会话"

    def test_describe_active(self, tmp_path):
        store = TaskStore(tmp_path / "t.db")
        for i in range(2):
            store.create(f"job {i}", str(tmp_path), "1000")
        assert describe_active(store.list_active(), "en") == "2 more queued."


class TestRunnersEn:
    async def test_claude_gets_the_english_prompt(self, tmp_path, monkeypatch):
        from test_runner import TestRunTaskModel as Base  # 同一套抓 options 的办法

        from task_server.policy import ExecutionPolicy
        from task_server.runner import Decision, run_task

        captured = Base._capture_options(monkeypatch)

        async def decide(request):
            return Decision(allow=True)

        exec_policy = ExecutionPolicy(workdir=tmp_path, allowed_dirs=(tmp_path,))
        await run_task("Fix it", exec_policy, decide=decide, lang="en")
        assert captured["options"].system_prompt["append"] == EXTRA_SYSTEM_PROMPT_EN
        await run_task("修一下", exec_policy, decide=decide)
        assert captured["options"].system_prompt["append"] == EXTRA_SYSTEM_PROMPT

    async def test_codex_gets_english_instructions_and_descriptions(self, fake_codex, policy, project):  # noqa: F811
        from test_codex_runner import Recorder, command_steps, go, message, sent

        from task_server.codex_runner import CODEX_SYSTEM_PROMPT_EN

        binary, script, received = fake_codex
        script({"turns": [[
            *command_steps("c1", "rm a.txt", str(project)),
            message("Removed the file."),
        ]]})
        rec = Recorder()
        result = await go(binary, policy, rec, lang="en")
        assert result.ok
        assert sent(received(), "thread/start")[0]["developerInstructions"] == CODEX_SYSTEM_PROMPT_EN
        assert rec.asked and rec.asked[0].description.startswith("run the command rm a.txt")
