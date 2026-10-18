# SPDX-License-Identifier: AGPL-3.0-only
"""老库升级测试。

CREATE TABLE IF NOT EXISTS 对已存在的表什么都不做，新增字段必须单独 ALTER。
不做迁移的话，升级后读老库会直接抛 KeyError —— 而这是生产库，不能一删了之。
"""

from __future__ import annotations

import sqlite3

import pytest

from task_server.store import TaskStore

# 加 announce_attempts 之前的建表语句
_OLD_SCHEMA = """
CREATE TABLE tasks (
    id             TEXT PRIMARY KEY,
    instruction    TEXT NOT NULL,
    workdir        TEXT NOT NULL,
    caller_id      TEXT NOT NULL,
    status         TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    started_at     TEXT,
    finished_at    TEXT,
    result_text    TEXT,
    announcement   TEXT,
    error          TEXT,
    session_id     TEXT,
    pending_action TEXT,
    announced      INTEGER NOT NULL DEFAULT 0,
    changed_files  TEXT NOT NULL DEFAULT '[]'
);
"""


@pytest.fixture
def legacy_db(tmp_path):
    path = tmp_path / "tasks.db"
    conn = sqlite3.connect(path)
    conn.executescript(_OLD_SCHEMA)
    conn.execute(
        "INSERT INTO tasks (id, instruction, workdir, caller_id, status, created_at,"
        " announcement) VALUES ('old-1', '老任务', 'F:/x', '1000', 'done', '2026-01-01', '干完了')"
    )
    conn.commit()
    conn.close()
    return path


class TestMigration:
    def test_opening_a_legacy_db_adds_the_column(self, legacy_db):
        store = TaskStore(legacy_db)
        try:
            task = store.get("old-1")
            assert task.announce_attempts == 0
            assert task.instruction == "老任务"
        finally:
            store.close()

    def test_legacy_rows_survive_intact(self, legacy_db):
        store = TaskStore(legacy_db)
        try:
            assert store.get("old-1").announcement == "干完了"
        finally:
            store.close()

    def test_attempts_can_be_recorded_after_migration(self, legacy_db):
        store = TaskStore(legacy_db)
        try:
            assert store.record_announce_attempt("old-1").announce_attempts == 1
            assert store.record_announce_attempt("old-1").announce_attempts == 2
        finally:
            store.close()

    def test_migration_is_idempotent(self, legacy_db):
        for _ in range(3):
            store = TaskStore(legacy_db)
            store.close()
        store = TaskStore(legacy_db)
        try:
            assert store.get("old-1").announce_attempts == 0
        finally:
            store.close()

    def test_a_fresh_db_already_has_the_column(self, tmp_path):
        store = TaskStore(tmp_path / "new.db")
        try:
            task = store.create("新任务", "F:/x", "1000")
            assert store.get(task.id).announce_attempts == 0
        finally:
            store.close()


class TestAttemptCounting:
    def test_counts_are_persisted_across_reopen(self, tmp_path):
        """次数留在内存里的话，网关一重启就重新开始拨号，"放弃"形同虚设。"""
        path = tmp_path / "tasks.db"
        store = TaskStore(path)
        task = store.create("干活", "F:/x", "1000")
        store.record_announce_attempt(task.id)
        store.record_announce_attempt(task.id)
        store.close()

        reopened = TaskStore(path)
        try:
            assert reopened.get(task.id).announce_attempts == 2
        finally:
            reopened.close()

    def test_unknown_task_raises(self, tmp_path):
        from task_server.store import TaskNotFound

        store = TaskStore(tmp_path / "t.db")
        try:
            with pytest.raises(TaskNotFound):
                store.record_announce_attempt("nope")
        finally:
            store.close()


# M2 时代的 transcript 表：没有 session_id，seq 按**任务**从 1 开始。
_OLD_TRANSCRIPT_SCHEMA = """
CREATE TABLE transcript_events (
    task_id      TEXT NOT NULL,
    seq          INTEGER NOT NULL,
    ts           TEXT NOT NULL,
    kind         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (task_id, seq)
);
"""


