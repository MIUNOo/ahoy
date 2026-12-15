# SPDX-License-Identifier: AGPL-3.0-only
"""后台任务执行器。

从队列里领任务、用 Agent SDK 跑、把结果落成终态，并生成可朗读的播报稿。

M2 之前这一层背着一堆补丁：``escalation_for`` 从中文描述里猜该放开哪些工具、
``AUTO_ESCALATION`` 在 auto 模式下"一次给足"、``MAX_APPROVAL_ROUNDS`` /
``MAX_DECISION_ROUNDS`` 两套死循环预算防着"批准了还是执行不了"。**它们全是
为了绕过猜测链路而生的**，链路一换就整批退役了：现在批准就是让阻塞中的
``can_use_tool`` 回调返回 allow，同一个进程从阻塞点往下走，没有"下一轮该给
哪些工具"这个问题，也就没有"批了还是执行不了"这个死循环。

M3 又改了一处：**按会话并发**。原来是全局一把锁，一个任务卡在等授权，别的
会话都得排队——而"卡在等授权"恰恰是常态（那正是 M2 的卖点）。现在是
「每会话至多一轮在跑，会话之间并发（上限 3），同一 workdir 的会话串行」。
最后那条是必须的：两个会话改同一个项目目录会互相踩，而它们各自的 claude
进程谁也不知道对方在。

现在一个任务只跑**一次** :func:`~task_server.runner.run_task`，中途可以停下来
问用户任意多次：

- **需要授权** —— 灰区工具落到回调，任务转 ``needs_confirm``，回拨请求放行。
  用户按 1 → Future 解析成 allow → 原进程继续。
- **岔路口** —— ``AskUserQuestion`` 走同一个回调，转 ``needs_choice``。
- **计划** —— plan 模式下的 ``ExitPlanMode`` 走同一个回调，转 ``needs_plan``。

三条出路仍然是 done / failed / cancelled，播报逻辑不变。
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

import structlog

from .allowlist import AllowList
from .diffs import SensitiveRules
from .events import (
    EVENT_PERMISSION_REQUEST,
    EVENT_SESSION,
    EVENT_TASK,
    EVENT_TRANSCRIPT,
    EventBus,
)
from .images import delete_image, is_safe_id, new_image_id, write_image
from . import codex_runner, osproc
from .providers import (
    CLAUDE,
    KIND_CODEX,
    MemoryKeys,
    Provider,
    ProviderError,
    ProviderRegistry,
    describe_failure,
    explain_failure,
    localize_provider_error,
)
from .policy import (
    ExecutionPolicy,
    PolicyViolation,
    resolve_workdir,
)
from .runner import (
    KIND_CHOICE,
    KIND_CONFIRM,
    KIND_PLAN,
    ClaudeNotFound,
    Decision,
    RunResult,
    ToolRequest,
    claude_missing,
    run_task,
)
from .models import ModelCatalog, session_model_view
from .runtime_state import AutoMode, PlanMode
from .store import (
    SOURCE_AI,
    SOURCE_USER,
    InvalidTransition,
    Session,
    SessionNotFound,
    SessionStatus,
    Task,
    TaskStatus,
    TaskStore,
    WAITING_STATUSES,
    session_view,
    workdir_key,
)
from .i18n import is_en, localize_detail, t
from .logredact import said
from .summarize import build_announcement, to_speech
from .titles import TitleSources

log = structlog.get_logger(__name__)

# 队列空时的轮询间隔。任务由电话触发，频率很低，不值得为它引入消息队列。
POLL_INTERVAL_SECONDS = 1.0

# 同时最多几个会话在跑。上限的理由是资源（每个会话一个 claude 进程），不是
# 语义——语义上会话之间本来就互不相干。3 是方案文档定的数。
MAX_CONCURRENT_SESSIONS = 3

# 会话标题（2026-11-09，见 titles.py）。CLI 写 aiTitle 是异步的，一轮收场时可能还没
# 落盘：这一轮读不到新的，就隔这么几秒再读一次（只读文件，几毫秒）。还没有就等下一轮。
TITLE_RECHECK_SECONDS = 5.0
# 启动补标题时，第三方会话最多替几个打模型起标题（读 CLI 文件不限）。
TITLE_BACKFILL_GENERATE = 5

# 一条权限请求最多挂多久。挂着的时候进程活着、模型停在那次工具调用上，
# 什么都不消耗——所以可以等很久。30 分钟之后判定"人不在"，deny 并掐掉这一轮，
# 免得一个没人管的任务永远占着执行器。
PERMISSION_TIMEOUT_SECONDS = 30 * 60

# auto 模式撞上岔路口时给模型的话。
#
# **不由我们代选。** 我们手上没有任何语义依据去判断哪个选项更对，代选等于
# 静默替用户做一个可能不可逆的决定。改为把"现在没人可问"这个事实告诉模型，
# 让它自己拍板——它至少读过上下文——并要求它在结尾说明选了哪个，
# 用户在完工回拨里能听见。技术上这是一次 deny：拒绝 AskUserQuestion 这次调用，
# 附上理由，模型读到之后继续干活。
AUTO_CHOICE_MESSAGE = (
    "自动模式开着，用户不在电脑前，没有人能回答这个问题。"
    "你自己判断走哪一条，把任务做完，不要再问。"
    "最后用一句话说明你替用户选了哪一个、为什么——这句会被念给他听。"
)

# 用户拒绝 = 终止这一轮（2026-09-29，用户定的规则：**拒绝即终止，换方法由用户
# 开口**）。以前 confirm 的拒绝只拒这一步、让模型「换个办法」，模型读到拒绝就
# 自己绕路接着干——用户说「不」的意思是「这件事停下，等我说」，不是「你另想办法」。
#
# 这几句是写进会话历史给模型看的：下一条指令 resume 回来，它得知道上一轮是
# 怎么停的、不能自作主张补做。
DENY_CONFIRM_MESSAGE = (
    "用户拒绝了这一步，并终止了本次任务。不要尝试其他方法，也不要继续这件事；"
    "停在这里，等待用户的新指令。"
)
DENY_PLAN_MESSAGE = (
    "用户否决了这份计划，并终止了本次任务。不要执行，也不要换一份计划再试；"
    "停在这里，等待用户的新指令。"
)
DENY_TIMEOUT_MESSAGE = (
    "用户半小时没有回应这个请求，本次任务已终止。不要尝试其他方法；"
    "停在这里，等待用户的新指令。"
)
# 拒绝之后念给用户的那句（电话 / SIP 路径原样念；App 路径网关念同一句固定确认）。
DENY_ANNOUNCEMENT = "好，不做了，等你的新指令。"
# 超时收场的记录稿。**不回拨**（人不在，响铃也没人接），会话页里看得到。
TIMEOUT_ANNOUNCEMENT = "等你批准等了半小时没人应，那件事停下了，等你的新指令。"
# 用户按住说话打断（2026-09-28）。任务正停在等人批准时，这句作为那次工具调用
# 的拒绝理由给模型看；在跑的时候走 ``client.interrupt()``，模型看到的是 CLI
# 自己记的那条「被用户打断」。
CANCEL_MESSAGE = "用户按住说话打断了你，要说一条新指令。立刻停下，这件事先不做了。"
# 打断之后的下一条指令前面垫的那句话（只给模型看，不进 transcript）。resume
# 回来模型看得到上一轮停在半路，但不一定明白「为什么停、还要不要接着做」。
INTERRUPTED_PREFACE = (
    "（上一条指令还没做完，就被我按住说话打断了——那件事先停在那儿，"
    "除非我下面又提到它。下面是我的新指令。）"
)
CANCEL_ANNOUNCEMENT = "好的，停下了。"
# 上一轮是被拒绝 / 超时终止的：下一条指令前面垫的话（只给模型看）。拒绝那句
# 已经写进了历史，这里再说一遍是保险——resume 之后模型最容易做的事就是「顺手
# 把上次没做完的补上」。
DENIED_PREFACE = (
    "（上一条指令做到一半，要执行的一步被我拒绝了，那件事就此终止——除非我下面"
    "又提到它，不要补做，也不要换个办法接着做。下面是我的新指令。）"
)
TIMEOUT_PREFACE = (
    "（上一条指令停在等我批准那一步，我没来得及回应，那件事已经终止——除非我下面"
    "又提到它，不要补做。下面是我的新指令。）"
)

# 「用户叫停」的三种来由。收场共用一套（_settle_user_stop），区别只在话术：
# - interrupt：按住说话打断（cancel()，client.interrupt()）；
# - deny：拒绝 / 否决计划（deny()）；
# - timeout：等批准超时，判定人不在。
STOP_INTERRUPT = "interrupt"
STOP_DENY = "deny"
STOP_TIMEOUT = "timeout"
_STOP_PREFACE = {
    STOP_INTERRUPT: INTERRUPTED_PREFACE,
    STOP_DENY: DENIED_PREFACE,
    STOP_TIMEOUT: TIMEOUT_PREFACE,
}
_STOP_MODEL_MESSAGE = {
    STOP_INTERRUPT: CANCEL_MESSAGE,
    STOP_DENY: DENY_CONFIRM_MESSAGE,
    STOP_TIMEOUT: DENY_TIMEOUT_MESSAGE,
}

# 会话钉在看不了图的接口上、这句话却带着图（2026-11-05）：图不发，这句话垫在前面
# 告诉模型，它回话时会跟用户说清楚。正常情况下上传那一步就拦住了，这里是兜底。
NO_VISION_PREFACE = (
    "（系统提示：用户随这句话发了 {count} 张图片，但这个会话用的 {name} 看不了图片，"
    "图片没有发给你。请在回答里先告诉用户「{name} 看不了图片，要看图请新开一个用 Claude 的会话」。）"
)

# 上面这些固定句的英文（2026-11-28，英文支持）。常量本身照旧是中文（老测试、老调用方
# 认的就是它们），用到的那一刻按任务的语言换：``_local(DENY_ANNOUNCEMENT, task.lang)``。
_EN_KEYS: dict[str, str] = {
    AUTO_CHOICE_MESSAGE: "auto_choice",
    DENY_CONFIRM_MESSAGE: "deny_confirm_model",
    DENY_PLAN_MESSAGE: "deny_plan_model",
    DENY_TIMEOUT_MESSAGE: "deny_timeout_model",
    DENY_ANNOUNCEMENT: "deny_announcement",
    TIMEOUT_ANNOUNCEMENT: "timeout_announcement",
    CANCEL_MESSAGE: "cancel_model",
    INTERRUPTED_PREFACE: "interrupted_preface",
    CANCEL_ANNOUNCEMENT: "cancel_announcement",
    DENIED_PREFACE: "denied_preface",
    TIMEOUT_PREFACE: "timeout_preface",
}


def _local(text: str, lang: str) -> str:
    """中文固定句 → 这个任务该说的那一句。中文任务原样返回（逐字和以前一样）。"""
    if is_en(lang) and text in _EN_KEYS:
        return t(_EN_KEYS[text], lang)
    return text


Announcer = Callable[[Task], Awaitable[None]]

# 能经 approve()/deny() 处理的等待态：confirm 是放行一个灰区工具，
# plan 是批准执行已经出好的计划——两者都是"批/否一整个决定"。
# 不包含 NEEDS_CHOICE：选项要靠 choose(index) 指明选的是哪一个。
_APPROVABLE_STATUSES = frozenset({TaskStatus.NEEDS_CONFIRM, TaskStatus.NEEDS_PLAN})

# 停顿 kind → 任务状态。用字典而不是 if/elif 链，漏映射一种就是 KeyError，
# 不会悄悄退化成某个默认值。
_KIND_STATUS: dict[str, TaskStatus] = {
    KIND_CONFIRM: TaskStatus.NEEDS_CONFIRM,
    KIND_CHOICE: TaskStatus.NEEDS_CHOICE,
    KIND_PLAN: TaskStatus.NEEDS_PLAN,
}


@dataclass(slots=True)
class _Pending:
    """一条正挂着等人的权限请求。

    ``future`` 就是「按钮」的另一端：HTTP 那边 approve/deny/choose 往它里塞一个
    :class:`~task_server.runner.Decision`，阻塞在 ``can_use_tool`` 里的那次工具
    调用立刻醒过来继续跑。**活在进程内存里**，所以进程一死这次调用就丢了——
    会话本身可以 resume，不丢历史，只丢这一次调用（见方案文档「权限」一节）。

    ``request_id`` 是 M3 加的：App 的按钮直接按它答（``POST /permissions/{id}``），
    不用先知道是哪个任务。电话路径仍然按 task_id 答，两条路打到同一个 Future，
    谁先答算谁的——``_resolve`` 里那个"已经解析过就抛"就是这条规则。
    """

    request_id: str
    task_id: str
    session_id: str | None
    request: ToolRequest
    future: asyncio.Future


class TaskExecutor:
    """按会话并发地执行任务队列。

    三条并发规则，都在这一层：

    1. **每会话至多一轮**——领活时跳过已经在跑的会话（``claim_next_queued``
       的 ``exclude_sessions``）。
    2. **会话之间并发，上限 3**——``MAX_CONCURRENT_SESSIONS``。
    3. **同一 workdir 的会话串行**——按目录加锁。两个会话改同一个项目会互相
       踩，而各自的 claude 进程谁也不知道对方在。

    一个会话卡在等权限**不阻塞别的会话**：等待期间它占着自己的会话槽和
    workdir 锁，但不占别人的。这是 M3 存在的直接理由。
    """

    def __init__(
        self,
        store: TaskStore,
        *,
        allowed_dirs: list[Path] | AllowList,
        claude_bin: str = "claude",
        codex_bin: str = "codex",
        task_model: str = "opus",
        timeout_seconds: float = 900,
        announcer: Announcer | None = None,
        auto_mode: AutoMode | None = None,
        plan_mode: PlanMode | None = None,
        permission_timeout: float = PERMISSION_TIMEOUT_SECONDS,
        bus: EventBus | None = None,
        max_sessions: int = MAX_CONCURRENT_SESSIONS,
        sensitive: SensitiveRules | None = None,
        providers: ProviderRegistry | None = None,
        titles: TitleSources | None = None,
    ) -> None:
        # 多接口（2026-11-05）：会话钉在哪家、Key 从哪读。不给就是「只有 Claude」
        # （没有状态文件、钥匙串换成空字典）——测试和老的调用方都走这条。
        self._providers = providers or ProviderRegistry(None, MemoryKeys())
        # 这一轮跑在哪家第三方接口上（Claude 的不记）。收场时据此把报错改成
        # 「DeepSeek 出错了：Key 不对」这种人话。
        self._task_providers: dict[str, Provider] = {}
        # Claude 会话这一轮用的是会话里选的模型（2026-11-14）：它不认时报「Claude 出错了：
        # 它不认模型名 X」。task_id → 模型名。
        self._task_claude_models: dict[str, str] = {}
        # 哪些文件的改动只报行数、不给看内容（见 diffs.SensitiveRules）。
        self._sensitive = sensitive or SensitiveRules()
        self._auto = auto_mode or AutoMode()
        self._plan = plan_mode or PlanMode()
        self._store = store
        # 目录白名单是**活的**（2026-11-28，选项目）：传 AllowList 就每轮现读（Mac 上改了名单立刻
        # 生效）；传一个 list（老调用方、测试）就包成固定名单。
        self._allow = (
            allowed_dirs if isinstance(allowed_dirs, AllowList) else AllowList.static(allowed_dirs)
        )
        # Windows：``.env`` 里写了空的 ``CLAUDE_BIN=`` 也照默认名自己找——空着交下去，就成了 SDK 自己去找
        # 命令行，找不到时报的是它那一大段英文。macOS 上照旧。
        self._claude_bin = claude_bin or ("claude" if osproc.WINDOWS else claude_bin)
        # Codex（2026-11-14）：会话钉在 kind=codex 的接口上时，这一轮走 codex_runner。
        self._codex_bin = codex_bin
        self._task_model = task_model
        # 选模型和强度（2026-11-14）：每家有哪些模型（在线 + 缓存 + 内置）。
        self._models = ModelCatalog(self._providers, task_model=task_model)
        self._timeout = timeout_seconds
        self._permission_timeout = permission_timeout
        self._announce = announcer
        self._bus = bus or EventBus()
        self._max_sessions = max_sessions
        # 在跑的会话：session_id → 那一轮的任务。**集合语义**，M2 的单个
        # _current 字段没了——"当前任务"这个说法在按会话并发之后就不成立。
        self._active: dict[str, Task] = {}
        self._pending: dict[str, _Pending] = {}
        self._by_request: dict[str, _Pending] = {}
        # 同一 workdir 串行。键是规整过的目录字符串，见 _workdir_lock。
        self._workdir_locks: dict[str, asyncio.Lock] = {}
        self._runners: set[asyncio.Task] = set()
        # 用户打断（2026-09-28）。task_id → 交给 run_task 的那个 Event；置位就是
        # 「停下」。只在这一轮跑着的时候有。
        self._cancel_events: dict[str, asyncio.Event] = {}
        # 被用户叫停了、还没收场的任务 → 来由（STOP_*）。收场时据此落 cancelled
        # 而不是 failed、不回拨。按住打断和拒绝共用这一张表。
        self._stopping: dict[str, str] = {}
        # 上一轮是被叫停的会话 → 下一条指令前面垫的那句话（_STOP_PREFACE）。
        self._stopped_sessions: dict[str, str] = {}
        # 概括会话标题（2026-11-08，见 titles.py）。不给 = 不起（测试、老的调用方）：
        # 标题就停在首条指令截的那一截，和以前一样。
        self._titles = titles
        # 正在问标题的会话（同一个会话不并发问两次）和那几个后台任务（留引用防被回收）。
        self._titling: set[str] = set()
        self._title_jobs: set[asyncio.Task] = set()
        # 第三方会话（本进程里）已经打过模型起标题的：只起一次，别每一轮都多打一个请求。
        # Claude 会话不自己起，只跟 CLI 的标题走，每轮都读（2026-11-09）。
        self._title_generated: set[str] = set()

    @property
    def bus(self) -> EventBus:
        return self._bus

    @property
    def providers(self) -> ProviderRegistry:
        return self._providers

    @property
    def models(self) -> ModelCatalog:
        return self._models

    @property
    def active_tasks(self) -> list[Task]:
        """此刻在跑（或在等人）的任务，每个会话至多一个。"""
        return list(self._active.values())

    @property
    def active_sessions(self) -> list[str]:
        return list(self._active)

    @property
    def auto_mode(self) -> AutoMode:
        return self._auto

    @property
    def plan_mode(self) -> PlanMode:
        return self._plan

    async def run_forever(self) -> None:
        """调度循环：能领就领，领到就**后台**跑，不等它跑完。

        M2 时这里是 ``await run_once()``——一轮跑完（包括停下来等人的那半小时）
        才看下一个。现在只负责把活分出去，并发由 ``_claim``（每会话至多一轮、
        总数不超上限）和 workdir 锁把关。
        """
        log.info("任务执行器已启动", claude=self._claude_bin, 并发上限=self._max_sessions)
        self.backfill_titles()
        while True:
            try:
                started = False
                while len(self._active) < self._max_sessions:
                    task = self._claim()
                    if task is None:
                        break
                    self._spawn(task)
                    started = True
                if not started:
                    await asyncio.sleep(POLL_INTERVAL_SECONDS)
                else:
                    # 让刚 create_task 出来的那几个先跑起来再回来看队列
                    await asyncio.sleep(0)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("执行循环异常，稍后重试")
                await asyncio.sleep(POLL_INTERVAL_SECONDS)

    async def run_once(self) -> bool:
        """领一个任务，跑完再返回。队列为空返回 False。

        和 ``run_forever`` 的区别只在"等不等"：这里是同步等它跑完，方便调用方
        （和测试）线性地驱动一轮。并发规则一样走 ``_claim``。
        """
        task = self._claim()
        if task is None:
            return False
        await self._run_guarded(task)
        return True

    def _claim(self) -> Task | None:
        """领一个队列里的活，顺手把它的会话标成占用。

        标记必须和领取同步发生：``asyncio.create_task`` 不会立刻开始跑，先返回
        再标记的话，调度循环下一圈会把同一个会话的第二个活也领出来，
        「每会话至多一轮」就破了。
        """
        task = self._store.claim_next_queued(
            exclude_sessions=set(self._active),
            exclude_workdirs={workdir_key(t.workdir) for t in self._active.values()},
        )
        if task is None:
            return None
        if task.session_id:
            self._active[task.session_id] = task
        self._publish_task(task)
        return task

    def _spawn(self, task: Task) -> None:
        runner = asyncio.create_task(
            self._run_guarded(task), name=f"task-{task.id}"
        )
        self._runners.add(runner)
        runner.add_done_callback(self._runners.discard)

    def _workdir_lock(self, workdir: str) -> asyncio.Lock:
        """同一 workdir 一把锁。

        领活时已经跳过了正在被占用的目录（``_claim`` 的 ``exclude_workdirs``），
        所以正常情况下这把锁不会真的挡住谁。留着是因为它才是那条不变式本身：
        直接调 ``_run_guarded`` 的路径（测试、将来的手动重派）绕过了领取过滤，
        而"两个会话同时改一个项目"的后果是互相踩掉对方的改动，不能只靠调度
        循环的自觉。
        """
        key = workdir_key(workdir)
        lock = self._workdir_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._workdir_locks[key] = lock
        return lock

    async def _run_guarded(self, task: Task) -> None:
        # 领取时已经占了会话槽（见 _claim）；直接调 _run_guarded 的老测试路径
        # 也补一次，保证 finally 里清得干净。
        if task.session_id:
            self._active.setdefault(task.session_id, task)
        try:
            async with self._workdir_lock(task.workdir):
                await self._execute(task)
        finally:
            if task.session_id:
                self._active.pop(task.session_id, None)
            self._stopping.pop(task.id, None)

    # ── 执行 ────────────────────────────────────────────

    async def _execute(self, task: Task) -> None:
        bound = log.bind(
            task=task.id, session=task.session_id, instruction=task.instruction[:80]
        )
        bound.info("开始执行")
        self._touch(task, SessionStatus.RUNNING)

        try:
            # 这个会话自己的「允许一次」目录也算（建会话时记在会话名下，见 allowlist.bind_session）。
            allowed_now = self._allow.dirs(task.session_id)
            workdir = resolve_workdir(task.workdir, allowed_now)
        except PolicyViolation as exc:
            bound.warning("拒绝执行：越过安全边界", error=str(exc))
            await self._fail_and_announce(
                task, t("workdir_rejected", task.lang, reason=localize_detail(str(exc), task.lang))
            )
            return

        policy = ExecutionPolicy(
            workdir=workdir,
            allowed_dirs=tuple(p.expanduser() for p in (allowed_now or [workdir])),
        )

        if task.id in self._stopping:
            # 领到活到这里的几毫秒里就被打断了：不用起模型。
            await self._settle(task, RunResult(ok=False, interrupted=True))
            return

        cancel = asyncio.Event()
        self._cancel_events[task.id] = cancel
        preface = None
        if task.session_id:
            preface = self._stopped_sessions.pop(task.session_id, None)
        if preface is not None:
            # 上一轮停在那儿的那句话，按**这一轮**的语言说（2026-11-28）。
            preface = _local(preface, task.lang)
        # 跟着这句话发出去的图片（2026-11-01）。只在有图时才传这个参数：没图的任务
        # 和以前一模一样地调 run_task。
        extra: dict = {}
        # 多接口（2026-11-05）：会话钉在第三方接口上时，这一轮的 env / 模型换成那家的。
        # Claude（含老会话）什么都不加——和以前一模一样地调 run_task。
        provider_id, chosen_model, effort = self._session_choice(task)
        model = chosen_model or self._task_model
        provider: Provider | None = None
        launch = None
        if effort:
            # 选模型和强度（2026-11-14）：只在选了时才带，没选和以前一模一样。
            extra["effort"] = effort
        if provider_id == CLAUDE and chosen_model:
            self._task_claude_models[task.id] = chosen_model
        if provider_id != CLAUDE:
            try:
                launch = await asyncio.to_thread(self._providers.launch, provider_id, chosen_model)
            except ProviderError as exc:
                bound.warning("AI 接口用不了", provider=provider_id, error=str(exc))
                self._stopping.pop(task.id, None)
                self._cancel_events.pop(task.id, None)
                await self._fail_and_announce(task, localize_provider_error(str(exc), task.lang))
                return
            assert launch is not None
            provider = launch.provider
            model = launch.model
            if provider.kind != KIND_CODEX:
                extra["env"] = launch.env
            self._task_providers[task.id] = provider
            bound.info("这一轮跑在第三方接口上", provider=provider.id, model=model, effort=effort)
        images = self._store.task_images(task.id)
        if images and provider is not None and not provider.vision:
            # 上传那一步已经拦过（api.upload_image），这里是兜底：图是在别处挂上的、
            # 或者控制台后来把「看图」关了。图不发，但跟模型说一声，它会告诉用户。
            bound.warning("这家接口看不了图，图片不发", provider=provider.id, images=len(images))
            note = (
                t("no_vision_preface", task.lang, count=len(images), name=provider.name)
                if is_en(task.lang)
                else NO_VISION_PREFACE.format(count=len(images), name=provider.name)
            )
            preface = f"{preface}\n\n{note}" if preface else note
            images = []
        if images:
            extra["images"] = images
        if is_en(task.lang):
            # 英文任务（2026-11-28）：系统提示和权限描述换英文。中文任务不带这个参数，
            # 和以前一模一样地调 runner。
            extra["lang"] = task.lang
        # agent 发图给用户（2026-11-01 下半篇）：有会话、有图片目录才挂（内存库的测试没有）。
        sink = self._agent_image_sink(task)
        if sink is not None:
            extra["agent_images"] = sink
        # Codex（2026-11-14）：另一个 agent，同一个契约。claude_bin / env 换成 codex_bin / launch。
        if provider is not None and provider.kind == KIND_CODEX:
            runner = codex_runner.run_task
            extra["codex_bin"] = self._codex_bin
            extra["launch"] = launch
        else:
            runner = run_task
            extra["claude_bin"] = self._claude_bin
        try:
            result = await runner(
                task.instruction,
                policy,
                decide=self._make_decider(task),
                cancel=cancel,
                preface=preface,
                timeout=self._timeout,
                # 会话级续跑：同一个会话的第二个活是这条 claude 对话的下一轮，
                # 上一轮读过的文件、做过的判断都还在上下文里。"刚才那个文件"
                # 这种指代能对上，靠的就是这一行。（Codex 会话里存的是 thread id。）
                resume_session=self._resume_id(task),
                plan_mode=self._plan.enabled,
                task_model=model,
                on_event=lambda kind, payload: self._record(task, kind, payload),
                save_diff=lambda diff_id, summary, rows: self._store.save_diff(
                    task.id, diff_id, summary, rows
                ),
                sensitive=self._sensitive,
                **extra,
            )
        except ClaudeNotFound as exc:
            bound.error("找不到 claude 可执行文件", error=str(exc))
            self._stopping.pop(task.id, None)
            self._task_providers.pop(task.id, None)
            self._task_claude_models.pop(task.id, None)
            await self._fail_and_announce(task, self._not_found_text(exc, task.lang))
            return
        finally:
            self._cancel_events.pop(task.id, None)

        await self._settle(task, result)

    @staticmethod
    def _not_found_text(exc: ClaudeNotFound, lang: str | None) -> str:
        """「找不到命令行」给人看的那句。中文就是异常里那句；英文：macOS 上的 Claude 照旧是
        ``claude_missing``，Codex 的和 Windows 上的各有各的英文（2026-12-12）。"""
        if not is_en(lang):
            return str(exc)
        translated = localize_provider_error(str(exc), lang)
        if translated != str(exc):
            return translated
        return claude_missing(lang)

    def _agent_image_sink(self, task: Task):
        """agent 发来的一张图怎么存：起 id → 落盘（原图 + 缩略图）→ ``session_images``
        记成 ``source='agent'``、挂在这个任务上。没有会话 / 没有图片目录时返回 None。"""
        root = self._store.images_dir
        session_id = task.session_id
        if root is None or not session_id or not is_safe_id(session_id):
            return None

        def sink(full: bytes, thumb: bytes, width: int, height: int):
            image_id = new_image_id()
            write_image(root, session_id, image_id, full, thumb)
            try:
                return self._store.add_agent_image(
                    session_id, task.id, image_id, width, height, len(full)
                )
            except Exception:
                delete_image(root, session_id, image_id)
                raise

        return sink

    # ── 会话标题（2026-11-08）────────────────────────────

    def backfill_titles(self) -> None:
        """启动时把老会话的标题补一遍。

        一个后台任务挨个来（不并发，别把启动压垮），最近活跃的先补。Claude 会话（有
        CLI 会话文件的）都读一遍 CLI 的标题——已经是 ``ai`` 的也读，CLI 可能改写过；
        第三方会话还挂着首条指令的，最多替 TITLE_BACKFILL_GENERATE 个打模型起一个
        （2026-11-09）。``user`` 的不动。
        """
        if self._titles is None:
            return
        pending = [
            session.id
            for session in self._store.list_sessions()
            if session.title_source != SOURCE_USER
            and not self._is_codex(session)
            and (
                (session.claude_session_id and not self._is_third_party(session))
                or (self._is_third_party(session) and session.title_source != SOURCE_AI)
            )
        ]
        if not pending:
            return
        job = asyncio.get_running_loop().create_task(self._backfill(pending))
        self._title_jobs.add(job)
        job.add_done_callback(self._title_jobs.discard)

    async def _backfill(self, session_ids: list[str]) -> None:
        generated = 0
        for session_id in session_ids:
            if session_id in self._titling:
                continue
            self._titling.add(session_id)
            try:
                _, did_generate = await self._refresh_title(
                    session_id, allow_generate=generated < TITLE_BACKFILL_GENERATE
                )
                if did_generate:
                    generated += 1
            finally:
                self._titling.discard(session_id)

    @staticmethod
    def _is_third_party(session: Session) -> bool:
        return bool(session.provider) and session.provider != CLAUDE

    def _is_codex(self, session: Session) -> bool:
        """Codex 会话（2026-11-14）：没有 Claude CLI 的会话文件可读，它的接口也不收
        ``/v1/messages``，起不了标题——标题停在首条指令截的那一截。"""
        return self._is_third_party(session) and self._providers.kind_of(session.provider) == KIND_CODEX

    def _schedule_title(self, session_id: str | None) -> None:
        """一轮收场后在后台同步标题。同一个会话正在同步就不再起一个（那个会读到最新的）。"""
        if self._titles is None or not session_id or session_id in self._titling:
            return
        self._titling.add(session_id)
        job = asyncio.get_running_loop().create_task(self._title_after_turn(session_id))
        self._title_jobs.add(job)

        def done(finished: asyncio.Task) -> None:
            self._title_jobs.discard(finished)
            self._titling.discard(session_id)

        job.add_done_callback(done)

    async def _title_after_turn(self, session_id: str) -> None:
        changed, _ = await self._refresh_title(session_id)
        if changed:
            return
        # CLI 起标题是异步的：收场那一刻多半还没写进会话文件。Claude 会话隔几秒再读
        # 一次；还没有就等下一轮收场再读（2026-11-09）。
        try:
            session = self._store.get_session(session_id)
        except SessionNotFound:
            return
        if not session.claude_session_id or self._is_third_party(session):
            return
        await asyncio.sleep(TITLE_RECHECK_SECONDS)
        await self._refresh_title(session_id, allow_generate=False)

    async def drain_titles(self) -> None:
        """等后台那几个同步标题的任务做完（测试用）。"""
        while self._title_jobs:
            await asyncio.gather(*list(self._title_jobs), return_exceptions=True)

    async def _refresh_title(
        self, session_id: str, *, allow_generate: bool = True
    ) -> tuple[bool, bool]:
        """取这个会话「概括出来的」标题，和库里的不一样就写回并推会话事件。

        先看 Claude Code 自己起的（``aiTitle`` / 终端里 ``/rename`` 的）——有就跟着它，
        哪怕之前已经是 ``ai``（CLI 改写过就跟着改）。Claude 会话就只有这一个来源，
        不自己起（2026-11-09）。第三方会话 CLI 起不了（结构化输出那几家不认），拿那家
        的小模型起一个，本进程里每个会话只起一次。用户自己起的名字（``user``）永远不动。
        返回（标题换了没有, 这次是不是打了模型去起）。
        """
        assert self._titles is not None
        changed = generated = False
        try:
            session = self._store.get_session(session_id)
            if session.title_source == SOURCE_USER or self._is_codex(session):
                return changed, generated
            title = None
            if session.claude_session_id:
                title = await asyncio.to_thread(
                    self._titles.read_cli, session.claude_session_id, session.workdir
                )
            if title is None:
                if (
                    not self._is_third_party(session)
                    or session.title_source == SOURCE_AI
                    or not allow_generate
                    or session_id in self._title_generated
                ):
                    return changed, generated
                tasks = self._store.list_session_tasks(session_id)
                if not tasks:
                    return changed, generated
                generated = True
                self._title_generated.add(session_id)
                title = await self._generate_title(session, tasks[0].instruction)
            if title is None:
                return changed, generated
            # 后台这几秒里用户可能改过名 / 别的设备上已经更新过：以库里此刻的为准。
            current = self._store.get_session(session_id)
            if current.title_source == SOURCE_USER:
                return changed, generated
            if current.title == title and current.title_source == SOURCE_AI:
                return changed, generated
            self._store.update_session(session_id, title=title, title_source=SOURCE_AI)
            changed = True
            log.info("会话标题换成概括的", session=session_id, title=said(title), 原来=said(current.title))
            self._publish_session(session_id)
        except SessionNotFound:
            pass
        except Exception:  # 标题不是要紧事：出什么错都别影响任务
            log.warning("取会话标题失败", session=session_id, exc_info=True)
        return changed, generated

    async def _generate_title(self, session: Session, instruction: str) -> str | None:
        """第三方会话：拿那家的小模型起一个（titles.generate_title）。"""
        assert self._titles is not None
        try:
            launch = await asyncio.to_thread(self._providers.launch, session.provider)
        except ProviderError:
            return None
        if launch is None:
            return None
        return await self._titles.generate(launch, instruction)

    def _session_choice(self, task: Task) -> tuple[str, str | None, str | None]:
        """这个任务的会话：钉在哪家、选了哪个模型、多大强度（后两个 None = 默认）。

        每轮开跑时现读库：会话里改了模型 / 强度，下一句就用新的（2026-11-14）。"""
        if not task.session_id:
            return CLAUDE, None, None
        try:
            session = self._store.get_session(task.session_id)
        except SessionNotFound:
            return CLAUDE, None, None
        return session.provider or CLAUDE, session.model, session.effort

    def _session_provider(self, task: Task) -> str:
        """这个任务的会话钉在哪家接口上。没会话 / 老会话 = Claude。"""
        if not task.session_id:
            return CLAUDE
        try:
            return self._store.get_session(task.session_id).provider or CLAUDE
        except SessionNotFound:
            return CLAUDE

    def _resume_id(self, task: Task) -> str | None:
        """这一轮该 resume 哪条 claude 对话。

        以**会话**上记的那个为准，不是任务上的：任务上那份是"这一轮实际跑在
        哪条对话上"的存档，会话上那份才是"这条对话现在的 ID"。
        """
        if not task.session_id:
            return task.claude_session_id
        try:
            return self._store.get_session(task.session_id).claude_session_id
        except SessionNotFound:
            return task.claude_session_id

    # ── 事件推送 ────────────────────────────────────────

    def _record(self, task: Task, kind: str, payload: dict) -> None:
        """逐条事件：落库 + 推给订阅者。

        两件事必须同一个入口做完。分开写的话，凡是新增一处 append_event 的
        地方都会漏推——而漏推在 App 上表现为"终端页卡住了"，查起来要从
        SQLite 里翻记录才能确认事件其实是有的。
        """
        event = self._store.append_event(task.id, kind, payload)
        self._bus.publish(
            EVENT_TRANSCRIPT,
            {
                "session_id": event.session_id,
                "task_id": task.id,
                "seq": event.seq,
                "ts": event.ts,
                "kind": event.kind,
                "payload": event.payload,
            },
        )

    def _publish_task(self, task: Task, *, decision: str | None = None) -> None:
        """推一条 task 事件。

        ``announced``（2026-09-29）：这一轮的播报是不是已经结算了（按住打断收场的
        那种直接销账、不念）——网关看它决定「是不是马上有汇报要念」。

        ``decision``：这条事件是因为用户做了个决定才推的（allow / allow_always /
        deny / choice / auto / cancel）。网关靠它**当场**撤回正在念的那条「要你
        批准」、接着念一句准确的确认，不用等会话状态绕一圈。
        """
        payload = {
            "id": task.id,
            "session_id": task.session_id,
            "status": str(task.status),
            "instruction": task.instruction,
            "announcement": task.announcement,
            "announced": bool(task.announced),
        }
        if decision is not None:
            payload["decision"] = decision
        self._bus.publish(EVENT_TASK, payload)

    def pending_permission_counts(self) -> dict[str, int]:
        """每个会话此刻挂着几条权限请求。

        住在这里而不是 store 里：挂着的请求是**进程内存**里的一批 Future，
        数据库根本不知道它们（任务行上只有一个 needs_confirm 状态，而同一
        会话可能同时挂着好几条）。
        """
        counts: dict[str, int] = {}
        for pending in self._by_request.values():
            if pending.session_id:
                counts[pending.session_id] = counts.get(pending.session_id, 0) + 1
        return counts

    @property
    def allowlist(self) -> AllowList:
        return self._allow

    def session_payloads(self, sessions: Iterable[Session]) -> list[dict]:
        """一批会话的线上表示，带上列表页红点要的两个计数。

        批量算而不是逐个调 :meth:`session_payload`：两个计数各要一次全量
        统计（一次 SQL group by、一次内存扫描），列表页每刷新一次就重复
        N 遍没有道理。
        """
        permissions = self.pending_permission_counts()
        unread = self._store.unread_report_counts()
        return [
            session_view(
                s,
                pending_permissions=permissions.get(s.id, 0),
                unread_reports=unread.get(s.id, 0),
                provider_name=self._providers.name_of(s.provider),
                model_view=self.session_model_view(s),
            )
            for s in sessions
        ]

    def session_model_view(self, session: Session) -> dict:
        """会话页顶上那颗胶囊（2026-11-14）。不起进程、不碰钥匙串。"""
        return session_model_view(
            session.provider,
            session.model,
            session.effort,
            default_model=self._models.default_model(session.provider),
        )

    def session_payload(self, session: Session) -> dict:
        """单个会话的线上表示。SSE 推送和 HTTP 单条响应共用。"""
        return self.session_payloads([session])[0]

    def _publish_session(self, session_id: str | None) -> None:
        if not session_id:
            return
        try:
            session = self._store.get_session(session_id)
        except SessionNotFound:
            return
        self._bus.publish(EVENT_SESSION, self.session_payload(session))

    def mark_reports_seen(self, session_id: str, upto_seq: int) -> list[Task]:
        """App 把这个会话的 transcript 显示到了 ``upto_seq``：文字已经在屏幕上的
        汇报记成读过（2026-10-05，见 :meth:`TaskStore.mark_reports_seen`）。

        记上了就各推一条 task 事件（``announced: true``）、再推一条会话事件——
        后者带着新的 ``unread_reports``，所有连着的设备上的红点一起灭。
        """
        marked = self._store.mark_reports_seen(session_id, upto_seq)
        for task in marked:
            self._publish_task(task)
        if marked:
            log.info(
                "汇报已在 App 上看过，记成已读",
                session=session_id,
                显示到=upto_seq,
                tasks=[t.id for t in marked],
            )
            self._publish_session(session_id)
        return marked

    def _touch(self, task: Task, status: SessionStatus) -> None:
        """会话状态跟着任务走，并广播出去。列表页上那个圆点就是它。"""
        if not task.session_id:
            return
        with contextlib.suppress(SessionNotFound):
            self._store.touch_session(task.session_id, status=status)
        self._publish_session(task.session_id)

    def _make_decider(self, task: Task):
        """造一个绑定到这个任务的权限决策函数，交给 runner 当回调。"""

        async def decide(request: ToolRequest) -> Decision:
            reason = self._stopping.get(task.id)
            if reason is not None:
                # 已经叫停了（拒绝 / 打断 / 超时），模型还在往下调工具——SDK 没来得及
                # 停住、或者模型没当回事。不再问人，直接拒绝并掐掉。
                log.warning(
                    "任务已叫停，模型还想调工具，直接挡掉",
                    task=task.id,
                    reason=reason,
                    tool=request.tool_name,
                )
                return Decision(
                    allow=False, message=_local(_STOP_MODEL_MESSAGE[reason], task.lang), interrupt=True
                )
            if self._auto.enabled:
                return self._auto_decide(request, task.lang)
            return await self._ask_user(task, request)

        return decide

    def _auto_decide(self, request: ToolRequest, lang: str = "zh") -> Decision:
        """auto 模式：灰区直接放行，岔路口让模型自己拍板。

        红线根本到不了这里——它在 ``disallowed_tools`` 和 PreToolUse hook 那两层
        就被挡掉了，auto 也批不掉。目录白名单同理。
        """
        if request.kind == KIND_CHOICE:
            log.info("自动模式：岔路口交给模型自决", question=said(request.question, 80))
            return Decision(allow=False, message=_local(AUTO_CHOICE_MESSAGE, lang))
        log.info("自动模式：直接放行", tool=request.tool_name, action=said(request.description, 80))
        return Decision(allow=True)

    async def _ask_user(self, task: Task, request: ToolRequest) -> Decision:
        """把任务停成「等用户拍板」，然后 await 一个 Future。

        整个等待期间模型还停在那次工具调用上，进程活着。用户按下按钮
        （或者 auto 被打开）之后 Future 解析，回调返回，**同一个进程从阻塞点
        继续**——这是整个 M2 存在的理由。
        """
        status = _KIND_STATUS[request.kind]
        fields = self._pause_fields(task, request)
        paused = self._store.transition(task.id, status, **fields)
        log.info(
            "任务待决策",
            task=task.id,
            session=task.session_id,
            kind=request.kind,
            tool=request.tool_name,
            action=request.description[:100],
        )
        self._touch(task, SessionStatus.WAITING)
        self._publish_task(paused)
        await self._announce_task(paused)

        loop = asyncio.get_running_loop()
        pending = _Pending(
            request_id=uuid.uuid4().hex[:12],
            task_id=task.id,
            session_id=task.session_id,
            request=request,
            future=loop.create_future(),
        )
        self._pending[task.id] = pending
        self._by_request[pending.request_id] = pending
        # 这一条要全量推给所有连接：会话列表页的红点要靠它，而看列表的人
        # 未必正开着这个会话。
        self._bus.publish(EVENT_PERMISSION_REQUEST, self._request_view(pending))
        try:
            decision = await asyncio.wait_for(
                pending.future, timeout=self._permission_timeout
            )
        except asyncio.TimeoutError:
            log.warning("等授权超时，判定人不在", task=task.id, kind=request.kind)
            decision = Decision(
                allow=False, message=_local(DENY_TIMEOUT_MESSAGE, task.lang), interrupt=True
            )
            self._forget(pending)
            # 和用户拒绝同一个收场：当场落终态、不回拨、会话回空闲。
            self._stop_now(task.id, STOP_TIMEOUT)
            return decision
        except asyncio.CancelledError:
            raise
        finally:
            self._forget(pending)

        if self._store.get(task.id).is_terminal:
            # 拒绝（deny）已经当场把任务落了终态、会话放回了空闲，别再翻回 running。
            return decision
        # 批准 / 选好了 / 被打断：这一轮回到 running，模型接下来要么继续干活，
        # 要么读着打断的理由收尾，都不是"在等人"了。
        self._resume_running(task.id)
        self._touch(task, SessionStatus.RUNNING)
        return decision

    @staticmethod
    def _request_view(pending: _Pending) -> dict:
        request = pending.request
        return {
            "request_id": pending.request_id,
            "task_id": pending.task_id,
            "session_id": pending.session_id,
            "kind": request.kind,
            "tool": request.tool_name,
            "tool_use_id": request.tool_use_id,
            "description": request.description,
            "input": request.input,
            "question": request.question,
            "options": list(request.options),
            "dropped": request.dropped,
            "plan_text": request.plan_text,
        }

    @property
    def pending_requests(self) -> list[dict]:
        """此刻挂着的权限请求，App 一连上来就要看到它们。"""
        return [self._request_view(p) for p in self._by_request.values()]

    def _forget(self, pending: _Pending) -> None:
        self._pending.pop(pending.task_id, None)
        self._by_request.pop(pending.request_id, None)

    def _pause_fields(self, task: Task, request: ToolRequest) -> dict:
        """按停顿类型算出要写进任务的字段和那句播报稿。"""
        if request.kind == KIND_CONFIRM:
            return {
                "pending_action": request.description,
                "announcement": build_announcement(
                    instruction=task.instruction,
                    ok=False,
                    pending_action=request.description,
                    lang=task.lang,
                ),
            }
        if request.kind == KIND_PLAN:
            plan_text = request.plan_text or ""
            return {
                "plan_text": plan_text,
                # 计划全文可能几百行，播报稿只念压缩版；按 7 听全文走
                # /tasks/{id} 的 plan_speech。
                "announcement": to_speech(plan_text, lang=task.lang) or t("plan_ready", task.lang),
            }
        # choice
        prompt = request.question
        if request.dropped:
            # 静默丢弃选项会让用户以为系统没听懂他的问题，必须念出来。
            prompt = t("choice_dropped", task.lang, prompt=prompt, count=request.dropped)
        return {
            "choice_options": list(request.options),
            "announcement": prompt,
        }

    def _resume_running(self, task_id: str) -> Task:
        """把一个在等人的任务放回 running。已经是 running 就原样返回。"""
        current = self._store.get(task_id)
        if current.status in WAITING_STATUSES:
            return self._store.transition(task_id, TaskStatus.RUNNING)
        return current

    # ── 收场 ────────────────────────────────────────────

    async def _settle(self, task: Task, result: RunResult) -> None:
        """把执行结果落成终态，并生成播报稿。

        比 M2 之前简单得多：三种停顿都已经在执行途中处理完了（它们不再是
        "这一轮的结局"，而是这一轮中间的几次暂停），所以这里只剩成功、
        失败、被用户掐掉三种。
        """
        if result.session_id:
            # 任务上存一份（这一轮跑在哪条 claude 对话上），会话上也存一份
            # （这条对话现在的 ID，下一轮 resume 用它）。首轮跑完才拿得到，
            # 所以只能在这里写——这正是"每轮 resume"链条的起点。
            self._store.update_fields(task.id, claude_session_id=result.session_id)
            if task.session_id:
                with contextlib.suppress(SessionNotFound):
                    self._store.update_session(
                        task.session_id, claude_session_id=result.session_id
                    )
        # 这一轮跑完，CLI 多半已经把概括的标题写进它的会话文件了：后台去取，
        # 不挡汇报（2026-11-08）。
        self._schedule_title(task.session_id)

        # 停在等待态说明是被 deny(interrupt) 或超时掐掉的：先归位再落终态，
        # 状态机不允许从 needs_* 直接跳 done/failed。
        self._resume_running(task.id)

        provider = self._task_providers.pop(task.id, None)
        claude_model = self._task_claude_models.pop(task.id, None)
        reason = self._stopping.pop(task.id, None)
        if reason is not None:
            updated = self._settle_user_stop(task, result, reason)
            # 先 task 后会话，理由同下。
            self._publish_task(updated)
            self._touch(task, SessionStatus.IDLE)
            # **不回拨**：打断时用户正拿着话筒说新指令；拒绝时他刚说了「不」、
            # 确认句当场已经念了。transcript 里看得到。
            return

        if result.interrupted and not result.timed_out:
            updated = self._store.transition(
                task.id,
                TaskStatus.CANCELLED,
                announcement=t("interrupted_announcement", task.lang),
                result_text=result.result_text,
                changed_files=result.changed_files,
            )
            log.info("任务被用户中止", task=task.id)
        elif not result.ok:
            error = result.error or t("unknown_error", task.lang)
            if provider is not None and not result.timed_out:
                # 第三方接口出的错（Key 不对、余额不足、模型名不认）：说清楚是哪家、为什么。
                error = describe_failure(provider, error, task.lang)
            elif claude_model and not result.timed_out and explain_failure(error) == "它不认这个模型名":
                # Claude 会话里选的模型它不认（2026-11-14）：别只甩一句英文。
                error = t("claude_bad_model", task.lang, model=claude_model)
            updated = self._finish_failed(task, error, result)
        else:
            announcement = build_announcement(
                instruction=task.instruction,
                ok=True,
                result_text=result.result_text,
                changed_files=result.changed_files,
                lang=task.lang,
            )
            updated = self._store.transition(
                task.id,
                TaskStatus.DONE,
                result_text=result.result_text,
                announcement=announcement,
                changed_files=result.changed_files,
            )
            log.info(
                "任务完成",
                task=task.id,
                changed=len(result.changed_files),
                cost=result.cost_usd,
                ms=result.duration_ms,
            )

        # 一轮结束，会话回到空闲。注意是 idle 而不是"跟着任务的终态走"——
        # 会话比任务活得久，这一轮失败了下一轮照样能接着聊。
        #
        # **先推 task、再推会话 idle**（2026-09-29）：网关看到 task 事件就知道
        # 「有一条汇报马上要念」，通话里先把门关着；反过来的话它先看到会话空闲、
        # 状态栏闪一下「在听你说」，汇报才跟上来。
        self._publish_task(updated)
        self._touch(task, SessionStatus.IDLE)
        await self._announce_task(updated)

    def _settle_user_stop(self, task: Task, result: RunResult, reason: str) -> Task:
        """用户叫停的那一轮怎么收——按住打断、拒绝、等批准超时共用。

        - 拒绝 / 超时：``_stop_now`` 当场就落了 cancelled，这里只补上这一轮的
          产出（改了哪些文件、最后说了什么），不再动状态。
        - 按住打断：模型恰好在打断前一刻做完了（没被 interrupt 到）就照实记
          done；否则 cancelled。

        都**直接销账**（announced），不进回拨队列。会话记下「上一轮是怎么停的」，
        下一条指令前面垫一句话给模型。
        """
        self._note_stopped_session(task.session_id, reason)
        current = self._store.get(task.id)
        if current.is_terminal:
            return self._store.update_fields(
                task.id,
                result_text=result.result_text,
                changed_files=result.changed_files,
            )
        if result.ok and not result.interrupted:
            updated = self._store.transition(
                task.id,
                TaskStatus.DONE,
                result_text=result.result_text,
                announcement=_local(CANCEL_ANNOUNCEMENT, task.lang),
                changed_files=result.changed_files,
            )
            log.info("用户打断时任务刚好做完，照实记完成、不回拨", task=task.id)
        else:
            updated = self._store.transition(
                task.id,
                TaskStatus.CANCELLED,
                announcement=_local(CANCEL_ANNOUNCEMENT, task.lang),
                result_text=result.result_text,
                changed_files=result.changed_files,
            )
            log.info("任务被用户按住说话打断", task=task.id, 保住会话=bool(result.session_id))
        return self._store.mark_announced(updated.id)

    # ── 打断（2026-09-28）──────────────────────────────

    async def cancel(self, task_id: str) -> Task:
        """用户按住说话打断：停下这个任务。

        - **排队中**：直接落 cancelled（还没起模型）。
        - **在跑**：置位交给 ``run_task`` 的那个 Event，runner 用
          ``client.interrupt()`` 让模型停在当前这一步；收场在 ``_settle``。
        - **在等人**（needs_*）：挂着的那条权限请求判为拒绝并带 interrupt，
          模型从阻塞点醒来就收尾；请求同时从挂着的列表里清掉。

        会话保持可继续：收场时 claude 的 session_id 照常记到会话上，下一条
        指令 resume 同一段对话。不回拨（``_settle_user_stop``）。
        返回的是此刻的任务（在跑的那种还没收场，状态仍是 running）。
        """
        task = self._store.get(task_id)
        if task.status is TaskStatus.QUEUED:
            updated = self._store.transition(
                task_id, TaskStatus.CANCELLED, announcement=_local(CANCEL_ANNOUNCEMENT, task.lang)
            )
            updated = self._store.mark_announced(task_id)
            log.info("排队中的任务被用户打断，直接取消", task=task_id)
            self._publish_task(updated)
            self._publish_session(task.session_id)
            return updated
        if task.status is not TaskStatus.RUNNING and task.status not in WAITING_STATUSES:
            raise ValueError(f"任务 {task_id} 现在没在做（{task.status}）")

        self._stopping[task_id] = STOP_INTERRUPT
        self._signal_stop(task_id)
        pending = self._pending.get(task_id)
        if pending is not None and not pending.future.done():
            self._resolve(
                task_id,
                Decision(allow=False, message=_local(CANCEL_MESSAGE, task.lang), interrupt=True),
            )
            log.info("打断：挂着的权限请求判为拒绝并清掉", task=task_id, request=pending.request_id)
            # 正在念的那条「要你批准」作废，但不念确认（用户正拿着话筒说新指令）。
            self._publish_task(self._store.get(task_id), decision="cancel")
        log.info("用户打断任务", task=task_id, status=str(task.status))
        return self._store.get(task_id)

    def _signal_stop(self, task_id: str) -> None:
        """叫醒 runner 的 canceller：``client.interrupt()``，模型停在当前这一步。

        按住打断靠它停下正在跑的模型；拒绝 / 超时时 SDK 本来就会被
        ``interrupt=True`` 停住，这里再补一刀——免得 CLI 没当回事、模型又去调
        不经回调的白名单工具（Read / Grep……）接着干。
        """
        event = self._cancel_events.get(task_id)
        if event is not None:
            event.set()

    def _note_stopped_session(self, session_id: str | None, reason: str) -> None:
        if session_id:
            self._stopped_sessions[session_id] = _STOP_PREFACE[reason]

    def _stop_now(self, task_id: str, reason: str) -> Task:
        """拒绝 / 超时：当场终止这个任务，不等 runner 收尾。

        - 任务落 **cancelled** 并销账（不回拨、不念「做完了」）；
        - 会话当场回 idle——网关念完「好，不做了，等你的新指令。」直接开门听，
          不经过「在干活」；
        - runner 那边照样叫停（``_signal_stop``），它收尾时 ``_settle`` 只补记
          这一轮的产出和 claude 的 session_id，会话照常可续。

        和按住打断的区别只在时机：打断时模型可能正在干活、也可能恰好做完，
        要等 runner 回来才知道落 done 还是 cancelled；拒绝时结局已经定了。
        """
        task = self._store.get(task_id)
        self._stopping[task_id] = reason
        self._signal_stop(task_id)
        self._note_stopped_session(task.session_id, reason)
        announcement = _local(
            TIMEOUT_ANNOUNCEMENT if reason == STOP_TIMEOUT else DENY_ANNOUNCEMENT, task.lang
        )
        self._store.transition(task_id, TaskStatus.CANCELLED, announcement=announcement)
        stopped = self._store.mark_announced(task_id)
        log.info("任务终止，等用户的新指令", task=task_id, reason=reason)
        # 先 task 后会话（同 _settle）：网关先知道「决定了、任务停了」，念确认，
        # 会话 idle 紧跟着到，确认念完直接「在听你说」。
        self._publish_task(stopped, decision="deny" if reason == STOP_DENY else None)
        self._touch(task, SessionStatus.IDLE)
        return stopped

    async def cancel_session(self, session_id: str) -> list[Task]:
        """停下这个会话里正在做和排着队的活。什么都没有就返回空列表。"""
        targets: list[str] = []
        running = self._active.get(session_id)
        if running is not None:
            targets.append(running.id)
        for task in self._store.list_active():
            if task.session_id == session_id and task.id not in targets:
                targets.append(task.id)
        stopped: list[Task] = []
        for task_id in targets:
            try:
                stopped.append(await self.cancel(task_id))
            except (ValueError, InvalidTransition):
                continue
        return stopped

    def _finish_failed(
        self, task: Task, error: str, result: RunResult | None = None
    ) -> Task:
        announcement = build_announcement(
            instruction=task.instruction,
            ok=False,
            error=error,
            changed_files=result.changed_files if result else [],
            lang=task.lang,
        )
        log.warning("任务失败", task=task.id, error=error[:200])
        return self._store.transition(
            task.id,
            TaskStatus.FAILED,
            error=error,
            announcement=announcement,
            changed_files=result.changed_files if result else [],
        )

    async def _fail_and_announce(self, task: Task, error: str) -> None:
        """执行前就判定跑不了的两种情况（越界目录、找不到 claude）。

        走这条路的任务从没进过模型，``_settle`` 那一整套收场逻辑对它没意义，
        但会话状态和事件推送不能省——否则会话页会永远停在"在跑"。
        """
        failed = self._finish_failed(task, error)
        # 先 task 后会话，理由同 _settle。
        self._publish_task(failed)
        self._touch(task, SessionStatus.IDLE)
        await self._announce_task(failed)

    async def _announce_task(self, task: Task) -> None:
        if self._announce is None:
            return
        try:
            await self._announce(task)
        except Exception:
            log.exception("回拨播报失败", task=task.id)

    # ── 按钮 ────────────────────────────────────────────

    def _resolve(self, task_id: str, decision: Decision) -> _Pending:
        """把一个决定塞进挂着的 Future。找不到或已解析就抛 ValueError。

        「谁先答算谁的」就落在这里：通话页热键、会话页按钮、锁屏来电三条路
        打的是同一个 Future，第二个到的会看到 ``future.done()`` 然后拿到
        409——而不是把第二个决定悄悄应用到**下一个**权限点上。
        """
        pending = self._pending.get(task_id)
        if pending is None or pending.future.done():
            raise ValueError(f"任务 {task_id} 现在没有在等决定")
        self._forget(pending)
        pending.future.set_result(decision)
        return pending

    # ── 按 request_id 答（App 的按钮）─────────────────────

    def request(self, request_id: str) -> _Pending:
        pending = self._by_request.get(request_id)
        if pending is None or pending.future.done():
            raise ValueError(f"权限请求 {request_id} 已经不在等了")
        return pending

    async def decide_request(self, request_id: str, decision: str) -> Task:
        """App 按钮：allow / deny / allow_always，直接按 request_id 答。

        不重新推断"这是哪个任务的第几次请求"——``request_id`` 就是那次调用
        本身。落到 approve/deny 是为了共用状态校验和播报文案，两条路一套逻辑。
        """
        pending = self.request(request_id)
        if decision == "deny":
            return await self.deny(pending.task_id)
        if decision in ("allow", "allow_always"):
            return await self.approve(
                pending.task_id, remember=decision == "allow_always"
            )
        raise ValueError(f"不认识的决定：{decision}")

    async def answer_request(self, request_id: str, choice: int | str) -> Task:
        """App 按钮：回答 AskUserQuestion。``choice`` 可以是序号（从 1 起）
        或者选项原文——手机上点的是文字，电话上按的是数字，两种都得认。"""
        pending = self.request(request_id)
        options = list(pending.request.options)
        if isinstance(choice, int) or (isinstance(choice, str) and choice.isdigit()):
            index = int(choice)
        else:
            if choice not in options:
                raise ValueError(f"没有这个选项：{choice}")
            index = options.index(choice) + 1
        return await self.choose(pending.task_id, index)

    async def approve(self, task_id: str, *, remember: bool = False) -> Task:
        """用户放行了这次工具调用（或批准了整份计划）。

        **不再起新进程。** M2 之前这里要算出"该放开哪些工具"再
        ``--resume`` 拉一个新的 claude，而那个新进程未必还会在同一个地方
        以同样方式再试——用户按下的"批准"到不了 claude。现在只是把一个
        Decision 塞进 Future，阻塞在回调里的那次调用立刻醒过来。

        ``remember`` 对应"本会话总是允许"：把 SDK 建议的权限规则回声回去，
        同类调用之后不再问。
        """
        task = self._store.get(task_id)
        if task.status not in _APPROVABLE_STATUSES:
            raise ValueError(f"任务 {task_id} 当前不在等待确认（{task.status}）")
        self._resolve(task_id, Decision(allow=True, remember=remember))
        log.info("用户放行", task=task_id, remember=remember)
        resumed = self._resume_running(task_id)
        self._publish_task(resumed, decision="allow_always" if remember else "allow")
        return resumed

    async def deny(self, task_id: str) -> Task:
        """用户否决：**终止这个任务，回到等新指令**（2026-09-29）。

        用户定的规则：拒绝即终止，换方法由用户开口。confirm（拒绝一步操作）和
        plan（否决整份计划）一样处理：

        - 给模型的拒绝带 ``interrupt=True``，SDK 停在这里，不再推理、不再调工具；
          拒绝理由写进会话历史（``DENY_*_MESSAGE``），下次 resume 模型知道
          发生了什么、不会自作主张补做；
        - 任务当场落 cancelled、销账，会话回 idle（:meth:`_stop_now`）；
        - 会话可续：下一条指令 resume 同一段 claude 对话。

        以前 confirm 的拒绝只拒这一步、让模型「换个办法」——状态栏回到「在干活」，
        跟那句「好，不做了。」自相矛盾。
        """
        task = self._store.get(task_id)
        if task.status not in _APPROVABLE_STATUSES:
            raise ValueError(f"任务 {task_id} 当前不在等待确认（{task.status}）")

        is_plan = task.status is TaskStatus.NEEDS_PLAN
        self._resolve(
            task_id,
            Decision(
                allow=False,
                message=_local(DENY_PLAN_MESSAGE if is_plan else DENY_CONFIRM_MESSAGE, task.lang),
                interrupt=True,
            ),
        )
        log.info("用户否决，终止任务", task=task_id, plan=is_plan, action=task.pending_action)
        return self._stop_now(task_id, STOP_DENY)

    async def choose(self, task_id: str, index: int) -> Task:
        """按用户选的选项继续。``index`` 从 1 起，和电话上按的数字一致。"""
        task = self._store.get(task_id)
        if task.status is not TaskStatus.NEEDS_CHOICE:
            raise ValueError(f"{task_id} 不在等选择")
        if not 1 <= index <= len(task.choice_options):
            raise ValueError(f"只有 {len(task.choice_options)} 个选项")

        picked = task.choice_options[index - 1]
        self._resolve(task_id, Decision(allow=True, answer=picked))
        log.info("用户选择", task=task_id, 选了=picked)
        resumed = self._resume_running(task_id)
        self._publish_task(resumed, decision="choice")
        return resumed

    async def approve_all(self) -> list[Task]:
        """把所有挂着的 Future 一并解析掉。打开 auto 模式时调用。

        岔路口是唯一的例外：批量放行同样没有"选哪个选项"的信息，所以走 auto
        那条路——告诉模型没人可问、让它自己拍板，而不是替用户按一个键。
        """
        started: list[Task] = []
        for task_id in list(self._pending):
            try:
                pending = self._pending[task_id]
                if pending.request.kind == KIND_CHOICE:
                    lang = self._store.get(task_id).lang
                    self._resolve(
                        task_id, Decision(allow=False, message=_local(AUTO_CHOICE_MESSAGE, lang))
                    )
                else:
                    self._resolve(task_id, Decision(allow=True))
                resumed = self._resume_running(task_id)
                self._publish_task(resumed, decision="auto")
                started.append(resumed)
            except (ValueError, KeyError, InvalidTransition):
                # 状态在这中间变了（比如刚被否决），跳过就好
                continue
        if started:
            log.info("批量放行", count=len(started))
        return started

    async def shutdown(self) -> None:
        """进程退出前把挂着的请求都掐掉，别让 run_task 悬在那里。"""
        for task_id in list(self._pending):
            with contextlib.suppress(ValueError):
                self._resolve(
                    task_id,
                    Decision(allow=False, message=t("service_closing"), interrupt=True),
                )
