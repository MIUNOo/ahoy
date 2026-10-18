# SPDX-License-Identifier: AGPL-3.0-only
"""会话模型测试（M3）。

M3 的三件事各有各的失败方式，测试也就分成三组：

- **归属**——每个任务必属一个会话，同一会话的下一轮 resume 得上上一轮的
  上下文。测不到的话，「刚才那个文件再改一下」会静悄悄变成一次全新对话，
  用户只会看到它改错了文件。
- **并发**——每会话至多一轮、会话之间并发（上限 3）、同一 workdir 串行。
  这三条只有在"一个会话卡住"的时候才分得出对错，所以每个用例都要真的卡住
  一个会话再看别人跑不跑得动。
- **按钮**——App 按 request_id 答，电话按 task_id 答，两条路打到同一个
  Future，谁先答算谁的。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from task_server import executor as executor_module
from task_server.events import (
    EVENT_PERMISSION_REQUEST,
    EVENT_RESET,
    EVENT_SESSION,
    EVENT_TASK,
    EVENT_TRANSCRIPT,
    EventBus,
)
from task_server.executor import TaskExecutor
from task_server.runner import Decision, RunResult
from task_server.store import (
    SessionNotFound,
    SessionStatus,
    TaskStatus,
    TaskStore,
    auto_title,
)

from conftest import confirm_request, choice_request, wait_status


# ── 归属：会话与任务 ────────────────────────────────────


class TestSessionModel:
    def test_a_task_always_belongs_to_a_session(self, store, workdir):
        task = store.create("补全 README", workdir, "1000")
        assert task.session_id
        assert store.get_session(task.session_id).workdir == workdir

    def test_the_first_instruction_names_the_session(self, store, workdir):
        task = store.create("把安装步骤改成 macOS 的", workdir, "1000")
        assert store.get_session(task.session_id).title == "把安装步骤改成 macOS 的"

    def test_a_long_instruction_is_trimmed(self, store, workdir):
        task = store.create("啊" * 80, workdir, "1000")
        assert len(store.get_session(task.session_id).title) == 30

    def test_the_title_is_only_set_once(self, store, workdir):
        first = store.create("头一句", workdir, "1000")
        store.create("第二句", workdir, "1000")
        assert store.get_session(first.session_id).title == "头一句"

    def test_renaming_sticks(self, store, workdir):
        task = store.create("头一句", workdir, "1000")
        store.update_session(task.session_id, title="重构 README")
        store.create("第三句", workdir, "1000")
        assert store.get_session(task.session_id).title == "重构 README"

    def test_tasks_in_the_same_workdir_share_a_session(self, store, workdir):
        a = store.create("活 A", workdir, "1000")
        b = store.create("活 B", workdir, "1000")
        assert a.session_id == b.session_id

    def test_the_session_fixes_the_workdir(self, store, workdir, tmp_path):
        """会话固定一个目录：指定了会话就以会话的 workdir 为准。

        不这样的话，同一条 claude 对话会在两个目录之间跳，上下文里的相对
        路径全部错位。
        """
        session = store.create_session(workdir)
        task = store.create("活", str(tmp_path / "别处"), "1000", session_id=session.id)
        assert task.workdir == workdir

    def test_archived_sessions_leave_the_list(self, store, workdir):
        session = store.create_session(workdir)
        store.archive_session(session.id)
        assert session.id not in [s.id for s in store.list_sessions()]
        assert session.id in [
            s.id for s in store.list_sessions(include_archived=True)
        ]

    def test_archiving_keeps_the_history(self, store, workdir):
        task = store.create("活", workdir, "1000")
        store.append_event(task.id, "assistant_text", {"text": "干完了"})
        store.archive_session(task.session_id)
        # 归档是软删除：任务和 transcript 都还在
        assert store.get(task.id).id == task.id
        assert len(store.list_session_events(task.session_id)) == 1

    def test_archived_sessions_are_not_the_latest_active_one(self, store, workdir):
        first = store.create_session(workdir, "甲")
        store.archive_session(first.id)
        assert store.latest_active_session() is None

    def test_latest_active_is_the_most_recently_touched(self, store, workdir):
        old = store.create_session(workdir, "旧")
        fresh = store.create_session(workdir, "新")
        store.touch_session(old.id)
        assert store.latest_active_session().id == old.id
        store.touch_session(fresh.id)
        assert store.latest_active_session().id == fresh.id

    def test_unknown_session_raises(self, store):
        with pytest.raises(SessionNotFound):
            store.get_session("nope")

    def test_unknown_field_is_rejected(self, store, workdir):
        session = store.create_session(workdir)
        with pytest.raises(ValueError, match="不可更新的会话字段"):
            store.update_session(session.id, 状态="hacked")

    def test_auto_title_squashes_whitespace(self):
        assert auto_title("  改一下\n  README  ") == "改一下 README"


class TestSessionTranscript:
    def test_seq_runs_across_the_whole_session(self, store, workdir):
        a = store.create("活 A", workdir, "1000")
        b = store.create("活 B", workdir, "1000")
        store.append_event(a.id, "user_instruction", {"text": "A"})
        store.append_event(b.id, "user_instruction", {"text": "B"})
        events = store.list_session_events(a.session_id)
        assert [e.seq for e in events] == [1, 2]
        assert [e.task_id for e in events] == [a.id, b.id]

    def test_after_catches_up_from_a_cursor(self, store, workdir):
        task = store.create("活", workdir, "1000")
        for i in range(5):
            store.append_event(task.id, "assistant_text", {"i": i})
        tail = store.list_session_events(task.session_id, after=3)
        assert [e.payload["i"] for e in tail] == [3, 4]

    def test_two_sessions_do_not_mix(self, store, workdir, tmp_path):
        other = tmp_path / "另一个项目"
        other.mkdir()
        a = store.create("活 A", workdir, "1000")
        b = store.create("活 B", str(other), "1000")
        assert a.session_id != b.session_id
        store.append_event(a.id, "assistant_text", {"text": "a"})
        store.append_event(b.id, "assistant_text", {"text": "b"})
        assert [e.payload["text"] for e in store.list_session_events(a.session_id)] == ["a"]
        assert [e.payload["text"] for e in store.list_session_events(b.session_id)] == ["b"]


# ── 并发：一个会话卡住，别的照跑 ─────────────────────────


@dataclass
class ScriptedAgent:
    """可以卡在半路的假 agent。

    ``gate`` 一天不开，被它接住的那一轮就一天不结束——这正是"卡在等权限"
    的等价物，而并发规则只有在有人卡住的时候才分得出对错。
    """

    gate: asyncio.Event
    started: list[str] = field(default_factory=list)
    finished: list[str] = field(default_factory=list)
    # 这些指令不等闸门，直接跑完
    passthrough: tuple[str, ...] = ()
    # 这些指令会撞上一次权限请求
    asks: tuple[str, ...] = ()
    decisions: list[Decision] = field(default_factory=list)

    async def __call__(self, instruction, policy, *, decide, on_event=None, **kwargs):
        self.started.append(instruction)
        if on_event is not None:
            on_event("user_instruction", {"text": instruction})
        if instruction in self.asks:
            self.decisions.append(await decide(confirm_request()))
        elif instruction not in self.passthrough:
            await self.gate.wait()
        self.finished.append(instruction)
        if on_event is not None:
            on_event("result", {"is_error": False, "text": "好了"})
        return RunResult(ok=True, result_text="好了", session_id="claude-x")


@pytest.fixture
def scripted(monkeypatch):
    agent = ScriptedAgent(gate=asyncio.Event())
    monkeypatch.setattr(executor_module, "run_task", agent)
    return agent


def _executor(store, workspace, **kwargs) -> TaskExecutor:
    return TaskExecutor(
        store,
        allowed_dirs=[Path(workspace)],
        timeout_seconds=60,
        permission_timeout=5,
        **kwargs,
    )


async def _until(predicate, timeout=2.0, message="条件没在时限内成立"):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(message)


async def _still(predicate, seconds=0.15):
    """确认某个条件在一小段时间里**保持**成立（用来证明"没有偷跑"）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while loop.time() < deadline:
        assert predicate(), "条件中途被打破"
        await asyncio.sleep(0.01)


