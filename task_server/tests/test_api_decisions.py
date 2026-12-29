# SPDX-License-Identifier: AGPL-3.0-only
"""plan 开关、待决策查询、按键选择这三个新接口的测试。

延用 test_api.py 的 fixture 写法（client 自建 store/executor/active）——
两个测试文件的同名 fixture 只在各自文件内生效，互不干扰。
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from task_server.api import ActiveProject, create_app
from task_server.executor import TaskExecutor, _Pending
from task_server.runner import ToolRequest
from task_server.runtime_state import build_switches
from task_server.store import TaskStatus, TaskStore


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "projects"
    root.mkdir()
    return root


@pytest.fixture
def store(tmp_path):
    s = TaskStore(tmp_path / "tasks.db")
    yield s


@pytest.fixture
def executor(store, workspace, tmp_path):
    # 用工厂接线，不能自己裸接两个开关——auto/plan 的互斥是靠 excludes()
    # 双向声明的，裸建两个 AutoMode()/PlanMode() 不会自动互斥，
    # 这个测试文件恰恰要验证互斥在 HTTP 层面真的生效。
    auto, plan = build_switches(tmp_path / "switches")
    return TaskExecutor(
        store,
        allowed_dirs=[workspace],
        timeout_seconds=5,
        auto_mode=auto,
        plan_mode=plan,
    )


@pytest.fixture
def active(workspace, monkeypatch):
    monkeypatch.setattr(
        "task_server.api.settings.allowed_dirs", str(workspace), raising=False
    )
    project = ActiveProject()
    project.set(str(workspace))
    return project


@pytest.fixture
def client(store, executor, active, monkeypatch):
    # 别让后台执行器在测试里真的去跑 claude
    async def idle():
        import asyncio

        await asyncio.Event().wait()

    monkeypatch.setattr(executor, "run_forever", idle)
    with TestClient(create_app(store, executor, active)) as c:
        yield c


def _waiting_task(store, status, **fields):
    """造一个停在某个待决策状态上的任务。只读接口用这个就够。"""
    task = store.create("干活", "/nowhere", "1000")
    store.transition(task.id, TaskStatus.RUNNING)
    store.transition(task.id, status, **fields)
    return task.id


def _arm(executor, task_id, request: ToolRequest):
    """给任务挂一条"正在等人"的权限请求。

    M2 之后按钮的另一端是一个活在进程内存里的 Future，不是数据库里的一个
    状态字段——所以光把任务改成 needs_choice 是按不动的（接口会如实回
    "现在没有在等决定"）。测试要按按钮就得先把 Future 挂上，这也正是
    "进程重启后挂着的请求救不回来"那条行为的来源。
    """
    loop = asyncio.new_event_loop()
    try:
        future = loop.create_future()
    finally:
        loop.close()
    pending = _Pending(
        request_id=f"req-{task_id}",
        task_id=task_id,
        session_id=None,
        request=request,
        future=future,
    )
    executor._pending[task_id] = pending
    # App 的按钮按的是 request_id，电话按的是 task_id，两条路打同一个 Future
    executor._by_request[pending.request_id] = pending
    return future


class TestPlanSwitch:
    def test_toggle_reports_spoken_state(self, client):
        body = client.post("/plan", json={"enabled": True}).json()
        assert "plan" in body["spoken"].lower() or "计划" in body["spoken"]
        assert client.get("/plan").json()["enabled"] is True

    def test_turning_on_plan_reports_auto_was_turned_off(self, client):
        """互斥必须说出来，否则用户不知道自动批准被关了。"""
        client.post("/auto", json={"enabled": True})
        spoken = client.post("/plan", json={"enabled": True}).json()["spoken"]
        assert "自动批准" in spoken
        assert client.get("/auto").json()["enabled"] is False

    def test_turning_off_plan_does_not_mention_auto(self, client):
        """关闭时不该联动，也就不该在播报里提起 auto。"""
        client.post("/plan", json={"enabled": True})
        spoken = client.post("/plan", json={"enabled": False}).json()["spoken"]
        assert "自动批准" not in spoken

    def test_turning_on_auto_reports_plan_was_turned_off(self, client):
        """反过来也要说：按 5 开自动批准时如果 plan 正开着，也要念出来。"""
        client.post("/plan", json={"enabled": True})
        spoken = client.post("/auto", json={"enabled": True}).json()["spoken"]
        assert "plan" in spoken.lower() or "计划" in spoken
        assert client.get("/plan").json()["enabled"] is False

    def test_toggle_with_null_body_flips_current_state(self, client):
        assert client.get("/plan").json()["enabled"] is False
        client.post("/plan", json={"enabled": None})
        assert client.get("/plan").json()["enabled"] is True


class TestPendingDecision:
    def test_nothing_pending_is_empty(self, client):
        assert client.get("/pending-decision").json() == {}

    def test_choice_is_reported_with_options(self, client, store):
        task_id = _waiting_task(
            store,
            TaskStatus.NEEDS_CHOICE,
            choice_options=["甲", "乙"],
            announcement="用哪种？",
        )
        body = client.get("/pending-decision").json()
        assert body["kind"] == "choice"
        assert body["task_id"] == task_id
        assert body["options"] == ["甲", "乙"]

    def test_plan_is_reported_without_options(self, client, store):
        _waiting_task(store, TaskStatus.NEEDS_PLAN, announcement="要改三个文件。")
        body = client.get("/pending-decision").json()
        assert body["kind"] == "plan"
        assert body["options"] == []

    def test_confirm_still_works(self, client, store):
        """老状态不能因为新增两个兄弟就坏掉。"""
        _waiting_task(store, TaskStatus.NEEDS_CONFIRM, pending_action="要删文件")
        assert client.get("/pending-decision").json()["kind"] == "confirm"

    def test_earliest_waiting_task_wins(self, client, store):
        """多个都在等时报最早那个，count 是等待总数——和 /pending-confirmation 语义一致。"""
        first = _waiting_task(store, TaskStatus.NEEDS_CONFIRM, pending_action="先来的")
        _waiting_task(store, TaskStatus.NEEDS_PLAN, announcement="后来的")
        body = client.get("/pending-decision").json()
        assert body["task_id"] == first
        assert body["count"] == 2

    def test_the_one_just_read_out_comes_first(self, client, store):
        """电话里连着念了两条请求：按键落在刚念的那条上（2026-12-29）。它不等了就照旧报最早的。"""
        first = _waiting_task(store, TaskStatus.NEEDS_CONFIRM, pending_action="先来的")
        second = _waiting_task(store, TaskStatus.NEEDS_CONFIRM, pending_action="后来的")
        ask = lambda task_id: client.get("/pending-decision", params={"task_id": task_id}).json()  # noqa: E731
        assert ask(second)["task_id"] == second and ask(second)["count"] == 2
        store.transition(second, TaskStatus.RUNNING)
        assert ask(second)["task_id"] == first

    def test_declining_over_http(self, client, store):
        task_id = _waiting_task(store, TaskStatus.NEEDS_CONFIRM, announcement="要批准")
        url = f"/tasks/{task_id}/announce-declined"
        assert client.post(url, params={"status": "done"}).json()["announce_declined"] is False
        assert client.post(url, params={"status": "needs_confirm"}).json()["announce_declined"] is True
        assert client.post("/tasks/nope/announce-declined", params={"status": "done"}).status_code == 404

    def test_dropped_choice_options_are_spoken(self, client, store):
        """超出按键上限被截掉的选项必须念出来。

        M2 之前这个数字要在接口里对 result_text 重跑一遍 extract_choice 才能
        算出来；现在执行器在停下来的那一刻就知道了（SDK 直接给了完整的
        options 数组），直接拼进 announcement。接口这边不再有重算逻辑。
        """
        _waiting_task(
            store,
            TaskStatus.NEEDS_CHOICE,
            choice_options=["甲", "乙", "丙", "丁"],
            announcement="用哪个？另外还有 2 个选项超过了按键上限，没能报出来。",
        )
        body = client.get("/pending-decision").json()
        assert "2 个选项" in body["prompt"]

    def test_a_plain_choice_says_nothing_about_dropped(self, client, store):
        _waiting_task(
            store,
            TaskStatus.NEEDS_CHOICE,
            choice_options=["甲", "乙"],
            announcement="用哪个？",
        )
        resp = client.get("/pending-decision")
        assert resp.status_code == 200
        assert "另外" not in resp.json()["prompt"]


class TestPlanTextIsSpeakable:
    """按 7 念的是完整计划正文，那它也得先被清洗成能念的样子。

    网关是跑在 WSL 里的另一个进程，import 不到 `to_speech`，所以清洗只能
    在这一侧做。系统里其他每一句要念的话都过了 `to_speech()`，这条新路径
    不能例外——Markdown 标题、列表符号、反引号、完整路径直接丢给 TTS 就是
    灾难，`summarize.py` 的模块注释里写的就是这句话。
    """

    def test_plan_speech_strips_markdown(self, client, store):
        task_id = _waiting_task(
            store,
            TaskStatus.NEEDS_PLAN,
            announcement="要改三个文件。",
            plan_text=(
                "## 第一步\n"
                "- 改 `voice_gateway/src/voice_gateway/dialog.py` 里的分支\n"
                "```python\nprint('x')\n```\n"
            ),
        )
        speech = client.get(f"/tasks/{task_id}").json()["plan_speech"]

        assert "##" not in speech
        assert "`" not in speech
        assert "```" not in speech
        assert "python" not in speech, "代码块整段不该念"
        assert "voice_gateway/src" not in speech, "长路径只念文件名"
        assert "dialog.py" in speech

    def test_plan_speech_is_length_capped(self, client, store):
        """电话里没有暂停键，一段没有尽头的朗读比截断更难受。"""
        from task_server.summarize import PLAN_SPEECH_MAX_CHARS

        task_id = _waiting_task(
            store, TaskStatus.NEEDS_PLAN, plan_text="第一步做这个。" * 400
        )
        speech = client.get(f"/tasks/{task_id}").json()["plan_speech"]
        assert 0 < len(speech) <= PLAN_SPEECH_MAX_CHARS + 1

    def test_the_raw_plan_text_is_still_returned(self, client, store):
        """原文照旧返回：清洗是为了念，不是把存下来的东西改掉。"""
        task_id = _waiting_task(
            store, TaskStatus.NEEDS_PLAN, plan_text="## 第一步\n改文件"
        )
        assert client.get(f"/tasks/{task_id}").json()["plan_text"] == "## 第一步\n改文件"

    def test_a_task_without_a_plan_has_no_plan_speech(self, client, store):
        task_id = _waiting_task(store, TaskStatus.NEEDS_CONFIRM, pending_action="要删文件")
        assert client.get(f"/tasks/{task_id}").json()["plan_speech"] is None


def _choice_request():
    return ToolRequest(
        kind="choice",
        tool_name="AskUserQuestion",
        tool_use_id="toolu_x",
        description="用哪个？",
        input={},
        question="用哪个？",
        options=("甲", "乙"),
    )


class TestChoose:
    def test_a_valid_choice_reaches_the_pending_call(self, client, store, executor):
        task_id = _waiting_task(
            store, TaskStatus.NEEDS_CHOICE, choice_options=["甲", "乙"]
        )
        future = _arm(executor, task_id, _choice_request())
        assert (
            client.post(f"/tasks/{task_id}/choose", json={"index": 2}).status_code
            == 200
        )
        # 按下的那个键真的送到了阻塞着的那次调用上
        assert future.result().answer == "乙"

    def test_out_of_range_is_a_400(self, client, store, executor):
        task_id = _waiting_task(
            store, TaskStatus.NEEDS_CHOICE, choice_options=["甲", "乙"]
        )
        _arm(executor, task_id, _choice_request())
        resp = client.post(f"/tasks/{task_id}/choose", json={"index": 9})
        assert resp.status_code == 400

    def test_choosing_a_task_that_is_not_waiting_is_a_400(self, client, store):
        task = store.create("干活", "/nowhere", "1000")
        resp = client.post(f"/tasks/{task.id}/choose", json={"index": 1})
        assert resp.status_code == 400

    def test_choosing_with_nothing_pending_is_a_400(self, client, store):
        """状态说在等，但 Future 没了（比如服务重启过）——如实报错，别假装成功。"""
        task_id = _waiting_task(
            store, TaskStatus.NEEDS_CHOICE, choice_options=["甲", "乙"]
        )
        assert client.post(f"/tasks/{task_id}/choose", json={"index": 1}).status_code == 400

    def test_valid_choice_returns_a_speakable_reply(self, client, store, executor):
        task_id = _waiting_task(
            store, TaskStatus.NEEDS_CHOICE, choice_options=["甲", "乙"]
        )
        _arm(executor, task_id, _choice_request())
        body = client.post(f"/tasks/{task_id}/choose", json={"index": 1}).json()
        assert body["spoken"]
        assert body["task_id"] == task_id

    def test_choosing_an_unknown_task_is_404(self, client):
        assert (
            client.post("/tasks/nope/choose", json={"index": 1}).status_code == 404
        )


class TestPermissionDeny:
    """App 按钮按 request_id 拒绝：任务终止，回话不能再说「我继续做」（2026-09-29）。"""

    def test_deny_by_request_id_ends_the_task(self, client, store, executor):
        from task_server.executor import DENY_ANNOUNCEMENT, DENY_CONFIRM_MESSAGE

        task_id = _waiting_task(store, TaskStatus.NEEDS_CONFIRM, pending_action="执行命令 rm x")
        future = _arm(
            executor,
            task_id,
            ToolRequest(kind="confirm", tool_name="Bash", tool_use_id="toolu_x",
                        description="执行命令 rm x", input={}),
        )
        body = client.post(f"/permissions/req-{task_id}", json={"decision": "deny"}).json()
        assert body["status"] == "cancelled"
        assert body["spoken"] == DENY_ANNOUNCEMENT
        decision = future.result()
        assert decision.interrupt is True
        assert decision.message == DENY_CONFIRM_MESSAGE
        assert store.get(task_id).announced is True
