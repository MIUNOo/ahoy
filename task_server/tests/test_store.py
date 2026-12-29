# SPDX-License-Identifier: AGPL-3.0-only
"""任务存储与状态机测试。"""

from __future__ import annotations

import pytest

from task_server.store import (
    ANNOUNCEABLE_STATUSES,
    InvalidTransition,
    TaskNotFound,
    TaskStatus,
    TaskStore,
    _ACTIVE_STATUSES,
)


@pytest.fixture
def store(tmp_path):
    s = TaskStore(tmp_path / "tasks.db")
    yield s
    s.close()


def _new_task(store: TaskStore, instruction="补全 README", caller="1000"):
    return store.create(instruction=instruction, workdir="F:/git_project/demo", caller_id=caller)


class TestCreate:
    def test_starts_queued_with_ids_and_timestamps(self, store):
        task = _new_task(store)
        assert task.status is TaskStatus.QUEUED
        assert task.id
        assert task.created_at
        assert task.started_at is None
        assert task.announced is False
        assert task.changed_files == []

    def test_round_trips_through_storage(self, store):
        created = _new_task(store, instruction="跑一下测试")
        loaded = store.get(created.id)
        assert loaded.instruction == "跑一下测试"
        assert loaded.caller_id == "1000"
        assert loaded.status is TaskStatus.QUEUED

    def test_ids_are_unique(self, store):
        ids = {_new_task(store).id for _ in range(20)}
        assert len(ids) == 20

    def test_missing_task_raises(self, store):
        with pytest.raises(TaskNotFound):
            store.get("nope")


class TestTransitions:
    def test_queued_to_running_sets_started_at(self, store):
        task = _new_task(store)
        running = store.transition(task.id, TaskStatus.RUNNING)
        assert running.status is TaskStatus.RUNNING
        assert running.started_at is not None
        assert running.finished_at is None

    def test_running_to_done_sets_finished_at(self, store):
        task = _new_task(store)
        store.transition(task.id, TaskStatus.RUNNING)
        done = store.transition(task.id, TaskStatus.DONE, result_text="改好了")
        assert done.status is TaskStatus.DONE
        assert done.finished_at is not None
        assert done.result_text == "改好了"
        assert done.is_terminal

    def test_cannot_skip_from_queued_to_done(self, store):
        task = _new_task(store)
        with pytest.raises(InvalidTransition, match="不被允许"):
            store.transition(task.id, TaskStatus.DONE)

    def test_terminal_states_are_final(self, store):
        task = _new_task(store)
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.FAILED, error="超时")
        with pytest.raises(InvalidTransition):
            store.transition(task.id, TaskStatus.RUNNING)

    def test_needs_confirm_can_resume_or_cancel(self, store):
        approved = _new_task(store)
        store.transition(approved.id, TaskStatus.RUNNING)
        store.transition(approved.id, TaskStatus.NEEDS_CONFIRM, pending_action="rm -rf build")
        assert store.get(approved.id).pending_action == "rm -rf build"
        resumed = store.transition(approved.id, TaskStatus.RUNNING)
        # 重新开跑后待确认动作应被清掉，避免下一轮误判
        assert resumed.pending_action is None

        denied = _new_task(store)
        store.transition(denied.id, TaskStatus.RUNNING)
        store.transition(denied.id, TaskStatus.NEEDS_CONFIRM, pending_action="git push")
        cancelled = store.transition(denied.id, TaskStatus.CANCELLED)
        assert cancelled.status is TaskStatus.CANCELLED

    def test_started_at_preserved_across_resume(self, store):
        task = _new_task(store)
        first = store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.NEEDS_CONFIRM)
        resumed = store.transition(task.id, TaskStatus.RUNNING)
        assert resumed.started_at == first.started_at

    def test_transition_on_missing_task_raises(self, store):
        with pytest.raises(TaskNotFound):
            store.transition("nope", TaskStatus.RUNNING)

    def test_unknown_field_is_rejected(self, store):
        task = _new_task(store)
        with pytest.raises(ValueError, match="不可更新的字段"):
            store.transition(task.id, TaskStatus.RUNNING, status="hacked")