@pytest.fixture
async def loop_runner():
    """跑起调度循环，测完收干净。"""
    tasks: list[asyncio.Task] = []

    def start(executor: TaskExecutor) -> asyncio.Task:
        task = asyncio.create_task(executor.run_forever(), name="loop")
        tasks.append(task)
        return task

    yield start
    for task in tasks:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def _dir(workspace, name: str) -> str:
    path = Path(workspace) / name
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


class TestSessionConcurrency:
    async def test_sessions_in_different_dirs_run_side_by_side(
        self, store, workspace, scripted, loop_runner
    ):
        for name in ("甲", "乙"):
            store.create(f"活 {name}", _dir(workspace, name), "1000")
        ex = _executor(store, workspace)
        loop_runner(ex)
        await _until(lambda: len(scripted.started) == 2, message="两个会话没能并发")

    async def test_one_round_per_session(self, store, workspace, scripted, loop_runner):
        """同一个会话的第二个活得等第一个跑完 —— 一条对话不能自己和自己并发。"""
        workdir = _dir(workspace, "甲")
        store.create("第一件事", workdir, "1000")
        store.create("第二件事", workdir, "1000")
        ex = _executor(store, workspace)
        loop_runner(ex)
        await _until(lambda: scripted.started == ["第一件事"])
        await _still(lambda: scripted.started == ["第一件事"])
        scripted.gate.set()
        await _until(lambda: scripted.started == ["第一件事", "第二件事"])

    async def test_same_workdir_sessions_are_serialised(
        self, store, workspace, scripted, loop_runner
    ):
        """两个会话改同一个项目会互相踩，所以按 workdir 串行。"""
        workdir = _dir(workspace, "甲")
        first = store.create_session(workdir, "会话一")
        second = store.create_session(workdir, "会话二")
        store.create("会话一的活", workdir, "1000", session_id=first.id)
        store.create("会话二的活", workdir, "1000", session_id=second.id)
        ex = _executor(store, workspace)
        loop_runner(ex)
        await _until(lambda: scripted.started == ["会话一的活"])
        await _still(lambda: scripted.started == ["会话一的活"])
        scripted.gate.set()
        await _until(lambda: len(scripted.started) == 2)

    async def test_a_workdir_blocked_task_stays_queued(
        self, store, workspace, scripted, loop_runner
    ):
        """等目录空出来的活要**如实**停在 queued。

        领取会把任务置成 running，而一个连模型都还没进的任务显示成"正在做"，
        /status 和 /health 就在说谎——实测里它报了三分钟 running。
        """
        workdir = _dir(workspace, "甲")
        first = store.create_session(workdir, "会话一")
        second = store.create_session(workdir, "会话二")
        store.create("会话一的活", workdir, "1000", session_id=first.id)
        blocked = store.create("会话二的活", workdir, "1000", session_id=second.id)
        ex = _executor(store, workspace)
        loop_runner(ex)
        await _until(lambda: scripted.started == ["会话一的活"])
        await _still(lambda: store.get(blocked.id).status is TaskStatus.QUEUED)
        assert store.get_session(second.id).status is SessionStatus.IDLE
        scripted.gate.set()
        await _until(lambda: store.get(blocked.id).status is TaskStatus.DONE)

    async def test_at_most_three_sessions_at_once(
        self, store, workspace, scripted, loop_runner
    ):
        for name in "甲乙丙丁":
            store.create(f"活 {name}", _dir(workspace, name), "1000")
        ex = _executor(store, workspace)
        loop_runner(ex)
        await _until(lambda: len(scripted.started) == 3)
        await _still(lambda: len(scripted.started) == 3)
        scripted.gate.set()
        await _until(lambda: len(scripted.started) == 4)

    async def test_waiting_for_a_button_does_not_block_other_sessions(
        self, store, workspace, scripted, loop_runner
    ):
        """M2 遗留的痛点：一个任务卡在等授权，全世界排队。

        现在卡住的只有它自己那个会话。这条是 M3 存在的直接理由。
        """
        scripted.asks = ("要授权的活",)
        scripted.passthrough = ("普通的活",)
        blocked = store.create("要授权的活", _dir(workspace, "甲"), "1000")
        free = store.create("普通的活", _dir(workspace, "乙"), "1000")
        ex = _executor(store, workspace)
        loop_runner(ex)

        await wait_status(store, blocked.id, TaskStatus.NEEDS_CONFIRM)
        # 另一个会话照跑到底
        await _until(lambda: store.get(free.id).status is TaskStatus.DONE)
        # 按下按钮，卡着的那个从阻塞点继续
        await ex.approve(blocked.id)
        await _until(lambda: store.get(blocked.id).status is TaskStatus.DONE)
        assert [d.allow for d in scripted.decisions] == [True]


