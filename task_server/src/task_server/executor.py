"""后台任务执行器。

从队列里领任务、跑 ``claude -p``、把结果落成终态，并生成可朗读的播报稿。

三条出路：

- **成功** —— 落 ``done``，播报稿来自 Claude 自己写的口语总结。
- **需要授权** —— Claude 按约定停下来请求许可（见 :mod:`task_server.policy`），
  落 ``needs_confirm`` 并保存 session_id，等电话里口头放行后 ``--resume`` 续跑。
- **失败** —— 落 ``failed``，播报稿说清失败原因而不是丢一句"出错了"。

三种情况都会触发回拨：前两者告诉用户结果，第三者请求决策。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

import structlog

from .policy import (
    CHOICE_PROTOCOL_PROMPT,
    PLAN_PROTOCOL_PROMPT,
    ExecutionPolicy,
    PolicyViolation,
    find_request_intents,
    resolve_workdir,
)
from .runner import (
    ClaudeNotFound,
    RunResult,
    extract_choice,
    extract_plan_summary,
    run_task,
    strip_markers,
)
from .runtime_state import AutoMode, PlanMode
from .store import InvalidTransition, Task, TaskStatus, TaskStore
from .summarize import build_announcement, to_speech

log = structlog.get_logger(__name__)

# 队列空时的轮询间隔。任务由电话触发，频率很低，不值得为它引入消息队列。
POLL_INTERVAL_SECONDS = 1.0

# 同一个任务最多被批准几轮。超过就判定它自己解决不了，如实告诉用户，
# 而不是无休止地回拨请求授权。
MAX_APPROVAL_ROUNDS = 2

# 一个任务全生命周期内 confirm + plan + choice 三种停顿合计最多问几轮。
# 上限不是为了省钱，是因为每一轮都要打一通电话给用户——对应实测踩过的
# "一个想不明白的任务打了 15 通电话"那类 bug。
#
# 和 approval_rounds/MAX_APPROVAL_ROUNDS 是两套互不合并的机制，各管各的：
# approval_rounds 只在 confirm 被真正批准时累加，专门识别"批准了还是执行
# 不了"这一种死循环；decision_rounds 在三种停顿各自发生时都累加，管的是
# "总共打扰用户几次"这个更宽的预算，与是否被批准过无关。
MAX_DECISION_ROUNDS = 3

# 放行危险操作时临时追加的工具权限。按类别授予而不是全开，
# 用户放行的是"删文件"，不该顺带把 git push 也放开。
ESCALATION_TOOLS: dict[str, tuple[str, ...]] = {
    "递归或强制删除文件": ("Bash(rm *)",),
    "推送到远端仓库": ("Bash(git push *)",),
    "丢弃本地改动": ("Bash(git reset *)",),
    "清除未跟踪文件": ("Bash(git clean *)",),
    "对外发起网络请求": ("Bash(curl *)", "Bash(wget *)", "WebFetch", "WebSearch"),
    "修改文件权限": ("Bash(chmod *)", "Bash(chown *)"),
    "发布软件包": ("Bash(npm publish *)", "Bash(pip *)"),
}

Announcer = Callable[[Task], Awaitable[None]]


# 放行时一律授予的 shell 权限。
#
# 卡住 Claude 的往往**不是**危险操作，而是一条普通命令不在白名单里 ——
# 实测有个任务反复要求运行 python build_resume.py，那既不是删除也不是推送，
# 匹配不到任何危险模式，于是放行后什么权限都没多给，续跑照样被拒，
# 转回来再问一次，无限循环（描述里写着"命令行权限已连续三次被拒绝"）。
#
# 用户听完描述说了"批准"，意思就是"去执行你说的那件事"。逐条解析自然语言
# 里的命令太脆弱，所以这一轮续跑直接放开 shell。目录白名单依然生效，
# 放开的也只是这一次续跑。
APPROVAL_SHELL = ("Bash",)

# auto 模式自动批准那一轮直接给的工具集，不再逐条从描述里推。
#
# 用户打开 auto 的语义就是"别问我，去干"，而逐条推断在这里只会重演它在
# 手动放行里已经犯过的错：描述是中文自然语言，推错一次的代价是整轮续跑
# 白跑，然后再问一次 —— 而 auto 模式下"再问一次"用掉的是死循环预算，
# 用完就把任务判失败，用户看到的现象就是"开了自动模式还是要我授权"。
#
# 这里放宽的只是工具白名单。目录白名单（ALLOWED_DIRS）依然是硬边界，
# auto 不碰它 —— 那才是这套系统真正的安全底线。
AUTO_ESCALATION: tuple[str, ...] = (
    *APPROVAL_SHELL,
    *dict.fromkeys(tool for tools in ESCALATION_TOOLS.values() for tool in tools),
)

# auto 模式在岔路口追加给模型的指令。
#
# **不由我们代选。** 我们手上没有任何语义依据去判断哪个选项更对，代选等于
# 静默替用户做一个可能不可逆的决定。改为把"现在没人可问"这个事实告诉模型，
# 让它自己拍板 —— 它至少读过上下文 —— 并要求它在结尾说明选了哪个，
# 用户在完工回拨里能听见。
AUTO_CHOICE_DIRECTIVE = """\
自动模式开着，用户不在电脑前，没有人能回答你刚才那个岔路口的问题。
你自己判断走哪一条，把任务做完，不要再输出 NEEDS_CHOICE。
最后用一句话说明你替用户选了哪一个、为什么 —— 这句会被念给他听。\
"""


def escalation_for(pending_action: str) -> tuple[str, ...]:
    """根据待确认动作的描述，推出该放开哪些工具。

    在通用 shell 之外，再按描述里识别出的危险类别补上对应工具 —— 这样
    ``Bash`` 之外的东西（比如 WebFetch）也能被正确授予。

    读的是 ``find_request_intents`` 而不是 ``find_dangerous``：这里的输入是
    claude 用中文写给用户听的一句请求，不是命令文本。
    """
    tools: list[str] = list(APPROVAL_SHELL)
    for description in find_request_intents(pending_action):
        tools.extend(ESCALATION_TOOLS.get(description, ()))
    return tuple(dict.fromkeys(tools))


# 能经 approve()/deny() 处理的等待态：confirm 是口头放行一个危险操作，
# plan 是批准执行已经出好的计划——两者都是"批/否一整个决定"。
# 不包含 NEEDS_CHOICE：选项要靠 choose(index) 指明选的是哪一个，
# 空泛的"批准"或"否决"在 choice 场景里没有对应的意义（设计规格里 choice
# 挂起时 1234 本身就临时变成选项，没有独立的否决键）。
_APPROVABLE_STATUSES = frozenset({TaskStatus.NEEDS_CONFIRM, TaskStatus.NEEDS_PLAN})


class TaskExecutor:
    """串行执行任务队列。

    刻意不做并发：一个人用电话派活，同时跑多个任务只会让回拨播报互相打架，
    也更难判断"现在到底在干什么"。
    """

    def __init__(
        self,
        store: TaskStore,
        *,
        allowed_dirs: list[Path],
        claude_bin: str = "claude",
        timeout_seconds: float = 900,
        announcer: Announcer | None = None,
        auto_mode: AutoMode | None = None,
        plan_mode: PlanMode | None = None,
    ) -> None:
        self._auto = auto_mode or AutoMode()
        self._plan = plan_mode or PlanMode()
        self._store = store
        self._allowed_dirs = allowed_dirs
        self._claude_bin = claude_bin
        self._timeout = timeout_seconds
        self._announce = announcer
        self._current: Task | None = None
        # 保证同一时刻只跑一个任务。轮询循环和口头放行是两条独立的入口，
        # 没有这把锁它们会并发跑 claude，回拨播报也会互相抢线。
        self._lock = asyncio.Lock()
        self._background: set[asyncio.Task] = set()

    @property
    def current_task(self) -> Task | None:
        return self._current

    @property
    def auto_mode(self) -> AutoMode:
        return self._auto

    @property
    def plan_mode(self) -> PlanMode:
        return self._plan

    async def wait_idle(self) -> None:
        """等所有后台续跑结束。给测试和优雅退出用。"""
        while self._background:
            await asyncio.gather(*tuple(self._background), return_exceptions=True)

    async def run_forever(self) -> None:
        log.info("任务执行器已启动", claude=self._claude_bin)
        while True:
            try:
                if not await self.run_once():
                    await asyncio.sleep(POLL_INTERVAL_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("执行循环异常，稍后重试")
                await asyncio.sleep(POLL_INTERVAL_SECONDS)

    async def run_once(self) -> bool:
        """领一个任务跑完。队列为空返回 False。"""
        task = self._store.claim_next_queued()
        if task is None:
            return False
        await self._run_guarded(task)
        return True

    async def _run_guarded(
        self,
        task: Task,
        *,
        escalations: tuple[str, ...] = (),
        instruction_extra: str = "",
    ) -> None:
        async with self._lock:
            self._current = task
            try:
                await self._execute(
                    task, escalations=escalations, instruction_extra=instruction_extra
                )
            finally:
                self._current = None

    async def _execute(
        self,
        task: Task,
        *,
        escalations: tuple[str, ...] = (),
        instruction_extra: str = "",
    ) -> None:
        bound = log.bind(task=task.id, instruction=task.instruction[:80])
        bound.info("开始执行")

        try:
            workdir = resolve_workdir(task.workdir, self._allowed_dirs)
        except PolicyViolation as exc:
            bound.warning("拒绝执行：越过安全边界", error=str(exc))
            self._finish_failed(task, f"工作目录不被允许：{exc}")
            return

        # 续跑时追加的那一段由调用方拼好原样带进来（choose() 带的是用户选的
        # 选项原文，auto 的自动决断带的是 AUTO_CHOICE_DIRECTIVE）——不在这里
        # 做任何转写，避免我们的转述引入歧义。
        instruction = task.instruction
        if instruction_extra:
            instruction = f"{instruction}\n\n{instruction_extra}"

        # 只有首轮（这个任务还没问过任何决策）才出计划。批准之后的续跑
        # decision_rounds 已经不是 0，那时候要真干活，再用只读工具集就
        # 永远干不完。
        planning = self._plan.enabled and task.decision_rounds == 0
        # 不 planning 的每一轮都带 choice 协议——choice 不靠开关，任何一次
        # 正常执行都可能在岔路口停下来问，这是"统一的待决策"设计的一部分。
        extra_prompt = PLAN_PROTOCOL_PROMPT if planning else CHOICE_PROTOCOL_PROMPT

        # 每一轮都从原始指令重新拼，不在上一轮的基础上追加——否则自动决断
        # 连着触发几次会把同一段指令叠上好几遍。
        base_instruction = instruction
        session_id = task.session_id
        while True:
            if planning:
                # escalations 恒为空——计划阶段没有任何理由提权。
                policy = ExecutionPolicy.for_planning(workdir)
            else:
                policy = ExecutionPolicy(workdir=workdir, escalations=escalations)
            try:
                result = await run_task(
                    instruction,
                    policy,
                    claude_bin=self._claude_bin,
                    timeout=self._timeout,
                    resume_session=session_id,
                    extra_system_prompt=extra_prompt,
                )
            except ClaudeNotFound as exc:
                bound.error("找不到 claude 可执行文件", error=str(exc))
                self._finish_failed(task, str(exc))
                return

            if not self._auto.enabled:
                break

            # auto 要接管**所有**会停下来问用户的通道，只堵一条等于没堵：
            # confirm 和 choice 都是"回拨打扰用户"，模型走哪条由它自己决定，
            # 而实测它会把"给我权限"写成一个 choice 选项。两条都在这里就地
            # 化解，各自带各自的死循环预算。
            if result.is_blocked:
                # 自动批准：不回拨询问，直接放宽权限就地续跑。
                # 死循环保护照样生效 —— 否则 auto 模式下一个解决不了的任务会
                # 无限重跑，而每一轮都是一次完整的 claude 调用。
                current = self._store.record_approval(task.id)
                if current.approval_rounds > MAX_APPROVAL_ROUNDS:
                    bound.warning(
                        "自动批准已达上限，停止重试", rounds=current.approval_rounds
                    )
                    break

                bound.info(
                    "自动批准并续跑",
                    round=current.approval_rounds,
                    action=(result.needs_confirmation or "")[:80],
                )
                # 逐条从中文描述里推工具在这里是错的成本最高的地方：推漏一次
                # 就整轮续跑白跑，然后再问一次，而"再问一次"用掉的是上面那个
                # 死循环预算——用完直接把任务判失败。auto 的语义本来就是
                # "别问我，去干"，一次给足。目录白名单不受影响。
                escalations = tuple(dict.fromkeys(escalations + AUTO_ESCALATION))
                session_id = result.session_id or session_id
                continue

            if result.ok and (choice := extract_choice(result.result_text)) is not None:
                # 岔路口。用 decision_rounds 而不是 approval_rounds 计数：它管的
                # 就是"这个任务一共在岔路口停了几次"，不论是我们替它决定的还是
                # 真去问了用户。超预算就 break，交给 _settle 按原有规则收场
                # （那里会再记一次，于是落到"问了几轮还定不下来"的失败上）。
                current = self._store.record_decision(task.id)
                if current.decision_rounds > MAX_DECISION_ROUNDS:
                    bound.warning(
                        "自动决断已达上限，停止重试", rounds=current.decision_rounds
                    )
                    break

                bound.info(
                    "自动决断并续跑",
                    round=current.decision_rounds,
                    question=choice.question[:80],
                )
                instruction = f"{base_instruction}\n\n{AUTO_CHOICE_DIRECTIVE}"
                session_id = result.session_id or session_id
                continue

            break

        await self._settle(task, result, planning=planning)

    def _pause(
        self,
        task: Task,
        result: RunResult,
        status: TaskStatus,
        *,
        stuck_reason: str | None = None,
        **fields,
    ) -> Task:
        """把任务停成一个"等用户拍板"的状态，先扣全局决策预算。

        三种停顿（confirm/plan/choice）共用这一段：记一次决策轮次、查
        ``MAX_DECISION_ROUNDS``、超了就如实告诉用户而不是继续问。抽出来的
        直接原因是这段逻辑原本有三份几乎相同的拷贝，而只有 confirm 那一份
        写了失败兜底——另外两份因此把 claude 的执行失败伪装成了"计划好了"。

        ``stuck_reason`` 是给 confirm 专用的第二道判据（``approval_rounds``，
        识别"批准了还是执行不了"这一种更具体的死循环）。它由调用方算好再
        传进来，而不是在这里判：**顺序不能调**，全局预算必须先记先查，否则
        被 approval_rounds 判失败的那一轮会漏记一次决策轮次。
        """
        current = self._store.record_decision(task.id)
        if current.decision_rounds > MAX_DECISION_ROUNDS:
            return self._finish_failed(
                task, f"问了 {current.decision_rounds} 轮还定不下来，先停了。", result
            )
        if stuck_reason is not None:
            log.warning("停不下来，判定为无法完成", task=task.id, reason=stuck_reason[:120])
            return self._finish_failed(task, stuck_reason, result)
        return self._store.transition(task.id, status, **fields)

    async def _settle(
        self, task: Task, result: RunResult, *, planning: bool = False
    ) -> None:
        """把执行结果落成状态，并生成播报稿。

        判定优先级：

        0. **这一轮跑失败了 → ``failed``。** 必须排在所有停顿判定之前：
           超时、非零退出、``is_error`` 三条失败路径的 ``result_text`` 是
           空串或半截文本，被当成计划或选项落库的话 ``error`` 就丢了、
           ``announcement`` 是空的，任务卡在等待态却又因为没有播报稿而
           被网关跳过——永远不回拨、永远不转终态。默认超时 900 秒，这条
           不是边角场景。（``is_blocked`` 的 ``ok`` 也是 False，但那是
           "按约定停下来请求授权"，不是失败，要排除掉。）
        1. ``extract_choice`` 命中 → ``needs_choice``。choice 协议在每一轮
           非计划执行里都生效（见 ``_execute``），排在 planning 之前是因为
           哪怕这一轮其实是在出计划，模型也可能自己选择用这个格式提问。
        2. 本轮是 planning → ``needs_plan``。
        3. 其余是原有 confirm / 终态逻辑。

        三种停顿都经 :meth:`_pause`，也就都会 ``record_decision`` 并检查
        ``MAX_DECISION_ROUNDS``——这是全局预算，管的是"总共打扰用户几次"，
        与是否被批准过无关。confirm 另外还保留它自己原有的
        ``approval_rounds``/``MAX_APPROVAL_ROUNDS`` 检查；两套机制并存、
        各查各的，谁先触发谁说了算。
        """
        if result.session_id:
            self._store.update_fields(task.id, session_id=result.session_id)

        if not result.ok and not result.is_blocked:
            updated = self._finish_failed(task, result.error or "未知错误", result)
        elif (choice := extract_choice(result.result_text)) is not None:
            updated = self._pause(
                task,
                result,
                TaskStatus.NEEDS_CHOICE,
                choice_options=list(choice.options),
                announcement=choice.question,
                result_text=result.result_text,
                # 停下来提问之前那一轮改过的文件不能缺席——confirm / done
                # 分支都落了这个字段，最终播报要靠它说清"改了什么"。
                changed_files=result.changed_files,
            )
            if updated.status is TaskStatus.NEEDS_CHOICE:
                log.info(
                    "任务待选择",
                    task=task.id,
                    question=choice.question,
                    options=choice.options,
                    dropped=choice.dropped,
                )
        elif planning:
            plan_text = strip_markers(result.result_text)
            # 模型不总是守协议，摘要缺席时回退到自动压缩，不能让任务失败。
            summary = extract_plan_summary(result.result_text) or to_speech(plan_text)
            updated = self._pause(
                task,
                result,
                TaskStatus.NEEDS_PLAN,
                plan_text=plan_text,
                announcement=summary,
                result_text=result.result_text,
                changed_files=result.changed_files,
            )
            if updated.status is TaskStatus.NEEDS_PLAN:
                log.info("计划已出，等待批准", task=task.id)
        elif result.is_blocked:
            # 反复索要授权是死循环的征兆：用户已经批准、权限也放开了，Claude
            # 却还在要。再问下去只是一遍遍打扰，不如如实告诉用户做不到。
            # 实测碰到过连问三次的（描述里写着"命令行权限已连续三次被拒绝"）。
            #
            # 读的是库里最新的 approval_rounds：approve() 和 auto 模式的自动
            # 批准都在这一轮之前把它加过，``task`` 是开跑前的快照，不能拿来判。
            rounds = self._store.get(task.id).approval_rounds
            updated = self._pause(
                task,
                result,
                TaskStatus.NEEDS_CONFIRM,
                stuck_reason=(
                    f"批准之后仍然执行不了：{result.needs_confirmation}"
                    if rounds >= MAX_APPROVAL_ROUNDS
                    else None
                ),
                pending_action=result.needs_confirmation,
                announcement=build_announcement(
                    instruction=task.instruction,
                    ok=False,
                    pending_action=result.needs_confirmation or "",
                ),
                result_text=result.result_text,
                changed_files=result.changed_files,
            )
            if updated.status is TaskStatus.NEEDS_CONFIRM:
                log.info("任务待授权", task=task.id, action=result.needs_confirmation)
        else:
            announcement = build_announcement(
                instruction=task.instruction,
                ok=True,
                result_text=result.result_text,
                changed_files=result.changed_files,
            )
            updated = self._store.transition(
                task.id,
                TaskStatus.DONE,
                result_text=result.result_text,
                announcement=announcement,
                changed_files=result.changed_files,
            )
            log.info("任务完成", task=task.id, changed=len(result.changed_files))

        if self._announce:
            try:
                await self._announce(updated)
            except Exception:
                log.exception("回拨播报失败", task=task.id)

    def _finish_failed(
        self, task: Task, error: str, result: RunResult | None = None
    ) -> Task:
        announcement = build_announcement(
            instruction=task.instruction,
            ok=False,
            error=error,
            changed_files=result.changed_files if result else [],
        )
        log.warning("任务失败", task=task.id, error=error[:200])
        return self._store.transition(
            task.id,
            TaskStatus.FAILED,
            error=error,
            announcement=announcement,
            changed_files=result.changed_files if result else [],
        )

    # ── 口头确认 ────────────────────────────────────────

    async def approve(self, task_id: str) -> Task:
        """用户在电话里放行了危险操作，带着放宽的权限续跑。

        **立刻返回，续跑放到后台。** 之前是同步等 ``_execute`` 跑完 —— 而那是
        一次完整的 claude 调用，可能好几分钟。结果电话那头按了 1 之后什么都
        听不到，客户端 30 秒超时报错，用户以为没按上又按了几次。
        跑完的结果会照常走回拨播报。
        """
        task = self._store.get(task_id)
        if task.status not in _APPROVABLE_STATUSES:
            raise ValueError(f"任务 {task_id} 当前不在等待确认（{task.status}）")

        # pending_action 对 plan 任务恒为 None——escalation_for("") 返回只含
        # Bash 的元组，这正是"批准计划就等于批准执行它描述的动作"要的效果，
        # 不需要另写一套授权逻辑。
        escalations = escalation_for(task.pending_action or "")
        if task.status is TaskStatus.NEEDS_CONFIRM:
            # approval_rounds 专门用来识别"批准了还是执行不了"这一种确认
            # 死循环，只该在真正批准一次危险操作时累加。批一次计划和这个
            # 语义无关，不该跟着占用这个预算——否则批完计划后只需一次真实
            # 的重复索权就会被误判成"批准了还是执行不了"而提前失败
            # （审查用独立脚本实测复现过这个问题）。
            self._store.record_approval(task_id)
        log.info("用户放行", task=task_id, tools=escalations)
        running = self._store.transition(task_id, TaskStatus.RUNNING)

        job = asyncio.create_task(
            self._run_guarded(running, escalations=escalations),
            name=f"approve-{task_id}",
        )
        # 留一个强引用，否则任务可能被垃圾回收掉
        self._background.add(job)
        job.add_done_callback(self._background.discard)
        return running

    async def _resume_auto_choice(self, task_id: str) -> Task:
        """让一个卡在待选择的任务自己拍板续跑。

        走 auto 那条"我们不代选、让模型自己选"的路子（``AUTO_CHOICE_DIRECTIVE``），
        因为批量放行同样没有"选哪个选项"的信息。
        """
        running = self._store.transition(task_id, TaskStatus.RUNNING)
        log.info("自动决断待选择任务", task=task_id)
        job = asyncio.create_task(
            self._run_guarded(running, instruction_extra=AUTO_CHOICE_DIRECTIVE),
            name=f"auto-choice-{task_id}",
        )
        self._background.add(job)
        job.add_done_callback(self._background.discard)
        return running

    async def approve_all(self) -> list[Task]:
        """把当前所有停着等用户拍板的任务一并推进。

        打开 auto 模式时调用 —— 用户之前正是被堆积的待决策卡住的，
        逐个按 1 批准四五次不现实。

        **含 needs_choice。** 它原本被排除在外，理由是"批量放行没有选哪个
        选项的信息"—— 但那个理由只否掉了"我们代选"，不该顺带把整类任务也
        排除掉：结果是卡在待选择的任务连"重新开一次 auto"都救不回来，只能
        人工按键，而用户开 auto 正是因为不想按。改为交给模型自己拍板。
        """
        waiting = self._store.list_by_status(
            *_APPROVABLE_STATUSES, TaskStatus.NEEDS_CHOICE
        )
        started: list[Task] = []
        for task in waiting:
            try:
                if task.status is TaskStatus.NEEDS_CHOICE:
                    started.append(await self._resume_auto_choice(task.id))
                else:
                    started.append(await self.approve(task.id))
            except (ValueError, InvalidTransition):
                # 状态在这中间变了（比如刚被否决），跳过就好
                continue
        if started:
            log.info("批量放行", count=len(started))
        return started

    async def deny(self, task_id: str) -> Task:
        """用户否决了（放行请求或整份计划），任务就此中止。"""
        task = self._store.get(task_id)
        if task.status not in _APPROVABLE_STATUSES:
            raise ValueError(f"任务 {task_id} 当前不在等待确认（{task.status}）")
        log.info("用户否决", task=task_id, action=task.pending_action)
        return self._store.transition(
            task_id,
            TaskStatus.CANCELLED,
            announcement="好的，已经取消了。",
        )

    async def choose(self, task_id: str, index: int) -> Task:
        """按用户选的选项续跑。``index`` 从 1 起，和电话上按的数字一致。"""
        task = self._store.get(task_id)
        if task.status is not TaskStatus.NEEDS_CHOICE:
            raise ValueError(f"{task_id} 不在等选择")
        if not 1 <= index <= len(task.choice_options):
            raise ValueError(f"只有 {len(task.choice_options)} 个选项")

        picked = task.choice_options[index - 1]
        running = self._store.transition(task_id, TaskStatus.RUNNING)
        log.info("用户选择", task=task_id, 选了=picked)

        # 立刻返回，真正的活在后台跑——客户端只有 30 秒超时，而一次 claude
        # 调用远不止。这个坑踩过：approve 早先是同步等的，用户按 1 之后
        # 听到的是"没有要批准的任务"，其实已经批准成功了。
        # 照抄 approve() 的后台派发写法，不另起一种。
        job = asyncio.create_task(
            self._run_guarded(running, instruction_extra=f"用户选择了：{picked}"),
            name=f"choose-{task_id}",
        )
        self._background.add(job)
        job.add_done_callback(self._background.discard)
        return running