class TestFieldUpdates:
    def test_update_fields_leaves_status_alone(self, store):
        task = _new_task(store)
        store.transition(task.id, TaskStatus.RUNNING)
        updated = store.update_fields(task.id, claude_session_id="sess-abc")
        assert updated.claude_session_id == "sess-abc"
        assert updated.status is TaskStatus.RUNNING

    def test_changed_files_round_trip_as_json(self, store):
        task = _new_task(store)
        files = ["README.md", "src/a.py"]
        updated = store.update_fields(task.id, changed_files=files)
        assert updated.changed_files == files
        assert store.get(task.id).changed_files == files

    def test_no_fields_is_a_noop(self, store):
        task = _new_task(store)
        assert store.update_fields(task.id).id == task.id

    def test_update_missing_task_raises(self, store):
        with pytest.raises(TaskNotFound):
            store.update_fields("nope", claude_session_id="x")


class TestQueries:
    def test_list_active_excludes_terminal(self, store):
        queued = _new_task(store, "a")
        running = _new_task(store, "b")
        finished = _new_task(store, "c")
        store.transition(running.id, TaskStatus.RUNNING)
        store.transition(finished.id, TaskStatus.RUNNING)
        store.transition(finished.id, TaskStatus.DONE)

        active_ids = {t.id for t in store.list_active()}
        assert active_ids == {queued.id, running.id}

    def test_claim_next_queued_is_fifo_and_marks_running(self, store):
        first = _new_task(store, "先来的")
        second = _new_task(store, "后来的")

        claimed = store.claim_next_queued()
        assert claimed is not None
        assert claimed.id == first.id
        assert claimed.status is TaskStatus.RUNNING
        assert claimed.started_at is not None

        assert store.claim_next_queued().id == second.id
        assert store.claim_next_queued() is None

    def test_claim_skips_non_queued(self, store):
        task = _new_task(store)
        store.transition(task.id, TaskStatus.RUNNING)
        assert store.claim_next_queued() is None

    def test_pending_announcements_covers_terminal_and_needs_confirm(self, store):
        done = _new_task(store, "done")
        failed = _new_task(store, "failed")
        confirm = _new_task(store, "confirm")
        running = _new_task(store, "running")
        already = _new_task(store, "already")

        for t in (done, failed, confirm, running, already):
            store.transition(t.id, TaskStatus.RUNNING)
        store.transition(done.id, TaskStatus.DONE)
        store.transition(failed.id, TaskStatus.FAILED, error="boom")
        store.transition(confirm.id, TaskStatus.NEEDS_CONFIRM, pending_action="rm")
        store.transition(already.id, TaskStatus.DONE)
        store.mark_announced(already.id)

        pending = {t.id for t in store.pending_announcements()}
        assert pending == {done.id, failed.id, confirm.id}

    def test_mark_announced_removes_from_pending(self, store):
        task = _new_task(store)
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.DONE)
        assert len(store.pending_announcements()) == 1
        store.mark_announced(task.id)
        assert store.pending_announcements() == []

    def test_list_recent_is_newest_first(self, store):
        _new_task(store, "旧")
        newest = _new_task(store, "新")
        recent = store.list_recent(limit=1)
        assert len(recent) == 1
        assert recent[0].id == newest.id