class TestSessionStatus:
    async def test_status_follows_the_round(self, store, workspace, scripted, loop_runner):
        scripted.asks = ("要授权的活",)
        task = store.create("要授权的活", _dir(workspace, "甲"), "1000")
        ex = _executor(store, workspace)
        loop_runner(ex)

        await _until(
            lambda: store.get_session(task.session_id).status is SessionStatus.WAITING,
            message="停下来等人时会话该是 waiting",
        )
        await ex.approve(task.id)
        await _until(
            lambda: store.get_session(task.session_id).status is SessionStatus.IDLE,
            message="跑完之后会话该回到 idle",
        )

    async def test_a_refused_workdir_still_releases_the_session(
        self, store, workspace, scripted, tmp_path
    ):
        """越界目录的活根本进不了模型，但会话不能就此挂在"在跑"上。"""
        outside = tmp_path / "别处"
        outside.mkdir()
        task = store.create("越界的活", str(outside), "1000")
        ex = _executor(store, workspace)
        await ex.run_once()
        assert store.get(task.id).status is TaskStatus.FAILED
        assert store.get_session(task.session_id).status is SessionStatus.IDLE
        assert ex.active_tasks == []


# ── 按钮：request_id 与 task_id 两条路 ───────────────────


class TestPermissionRequests:
    async def test_the_app_button_reaches_the_same_future(
        self, store, workspace, scripted, loop_runner
    ):
        scripted.asks = ("要授权的活",)
        task = store.create("要授权的活", _dir(workspace, "甲"), "1000")
        ex = _executor(store, workspace)
        loop_runner(ex)

        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        [request] = ex.pending_requests
        assert request["session_id"] == task.session_id
        assert request["tool"] == "Bash"

        await ex.decide_request(request["request_id"], "allow")
        await _until(lambda: store.get(task.id).status is TaskStatus.DONE)
        assert [d.allow for d in scripted.decisions] == [True]

    async def test_allow_always_echoes_the_rule_back(
        self, store, workspace, scripted, loop_runner
    ):
        scripted.asks = ("要授权的活",)
        task = store.create("要授权的活", _dir(workspace, "甲"), "1000")
        ex = _executor(store, workspace)
        loop_runner(ex)
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        await ex.decide_request(ex.pending_requests[0]["request_id"], "allow_always")
        await _until(lambda: store.get(task.id).status is TaskStatus.DONE)
        assert scripted.decisions[0].remember is True

    async def test_second_answer_loses(self, store, workspace, scripted, loop_runner):
        """三处都能答，谁先答算谁的 —— 第二个不该落到下一个权限点上。"""
        scripted.asks = ("要授权的活",)
        task = store.create("要授权的活", _dir(workspace, "甲"), "1000")
        ex = _executor(store, workspace)
        loop_runner(ex)
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        request_id = ex.pending_requests[0]["request_id"]
        await ex.decide_request(request_id, "allow")
        with pytest.raises(ValueError):
            await ex.decide_request(request_id, "deny")

    async def test_answering_a_question_by_label_or_index(
        self, store, workspace, monkeypatch, loop_runner
    ):
        agent = ScriptedAgent(gate=asyncio.Event(), passthrough=("问一句",))

        async def run(instruction, policy, *, decide, **kwargs):
            agent.started.append(instruction)
            agent.decisions.append(await decide(choice_request(options=("甲", "乙"))))
            return RunResult(ok=True, result_text="好了", session_id="claude-x")

        monkeypatch.setattr(executor_module, "run_task", run)
        task = store.create("问一句", _dir(workspace, "甲"), "1000")
        ex = _executor(store, workspace)
        loop_runner(ex)

        await wait_status(store, task.id, TaskStatus.NEEDS_CHOICE)
        await ex.answer_request(ex.pending_requests[0]["request_id"], "乙")
        await _until(lambda: store.get(task.id).status is TaskStatus.DONE)
        assert agent.decisions[0].answer == "乙"

    async def test_an_unknown_request_is_refused(self, store, workspace, scripted):
        ex = _executor(store, workspace)
        with pytest.raises(ValueError):
            await ex.decide_request("nope", "allow")


