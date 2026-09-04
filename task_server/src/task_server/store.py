"""任务存储与状态机。

一通电话派下来的活就是一个 Task。它的生命周期是::

    queued ──► running ──┬──► done
                 ▲       ├──► failed
                 │       └──► needs_confirm / needs_plan / needs_choice ──┬──► running   (按钮放行/按键选择)
                 └──────────────────────────────────────────────────────┘
                                                                          ├──► cancelled (否决整份计划)
                                                                          └──► failed    (进程没了，救不回来)

``done`` / ``failed`` / ``cancelled`` 是终态。终态与三种 ``WAITING_STATUSES`` 都会触发回拨：
前者播报成果或失败原因，后者请求用户做一个决定（放行一个工具 / 批准计划 / 选一个岔路）。

**等待态不是"停在那儿等着就行"**（M2 起）：它对应一次真的阻塞在
``can_use_tool`` 里的工具调用，另一端是活在进程内存里的 Future。所以等待态
也能直接落 ``failed`` —— 进程被杀之后那条挂着的调用谁也救不回来，
``recover_orphans`` 要能如实收掉它。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path

import structlog

log = structlog.get_logger(__name__)


class TaskStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    NEEDS_CONFIRM = "needs_confirm"
    # 计划已出，等用户按 1 批准执行
    NEEDS_PLAN = "needs_plan"
    # 岔路口，等用户按数字键选一个
    NEEDS_CHOICE = "needs_choice"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


# 三种"停下来等用户一个决定"的状态。它们的共性比差异多，凡是
# 按"在等人"来判断的地方都该用这个集合，别再逐个列举。
WAITING_STATUSES = frozenset(
    {TaskStatus.NEEDS_CONFIRM, TaskStatus.NEEDS_PLAN, TaskStatus.NEEDS_CHOICE}
)

TERMINAL_STATUSES = frozenset({TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED})

# 需要回拨给用户的状态：终态播报结果，等待类状态请求一个口头/按键决定。
ANNOUNCEABLE_STATUSES = TERMINAL_STATUSES | WAITING_STATUSES

# 还没走完的任务：排队、执行中、以及各种在等用户决定的状态。
_ACTIVE_STATUSES = frozenset({TaskStatus.QUEUED, TaskStatus.RUNNING}) | WAITING_STATUSES

_ALLOWED_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.QUEUED: frozenset({TaskStatus.RUNNING, TaskStatus.CANCELLED}),
    TaskStatus.RUNNING: frozenset(
        {TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED} | WAITING_STATUSES
    ),
    # FAILED 是 M2 加的：一条挂着的权限请求对应一个活在进程内存里的 Future，
    # 进程被杀之后这个任务谁也救不回来，recover_orphans 要能如实把它判失败。
    TaskStatus.NEEDS_CONFIRM: frozenset(
        {TaskStatus.RUNNING, TaskStatus.CANCELLED, TaskStatus.FAILED}
    ),
    TaskStatus.NEEDS_PLAN: frozenset(
        {TaskStatus.RUNNING, TaskStatus.CANCELLED, TaskStatus.FAILED}
    ),
    TaskStatus.NEEDS_CHOICE: frozenset(
        {TaskStatus.RUNNING, TaskStatus.CANCELLED, TaskStatus.FAILED}
    ),
    TaskStatus.DONE: frozenset(),
    TaskStatus.FAILED: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
}


class InvalidTransition(Exception):
    """试图做状态机不允许的迁移。"""


class TaskNotFound(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(slots=True)
class Task:
    id: str
    instruction: str
    workdir: str
    caller_id: str
    status: TaskStatus = TaskStatus.QUEUED
    created_at: str = field(default_factory=_now)
    started_at: str | None = None
    finished_at: str | None = None
    # claude 的最终文本输出，原样保留供追问时引用
    result_text: str | None = None
    # 压缩成适合朗读的播报稿
    announcement: str | None = None
    error: str | None = None
    # claude 的会话 id。M2 之前它的用途是"放行之后 --resume 起一个新进程"——
    # 那条路没了（放行就在原进程里继续）。现在它是"下一轮接着这条对话聊"的
    # 依据，M3 会把它提升成 Session 的一等字段。
    session_id: str | None = None
    # 待放行的那次工具调用，一句能念的描述
    pending_action: str | None = None
    announced: bool = False
    # 回拨尝试次数。持久化而不是留在网关内存里 —— 否则网关一重启就
    # 重新开始拨号，"放弃"就形同虚设。
    announce_attempts: int = 0
    changed_files: list[str] = field(default_factory=list)
    # plan 模式下的完整计划正文，取自 ExitPlanMode 的入参。
    # 存库而不是去读 ~/.claude/plans/ 里那份草稿：电话里本来就要念它，
    # 而且那个文件是 Claude Code 的内部实现，不该成为我们的数据源。
    plan_text: str | None = None
    choice_options: list[str] = field(default_factory=list)

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES


@dataclass(slots=True)
class TranscriptEvent:
    """终端式 transcript 里的一行。

    ``seq`` 按任务递增，是断线补齐的唯一依据；``payload`` 的形状随 ``kind``
    变，不做成强类型 —— 这层就是如实转录 SDK 的事件流，加一层 schema 只会在
    SDK 多出一种事件时把它吞掉。
    """

    task_id: str
    seq: int
    ts: str
    kind: str
    payload: dict


_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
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
    announce_attempts INTEGER NOT NULL DEFAULT 0,
    changed_files  TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at);

CREATE TABLE IF NOT EXISTS transcript_events (
    task_id      TEXT NOT NULL,
    seq          INTEGER NOT NULL,
    ts           TEXT NOT NULL,
    kind         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (task_id, seq)
);
"""

