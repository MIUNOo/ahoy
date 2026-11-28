# SPDX-License-Identifier: AGPL-3.0-only
"""「任务有结果了，怎么把它送到用户耳朵里」的三条通道。

M6 之前只有一条：ARI 拨一路 SIP 到分机，接通后把播报稿当开场白念。那条路
在 App 时代变成了兜底——iOS 上软电话退到后台根本收不到 SIP 呼入（挂了几个月
的已知问题），而 App 自己有一条现成的长连接。

三个实现，按「送达概率 × 打扰程度」排出优先级，见
:class:`~voice_gateway.announcer.AnnouncementDispatcher` 里的分发顺序：

1. :class:`WsNotifier` —— App 在线就直推 ``report``，App 响铃，用户接听后
   在**那条连接**上念出来。体验和来电一样，代价是零。
2. :class:`BarkNotifier` —— App 不在线（被系统杀了、手机没带）时发一条
   推送通知，带 ``speech2agent://`` 的 URL scheme，点开就直达那条播报。
3. :class:`SipNotifier` —— 老路，Zoiper 双入口期保留，M7 决定去留。

**接口只有一个方法**：``notify(item) -> bool``，True 表示「已送达，销账
责任转移」。加上两个便宜的前置判断，把「这一轮能不能用这条通道」和「这条
播报该不该走这条通道」分开：

- :meth:`Notifier.ready` —— 通道此刻可用吗（SIP 要问线路空不空，WS 要看有
  没有活着的连接）。每轮问一次，全体不可用就整轮不做事。
- :meth:`Notifier.wants` —— 这一条播报还归我管吗（试满次数了就该让给
  下一条通道）。按条判断，不归我管的**跳过看下一条播报**，而不是整轮罢工。

**销账责任**：只有真的念给人听了才算送达（`POST /tasks/{id}/announced`）。
Bark 是个例外——它只是把人叫醒，播报稿还在队列里等着 App 连上来念，所以它
返回 True 表示"这一轮别再打扰用户了"，不表示"这条已经念过了"。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

import httpx
import structlog

from .ari import AriClient, AriError
from .i18n import LANG_ZH, t
from .taskclient import PendingAnnouncement, TaskClient, TaskServerError

log = structlog.get_logger(__name__)

# 同一个任务最多尝试送达几次。iOS 上软电话退到后台就打不进去、App 也可能
# 一直没人接，没有上限的话任务会永远留在队列里每两分钟骚扰一次。超过上限
# 这条通道就不再要它，让给下一条（WS 试满 → Bark；SIP 试满 → 等用户主动
# 打进来时补报，见 AnnouncementDispatcher.undelivered）。
MAX_ANNOUNCE_ATTEMPTS = 3

# App 响铃之后等多久算「没人接」。60 秒是照电话的习惯定的：再久用户已经
# 走开了，再短则从裤兜里掏手机都来不及。
REPORT_ANSWER_TIMEOUT = 60.0

# Bark 的 HTTP 超时。它是兜底通道，慢一点不要紧，但不能把分发循环吊住。
BARK_TIMEOUT = 5.0


@runtime_checkable
class Notifier(Protocol):
    """一条把播报送到用户那里的通道。"""

    #: 日志里认得出是谁。
    name: str

    async def ready(self) -> bool:
        """这条通道此刻能用吗。每轮问一次，和具体哪条播报无关。"""
        ...

    def wants(self, item: PendingAnnouncement) -> bool:
        """这一条播报还归这条通道管吗。便宜、同步，不许发网络请求。"""
        ...

    async def notify(self, item: PendingAnnouncement) -> bool:
        """送。True = 已送达，销账责任转移，本轮到此为止。"""
        ...


class ReportSpeechFailed(Exception):
    """这条汇报交到了一条连接上，但合成彻底失败、一个字没念出来（或念到一半断了）。

    2026-09-29 第七轮：以前这种情况照样销账，汇报就丢了。现在不销账、抛这个
    给分发器，由它按「有限次数 + 退避」重试、超限放弃（见
    :class:`~voice_gateway.announcer.AnnouncementDispatcher`）。**不转 Bark**：
    用户就在 App 上，推一条通知没用，缺的是那段声音。
    """

    def __init__(self, item: PendingAnnouncement) -> None:
        super().__init__(f"汇报没念出来：{item.task_id}")
        self.item = item


# ── WS 直推：App 在线时的主力 ──────────────────────────────


class ReportCutByHangup(Exception):
    """这条汇报在持续通话里念到一半，用户挂断了（2026-09-30 问题 2）。

    和 :class:`ReportSpeechFailed` 不同：TTS 没坏，是用户挂了。没销账（没听完不能算
    念过），也**不**马上重念或转响铃——他刚挂断，五秒后手机又响一通来电只会和他
    紧跟着的重拨撞在一起。分发器把它留着：他重拨进来（任一连接进入持续通话）就
    当场接着念；一直没回来，冷却过了照常走响铃 / Bark。
    """

    def __init__(self, item: PendingAnnouncement) -> None:
        super().__init__(f"汇报念到一半挂断了：{item.task_id}")
        self.item = item


class ReportYielded(Exception):
    """这条汇报念着的时候，一条「要你批准」到了，汇报让了位（2026-10-06 B3）。

    没销账、不算失败，也不进冷却：分发器立刻再看一轮，先念请求（队列按优先级排，
    请求在汇报前面），再把这条汇报从头念一遍——汇报是新信息，被打断不能就丢了。
    """

    def __init__(self, item: PendingAnnouncement) -> None:
        super().__init__(f"汇报给请求让位：{item.task_id}")
        self.item = item


class ReportTarget(Protocol):
    """一条能响铃、能念播报的 App 连接。

    只声明 :class:`WsNotifier` 用得到的那四件事，而不是直接依赖
    :class:`~voice_gateway.ws_server.AppClient` —— 反过来的话 ws_server 要
    import 本模块、本模块又要 import ws_server，绕成一个环。
    """

    @property
    def can_report(self) -> bool:
        """这条连接的语音链路（ASR/TTS/CallSession）起来了没。没起来就别响铃：
        用户接了却听不到声音，比压根没响还糟。"""
        ...

    async def send_report(self, item: PendingAnnouncement) -> None: ...

    async def send_report_taken(self, task_id: str, reason: str) -> None: ...

    async def play_report(self, item: PendingAnnouncement) -> bool:
        """念给用户听，念完销账。返回是否真的销账成功。"""
        ...


class ReportBroker:
    """一条播报在 App 侧的「响铃 —— 接听」会合点。

    响铃发生在分发器的那个任务里，接听发生在某条连接的读循环里，两边要碰头，
    所以需要这么个中间人。

    **多条连接同时在线时全部推**（Mac 和手机可能都开着），谁先按接听谁播，
    其余的收一帧 ``report_taken`` 把铃收起来。抢的动作发生在
    :meth:`accept`——一个 Future，第二个人来的时候已经 done，自然出局。

    接听之后**不在读循环里播**：``say()` 要几秒到十几秒，而那条协程正是这条
    连接读音频和按钮的地方，堵在那里等于播报期间用户按什么都没反应，连打断
    都做不到。所以 :meth:`accept` 只负责把 Future 解开，真正的播放留在
    :meth:`ring` 所在的分发器任务里。
    """

    def __init__(self) -> None:
        self._offers: dict[str, _Offer] = {}

    def pending(self, task_id: str) -> bool:
        return task_id in self._offers

    async def ring(
        self,
        item: PendingAnnouncement,
        targets: list[ReportTarget],
        *,
        timeout: float = REPORT_ANSWER_TIMEOUT,
    ) -> bool:
        """给这几条连接响铃，等谁接，接了就在那条连接上念完。"""
        if not targets:
            return False
        # 持续通话中的那条连接：用户就在电话上，不响铃、直接念（2026-09-28）。
        # 别的连接压根没响过铃，也就不用收铃。
        in_call = [t for t in targets if getattr(t, "in_call", False)]
        if in_call:
            log.info("有连接正在持续通话，播报直接念、不响铃", task=item.task_id)
            return await in_call[0].play_report(item)
        offer = _Offer(
            future=asyncio.get_running_loop().create_future(), targets=list(targets)
        )
        self._offers[item.task_id] = offer
        try:
            for target in targets:
                await target.send_report(item)
            log.info(
                "WsNotifier 推送 report",
                task=item.task_id,
                agent_session=item.agent_session_id,
                kind=item.status,
                连接数=len(targets),
            )
            try:
                winner: ReportTarget = await asyncio.wait_for(offer.future, timeout)
            except asyncio.TimeoutError:
                log.info("播报无人接听", task=item.task_id, 等了=timeout)
                await self._dismiss(targets, item.task_id, "timeout")
                return False
            except _AllDeclined:
                log.info("播报被拒接", task=item.task_id)
                await self._dismiss(targets, item.task_id, "declined")
                return False
            except _Withdrawn as withdrawn:
                # 铃还在响，用户已经在某台设备的会话页上看到了这条汇报的文字
                # （2026-10-05）：收铃，算这条处理完了——返回 False 的话分发器会
                # 转头去推 Bark，可用户已经知道了。
                log.info("响铃中的播报已在 App 上看过，收铃", task=item.task_id, 原因=withdrawn.reason)
                await self._dismiss(targets, item.task_id, withdrawn.reason)
                return True
        finally:
            self._offers.pop(item.task_id, None)

        # 铃只该在一个地方响完：其余连接立刻收起来，否则用户会在另一台设备上
        # 接到一通已经被接走的"来电"。
        await self._dismiss(
            [t for t in targets if t is not winner], item.task_id, "taken"
        )
        return await winner.play_report(item)

    def accept(self, task_id: str, target: ReportTarget) -> bool:
        """某条连接按了接听。返回它是不是抢到的那个。"""
        offer = self._offers.get(task_id)
        if offer is None or offer.future.done():
            return False
        offer.future.set_result(target)
        return True

    def withdraw(self, task_id: str, reason: str) -> bool:
        """这条播报不用再响了（2026-10-05：用户已经在会话页上看过它的文字）。
        正在响就收铃（所有连接一起收），返回是不是真有一通在响。"""
        offer = self._offers.get(task_id)
        if offer is None or offer.future.done():
            return False
        offer.future.set_exception(_Withdrawn(reason))
        return True

    def decline(self, task_id: str, target: ReportTarget) -> None:
        """某条连接按了「稍后」。**所有**响过铃的连接都拒了才算这次失败——
        Mac 上顺手点掉「稍后」不该让手机那边的铃也停掉。"""
        offer = self._offers.get(task_id)
        if offer is None or offer.future.done():
            return
        offer.declined.add(id(target))
        if len(offer.declined) >= len(offer.targets):
            offer.future.set_exception(_AllDeclined())

    async def _dismiss(
        self, targets: Iterable[ReportTarget], task_id: str, reason: str
    ) -> None:
        for target in targets:
            try:
                await target.send_report_taken(task_id, reason)
            except Exception:
                log.exception("收铃失败", task=task_id)


@dataclass(slots=True)
class _Offer:
    """一次响铃：等谁接的 Future、响给了谁、谁按了「稍后」。"""

    future: asyncio.Future
    targets: list[ReportTarget]
    # 按 id() 记，连接对象本身不必可哈希。
    declined: set[int] = field(default_factory=set)


class _AllDeclined(Exception):
    """在线的连接全按了「稍后」。"""


class _Withdrawn(Exception):
    """铃响着的时候这条播报已经不用响了（用户看过了）。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class WsNotifier:
    """App 在线就直推，响铃、接听、在那条连接上念完。

    **要真的被念出来才算送达**：推一帧 ``report`` 什么都不证明——App 可能在
    锁屏、可能已经被系统冻住、通知可能被静音吞了。所以销账挂在
    ``play_report`` 里（念完 → ``POST /tasks/{id}/announced``），推送本身只
    是响铃。拒接或 60 秒没人接就算这次失败，走和电话回拨同一套重试计数，
    试满了让给 Bark。
    """

    name = "ws"

    def __init__(
        self,
        tasks: TaskClient,
        targets: Callable[[], Iterable[ReportTarget]],
        broker: ReportBroker,
        *,
        timeout: float = REPORT_ANSWER_TIMEOUT,
        max_attempts: int = MAX_ANNOUNCE_ATTEMPTS,
    ) -> None:
        self._tasks = tasks
        self._targets = targets
        self._broker = broker
        self._timeout = timeout
        self._max_attempts = max_attempts

    def _live(self) -> list[ReportTarget]:
        return [t for t in self._targets() if t.can_report]

    async def ready(self) -> bool:
        return bool(self._live())

    def wants(self, item: PendingAnnouncement) -> bool:
        return item.attempts < self._max_attempts

    async def notify(self, item: PendingAnnouncement) -> bool:
        targets = self._live()
        if not targets:
            return False
        # 先记账再响铃。反过来的话，响铃这一路上任何异常都会漏记，重试次数
        # 永远到不了上限，"转 Bark"也就永远不会发生。和 SipNotifier 同理。
        try:
            await self._tasks.record_announce_attempt(item.task_id)
        except TaskServerError as exc:
            log.warning("记录播报尝试失败，本轮跳过", task=item.task_id, error=str(exc))
            return False
        return await self._broker.ring(item, targets, timeout=self._timeout)


# ── Bark：App 不在线时的兜底 ───────────────────────────────


class BarkNotifier:
    """一条推送通知，把人叫回 App 里来听。

    不是响铃接听，但链路一次点击就闭环：通知带着
    ``speech2agent://report?session=<id>&task=<id>``，点开 → App 起来 →
    连上网关 → hello 带 ``open_report`` → 服务端当成一次 ``report_accept``
    直接念。

    **一条播报只推一次**。推送已经躺在通知中心里了，每两分钟再推一条只是
    刷屏，而且 Bark 的通知不会自己合并。返回 True 是"这一轮别再打扰用户
    了"，**不是**"已经念过了"——播报稿还在队列里等 App 连上来念，销账仍然
    只发生在真的出声之后。
    """

    name = "bark"

    def __init__(
        self,
        base_url: str,
        key: str,
        *,
        sound: str = "",
        level: str = "",
        timeout: float = BARK_TIMEOUT,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._key = key.strip("/")
        self._sound = sound
        self._level = level
        self._timeout = timeout
        self._client = client
        self._pushed: set[str] = set()

    @property
    def configured(self) -> bool:
        return bool(self._base_url and self._key)

    async def ready(self) -> bool:
        return self.configured

    def wants(self, item: PendingAnnouncement) -> bool:
        return item.task_id not in self._pushed

    def payload(self, item: PendingAnnouncement) -> dict:
        """通知的正文。单独拆出来是为了能直接断言——发错了的表现是手机上
        弹出一条点不开的通知，而那时人不在电脑前，查不了。"""
        waiting = item.status in ("needs_confirm", "needs_plan", "needs_choice")
        # Bark 推的时候没有连接可看：按任务派下来时的语言说（2026-11-28）。
        lang = getattr(item, "lang", LANG_ZH)
        body = item.announcement.strip() or t("bark_body_fallback", lang)
        fields = {
            "title": t("bark_title_waiting" if waiting else "bark_title_done", lang),
            "body": f"{body[:120]}\n{t('bark_tap', lang)}",
            # 点通知跳回 App，并直达这一条播报。session 也带上：Bark 唤起的
            # 是冷启动，App 那时还不知道该打开哪一页。
            "url": self._deep_link(item),
            # 分组：同一个会话的通知在通知中心里叠在一起，不会刷屏。
            "group": "speech2agent",
        }
        if self._sound:
            fields["sound"] = self._sound
        if self._level:
            fields["level"] = self._level
        return fields

    def _deep_link(self, item: PendingAnnouncement) -> str:
        link = f"speech2agent://report?task={item.task_id}"
        if item.agent_session_id:
            link += f"&session={item.agent_session_id}"
        return link

    async def notify(self, item: PendingAnnouncement) -> bool:
        if not self.configured:
            return False
        url = f"{self._base_url}/{self._key}"
        try:
            if self._client is not None:
                response = await self._client.post(
                    url, json=self.payload(item), timeout=self._timeout
                )
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.post(url, json=self.payload(item))
            response.raise_for_status()
        except Exception as exc:
            # 兜底通道自己失败了不该掀翻分发循环：下一条通道还等着试。
            log.warning("Bark 推送失败", task=item.task_id, error=str(exc))
            return False
        self._pushed.add(item.task_id)
        log.info(
            "BarkNotifier 已推送",
            task=item.task_id,
            agent_session=item.agent_session_id,
            status=item.status,
        )
        return True


# ── SIP：老路，原样搬家 ────────────────────────────────────


class SipNotifier:
    """ARI 拨一路到分机，接通后把播报稿当开场白念。

    从 :class:`~voice_gateway.announcer.AnnouncementDispatcher` 原样搬过来，
    一行逻辑没改（``_line_is_idle`` → :meth:`ready`，试满次数 →
    :meth:`wants`，``_place_call`` → :meth:`notify`）。Zoiper 双入口期保留，
    M7 决定去留。

    返回 True 只表示**呼叫已发起**——真正的销账在接通之后由会话侧
    ``after_greeting`` 完成（见 ``__main__._opening``）。没接通的话任务留在
    队列里，下一轮冷却过后再拨。
    """

    name = "sip"

    def __init__(
        self,
        tasks: TaskClient,
        ari: AriClient,
        *,
        extension: str,
        max_attempts: int = MAX_ANNOUNCE_ATTEMPTS,
    ) -> None:
        self._tasks = tasks
        self._ari = ari
        self._extension = extension
        self._max_attempts = max_attempts

    async def ready(self) -> bool:
        """线路上有任何通话就不拨。

        这条比「每轮只拨一路」重要得多 —— 后者每轮挑的是**不同**的任务，
        队列里积压 30 个就会变成每几秒拨一个新号码的连环呼叫。实测把手机
        打炸了。而且用户正在通话中时也不该被另一路播报插进来。
        """
        try:
            channels = await self._ari.active_channels()
        except AriError as exc:
            # 拿不到通道状态时宁可不拨 —— 打扰的代价远大于晚播报一轮
            log.warning("无法确认线路状态，本轮不回拨", error=str(exc))
            return False
        if channels:
            log.debug("线路忙，本轮不回拨", channels=len(channels))
            return False
        # 分机没注册就别认领、别拨（2026-09-28 晚）。以前照拨不误：每条播报
        # 都先被这个进程认领走、拨一次 ``Allocation failed``，90 秒租约里 App
        # 那边念不了——用户正在 App 的持续通话里，汇报却晚了一分半、甚至挂断
        # 之后才改成来电打进来。只认 ``offline``：``unknown``（没开 qualify）
        # 和查询失败都照旧放行，别因为查不到状态就把电话这条路整个关了。
        try:
            state = await self._ari.endpoint_state("PJSIP", self._extension)
        except AriError as exc:
            log.debug("查不到分机注册状态，照旧可拨", error=str(exc))
            return True
        if state == "offline":
            log.debug("分机没注册，本轮不回拨", extension=self._extension)
            return False
        return True

    def wants(self, item: PendingAnnouncement) -> bool:
        return item.attempts < self._max_attempts

    async def notify(self, item: PendingAnnouncement) -> bool:
        # 先记账再拨号：反过来的话，拨号抛异常就会漏记，重试次数永远到不了
        # 上限，"放弃"也就永远不会发生。
        try:
            await self._tasks.record_announce_attempt(item.task_id)
        except TaskServerError as exc:
            log.warning("记录回拨尝试失败，本轮跳过", task=item.task_id, error=str(exc))
            return False
        try:
            channel = await self._ari.originate(
                f"PJSIP/{self._extension}",
                app_args=("announce", item.task_id),
                caller_id="agent",
            )
        except AriError as exc:
            log.warning("回拨失败", task=item.task_id, error=str(exc))
            return False
        log.info(
            "已发起回拨播报",
            task=item.task_id,
            status=item.status,
            channel=channel,
        )
        return True


# ── 进阶方案的插槽 ────────────────────────────────────────


class ApnsNotifier:
    """**占位，不实现。** 付费 Developer Program 解锁后的第一层。

    开通之后只动两处，架构不变（见方案文档「进阶方案」）：

    1. App 加 PushKit handler：收到 VoIP push → ``reportNewIncomingCall`` →
       连 WS。CallKit 那半边代码和 :class:`WsNotifier` 完全共用。
    2. 这里实现 ``notify``：token-based auth（p8 密钥），HTTP/2 直连
       ``api.push.apple.com``，``aioapns`` 百行内。``ready()`` 就是"手上有没有
       这台设备的 device_token"（``hello`` 帧早就在收了，见
       ``WsConnection.device_token``）；``wants()`` 和 WS 那条一样看重试次数。

    届时它插在 :class:`WsNotifier` **之前**：APNs 能唤醒一个已经死掉的 App，
    而 WS 直推的前提是进程还活着。第一层的保活 hack 和第二层 Bark 随之退役。

    留这个空壳不是仪式感：接口长什么样、插在哪一顺位、``ready``/``wants``
    各对应什么，是这次抽象的产物，不写下来三个月后要重新推一遍。
    """

    name = "apns"

    async def ready(self) -> bool:
        return False

    def wants(self, item: PendingAnnouncement) -> bool:
        return False

    async def notify(self, item: PendingAnnouncement) -> bool:
        raise NotImplementedError("APNs 是付费账号解锁后的进阶方案，M6 不做")