# ── 事件流 ──────────────────────────────────────────────


class TestEventBus:
    async def test_subscribers_get_what_happens_next(self):
        bus = EventBus()
        async with bus.subscribe() as feed:
            bus.publish(EVENT_SESSION, {"id": "s1"})
            event = await asyncio.wait_for(anext(feed), 1)
        assert (event.type, event.data) == (EVENT_SESSION, {"id": "s1"})

    async def test_reconnecting_with_after_catches_up(self):
        """断线重连补齐：漏掉的那几条要能拿回来，不用整段重传。"""
        bus = EventBus()
        first = bus.publish(EVENT_TRANSCRIPT, {"seq": 1})
        bus.publish(EVENT_TRANSCRIPT, {"seq": 2})
        bus.publish(EVENT_TRANSCRIPT, {"seq": 3})
        got = []
        async with bus.subscribe(after=first.seq) as feed:
            got.append(await asyncio.wait_for(anext(feed), 1))
            got.append(await asyncio.wait_for(anext(feed), 1))
        assert [e.data["seq"] for e in got] == [2, 3]

    async def test_a_fresh_subscriber_does_not_replay_history(self):
        bus = EventBus()
        bus.publish(EVENT_TRANSCRIPT, {"seq": 1})
        async with bus.subscribe() as feed:
            bus.publish(EVENT_TRANSCRIPT, {"seq": 2})
            event = await asyncio.wait_for(anext(feed), 1)
        assert event.data["seq"] == 2

    async def test_falling_too_far_behind_gets_a_reset(self):
        """补不齐就明说。默默漏事件会让会话页停在一个不存在的状态上。"""
        bus = EventBus(buffer_size=2)
        for i in range(5):
            bus.publish(EVENT_TRANSCRIPT, {"seq": i})
        async with bus.subscribe(after=1) as feed:
            event = await asyncio.wait_for(anext(feed), 1)
        assert event.type == EVENT_RESET

    async def test_publishing_with_no_subscribers_is_fine(self):
        bus = EventBus()
        assert bus.publish(EVENT_SESSION, {}).seq == 1
        assert bus.subscriber_count == 0