class TestOrphanRecovery:
    """进程被杀时正在跑的任务会永远停在 running。

    领取逻辑只挑 queued，没人会再碰它们 —— 既不重跑也不报错，就那么悬着。
    """

    def test_running_tasks_are_failed_on_recovery(self, store):
        task = _new_task(store)
        store.transition(task.id, TaskStatus.RUNNING)

        recovered = store.recover_orphans()
        assert [t.id for t in recovered] == [task.id]
        assert store.get(task.id).status is TaskStatus.FAILED

    def test_recovery_leaves_a_speakable_explanation(self, store):
        task = _new_task(store)
        store.transition(task.id, TaskStatus.RUNNING)
        store.recover_orphans()

        recovered = store.get(task.id)
        assert recovered.announcement
        assert "中断" in recovered.announcement

    def test_orphans_are_not_requeued(self, store):
        """不盲目重跑：被中断的任务可能已经改了一半文件，重跑会重复副作用。"""
        task = _new_task(store)
        store.transition(task.id, TaskStatus.RUNNING)
        store.recover_orphans()

        assert store.claim_next_queued() is None

    def test_queued_and_finished_tasks_are_untouched(self, store):
        queued = _new_task(store, "排队中")
        done = _new_task(store, "已完成")
        store.transition(done.id, TaskStatus.RUNNING)
        store.transition(done.id, TaskStatus.DONE)

        store.recover_orphans()
        assert store.get(queued.id).status is TaskStatus.QUEUED
        assert store.get(done.id).status is TaskStatus.DONE

    def test_needs_confirm_is_recovered_too(self, store):
        """待确认也要收掉——M2 起它不再是"有意停在那里等人"那么简单。

        按钮的另一端是一条活在进程内存里的 Future，进程一死这条挂着的调用
        就没了。留着这个 needs_confirm 只会让 /pending-decision 一直报一个
        按了也不会有反应的决定：用户在电话里按 1，听到的是"现在没有在等
        决定"。如实说它断了。
        """
        task = _new_task(store)
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.NEEDS_CONFIRM, pending_action="rm -rf")

        store.recover_orphans()
        assert store.get(task.id).status is TaskStatus.FAILED

    def test_recovery_on_a_clean_store_does_nothing(self, store):
        assert store.recover_orphans() == []


class TestPersistence:
    def test_survives_reopen(self, tmp_path):
        path = tmp_path / "tasks.db"
        store = TaskStore(path)
        task = store.create("持久化测试", "F:/x", "1000")
        store.transition(task.id, TaskStatus.RUNNING)
        store.close()

        reopened = TaskStore(path)
        loaded = reopened.get(task.id)
        assert loaded.instruction == "持久化测试"
        assert loaded.status is TaskStatus.RUNNING
        reopened.close()

    def test_creates_parent_directory(self, tmp_path):
        store = TaskStore(tmp_path / "nested" / "deeper" / "tasks.db")
        assert store.create("x", "y", "1000").id
        store.close()


class TestDecisionStates:
    def test_running_can_go_to_needs_plan(self, store):
        task = store.create("干活", "C:/x", "1000")
        store.transition(task.id, TaskStatus.RUNNING)
        assert store.transition(task.id, TaskStatus.NEEDS_PLAN).status is TaskStatus.NEEDS_PLAN

    def test_needs_plan_can_resume(self, store):
        task = store.create("干活", "C:/x", "1000")
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.NEEDS_PLAN)
        assert store.transition(task.id, TaskStatus.RUNNING).status is TaskStatus.RUNNING

    def test_needs_choice_round_trip(self, store):
        task = store.create("干活", "C:/x", "1000")
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.NEEDS_CHOICE, choice_options=["甲", "乙"])
        assert store.get(task.id).choice_options == ["甲", "乙"]
        store.transition(task.id, TaskStatus.RUNNING)

    def test_choice_options_survive_update_fields(self, store):
        """两条写入路径都要序列化，漏一条就是写进去读不出来。

        transition() 那条已有覆盖，这条补上 —— _JSON_FIELDS 分支在
        update_fields() 里此前零覆盖。
        """
        task = store.create("干活", "C:/x", "1000")
        store.update_fields(task.id, choice_options=["甲", "乙", "丙"])
        assert store.get(task.id).choice_options == ["甲", "乙", "丙"]

    def test_both_states_are_announceable(self):
        """不回拨的话用户根本不知道有东西在等他。"""
        assert TaskStatus.NEEDS_PLAN in ANNOUNCEABLE_STATUSES
        assert TaskStatus.NEEDS_CHOICE in ANNOUNCEABLE_STATUSES

    def test_both_states_count_as_active(self):
        """在等决策的任务占着线路，announcer 判空闲时要看得见它们。"""
        assert TaskStatus.NEEDS_PLAN in _ACTIVE_STATUSES
        assert TaskStatus.NEEDS_CHOICE in _ACTIVE_STATUSES

    def test_plan_text_survives(self, store):
        task = store.create("干活", "C:/x", "1000")
        store.update_fields(task.id, plan_text="第一步……")
        assert store.get(task.id).plan_text == "第一步……"

    def test_choice_options_survive(self, store):
        task = store.create("干活", "C:/x", "1000")
        store.update_fields(task.id, choice_options=["甲", "乙"])
        assert store.get(task.id).choice_options == ["甲", "乙"]


