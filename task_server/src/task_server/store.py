# SPDX-License-Identifier: AGPL-3.0-only
"""会话与任务的存储、状态机。

M3 起**会话（Session）是一等公民**：一个 Session = 一条 Claude 对话（一个
``claude_session_id``、一个固定的 workdir），派下来的每个活都是这条对话的下一轮。
任务仍然叫 Task，但它不再是孤儿——**每个任务必属一个会话**，不带 ``session_id``
建任务时这里会替它找一个（同 workdir 的最近一个会话，没有就新建）。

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
import os
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path

import structlog

from .i18n import t
from .images import MAX_PENDING_IMAGES, ImageRejected, StoredImage
from .logredact import said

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

# 「汇报」——列表页蓝点数的那一类，也是「看过就算读过」的那一类（2026-10-05）。
# 等待类（要你批准）**不在里面**：它有自己的计数（挂着的权限请求），看过不算处理，
# 要等批准 / 拒绝 / 取消才灭。以前 unread_reports 把没念过的「要你批准」也数进去，
# 同一件事在红点上算了两遍。
REPORT_STATUSES = TERMINAL_STATUSES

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


class SessionStatus(StrEnum):
    """会话此刻在干什么。

    只有三档，对应 App 会话列表页上那个圆点：空闲 / 在跑 / 等你拍板。
    归档不是状态而是单独的 ``archived_at`` —— 归档的会话仍然可能是 idle，
    两件事正交，混成一个字段就得在每处判断里排除它。
    """

    IDLE = "idle"
    RUNNING = "running"
    WAITING = "waiting"


class InvalidTransition(Exception):
    """试图做状态机不允许的迁移。"""


class TaskNotFound(Exception):
    pass


class SessionNotFound(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _now_precise() -> str:
    """带微秒的时间戳，只给会话的活动时间用。

    「最近活跃的会话」是派活时的默认归宿，而秒级精度下同一秒里碰过的两个
    会话分不出先后——排序会退化成按创建时间，表现为"我刚在 A 里说完话，
    下一句却落到了 B"。多几位小数就解决了，格式仍然是同一族 ISO 串，
    字典序比较照旧成立。

    同一个进程里保证一次比一次大：Windows 的系统时钟一格约 16 毫秒，紧挨着的两次调用会拿到
    同一个时刻（2026-12-09）。撞上了就在上一次的基础上加 1 微秒。
    """
    global _last_precise
    with _precise_lock:
        now = datetime.now(timezone.utc)
        if _last_precise is not None and now <= _last_precise:
            now = _last_precise + timedelta(microseconds=1)
        _last_precise = now
        return now.isoformat(timespec="microseconds")


_last_precise: datetime | None = None
_precise_lock = threading.Lock()


# 自动起名取首条指令的前多少字。再长手机列表页一行也放不下。
TITLE_MAX_CHARS = 30

# 会话标题从哪来（2026-11-08，``Session.title_source``）。
SOURCE_AUTO = "auto"
SOURCE_AI = "ai"
SOURCE_USER = "user"

# 老库里那些不属于任何会话的任务的兜底会话标题。
LEGACY_SESSION_TITLE = "历史"


def workdir_key(workdir: str) -> str:
    """把一个工作目录规整成可比较的字符串。

    只用来回答"这两个会话说的是不是同一个目录"（同 workdir 串行）。不碰磁盘
    ——``Path.resolve()`` 会解符号链接、要求路径存在，而这个判断在任务还没跑
    起来的时候就要做。真正的越界校验在 policy 那层，不靠它。
    """
    return os.path.normpath(os.path.expanduser(workdir))


def auto_title(instruction: str) -> str:
    """把首条指令压成一个会话标题。用户随时可以 PATCH 改掉。"""
    cleaned = " ".join(instruction.split())
    return cleaned[:TITLE_MAX_CHARS]


@dataclass(slots=True)
class Session:
    """一条 Claude 对话。

    ``id`` 是我们自己的 UUID，App 里稳定不变；``claude_session_id`` 是 Claude Code
    那边的会话 ID，首轮跑完从 ``ResultMessage`` 拿到，之后每轮 ``resume=`` 用它。
    两个 ID 必须分开：前者是我们的对象标识（会话建出来那一刻就有，还没跑过任何
    一轮时后者是 None），后者是别人家的实现细节，理论上可能变。

    ``workdir`` 会话固定，不再每通电话切「当前项目」——同一条对话跨目录跑
    没有意义，上下文里的相对路径会全部错位。
    """

    id: str
    title: str
    workdir: str
    claude_session_id: str | None = None
    status: SessionStatus = SessionStatus.IDLE
    created_at: str = field(default_factory=_now_precise)
    last_active_at: str = field(default_factory=_now_precise)
    # 归档时间。归档是软删除：transcript 和任务历史都还在，只是不再出现在列表里。
    archived_at: str | None = None
    # 置顶时间（2026-10-05）。置顶的会话在 App 列表里固定在最上面。存时间而不是
    # 布尔：将来要「按置顶先后排」不用再迁一次库；归档时不清，恢复回来还是置顶的。
    pinned_at: str | None = None
    # 这个会话钉在哪家 AI 接口上（2026-11-05，见 providers.py）。None = Claude（本机登录），
    # 老会话没有这一列，补列后也是 NULL——和「一直用 Claude」是同一个意思。建的时候定，
    # 之后不改：要换就开新会话。
    provider: str | None = None
    # 标题是怎么来的（2026-11-08，见 titles.py）：``auto`` = 首条指令截的（占位），
    # ``ai`` = 概括出来的（Claude Code 的 aiTitle / 第三方小模型起的），``user`` = 用户
    # 自己起的（建会话时给了、或 PATCH 改过）。None = 还没标题 / 老库补出来的列——
    # 和 ``auto`` 一样，都等着被概括的标题顶掉；``user`` 的永远不动。
    title_source: str | None = None
    # 选的模型和强度（2026-11-14，docs/2026-11-14-选模型和强度.md）。None = 跟着这家接口的默认
    # （Claude 是 TASK_MODEL，第三方是控制台「AI 接口」里配的那个）。和 provider 不同，这两个
    # 会话里能改：改了从下一句起生效。
    model: str | None = None
    effort: str | None = None

    @property
    def archived(self) -> bool:
        return self.archived_at is not None

    @property
    def pinned(self) -> bool:
        return self.pinned_at is not None


def session_view(
    session: Session,
    *,
    pending_permissions: int = 0,
    unread_reports: int = 0,
    provider_name: str | None = None,
    model_view: dict | None = None,
) -> dict:
    """会话的线上表示。

    HTTP 响应和 SSE 推送共用这一份，不各拼各的——两处的字段名一旦漂了，App
    收到实时更新后渲染出来的行会和它刚拉的列表对不上。

    两个计数（M5）是列表页红点的原料，默认 0：它们不住在 sessions 表里
    ——挂着的权限请求活在执行器的内存里，未销账的播报要跨表数 tasks——
    所以由调用方算好传进来（见 ``TaskExecutor.session_payload``）。给默认值
    是为了让「不关心红点」的调用方（比如新建会话时那一发事件）不必先去
    问执行器。
    """
    return {
        "id": session.id,
        "title": session.title,
        "workdir": session.workdir,
        "claude_session_id": session.claude_session_id,
        "status": str(session.status),
        "created_at": session.created_at,
        "last_active_at": session.last_active_at,
        "archived": session.archived,
        # 置顶（2026-10-05）。排序在 App 那头做：置顶的在前，各自按最近活跃排。
        "pinned": session.pinned,
        "pinned_at": session.pinned_at,
        # 这个会话此刻挂着几条权限请求（模型阻塞着等人按按钮）
        "pending_permissions": pending_permissions,
        # 有结果但还没念给用户听的任务数
        "unread_reports": unread_reports,
        # 钉在哪家 AI 接口上（2026-11-05）。老会话 = claude。名字由调用方查好传进来
        # （自定义那家的名字是用户起的，住在 ProviderRegistry 里）；没传就用 id。
        "provider": session.provider or "claude",
        "provider_name": provider_name or ("Claude" if not session.provider else session.provider),
        # 模型和强度（2026-11-14）。``model`` / ``effort`` 是这一轮实际会用的（库里没存就是
        # 接口的默认），``model_label`` / ``effort_label`` 是会话页顶上那颗胶囊上的字；
        # ``effort`` 为 None = 这个模型没有强度这回事 / 用默认。调用方（执行器）算好传进来，
        # 没传就只给库里存的。
        **(model_view or {"model": session.model, "effort": session.effort}),
    }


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
    # 我们自己的会话 ID。每个任务必属一个会话（M3）。
    session_id: str | None = None
    # claude 的会话 id。M2 之前这一列就叫 session_id —— 那时"会话"只有 claude
    # 那一个含义。M3 把它改名让位给上面那个：Session 才是一等公民，claude 的
    # 会话 ID 是它的一个字段。任务上留一份是为了"这一轮跑在哪条 claude 对话上"
    # 有据可查（会话中途 fork 或换 ID 时能对上）。
    claude_session_id: str | None = None
    # 待放行的那次工具调用，一句能念的描述
    pending_action: str | None = None
    announced: bool = False
    # 回拨尝试次数。持久化而不是留在网关内存里 —— 否则网关一重启就
    # 重新开始拨号，"放弃"就形同虚设。
    announce_attempts: int = 0
    # 用户响铃时按了「稍后」（2026-12-29）：这一条汇报不再响铃，但还算没读过。持久化的理由
    # 同上。换了状态就是新的一条，和次数一起清掉（见 ``transition``）。
    announce_declined: bool = False
    changed_files: list[str] = field(default_factory=list)
    # plan 模式下的完整计划正文，取自 ExitPlanMode 的入参。
    # 存库而不是去读 ~/.claude/plans/ 里那份草稿：电话里本来就要念它，
    # 而且那个文件是 Claude Code 的内部实现，不该成为我们的数据源。
    plan_text: str | None = None
    choice_options: list[str] = field(default_factory=list)
    # 派活时用户的语言（2026-11-28，英文支持）：``zh`` / ``en``。播报稿、权限描述、给
    # 模型的「最后用几句话总结」都照它来。老库补出来的列是 NULL，读出来当 zh。
    lang: str = "zh"

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES


@dataclass(slots=True)
class TranscriptEvent:
    """终端式 transcript 里的一行。

    ``seq`` **按会话递增**（M3 起；M2 时它是按任务的）。改的理由：会话页要把
    这条对话里所有任务的事件连成一条流，断线重连时客户端只带一个
    ``after=seq`` 回来。如果 seq 还是按任务编号，同一个会话里就有很多个 1，
    客户端要么带一堆游标、要么在聚合时重排——重排还得依赖时间戳，而同一秒
    里落多条事件是常态，排出来的顺序不稳定。直接按会话编号最省事，代价只有
    老库迁移时重编一次号（见 ``_migrate_transcripts``）。

    ``payload`` 的形状随 ``kind`` 变，不做成强类型 —— 这层就是如实转录 SDK 的
    事件流，加一层 schema 只会在 SDK 多出一种事件时把它吞掉。
    """

    task_id: str
    seq: int
    ts: str
    kind: str
    payload: dict
    session_id: str | None = None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id                TEXT PRIMARY KEY,
    title             TEXT NOT NULL DEFAULT '',
    workdir           TEXT NOT NULL,
    claude_session_id TEXT,
    status            TEXT NOT NULL DEFAULT 'idle',
    created_at        TEXT NOT NULL,
    last_active_at    TEXT NOT NULL,
    archived_at       TEXT,
    pinned_at         TEXT,
    provider          TEXT,
    title_source      TEXT,
    model             TEXT,
    effort            TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_active ON sessions(last_active_at);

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
    session_id     TEXT REFERENCES sessions(id),
    claude_session_id TEXT,
    pending_action TEXT,
    announced      INTEGER NOT NULL DEFAULT 0,
    announce_attempts INTEGER NOT NULL DEFAULT 0,
    announce_declined INTEGER NOT NULL DEFAULT 0,
    changed_files  TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at);

CREATE TABLE IF NOT EXISTS transcript_events (
    task_id      TEXT NOT NULL,
    session_id   TEXT,
    seq          INTEGER NOT NULL,
    ts           TEXT NOT NULL,
    kind         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (task_id, seq)
);

-- 完整的文件 diff（2026-10-02）。transcript 里的 file_diff 事件只带摘要，
-- App 点「全屏查看」才按 id 来取这里的 rows_json。敏感 / 二进制 / 太大的文件
-- 没有完整 diff，这里也就没有它的行。
CREATE TABLE IF NOT EXISTS file_diffs (
    id           TEXT PRIMARY KEY,
    task_id      TEXT NOT NULL,
    session_id   TEXT,
    path         TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    rows_json    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_file_diffs_session ON file_diffs(session_id);

-- 用户发给 agent 的图片（2026-11-01，见 images.py）。文件在数据库旁边的
-- images/<session_id>/ 下，这里只记元数据。task_id 为空 = 还挂在会话上「待发」，
-- 下一句话派活时整批领走（attach_pending_images）。新表，老库靠 CREATE TABLE
-- IF NOT EXISTS 就补上了，不用 ALTER。
CREATE TABLE IF NOT EXISTS session_images (
    id           TEXT PRIMARY KEY,
    session_id   TEXT NOT NULL,
    task_id      TEXT,
    width        INTEGER NOT NULL,
    height       INTEGER NOT NULL,
    bytes        INTEGER NOT NULL,
    created_at   TEXT NOT NULL,
    attached_at  TEXT,
    -- 谁发的（2026-11-01 下半篇）：'user' = 用户发给 agent 的，'agent' = agent 发给用户的
    -- （见 agent_images.py）。agent 的图一落库就挂在任务上，永远不是「待发」。
    source       TEXT NOT NULL DEFAULT 'user'
);
CREATE INDEX IF NOT EXISTS idx_session_images_session ON session_images(session_id, task_id);
"""

