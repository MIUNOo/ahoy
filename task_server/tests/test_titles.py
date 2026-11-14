# SPDX-License-Identifier: AGPL-3.0-only
"""会话标题用概括出来的那个（2026-11-08，见 task_server.titles）。"""

from __future__ import annotations

import json
import sqlite3

import httpx
import pytest

from task_server import executor as executor_module
from task_server.events import EVENT_SESSION
from task_server.executor import TaskExecutor
from task_server.providers import MemoryKeys, ProviderRegistry
from task_server.runtime_state import AutoMode, PlanMode
from task_server.store import SOURCE_AI, SOURCE_AUTO, SOURCE_USER, TaskStore
from task_server.titles import TitleSources, clean_title, generate_title

SECRET = "sk-title-test"


class TestCleanTitle:
    def test_strips_wrappers_and_punctuation(self):
        assert clean_title("「修复登录页的报错」。") == "修复登录页的报错"
        assert clean_title('标题："Fix login bug".') == "Fix login bug"
        assert clean_title("\n\n  整理 README  \n第二行解释") == "整理 README"

    def test_empty_is_none(self):
        assert clean_title(None) is None
        assert clean_title("  「」。 ") is None

    def test_caps_length(self):
        assert len(clean_title("字" * 100)) == 30


class TestGenerate:
    async def test_posts_to_the_small_model(self, tmp_path):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["auth"] = request.headers["authorization"]
            seen["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={"content": [{"type": "thinking", "thinking": "嗯"},
                                  {"type": "text", "text": "「整理 README」"}]},
            )

        registry = ProviderRegistry(tmp_path / "p.json", MemoryKeys({"kimi": SECRET}))
        launch = registry.launch("kimi")
        title = await generate_title(
            launch, "帮我把 README 整理一下", transport=httpx.MockTransport(handler)
        )
        assert title == "整理 README"
        assert seen["url"] == "https://api.moonshot.cn/anthropic/v1/messages"
        assert seen["auth"] == f"Bearer {SECRET}"
        assert seen["body"]["model"] == "kimi-k3"
        assert "README" in seen["body"]["messages"][0]["content"]
        # 不要结构化输出：那正是 CLI 在这些家起不了标题的原因
        assert "output_format" not in seen["body"]

    async def test_failure_is_none(self, tmp_path):
        registry = ProviderRegistry(tmp_path / "p.json", MemoryKeys({"kimi": SECRET}))
        transport = httpx.MockTransport(lambda r: httpx.Response(400, text="bad"))
        assert await generate_title(registry.launch("kimi"), "x", transport=transport) is None


# ── 存储 ─────────────────────────────────────────────


class TestStore:
    def test_first_instruction_is_a_placeholder(self, store, workdir):
        session = store.create_session(workdir)
        assert session.title_source is None
        store.create(instruction="帮我看看这个目录", workdir=workdir, caller_id="app",
                     session_id=session.id)
        got = store.get_session(session.id)
        assert got.title == "帮我看看这个目录" and got.title_source == SOURCE_AUTO

    def test_given_title_is_the_users(self, store, workdir):
        assert store.create_session(workdir, "我的会话").title_source == SOURCE_USER

    def test_old_db_gets_the_column(self, tmp_path):
        path = tmp_path / "old.db"
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '',"
            " workdir TEXT NOT NULL, claude_session_id TEXT, status TEXT NOT NULL DEFAULT 'idle',"
            " created_at TEXT NOT NULL, last_active_at TEXT NOT NULL, archived_at TEXT)"
        )
        conn.execute(
            "INSERT INTO sessions (id, title, workdir, created_at, last_active_at)"
            " VALUES ('old1', '老标题', '/tmp', '2026-01-01', '2026-01-01')"
        )
        conn.commit()
        conn.close()
        store = TaskStore(path)
        assert store.get_session("old1").title_source is None
        store.close()


# ── 执行器 ───────────────────────────────────────────


class FakeTitles:
    def __init__(self, cli: str | None = None, generated: str | None = None):
        self.cli = cli
        self.generated = generated
        self.cli_calls: list[tuple[str, str]] = []
        self.generate_calls: list[tuple[str, str]] = []

    def sources(self) -> TitleSources:
        def read_cli(claude_session_id, workdir):
            self.cli_calls.append((claude_session_id, workdir))
            # 给个列表 = 一次一次往下读（模拟 CLI 晚写 / 改写），读到最后一个就停在那
            if isinstance(self.cli, list):
                return self.cli.pop(0) if len(self.cli) > 1 else self.cli[0]
            return self.cli

        async def generate(launch, instruction):
            self.generate_calls.append((launch.provider.id, instruction))
            return self.generated

        return TitleSources(read_cli=read_cli, generate=generate)


