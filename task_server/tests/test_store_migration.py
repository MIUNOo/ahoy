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