@pytest.fixture
def m2_db(tmp_path):
    """一个 M2 形态的库：tasks.session_id 存的是 claude 的会话 ID，
    transcript 表还没有 session_id 列。生产库就长这样。"""
    path = tmp_path / "m2.db"
    conn = sqlite3.connect(path)
    conn.executescript(_OLD_SCHEMA + _OLD_TRANSCRIPT_SCHEMA)
    for i, (task_id, claude) in enumerate([("t-1", "claude-a"), ("t-2", "claude-b")]):
        conn.execute(
            "INSERT INTO tasks (id, instruction, workdir, caller_id, status, created_at,"
            " session_id) VALUES (?, ?, '/Users/x/proj', '1000', 'done', ?, ?)",
            (task_id, f"老任务 {i}", f"2026-01-0{i + 1}", claude),
        )
        for seq in (1, 2):
            conn.execute(
                "INSERT INTO transcript_events (task_id, seq, ts, kind, payload_json)"
                " VALUES (?, ?, ?, 'assistant_text', ?)",
                (task_id, seq, f"2026-01-0{i + 1}T00:0{seq}:00+00:00", '{"text": "x"}'),
            )
    conn.commit()
    conn.close()
    return path


class TestSessionMigration:
    """M2 → M3：旧列改名、任务认领会话、transcript 按会话重编号。"""

    def test_opening_an_m2_database_works_at_all(self, m2_db):
        """开库这一步本身就踩过坑。

        ``CREATE TABLE IF NOT EXISTS`` 对老表什么都不做，紧跟其后的
        ``CREATE INDEX ... (session_id)`` 却立刻要那一列 —— 老库的
        transcript 表没有它，开库直接抛 no such column。拿生产库副本撞到的。
        """
        store = TaskStore(m2_db)
        try:
            assert len(store.list_recent()) == 2
        finally:
            store.close()

    def test_the_old_column_keeps_its_meaning_under_the_new_name(self, m2_db):
        store = TaskStore(m2_db)
        try:
            assert store.get("t-1").claude_session_id == "claude-a"
            assert store.get("t-2").claude_session_id == "claude-b"
        finally:
            store.close()

    def test_every_old_task_gets_a_session(self, m2_db):
        store = TaskStore(m2_db)
        try:
            sessions = store.list_sessions()
            assert [s.title for s in sessions] == ["历史"]
            assert sessions[0].workdir == "/Users/x/proj"
            assert {t.session_id for t in store.list_recent()} == {sessions[0].id}
        finally:
            store.close()

    def test_transcript_events_are_renumbered_per_session(self, m2_db):
        """老库里每个任务的 seq 都从 1 开始，直接摆进会话就是一串重复的 1。

        不重编号的话，``after=seq`` 补齐会漏掉一大片。
        """
        store = TaskStore(m2_db)
        try:
            session_id = store.list_sessions()[0].id
            events = store.list_session_events(session_id)
            assert [e.seq for e in events] == [1, 2, 3, 4]
            # 内容一条不少，顺序按时间
            assert [e.task_id for e in events] == ["t-1", "t-1", "t-2", "t-2"]
        finally:
            store.close()

    def test_migrating_twice_does_not_renumber_again(self, m2_db):
        for _ in range(3):
            store = TaskStore(m2_db)
            store.close()
        store = TaskStore(m2_db)
        try:
            assert len(store.list_sessions()) == 1
            session_id = store.list_sessions()[0].id
            assert [e.seq for e in store.list_session_events(session_id)] == [1, 2, 3, 4]
        finally:
            store.close()

    def test_new_events_continue_the_session_numbering(self, m2_db):
        store = TaskStore(m2_db)
        try:
            event = store.append_event("t-2", "assistant_text", {"text": "新的"})
            assert event.seq == 5
        finally:
            store.close()