class TestExecutorPublishes:
    async def test_transcript_and_permission_events_go_out(
        self, store, workspace, scripted, loop_runner
    ):
        scripted.asks = ("要授权的活",)
        bus = EventBus()
        seen: list = []
        task = store.create("要授权的活", _dir(workspace, "甲"), "1000")
        ex = _executor(store, workspace, bus=bus)

        async def collect():
            async with bus.subscribe() as feed:
                async for event in feed:
                    seen.append(event)

        collector = asyncio.create_task(collect())
        await asyncio.sleep(0)
        loop_runner(ex)
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        await _until(lambda: any(e.type == EVENT_PERMISSION_REQUEST for e in seen))
        await ex.approve(task.id)
        await _until(lambda: store.get(task.id).status is TaskStatus.DONE)
        collector.cancel()

        kinds = {e.type for e in seen}
        assert EVENT_TRANSCRIPT in kinds
        assert EVENT_SESSION in kinds
        transcripts = [e for e in seen if e.type == EVENT_TRANSCRIPT]
        assert transcripts[0].data["session_id"] == task.session_id
        assert transcripts[0].data["seq"] == 1


class TestLegacyStore:
    def test_a_store_without_sessions_grows_one(self, tmp_path):
        """老库开起来之后，孤儿任务得有个家。"""
        import sqlite3

        path = tmp_path / "old.db"
        conn = sqlite3.connect(path)
        conn.executescript(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, instruction TEXT NOT NULL,"
            " workdir TEXT NOT NULL, caller_id TEXT NOT NULL, status TEXT NOT NULL,"
            " created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,"
            " result_text TEXT, announcement TEXT, error TEXT, session_id TEXT,"
            " pending_action TEXT, announced INTEGER NOT NULL DEFAULT 0,"
            " changed_files TEXT NOT NULL DEFAULT '[]');"
        )
        conn.execute(
            "INSERT INTO tasks (id, instruction, workdir, caller_id, status, created_at,"
            " session_id) VALUES ('old-1', '老任务', '/Users/x/proj', '1000', 'done',"
            " '2026-01-01', 'claude-abc')"
        )
        conn.commit()
        conn.close()

        store = TaskStore(path)
        try:
            task = store.get("old-1")
            # 老列的语义是 claude 的会话 ID，改名之后还在
            assert task.claude_session_id == "claude-abc"
            # 并且被收进了兜底会话
            assert task.session_id
            session = store.get_session(task.session_id)
            assert session.title == "历史"
            assert session.workdir == "/Users/x/proj"
            # 兜底会话不认领任何一条 claude 对话：随便挑一个会让下一轮
            # resume 到一段风马牛不相及的历史里
            assert session.claude_session_id is None
        finally:
            store.close()