# 权限请求也走这张表，没有单开一张 permission_requests。
#
# 理由：一条权限请求要么正在被人回答（对应的 Future 活在进程内存里，进程一死
# 这次调用就丢了——SDK 文档明说的），要么已经有了决定、只剩「发生过什么」这层
# 意义。前者存库救不回来，后者正是 transcript 要记的东西。多一张表只会让 M3
# 的 sessions 改造多改一处。
TRANSCRIPT_KINDS = frozenset(
    {
        "user_instruction",
        "assistant_text",
        "tool_use",
        "tool_result",
        "permission_request",
        "permission_decision",
        "result",
        "error",
    }
)

# 建表之后陆续新增的列。老库靠 _migrate() 补上。
# approval_rounds / decision_rounds 曾经也在这里。M2 把两套死循环预算都删了
# —— 它们防的是"批准了还是执行不了"，而那种死循环只在"批准 = 猜工具 + 起新
# 进程 resume"的旧链路里存在。现在批准就是让阻塞中的回调返回 allow，没有
# 「下一轮」可以再问一次。老库里那两列留着不管，没人读它。
_ADDED_COLUMNS = {
    "announce_attempts": "announce_attempts INTEGER NOT NULL DEFAULT 0",
    "plan_text": "plan_text TEXT",
    "choice_options": "choice_options TEXT NOT NULL DEFAULT '[]'",
}