# 建在"迁移之后才一定存在"的列上的索引。
#
# **不能放进 _SCHEMA**：``CREATE TABLE IF NOT EXISTS`` 对老库什么都不做，紧跟
# 其后的 ``CREATE INDEX`` 却会立刻去找那一列 —— 老库的 transcript_events 没有
# session_id，开库直接抛 ``no such column``（实测拿生产库的副本撞到过）。
# tasks.session_id 更隐蔽：老库里那个名字底下是 claude 的会话 ID，等下要改名，
# 在改名前建索引等于给错误的列建了个对的名字。
_POST_MIGRATION_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_tasks_session ON tasks(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_events_session ON transcript_events(session_id, seq)",
)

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
        # 2026-10-02：一次文件改动的摘要（完整 diff 在 file_diffs 表）、
        # 一轮任务结束时的「本次改动」汇总。
        "file_diff",
        "change_summary",
        # 2026-11-01：agent 发给用户的图（只有 id 和尺寸，见 agent_images.py）。
        "agent_image",
    }
)

# 建表之后陆续新增的列。老库靠 _migrate() 补上。
# approval_rounds / decision_rounds 曾经也在这里。M2 把两套死循环预算都删了
# —— 它们防的是"批准了还是执行不了"，而那种死循环只在"批准 = 猜工具 + 起新
# 进程 resume"的旧链路里存在。现在批准就是让阻塞中的回调返回 allow，没有
# 「下一轮」可以再问一次。老库里那两列留着不管，没人读它。
_ADDED_COLUMNS = {
    "announce_attempts": "announce_attempts INTEGER NOT NULL DEFAULT 0",
    # 2026-12-29：响铃时按了「稍后」的汇报不再响。
    "announce_declined": "announce_declined INTEGER NOT NULL DEFAULT 0",
    "plan_text": "plan_text TEXT",
    "choice_options": "choice_options TEXT NOT NULL DEFAULT '[]'",
    # M3：老列 session_id 改名成 claude_session_id 之后，这个名字空出来给
    # 我们自己的会话 ID。改名与补列的顺序在 _migrate() 里，不能颠倒。
    "session_id": "session_id TEXT REFERENCES sessions(id)",
    "claude_session_id": "claude_session_id TEXT",
    # 英文支持（2026-11-28）：NULL = 中文（老任务、老网关派的活）。
    "lang": "lang TEXT",
}