class TestAnnouncedResetsOnResume:
    """接了决策回拨之后，这个任务的完工回拨还得能发生。

    ``announced`` 曾经是个一次性标志：``mark_announced()`` 置 1 之后没有
    任何地方重置它。于是"按 1 批准 → 续跑 → 完工再回拨"这条 plan 模式的
    全部卖点断在最后一步——只有用户**没接**那通决策回拨时，完工回拨才恰好
    还能出去。choice 与 confirm 同理。
    """

    def test_resuming_clears_the_announced_flag(self, store):
        task = store.create("干活", "C:/x", "1000")
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.NEEDS_PLAN, announcement="计划好了")
        store.mark_announced(task.id)
        assert store.get(task.id).announced is True

        assert store.transition(task.id, TaskStatus.RUNNING).announced is False

    def test_the_completion_callback_still_happens_after_a_plan_is_approved(self, store):
        """整条链路：出计划 → 用户接了回拨 → 批准 → 续跑 → 完工要能再回拨。"""
        task = store.create("干活", "C:/x", "1000")
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.NEEDS_PLAN, announcement="计划好了")
        assert [t.id for t in store.pending_announcements()] == [task.id]

        store.mark_announced(task.id)          # 用户接了这通决策回拨
        store.transition(task.id, TaskStatus.RUNNING)   # 按 1 批准，续跑
        store.transition(task.id, TaskStatus.DONE, announcement="干完了")

        assert [t.id for t in store.pending_announcements()] == [task.id]

    def test_a_chosen_option_also_gets_its_completion_callback(self, store):
        task = store.create("干活", "C:/x", "1000")
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.NEEDS_CHOICE, announcement="选哪个？")
        store.mark_announced(task.id)
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.DONE, announcement="干完了")

        assert [t.id for t in store.pending_announcements()] == [task.id]


class TestDeclinedAnnouncement:
    """响铃时按了「稍后」（2026-12-29）：不再响，但不销账；换了状态从头算。"""

    def test_declined_is_kept_across_a_restart_and_stays_pending(self, tmp_path):
        store = TaskStore(tmp_path / "t.db")
        task = _new_task(store)
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.DONE, announcement="好了")
        store.record_announce_declined(task.id, expect_status="needs_confirm")
        assert not store.get(task.id).announce_declined, "拒的是上一条"
        store.record_announce_declined(task.id, expect_status="done")
        store.close()
        again = TaskStore(tmp_path / "t.db")
        (pending,) = again.pending_announcements()
        assert pending.announce_declined and not pending.announced
        again.close()

    def test_a_new_status_starts_over(self, store):
        task = _new_task(store)
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.NEEDS_CONFIRM, announcement="要批准")
        for _ in range(3):
            store.record_announce_attempt(task.id)
        store.record_announce_declined(task.id, expect_status="needs_confirm")
        store.transition(task.id, TaskStatus.RUNNING)
        done = store.transition(task.id, TaskStatus.DONE, announcement="好了")
        assert done.announce_attempts == 0, "请求响满三次，不该让做完了的汇报也不响"
        assert not done.announce_declined