def _row_to_task(row: sqlite3.Row) -> Task:
    return Task(
        id=row["id"],
        instruction=row["instruction"],
        workdir=row["workdir"],
        caller_id=row["caller_id"],
        status=TaskStatus(row["status"]),
        created_at=row["created_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        result_text=row["result_text"],
        announcement=row["announcement"],
        error=row["error"],
        session_id=row["session_id"],
        pending_action=row["pending_action"],
        announced=bool(row["announced"]),
        announce_attempts=row["announce_attempts"],
        changed_files=json.loads(row["changed_files"] or "[]"),
        plan_text=row["plan_text"],
        choice_options=json.loads(row["choice_options"] or "[]"),
    )


class TaskStore:
    """SQLite 支撑的任务表。

    并发规模只有个位数（一个执行器 + 一个 HTTP 服务），用一把进程内的锁配合
    SQLite 的 WAL 模式足够，不引入异步驱动增加复杂度。
    """

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._migrate()
        if str(self.db_path) != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.commit()

    def _migrate(self) -> None:
        """给已存在的表补上后加的列。

        ``CREATE TABLE IF NOT EXISTS`` 对已存在的表什么都不做，所以新增字段
        必须单独 ALTER，否则升级后读老库会直接抛 KeyError。
        """
        existing = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(tasks)")
        }
        for column, ddl in _ADDED_COLUMNS.items():
            if column not in existing:
                self._conn.execute(f"ALTER TABLE tasks ADD COLUMN {ddl}")
                log.info("已为任务表补列", column=column)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # ── 写 ──────────────────────────────────────────────

    def create(self, instruction: str, workdir: str, caller_id: str) -> Task:
        task = Task(
            id=uuid.uuid4().hex[:12],
            instruction=instruction,
            workdir=workdir,
            caller_id=caller_id,
        )
        with self._write() as conn:
            conn.execute(
                "INSERT INTO tasks (id, instruction, workdir, caller_id, status, created_at,"
                " announced, changed_files) VALUES (?, ?, ?, ?, ?, ?, 0, '[]')",
                (
                    task.id,
                    task.instruction,
                    task.workdir,
                    task.caller_id,
                    str(task.status),
                    task.created_at,
                ),
            )
        return task

    def transition(self, task_id: str, new_status: TaskStatus, **fields) -> Task:
        """迁移状态并顺带更新字段。非法迁移抛 InvalidTransition。"""
        with self._write() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise TaskNotFound(task_id)

            current = TaskStatus(row["status"])
            if new_status not in _ALLOWED_TRANSITIONS[current]:
                raise InvalidTransition(f"{task_id}: {current} -> {new_status} 不被允许")

            updates: dict[str, object] = {"status": str(new_status)}
            if new_status is TaskStatus.RUNNING and row["started_at"] is None:
                updates["started_at"] = _now()
            if new_status in TERMINAL_STATUSES:
                updates["finished_at"] = _now()
            # 重新开跑意味着上一轮的待确认动作已被处理掉
            if new_status is TaskStatus.RUNNING:
                updates["pending_action"] = None
                # announced 同理：它记的是"上一轮的播报已经结算完了"，
                # 而不是"这个任务这辈子播报过了"。不在这里重置的话它就是个
                # 一次性标志（mark_announced 之后没有任何地方清它），于是
                # 用户**接了**那通决策回拨之后，这个任务的完工回拨永远不会
                # 再发生——pending_announcements() 里再也看不到它。而
                # "按 1 批准了它自己干完再打给你"正是 plan 模式的全部卖点。
                updates["announced"] = False

            for key, value in fields.items():
                if key not in _MUTABLE_FIELDS:
                    raise ValueError(f"不可更新的字段：{key}")
                updates[key] = json.dumps(value) if key in _JSON_FIELDS else value

            assignments = ", ".join(f"{k} = ?" for k in updates)
            conn.execute(
                f"UPDATE tasks SET {assignments} WHERE id = ?",
                (*updates.values(), task_id),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _row_to_task(row)

    def update_fields(self, task_id: str, **fields) -> Task:
        """只更新字段不动状态，用于执行过程中记录 session_id 等。"""
        if not fields:
            return self.get(task_id)
        for key in fields:
            if key not in _MUTABLE_FIELDS:
                raise ValueError(f"不可更新的字段：{key}")
        payload = {
            k: (json.dumps(v) if k in _JSON_FIELDS else v) for k, v in fields.items()
        }
        with self._write() as conn:
            assignments = ", ".join(f"{k} = ?" for k in payload)
            cur = conn.execute(
                f"UPDATE tasks SET {assignments} WHERE id = ?",
                (*payload.values(), task_id),
            )
            if cur.rowcount == 0:
                raise TaskNotFound(task_id)
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _row_to_task(row)

    def mark_announced(self, task_id: str) -> Task:
        return self.update_fields(task_id, announced=True)

    def append_event(self, task_id: str, kind: str, payload: dict) -> TranscriptEvent:
        """往任务的 transcript 尾巴上追一条事件。

        ``seq`` 在写锁里算（``MAX(seq)+1``），所以同一个任务的事件序号连续、
        可比较——断线重连时客户端就是靠 ``after=seq`` 补齐漏掉的那几条。
        """
        ts = _now()
        with self._write() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM transcript_events WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            seq = int(row["m"]) + 1
            conn.execute(
                "INSERT INTO transcript_events (task_id, seq, ts, kind, payload_json)"
                " VALUES (?, ?, ?, ?, ?)",
                (task_id, seq, ts, kind, json.dumps(payload, ensure_ascii=False, default=str)),
            )
        return TranscriptEvent(task_id=task_id, seq=seq, ts=ts, kind=kind, payload=payload)

    def list_events(self, task_id: str, *, after: int = 0, limit: int = 500) -> list[TranscriptEvent]:
        """读 transcript。``after`` 是已经拿到的最大 seq，只回它之后的。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM transcript_events WHERE task_id = ? AND seq > ?"
                " ORDER BY seq LIMIT ?",
                (task_id, after, limit),
            ).fetchall()
        return [
            TranscriptEvent(
                task_id=r["task_id"],
                seq=r["seq"],
                ts=r["ts"],
                kind=r["kind"],
                payload=json.loads(r["payload_json"]),
            )
            for r in rows
        ]

    def record_announce_attempt(self, task_id: str) -> Task:
        """记一次回拨尝试。达到上限后调度器就不再拨了。"""
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE tasks SET announce_attempts = announce_attempts + 1 WHERE id = ?",
                (task_id,),
            )
            if cur.rowcount == 0:
                raise TaskNotFound(task_id)
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _row_to_task(row)

    # ── 读 ──────────────────────────────────────────────

    def get(self, task_id: str) -> Task:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        if row is None:
            raise TaskNotFound(task_id)
        return _row_to_task(row)

    def list_by_status(self, *statuses: TaskStatus) -> list[Task]:
        placeholders = ", ".join("?" for _ in statuses)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM tasks WHERE status IN ({placeholders}) ORDER BY created_at",
                tuple(str(s) for s in statuses),
            ).fetchall()
        return [_row_to_task(r) for r in rows]

    def list_active(self) -> list[Task]:
        """还没走完的任务，电话里问「现在几个活在跑」时用。

        必须覆盖所有等待类状态：回拨调度器靠这个判断"线路是不是空闲"，
        漏掉一种就会在用户还在等决策时又拨一通电话过去。
        """
        return self.list_by_status(*_ACTIVE_STATUSES)

    def list_recent(self, limit: int = 20) -> list[Task]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [_row_to_task(r) for r in rows]

    def recover_orphans(self) -> list[Task]:
        """把上次进程退出时卡在 running 或等待态的任务收尾掉。

        领取逻辑只挑 queued，所以进程被杀时正在跑的任务会永远停在 running，
        既不会重跑也不会有人知道。

        **等待态一并收掉**（M2 起）：一条挂着的权限请求就是一个活在进程内存里
        的 Future，进程一死它就没了。留着这些 needs_confirm 任务只会让
        /pending-decision 一直报一个按了也不会有反应的决定 —— 按钮点下去
        找不到 Future，用户听到的是"现在没有在等决定"。如实说它断了。

        **不重新排队而是标记失败**：被中断的任务可能已经改了一半文件，盲目重跑
        会重复副作用。宁可如实告诉用户"这个任务中断了"，让他决定要不要再派一次。
        """
        orphans = self.list_by_status(TaskStatus.RUNNING, *WAITING_STATUSES)
        recovered: list[Task] = []
        for task in orphans:
            recovered.append(
                self.transition(
                    task.id,
                    TaskStatus.FAILED,
                    error="服务重启，任务被中断",
                    announcement="有个任务因为服务重启中断了，可能只做了一半，需要的话再派一次。",
                )
            )
        if recovered:
            log.warning("回收了中断的任务", count=len(recovered))
        return recovered

    def claim_next_queued(self) -> Task | None:
        """取一个排队中的任务并原子地置为 running。没有则返回 None。"""
        with self._write() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE status = ? ORDER BY created_at LIMIT 1",
                (str(TaskStatus.QUEUED),),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE tasks SET status = ?, started_at = ? WHERE id = ? AND status = ?",
                (str(TaskStatus.RUNNING), _now(), row["id"], str(TaskStatus.QUEUED)),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (row["id"],)).fetchone()
        return _row_to_task(row)

    def pending_announcements(self) -> list[Task]:
        """已到可播报状态但还没回拨过的任务。"""
        placeholders = ", ".join("?" for _ in ANNOUNCEABLE_STATUSES)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM tasks WHERE announced = 0 AND status IN ({placeholders})"
                " ORDER BY created_at",
                tuple(str(s) for s in ANNOUNCEABLE_STATUSES),
            ).fetchall()
        return [_row_to_task(r) for r in rows]


_MUTABLE_FIELDS = frozenset(
    {
        "result_text",
        "announcement",
        "error",
        "session_id",
        "pending_action",
        "announced",
        "announce_attempts",
        "changed_files",
        "plan_text",
        "choice_options",
    }
)

# 存成 JSON 文本的字段：SQLite 没有原生的列表类型。
_JSON_FIELDS = frozenset({"changed_files", "choice_options"})