# ── 红点：两个计数（M5）────────────────────────────────


class TestSessionCounters:
    """列表页红点的两个原料。

    它们不住在 sessions 表里，所以每一个都有独立的失败方式：挂着的权限请求
    活在执行器**内存**里（数据库上只看到一个 needs_confirm 状态，而同一个
    会话可能同时挂着好几条）；未销账的播报要跨表数 tasks。少了任何一个，
    用户在列表页上就看不出"另一个会话在等你"。
    """

    def test_a_quiet_session_counts_zero(self, store, executor, workdir):
        task = store.create("补全 README", workdir, "1000")
        payload = executor.session_payload(store.get_session(task.session_id))
        assert payload["pending_permissions"] == 0
        assert payload["unread_reports"] == 0

    async def test_a_blocked_session_counts_its_requests(
        self, store, executor, workdir, fake_agent
    ):
        fake_agent.requests = [confirm_request()]
        task = store.create("curl 一下", workdir, "1000")
        runner = asyncio.create_task(executor.run_once())
        try:
            await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
            payload = executor.session_payload(store.get_session(task.session_id))
            assert payload["pending_permissions"] == 1
        finally:
            await executor.approve(task.id)
            await runner

    def test_a_finished_task_counts_as_an_unread_report(self, store, executor, workdir):
        task = store.create("补全 README", workdir, "1000")
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.DONE, announcement="干完了")
        payload = executor.session_payload(store.get_session(task.session_id))
        assert payload["unread_reports"] == 1

        # 念给用户听过了，红点就该灭
        store.mark_announced(task.id)
        payload = executor.session_payload(store.get_session(task.session_id))
        assert payload["unread_reports"] == 0

    def test_counts_do_not_leak_between_sessions(self, store, executor, workdir):
        a = store.create("第一件事", workdir, "1000")
        store.transition(a.id, TaskStatus.RUNNING)
        store.transition(a.id, TaskStatus.DONE, announcement="干完了")
        b = store.create_session(workdir, "另一个会话")

        payloads = {p["id"]: p for p in executor.session_payloads(store.list_sessions())}
        assert payloads[a.session_id]["unread_reports"] == 1
        assert payloads[b.id]["unread_reports"] == 0