@pytest.fixture
def make_executor(store, workspace, fake_agent, monkeypatch, tmp_path):
    async def fake_run_task(instruction, policy, **kwargs):
        return await fake_agent.run(instruction, policy, **kwargs)

    monkeypatch.setattr(executor_module, "run_task", fake_run_task)
    # 收场后隔几秒的那次复查：测试里不等（2026-11-09）
    monkeypatch.setattr(executor_module, "TITLE_RECHECK_SECONDS", 0)

    def make(titles: FakeTitles) -> TaskExecutor:
        return TaskExecutor(
            store,
            allowed_dirs=[workspace],
            timeout_seconds=60,
            auto_mode=AutoMode(),
            plan_mode=PlanMode(),
            permission_timeout=5,
            providers=ProviderRegistry(tmp_path / "providers.json", MemoryKeys({"kimi": SECRET})),
            titles=titles.sources(),
        )

    return make


def _session_with_task(store, workdir, provider=None, instruction="帮我看一下这个目录下面有哪些文件"):
    session = store.create_session(workdir, provider=provider)
    store.create(instruction=instruction, workdir=workdir, caller_id="app", session_id=session.id)
    return session


def _session_events(executor):
    return [e for e in executor.bus._buffer if e.type == EVENT_SESSION]


class TestExecutorTitles:
    async def test_cli_title_replaces_the_placeholder(self, make_executor, store, workdir):
        titles = FakeTitles(cli="目录文件列表")
        executor = make_executor(titles)
        session = _session_with_task(store, workdir)
        await executor.run_once()
        await executor.drain_titles()
        got = store.get_session(session.id)
        assert got.title == "目录文件列表" and got.title_source == SOURCE_AI
        assert titles.cli_calls == [("fake-session", workdir)]
        # 推了一条带新标题的会话事件：App 列表 / 会话页当场跟上
        assert _session_events(executor)[-1].data["title"] == "目录文件列表"

    async def test_user_title_is_never_touched(self, make_executor, store, workdir):
        titles = FakeTitles(cli="目录文件列表")
        executor = make_executor(titles)
        session = store.create_session(workdir, "我自己起的")
        store.create(instruction="随便", workdir=workdir, caller_id="app", session_id=session.id)
        await executor.run_once()
        await executor.drain_titles()
        assert store.get_session(session.id).title == "我自己起的"
        assert titles.cli_calls == []

    async def test_third_party_without_cli_title_generates_one(self, make_executor, store, workdir):
        titles = FakeTitles(cli=None, generated="目录文件清单")
        executor = make_executor(titles)
        session = _session_with_task(store, workdir, provider="kimi")
        await executor.run_once()
        await executor.drain_titles()
        got = store.get_session(session.id)
        assert got.title == "目录文件清单" and got.title_source == SOURCE_AI
        assert titles.generate_calls == [("kimi", "帮我看一下这个目录下面有哪些文件")]

    async def test_claude_without_cli_title_keeps_placeholder(self, make_executor, store, workdir):
        titles = FakeTitles(cli=None, generated="不该用到")
        executor = make_executor(titles)
        session = _session_with_task(store, workdir)
        await executor.run_once()
        await executor.drain_titles()
        got = store.get_session(session.id)
        assert got.title_source == SOURCE_AUTO
        assert titles.generate_calls == []

    async def test_generated_only_once_per_session(self, make_executor, store, workdir):
        titles = FakeTitles(cli=None, generated=None)
        executor = make_executor(titles)
        session = _session_with_task(store, workdir, provider="kimi")
        await executor.run_once()
        await executor.drain_titles()
        store.create(instruction="再来", workdir=workdir, caller_id="app", session_id=session.id)
        await executor.run_once()
        await executor.drain_titles()
        assert len(titles.generate_calls) == 1

    async def test_claude_never_generates_even_across_turns(self, make_executor, store, workdir):
        titles = FakeTitles(cli=None, generated="不该用到")
        executor = make_executor(titles)
        session = _session_with_task(store, workdir)
        await executor.run_once()
        await executor.drain_titles()
        store.create(instruction="再来", workdir=workdir, caller_id="app", session_id=session.id)
        await executor.run_once()
        await executor.drain_titles()
        assert titles.generate_calls == []
        # 每轮都读 CLI：收场一次 + 隔几秒复查一次，两轮共四次——不是「试一次就放弃」
        assert len(titles.cli_calls) == 4
        assert store.get_session(session.id).title_source == SOURCE_AUTO

    async def test_late_cli_title_caught_by_recheck(self, make_executor, store, workdir):
        # 收场那一刻 CLI 还没写标题，隔几秒复查时写上了
        titles = FakeTitles(cli=[None, "目录文件列表"])
        executor = make_executor(titles)
        session = _session_with_task(store, workdir)
        await executor.run_once()
        await executor.drain_titles()
        got = store.get_session(session.id)
        assert got.title == "目录文件列表" and got.title_source == SOURCE_AI
        assert len(titles.cli_calls) == 2

    async def test_cli_title_picked_up_on_later_turn(self, make_executor, store, workdir):
        titles = FakeTitles(cli=[None, None, "目录文件列表"])
        executor = make_executor(titles)
        session = _session_with_task(store, workdir)
        await executor.run_once()
        await executor.drain_titles()
        assert store.get_session(session.id).title_source == SOURCE_AUTO
        store.create(instruction="再来", workdir=workdir, caller_id="app", session_id=session.id)
        await executor.run_once()
        await executor.drain_titles()
        got = store.get_session(session.id)
        assert got.title == "目录文件列表" and got.title_source == SOURCE_AI
        assert _session_events(executor)[-1].data["title"] == "目录文件列表"

    async def test_cli_rewrite_propagates(self, make_executor, store, workdir):
        titles = FakeTitles(cli="第一版标题")
        executor = make_executor(titles)
        session = _session_with_task(store, workdir)
        await executor.run_once()
        await executor.drain_titles()
        assert store.get_session(session.id).title == "第一版标题"
        titles.cli = "改写后的标题"
        store.create(instruction="再来", workdir=workdir, caller_id="app", session_id=session.id)
        await executor.run_once()
        await executor.drain_titles()
        got = store.get_session(session.id)
        assert got.title == "改写后的标题" and got.title_source == SOURCE_AI
        assert _session_events(executor)[-1].data["title"] == "改写后的标题"

    async def test_user_rename_after_ai_title_sticks(self, make_executor, store, workdir):
        titles = FakeTitles(cli="目录文件列表")
        executor = make_executor(titles)
        session = _session_with_task(store, workdir)
        await executor.run_once()
        await executor.drain_titles()
        store.update_session(session.id, title="我改的名", title_source=SOURCE_USER)
        titles.cli = "CLI 又改了"
        store.create(instruction="再来", workdir=workdir, caller_id="app", session_id=session.id)
        await executor.run_once()
        await executor.drain_titles()
        executor.backfill_titles()
        await executor.drain_titles()
        got = store.get_session(session.id)
        assert got.title == "我改的名" and got.title_source == SOURCE_USER

    async def test_backfill_follows_cli_rewrite_of_ai_title(self, make_executor, store, workdir):
        titles = FakeTitles(cli="新的 CLI 标题", generated="不该用到")
        executor = make_executor(titles)
        session = _session_with_task(store, workdir)
        store.update_session(
            session.id, claude_session_id="old-claude", title="旧标题", title_source=SOURCE_AI
        )
        executor.backfill_titles()
        await executor.drain_titles()
        assert store.get_session(session.id).title == "新的 CLI 标题"
        assert titles.generate_calls == []

    async def test_backfill_reads_old_sessions(self, make_executor, store, workdir):
        titles = FakeTitles(cli="老会话的标题")
        executor = make_executor(titles)
        session = _session_with_task(store, workdir)
        store.update_session(session.id, claude_session_id="old-claude")
        executor.backfill_titles()
        await executor.drain_titles()
        assert store.get_session(session.id).title == "老会话的标题"

    def test_off_without_sources(self, store, workspace, workdir):
        executor = TaskExecutor(store, allowed_dirs=[workspace])
        executor.backfill_titles()  # 不给 titles：什么都不做，也不需要事件循环