# sessions 表建表之后新增的列，老库靠 _migrate() 补上。
_ADDED_SESSION_COLUMNS = {
    # 置顶（2026-10-05）
    "pinned_at": "pinned_at TEXT",
    # 多接口（2026-11-05）：NULL = Claude，老会话补出来的就是 NULL。
    "provider": "provider TEXT",
    # 标题来源（2026-11-08）：NULL = 老会话，当首条指令截的那种看。
    "title_source": "title_source TEXT",
    # 选模型和强度（2026-11-14）：NULL = 跟着接口的默认。
    "model": "model TEXT",
    "effort": "effort TEXT",
}


def _row_to_session(row: sqlite3.Row) -> Session:
    return Session(
        id=row["id"],
        title=row["title"] or "",
        workdir=row["workdir"],
        claude_session_id=row["claude_session_id"],
        status=SessionStatus(row["status"]),
        created_at=row["created_at"],
        last_active_at=row["last_active_at"],
        archived_at=row["archived_at"],
        pinned_at=row["pinned_at"],
        provider=row["provider"],
        title_source=row["title_source"],
        model=row["model"],
        effort=row["effort"],
    )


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
        claude_session_id=row["claude_session_id"],
        pending_action=row["pending_action"],
        announced=bool(row["announced"]),
        announce_attempts=row["announce_attempts"],
        announce_declined=bool(row["announce_declined"]),
        changed_files=json.loads(row["changed_files"] or "[]"),
        plan_text=row["plan_text"],
        choice_options=json.loads(row["choice_options"] or "[]"),
        lang=row["lang"] or "zh",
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
        """给已存在的表补上后加的列，并把老数据搬进会话模型。

        ``CREATE TABLE IF NOT EXISTS`` 对已存在的表什么都不做，所以新增字段
        必须单独 ALTER，否则升级后读老库会直接抛 KeyError。

        M3 这一步比补列复杂：老库的 ``tasks.session_id`` 存的是 **claude 的**
        会话 ID，而这个名字现在归我们自己的 Session 用了。所以顺序是
        「先改名、再补列、最后回填」，颠倒任何一步都会把老数据认成新语义
        （表现为：老任务全被当成"已属于某个会话"，而那个 ID 根本不在
        sessions 表里）。生产库不能一删了之，这条路必须走通。
        """
        columns = lambda table: {  # noqa: E731 - 就近用一次，起个名字反而绕
            row["name"] for row in self._conn.execute(f"PRAGMA table_info({table})")
        }

        existing = columns("tasks")
        if "session_id" in existing and "claude_session_id" not in existing:
            # SQLite 3.25+ 才有 RENAME COLUMN。macOS 自带的和 Python 打包的都
            # 远高于这个版本，不做兼容分支。
            self._conn.execute(
                "ALTER TABLE tasks RENAME COLUMN session_id TO claude_session_id"
            )
            log.info("任务表旧列改名", 从="session_id", 到="claude_session_id")
            existing = columns("tasks")

        for column, ddl in _ADDED_COLUMNS.items():
            if column not in existing:
                self._conn.execute(f"ALTER TABLE tasks ADD COLUMN {ddl}")
                log.info("已为任务表补列", column=column)

        existing_sessions = columns("sessions")
        for column, ddl in _ADDED_SESSION_COLUMNS.items():
            if column not in existing_sessions:
                self._conn.execute(f"ALTER TABLE sessions ADD COLUMN {ddl}")
                log.info("已为会话表补列", column=column)

        # session_images 是上一轮（2026-11-01 上半篇）才建的表，那时还没有 source 列。
        if "source" not in columns("session_images"):
            self._conn.execute(
                "ALTER TABLE session_images ADD COLUMN source TEXT NOT NULL DEFAULT 'user'"
            )
            log.info("已为图片表补列", column="source")

        if "session_id" not in columns("transcript_events"):
            self._conn.execute("ALTER TABLE transcript_events ADD COLUMN session_id TEXT")
            log.info("已为 transcript 表补列", column="session_id")

        self._adopt_orphan_tasks()
        self._migrate_transcripts()
        for ddl in _POST_MIGRATION_INDEXES:
            self._conn.execute(ddl)

    def _adopt_orphan_tasks(self) -> None:
        """老库里那些不属于任何会话的任务，收进一个「历史」会话。

        **每个任务必属一个会话**是 M3 的模型前提，孤儿任务会让按会话聚合的
        transcript、会话并发、会话页全部出现"这条记录没有归属"的分支。与其在
        十个地方判 None，不如在开库时就补齐。

        兜底会话的 ``claude_session_id`` 留空：老任务各自跑在不同的 claude 会话
        上，随便挑一个当"这条对话的上下文"只会让下一轮 resume 到一段风马牛不
        相及的历史里。宁可这个会话从零开始。
        """
        rows = self._conn.execute(
            "SELECT id, workdir FROM tasks WHERE session_id IS NULL OR session_id = ''"
        ).fetchall()
        if not rows:
            return
        # workdir 取老任务里最常见的那个：兜底会话总得有一个目录，而"大多数
        # 老任务在哪干活"是唯一有依据的猜法。
        workdir = self._conn.execute(
            "SELECT workdir, COUNT(*) AS n FROM tasks WHERE session_id IS NULL OR"
            " session_id = '' GROUP BY workdir ORDER BY n DESC LIMIT 1"
        ).fetchone()["workdir"]
        session = Session(
            id=uuid.uuid4().hex[:12],
            title=LEGACY_SESSION_TITLE,
            workdir=workdir,
            status=SessionStatus.IDLE,
            # 「历史」是个收纳桶，不是一段对话：别让概括的标题顶掉它。
            title_source=SOURCE_USER,
        )
        self._insert_session(self._conn, session)
        self._conn.execute(
            "UPDATE tasks SET session_id = ? WHERE session_id IS NULL OR session_id = ''",
            (session.id,),
        )
        log.info("老任务已收进兜底会话", session=session.id, count=len(rows), workdir=workdir)

    def _migrate_transcripts(self) -> None:
        """给 transcript 事件补上 session_id，并按会话重新编号 seq。

        seq 从"按任务"改成"按会话"（见 :class:`TranscriptEvent` 的说明），老库里
        每个任务的 seq 都从 1 开始，直接摆到会话里就是一串重复的 1、2、3，
        ``after=seq`` 补齐会漏掉一大片。重编号只做一次：之后的新事件由
        ``append_event`` 直接按会话算号。

        用「删了重插」而不是 UPDATE：主键是 ``(task_id, seq)``，原地改号中途会
        撞主键（新号可能正好是同一任务里另一条的旧号）。
        """
        rows = self._conn.execute(
            "SELECT e.rowid AS rid, e.task_id, t.session_id AS sid FROM transcript_events e"
            " LEFT JOIN tasks t ON t.id = e.task_id WHERE e.session_id IS NULL"
        ).fetchall()
        if not rows:
            return
        for row in rows:
            self._conn.execute(
                "UPDATE transcript_events SET session_id = ? WHERE rowid = ?",
                (row["sid"], row["rid"]),
            )
        touched = {row["sid"] for row in rows if row["sid"]}
        for session_id in touched:
            events = self._conn.execute(
                "SELECT * FROM transcript_events WHERE session_id = ?"
                " ORDER BY ts, task_id, seq",
                (session_id,),
            ).fetchall()
            self._conn.execute(
                "DELETE FROM transcript_events WHERE session_id = ?", (session_id,)
            )
            for seq, event in enumerate(events, 1):
                self._conn.execute(
                    "INSERT INTO transcript_events (task_id, session_id, seq, ts, kind,"
                    " payload_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        event["task_id"],
                        session_id,
                        seq,
                        event["ts"],
                        event["kind"],
                        event["payload_json"],
                    ),
                )
        log.info("transcript 事件已按会话重新编号", sessions=len(touched), events=len(rows))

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

    # ── 会话 ────────────────────────────────────────────

    @staticmethod
    def _insert_session(conn: sqlite3.Connection, session: Session) -> None:
        conn.execute(
            "INSERT INTO sessions (id, title, workdir, claude_session_id, status,"
            " created_at, last_active_at, archived_at, pinned_at, provider, title_source,"
            " model, effort)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session.id,
                session.title,
                session.workdir,
                session.claude_session_id,
                str(session.status),
                session.created_at,
                session.last_active_at,
                session.archived_at,
                session.pinned_at,
                session.provider,
                session.title_source,
                session.model,
                session.effort,
            ),
        )

    def create_session(
        self,
        workdir: str,
        title: str = "",
        *,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
    ) -> Session:
        """``provider``（2026-11-05）：钉哪家 AI 接口，None = Claude。校验在调用方
        （``ProviderRegistry.resolve_for_new_session``），这里只管存。"""
        session = Session(
            id=uuid.uuid4().hex[:12],
            title=title,
            workdir=workdir,
            provider=provider or None,
            # 选的模型 / 强度（2026-11-14），校验在调用方（models.check_choice）。
            model=model or None,
            effort=effort or None,
            # 建的时候就给了名字 = 用户起的，概括出来的标题不去顶它（2026-11-08）。
            title_source=SOURCE_USER if title else None,
        )
        with self._write() as conn:
            self._insert_session(conn, session)
        log.info("新建会话", session=session.id, workdir=workdir, title=said(title),
                 provider=session.provider or "claude", model=session.model, effort=session.effort)
        return session

    def get_session(self, session_id: str) -> Session:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        if row is None:
            raise SessionNotFound(session_id)
        return _row_to_session(row)

    def list_sessions(self, *, include_archived: bool = False) -> list[Session]:
        """会话列表，最近活跃的排前面 —— App 首页就是这个顺序。"""
        sql = "SELECT * FROM sessions"
        if not include_archived:
            sql += " WHERE archived_at IS NULL"
        sql += " ORDER BY last_active_at DESC, created_at DESC"
        with self._lock:
            rows = self._conn.execute(sql).fetchall()
        return [_row_to_session(r) for r in rows]

    def latest_active_session(self) -> Session | None:
        """「最近活跃」的那个会话。

        电话入口（和没发过 ``session_open`` 的 App）派活时默认落它 —— 那条路
        上没有选会话的 UI，而"接着刚才那件事聊"是唯一说得通的默认。归档的
        不算：用户把它收起来就是不想再看见它。
        """
        sessions = self.list_sessions()
        return sessions[0] if sessions else None

    def update_session(self, session_id: str, **fields) -> Session:
        for key in fields:
            if key not in _MUTABLE_SESSION_FIELDS:
                raise ValueError(f"不可更新的会话字段：{key}")
        if not fields:
            return self.get_session(session_id)
        payload = {k: (str(v) if isinstance(v, SessionStatus) else v) for k, v in fields.items()}
        with self._write() as conn:
            assignments = ", ".join(f"{k} = ?" for k in payload)
            cur = conn.execute(
                f"UPDATE sessions SET {assignments} WHERE id = ?",
                (*payload.values(), session_id),
            )
            if cur.rowcount == 0:
                raise SessionNotFound(session_id)
            row = conn.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        return _row_to_session(row)

    def touch_session(
        self, session_id: str, *, status: SessionStatus | None = None
    ) -> Session:
        """刷新最近活动时间，顺带改状态。

        列表页排序和"未读"角标都吃这个时间戳，所以凡是会话里发生了事（派活、
        开跑、停下来等人、跑完）都要经这里过一趟。
        """
        fields: dict[str, object] = {"last_active_at": _now_precise()}
        if status is not None:
            fields["status"] = status
        return self.update_session(session_id, **fields)

    def archive_session(self, session_id: str) -> Session:
        """归档（软删除）。transcript 和任务都留着，只是不再出现在列表里。

        已经归档的再归档一次不动时间戳：两台设备前后脚各滑了一次，「归档于」
        不该被后一下改掉。
        """
        session = self.get_session(session_id)
        if session.archived:
            return session
        return self.update_session(session_id, archived_at=_now())

    def unarchive_session(self, session_id: str) -> Session:
        """取消归档（2026-10-05）：回到列表里。置顶标记归档时没清，恢复后照旧。"""
        return self.update_session(session_id, archived_at=None)

    def pin_session(self, session_id: str) -> Session:
        """置顶（2026-10-05）。已经置顶的不刷新时间：重复的请求不该改变置顶先后。"""
        session = self.get_session(session_id)
        if session.pinned:
            return session
        return self.update_session(session_id, pinned_at=_now_precise())

    def unpin_session(self, session_id: str) -> Session:
        return self.update_session(session_id, pinned_at=None)

    def session_for_workdir(self, workdir: str) -> Session:
        """给一个目录找会话：同目录最近活跃的那个，没有就新建。

        只在**没人指定会话**时用（直接调 store 的老代码、迁移兜底）。HTTP 那
        一层的默认规则不一样——它落的是"最近活跃的会话"，不看目录，因为电话
        里说的"接着刚才那个"跟当前项目目录没关系。两条规则不能合并成一条：
        按目录找是"给这个目录一个家"，按最近活跃找是"接着聊"。
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE workdir = ? AND archived_at IS NULL"
                " ORDER BY last_active_at DESC LIMIT 1",
                (workdir,),
            ).fetchone()
        if row is not None:
            return _row_to_session(row)
        return self.create_session(workdir)

    def list_session_tasks(self, session_id: str) -> list[Task]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE session_id = ? ORDER BY created_at",
                (session_id,),
            ).fetchall()
        return [_row_to_task(r) for r in rows]

    # ── 写 ──────────────────────────────────────────────

    def create(
        self,
        instruction: str,
        workdir: str,
        caller_id: str,
        session_id: str | None = None,
        lang: str | None = None,
    ) -> Task:
        """派一个活。

        ``lang``（2026-11-28）：用户的语言，只有 ``en`` 才落库，别的都是 NULL（= 中文）。

        ``session_id`` 不传就按 workdir 找一个会话（没有则新建）——**每个任务
        必属一个会话**，这条不变式在这里兜底，而不是指望每个调用方都记得传。
        任务的 workdir 一律以会话为准：会话固定一个目录，同一条对话跑到别的
        目录去，上下文里的相对路径会全部错位。

        会话还没名字时用首条指令起一个（前 30 字），之后 PATCH 可以改。
        """
        session = (
            self.get_session(session_id)
            if session_id
            else self.session_for_workdir(workdir)
        )
        task = Task(
            id=uuid.uuid4().hex[:12],
            instruction=instruction,
            workdir=session.workdir,
            caller_id=caller_id,
            session_id=session.id,
            lang="en" if lang == "en" else "zh",
        )
        with self._write() as conn:
            conn.execute(
                "INSERT INTO tasks (id, instruction, workdir, caller_id, status, created_at,"
                " session_id, announced, changed_files, lang)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 0, '[]', ?)",
                (
                    task.id,
                    task.instruction,
                    task.workdir,
                    task.caller_id,
                    str(task.status),
                    task.created_at,
                    task.session_id,
                    "en" if task.lang == "en" else None,
                ),
            )
        if not session.title:
            # 先拿首条指令占个位；这一轮跑完，概括出来的标题会顶掉它（2026-11-08，titles.py）。
            self.update_session(
                session.id, title=auto_title(instruction), title_source=SOURCE_AUTO
            )
        self.touch_session(session.id)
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

            # 换了状态 = 新的一条播报：响过几次、拒没拒都从头算（2026-12-29）。不清的话，
            # 「要你批准」响满三次之后，同一个任务做完了也再不会响。
            updates.setdefault("announce_attempts", 0)
            updates["announce_declined"] = 0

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

    def mark_announced(self, task_id: str, *, expect_status: str | None = None) -> Task:
        """销账。``expect_status`` 给了的话，任务此刻不在这个状态就不销。

        条件和写入在同一条 UPDATE 里，不会出现「查的时候还是 needs_confirm、
        写的时候已经 done」的窗口。
        """
        if expect_status is None:
            return self.update_fields(task_id, announced=True)
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE tasks SET announced = 1 WHERE id = ? AND status = ?",
                (task_id, expect_status),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise TaskNotFound(task_id)
        if cur.rowcount == 0:
            log.info(
                "念的那一轮已经过去了，不销账",
                task=task_id,
                念的是=expect_status,
                现在是=row["status"],
            )
        return _row_to_task(row)

    def append_event(self, task_id: str, kind: str, payload: dict) -> TranscriptEvent:
        """往会话的 transcript 尾巴上追一条事件。

        ``seq`` 在写锁里算（``MAX(seq)+1``），**按会话**递增——同一个会话里的
        事件序号连续、可比较，断线重连时客户端就是靠 ``after=seq`` 补齐漏掉的
        那几条。同一会话同时只跑一轮（执行器保证），所以不存在两个任务交错
        取号的情况。
        """
        ts = _now()
        with self._write() as conn:
            row = conn.execute(
                "SELECT session_id FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            session_id = row["session_id"] if row is not None else None
            if session_id:
                last = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS m FROM transcript_events"
                    " WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
            else:
                # 理论上不该发生（每个任务必属一个会话），但落库这一步不该因为
                # 数据异常就把整轮执行掀翻——退回按任务编号，至少事件不丢。
                last = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS m FROM transcript_events"
                    " WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
            seq = int(last["m"]) + 1
            conn.execute(
                "INSERT INTO transcript_events (task_id, session_id, seq, ts, kind,"
                " payload_json) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    session_id,
                    seq,
                    ts,
                    kind,
                    json.dumps(payload, ensure_ascii=False, default=str),
                ),
            )
        return TranscriptEvent(
            task_id=task_id,
            seq=seq,
            ts=ts,
            kind=kind,
            payload=payload,
            session_id=session_id,
        )

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> TranscriptEvent:
        return TranscriptEvent(
            task_id=row["task_id"],
            seq=row["seq"],
            ts=row["ts"],
            kind=row["kind"],
            payload=json.loads(row["payload_json"]),
            session_id=row["session_id"],
        )

    def list_events(self, task_id: str, *, after: int = 0, limit: int = 500) -> list[TranscriptEvent]:
        """读一个任务的 transcript。``after`` 是已经拿到的最大 seq，只回它之后的。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM transcript_events WHERE task_id = ? AND seq > ?"
                " ORDER BY seq LIMIT ?",
                (task_id, after, limit),
            ).fetchall()
        return [self._row_to_event(r) for r in rows]

    def last_event(self, task_id: str, kind: str) -> TranscriptEvent | None:
        """一个任务最近一条某种事件（按 3 听进度要「刚才在干什么」，2026-10-01）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM transcript_events WHERE task_id = ? AND kind = ?"
                " ORDER BY seq DESC LIMIT 1",
                (task_id, kind),
            ).fetchone()
        return self._row_to_event(row) if row is not None else None

    def list_session_events(
        self, session_id: str, *, after: int = 0, limit: int = 500
    ) -> list[TranscriptEvent]:
        """读一个会话的 transcript：这条对话里所有任务的事件，一条流。

        不用重排——seq 本来就是按会话编的，``ORDER BY seq`` 就是发生顺序。
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM transcript_events WHERE session_id = ? AND seq > ?"
                " ORDER BY seq LIMIT ?",
                (session_id, after, limit),
            ).fetchall()
        return [self._row_to_event(r) for r in rows]

    # ── 文件 diff ───────────────────────────────────────

    def save_diff(self, task_id: str, diff_id: str, summary: dict, rows: list) -> None:
        """存一份完整 diff。会话 ID 跟着任务走，取的时候按会话校验。"""
        with self._write() as conn:
            row = conn.execute(
                "SELECT session_id FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            session_id = row["session_id"] if row is not None else None
            conn.execute(
                "INSERT OR REPLACE INTO file_diffs (id, task_id, session_id, path,"
                " created_at, summary_json, rows_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    diff_id,
                    task_id,
                    session_id,
                    str(summary.get("path") or ""),
                    _now(),
                    json.dumps(summary, ensure_ascii=False, default=str),
                    json.dumps(rows, ensure_ascii=False, separators=(",", ":")),
                ),
            )

    def get_diff(self, session_id: str, diff_id: str) -> dict | None:
        """按会话取一份完整 diff：``{summary, rows, task_id}``。不是这个会话的当没有。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM file_diffs WHERE id = ? AND session_id = ?",
                (diff_id, session_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "task_id": row["task_id"],
            "summary": json.loads(row["summary_json"]),
            "rows": json.loads(row["rows_json"]),
        }

    # ── 图片（2026-11-01）───────────────────────────────

    @property
    def images_dir(self) -> Path | None:
        """图片文件放哪：数据库旁边的 ``images/``。内存库（只在测试里）没有。"""
        if str(self.db_path) == ":memory:":
            return None
        return self.db_path.parent / "images"

    @staticmethod
    def _row_to_image(row: sqlite3.Row, root: Path) -> StoredImage:
        return StoredImage(
            id=row["id"],
            session_id=row["session_id"],
            width=row["width"],
            height=row["height"],
            path=root / row["session_id"] / f"{row['id']}.jpg",
        )

    def add_pending_image(
        self, session_id: str, image_id: str, width: int, height: int, size: int
    ) -> None:
        """登记一张「待发」。超过 :data:`MAX_PENDING_IMAGES` 抛 :class:`ImageRejected`
        ——数和插在同一把写锁里，两台设备同时传也不会挂上第五张。"""
        with self._write() as conn:
            (count,) = conn.execute(
                "SELECT COUNT(*) FROM session_images WHERE session_id = ? AND task_id IS NULL"
                " AND source = 'user'",
                (session_id,),
            ).fetchone()
            if count >= MAX_PENDING_IMAGES:
                raise ImageRejected(f"一次最多带 {MAX_PENDING_IMAGES} 张图")
            conn.execute(
                "INSERT INTO session_images (id, session_id, width, height, bytes, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (image_id, session_id, width, height, size, _now()),
            )

    def pending_images(self, session_id: str) -> list[StoredImage]:
        root = self.images_dir or Path(".")
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM session_images WHERE session_id = ? AND task_id IS NULL"
                " AND source = 'user' ORDER BY created_at, rowid",
                (session_id,),
            ).fetchall()
        return [self._row_to_image(r, root) for r in rows]

    def discard_pending_image(self, session_id: str, image_id: str) -> bool:
        """删掉一张「待发」的元数据。已经跟着某句话发出去的不删（返回 False）。"""
        with self._write() as conn:
            cur = conn.execute(
                "DELETE FROM session_images WHERE id = ? AND session_id = ? AND task_id IS NULL"
                " AND source = 'user'",
                (image_id, session_id),
            )
        return cur.rowcount > 0

    def attach_pending_images(self, session_id: str, task_id: str) -> list[StoredImage]:
        """把这个会话所有「待发」的图挂到这个任务上，返回挂上的那几张（按传上来的顺序）。

        查和改在同一把写锁里：派活的同时有一张刚传完，要么整张跟这句走、要么整张
        留给下一句，不会出现「元数据挂上了、列表里却还显示待发」。
        """
        root = self.images_dir or Path(".")
        with self._write() as conn:
            rows = conn.execute(
                "SELECT * FROM session_images WHERE session_id = ? AND task_id IS NULL"
                " AND source = 'user' ORDER BY created_at, rowid",
                (session_id,),
            ).fetchall()
            if rows:
                conn.execute(
                    "UPDATE session_images SET task_id = ?, attached_at = ?"
                    " WHERE session_id = ? AND task_id IS NULL AND source = 'user'",
                    (task_id, _now(), session_id),
                )
        return [self._row_to_image(r, root) for r in rows]

    def task_images(self, task_id: str) -> list[StoredImage]:
        """跟着这个任务的指令发给模型的图——**只有用户发的**。agent 这一轮发给用户的
        图也挂在这个任务上（``source='agent'``），任务重跑时不能把它们当成用户的图再喂回去。"""
        root = self.images_dir or Path(".")
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM session_images WHERE task_id = ? AND source = 'user'"
                " ORDER BY created_at, rowid",
                (task_id,),
            ).fetchall()
        return [self._row_to_image(r, root) for r in rows]

    def add_agent_image(
        self, session_id: str, task_id: str, image_id: str, width: int, height: int, size: int
    ) -> StoredImage:
        """登记一张 agent 发给用户的图（2026-11-01）。一落库就挂在任务上、``source='agent'``
        ——「待发」的查询都只认 ``source='user' AND task_id IS NULL``，它永远进不了托盘。"""
        now = _now()
        with self._write() as conn:
            conn.execute(
                "INSERT INTO session_images (id, session_id, task_id, width, height, bytes,"
                " created_at, attached_at, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'agent')",
                (image_id, session_id, task_id, width, height, size, now, now),
            )
        root = self.images_dir or Path(".")
        return StoredImage(
            id=image_id, session_id=session_id, width=width, height=height,
            path=root / session_id / f"{image_id}.jpg",
        )

    def get_image(self, session_id: str, image_id: str) -> StoredImage | None:
        """按会话取一张（待发的、发出去的都算）。不是这个会话的当没有。"""
        root = self.images_dir or Path(".")
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM session_images WHERE id = ? AND session_id = ?",
                (image_id, session_id),
            ).fetchone()
        return self._row_to_image(row, root) if row is not None else None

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

    def record_announce_declined(self, task_id: str, *, expect_status: str) -> Task:
        """响铃时用户按了「稍后」：这一条不再响。不销账——还没听过，也还没看过。

        任务已经不在 ``expect_status`` 了就不记：拒的是上一条，新的那条照常响。
        """
        with self._write() as conn:
            conn.execute(
                "UPDATE tasks SET announce_declined = 1 WHERE id = ? AND status = ?",
                (task_id, expect_status),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise TaskNotFound(task_id)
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
                    error=t("restart_error", task.lang),
                    announcement=t("restart_announcement", task.lang),
                )
            )
        if recovered:
            log.warning("回收了中断的任务", count=len(recovered))
        return recovered

    def claim_next_queued(
        self,
        *,
        exclude_sessions: set[str] | None = None,
        exclude_workdirs: set[str] | None = None,
    ) -> Task | None:
        """取一个排队中的任务并原子地置为 running。没有则返回 None。

        两份排除名单都来自执行器手上的并发规则：

        - ``exclude_sessions``——**每会话至多一轮**。不跳过的话，会话并发就
          退化成"队首那个会话堵住所有人"，正是 M2 的痛点换了个粒度。
        - ``exclude_workdirs``——**同一 workdir 的会话串行**。这里跳过而不是
          领了再去抢锁：领取会把任务置成 running，而一个卡在锁上、连模型都
          还没进的任务显示成"正在做"，``/status`` 和 ``/health`` 就在说谎
          （实测：另一个会话在等授权时，同目录的活报了三分钟"running"）。
        """
        skip = exclude_sessions or set()
        skip_dirs = exclude_workdirs or set()
        with self._write() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE status = ? ORDER BY created_at",
                (str(TaskStatus.QUEUED),),
            ).fetchall()
            row = next(
                (
                    r
                    for r in rows
                    if r["session_id"] not in skip
                    and workdir_key(r["workdir"]) not in skip_dirs
                ),
                None,
            )
            if row is None:
                return None
            conn.execute(
                "UPDATE tasks SET status = ?, started_at = ? WHERE id = ? AND status = ?",
                (str(TaskStatus.RUNNING), _now(), row["id"], str(TaskStatus.QUEUED)),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (row["id"],)).fetchone()
        return _row_to_task(row)

    def unread_report_counts(self) -> dict[str, int]:
        """每个会话有几条「有结果、但用户既没听过也没看过」的汇报。

        列表页红点的一半（另一半是挂着的权限请求）。只数 :data:`REPORT_STATUSES`
        （做完了 / 出错了 / 取消了）：「要你批准」由挂着的权限请求那一半负责，
        两边都数就是一件事算两遍（2026-10-05）。

        单独走一条 count 查询，而不是把 :meth:`pending_announcements` 整行拉回来在
        Python 里分组：列表页每刷新一次就要算一遍，而待播报队列里可能积着几十条
        完整任务行。
        """
        placeholders = ", ".join("?" for _ in REPORT_STATUSES)
        with self._lock:
            rows = self._conn.execute(
                "SELECT session_id, COUNT(*) AS n FROM tasks"
                " WHERE announced = 0 AND session_id IS NOT NULL"
                f" AND status IN ({placeholders}) GROUP BY session_id",
                tuple(str(s) for s in REPORT_STATUSES),
            ).fetchall()
        return {row["session_id"]: row["n"] for row in rows}

    def mark_reports_seen(self, session_id: str, upto_seq: int) -> list[Task]:
        """App 说「这个会话的 transcript 我已经显示到 ``upto_seq`` 了」：把文字已经
        全在屏幕上的汇报记成读过（2026-10-05）。

        记的就是 ``announced``——和「念给你听过了」同一个标志：两者对用户是一回事
        （这条结果他已经知道了），对分发器也是一回事（别再为它响铃、回拨、推 Bark）。

        「文字全在屏幕上」的判据：这个任务**至少有一条** transcript 事件，并且
        **最后一条**的 seq ≤ ``upto_seq``。终态任务不会再长新事件，所以最后一条
        显示出来了就是整段都显示出来了。一条事件都没有的任务（比如服务重启时被
        记成中断的那种，稿子不在 transcript 里）不算看过——它照旧走回拨。

        只动 :data:`REPORT_STATUSES`：「要你批准」看过不算处理。

        返回这次新记成读过的任务（已经读过的不在里面）。
        """
        placeholders = ", ".join("?" for _ in REPORT_STATUSES)
        with self._write() as conn:
            rows = conn.execute(
                "SELECT t.id FROM tasks t"
                " WHERE t.session_id = ? AND t.announced = 0"
                f" AND t.status IN ({placeholders})"
                " AND EXISTS (SELECT 1 FROM transcript_events e WHERE e.task_id = t.id)"
                " AND NOT EXISTS (SELECT 1 FROM transcript_events e"
                "                 WHERE e.task_id = t.id AND e.seq > ?)",
                (session_id, *(str(s) for s in REPORT_STATUSES), int(upto_seq)),
            ).fetchall()
            ids = [row["id"] for row in rows]
            if not ids:
                return []
            marks = ", ".join("?" for _ in ids)
            conn.execute(f"UPDATE tasks SET announced = 1 WHERE id IN ({marks})", ids)
            updated = conn.execute(
                f"SELECT * FROM tasks WHERE id IN ({marks}) ORDER BY created_at", ids
            ).fetchall()
        return [_row_to_task(r) for r in updated]

    def pending_announcements(self) -> list[Task]:
        """已到可播报状态但还没回拨过的任务。

        **归档会话里的不算**（2026-10-05）：用户把会话收起来了，它的汇报不该再
        响铃、回拨、推 Bark——接起来绑进一个列表里看不见的会话更莫名其妙。
        ``announced`` 不动：恢复归档之后蓝点和回拨都回来。
        """
        placeholders = ", ".join("?" for _ in ANNOUNCEABLE_STATUSES)
        with self._lock:
            rows = self._conn.execute(
                "SELECT t.* FROM tasks t LEFT JOIN sessions s ON s.id = t.session_id"
                f" WHERE t.announced = 0 AND t.status IN ({placeholders})"
                " AND s.archived_at IS NULL"
                " ORDER BY t.created_at",
                tuple(str(s) for s in ANNOUNCEABLE_STATUSES),
            ).fetchall()
        return [_row_to_task(r) for r in rows]


_MUTABLE_SESSION_FIELDS = frozenset(
    {
        "title",
        "workdir",
        "claude_session_id",
        "status",
        "last_active_at",
        "archived_at",
        "pinned_at",
        "title_source",
        # 会话里换模型 / 强度（2026-11-14）。provider 不在这里：钉死的。
        "model",
        "effort",
    }
)

_MUTABLE_FIELDS = frozenset(
    {
        "result_text",
        "announcement",
        "error",
        "claude_session_id",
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