class TestReportsSeen:
    """App 上已经显示过的汇报记成已读（2026-10-05）。

    「已读」就是 ``announced``：用户看过文字了，红点该灭，分发器也不该再为它
    响铃 / 回拨 / 推 Bark。判据是这个任务的 transcript 已经全部显示到了
    ``upto_seq`` 之内。「要你批准」看过不算处理。
    """

    @staticmethod
    def _finished(store, workdir, instruction="补全 README", *, session_id=None, events=2):
        task = store.create(instruction, workdir, "1000", session_id=session_id)
        store.transition(task.id, TaskStatus.RUNNING)
        seqs = [
            store.append_event(task.id, "assistant_text", {"text": f"第 {i} 段"}).seq
            for i in range(events)
        ]
        store.transition(task.id, TaskStatus.DONE, announcement="干完了")
        return task, seqs

    @staticmethod
    def _unread(executor, store, session_id):
        return executor.session_payload(store.get_session(session_id))["unread_reports"]

    def test_a_report_whose_text_is_on_screen_becomes_read(self, store, executor, workdir):
        task, seqs = self._finished(store, workdir)
        assert self._unread(executor, store, task.session_id) == 1

        marked = executor.mark_reports_seen(task.session_id, seqs[-1])

        assert [t.id for t in marked] == [task.id]
        assert store.get(task.id).announced
        assert self._unread(executor, store, task.session_id) == 0
        # 已读的汇报从回拨队列里消失：不再响铃、回拨、推 Bark
        assert task.id not in [t.id for t in store.pending_announcements()]

    def test_only_reports_fully_on_screen_are_read(self, store, executor, workdir):
        task, seqs = self._finished(store, workdir, events=3)
        assert executor.mark_reports_seen(task.session_id, seqs[1]) == []
        assert not store.get(task.id).announced
        assert self._unread(executor, store, task.session_id) == 1

    def test_older_reports_backlog_is_read_in_one_go(self, store, executor, workdir):
        """第一次打开积压的会话：一次把所有显示过的汇报都记成已读。"""
        first, _ = self._finished(store, workdir, "第一件")
        second, seqs = self._finished(store, workdir, "第二件", session_id=first.session_id)
        assert self._unread(executor, store, first.session_id) == 2

        marked = executor.mark_reports_seen(first.session_id, seqs[-1])

        assert {t.id for t in marked} == {first.id, second.id}
        assert self._unread(executor, store, first.session_id) == 0

    def test_a_pending_approval_is_not_read_by_looking(self, store, executor, workdir):
        task = store.create("curl 一下", workdir, "1000")
        store.transition(task.id, TaskStatus.RUNNING)
        seq = store.append_event(task.id, "tool_use", {"name": "Bash"}).seq
        store.transition(task.id, TaskStatus.NEEDS_CONFIRM, announcement="要你批准")

        assert executor.mark_reports_seen(task.session_id, seq) == []
        assert not store.get(task.id).announced
        # 「要你批准」照旧要响铃叫人
        assert task.id in [t.id for t in store.pending_announcements()]

    def test_waiting_tasks_are_not_counted_as_unread_reports(self, store, executor, workdir):
        """等批准由挂着的权限请求那一半负责；以前这里也数，一件事算两遍。"""
        task = store.create("curl 一下", workdir, "1000")
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.NEEDS_CONFIRM, announcement="要你批准")
        assert self._unread(executor, store, task.session_id) == 0

    def test_a_report_with_nothing_in_the_transcript_is_not_read(self, store, executor, workdir):
        """一条事件都没有（服务重启被记成中断的那种）：文字不在屏幕上，照旧回拨。"""
        task = store.create("补全 README", workdir, "1000")
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.FAILED, announcement="中断了")
        assert executor.mark_reports_seen(task.session_id, 10_000) == []
        assert self._unread(executor, store, task.session_id) == 1

    def test_reports_in_other_sessions_are_untouched(self, store, executor, workdir):
        a, seqs = self._finished(store, workdir, "甲")
        b, _ = self._finished(store, workdir, "乙", session_id=store.create_session(workdir, "另一个").id)
        executor.mark_reports_seen(a.session_id, 10_000)
        assert not store.get(b.id).announced
        assert self._unread(executor, store, b.session_id) == 1

    def test_reading_pushes_task_and_session_events(self, store, executor, workdir):
        """多台设备同步靠这条：会话事件带着新的 unread_reports 推出去。"""
        task, seqs = self._finished(store, workdir)
        before = executor._bus.last_seq
        executor.mark_reports_seen(task.session_id, seqs[-1])
        fresh = [e for e in executor._bus._buffer if e.seq > before]
        kinds = [e.type for e in fresh]
        assert kinds == [EVENT_TASK, EVENT_SESSION]
        assert fresh[0].data["announced"] is True
        assert fresh[1].data["unread_reports"] == 0

    def test_reading_twice_marks_nothing_and_pushes_nothing(self, store, executor, workdir):
        task, seqs = self._finished(store, workdir)
        executor.mark_reports_seen(task.session_id, seqs[-1])
        before = executor._bus.last_seq
        assert executor.mark_reports_seen(task.session_id, seqs[-1]) == []
        assert executor._bus.last_seq == before
