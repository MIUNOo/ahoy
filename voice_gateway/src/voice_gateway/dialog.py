# SPDX-License-Identifier: AGPL-3.0-only
"""电话对话的意图路由。

**刻意不用 LLM 分类。** 需要识别的特殊意图只有四个 —— 查进度、确认、否决、
挂断 —— 其余一律当作派活，因为派活的内容就是用户说的原话，不需要理解，
原样转交给 Claude Code 即可。规则匹配零延迟、可测试；多一次 LLM 调用只会在
本就偏慢的链路上再加一秒，换不来什么。

一个关键约束：**「好的」「行」这类词只在有待确认任务时才算放行**。否则用户
随口一句"好的"就会误触发某个危险操作 —— 这是安全边界的一部分，不只是体验问题。
"""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum, auto

import structlog

from .heard import has_words, strip_leading_junk
from .i18n import LANG_ZH, is_en, localize, t
from .logredact import said
from .taskclient import PendingAnnouncement, PendingDecision, TaskClient, TaskServerError

log = structlog.get_logger(__name__)


class Intent(Enum):
    DISPATCH = auto()    # 派活：默认归宿
    STATUS = auto()      # 问进度
    APPROVE = auto()     # 放行待确认的危险操作 / 批准计划
    DENY = auto()        # 否决
    HANGUP = auto()      # 结束通话
    REPEAT = auto()      # 重听刚才那句
    AUTO = auto()        # 开关自动批准
    PLAN = auto()        # 开关 plan 模式
    CHOOSE = auto()      # 选中多选问题的一个选项
    READ_PLAN = auto()   # 念完整计划正文（读，不是决策）
    # 没听清是哪个决定（2026-11-28，只有英文规则会给）：说了「好」又带着否定词、选项
    # 报了两个数……这种时候**再问一遍**，不猜。
    UNCLEAR = auto()


# 挂断意图。放在最前面判断 —— 用户想结束时不该再被派活逻辑截住。
_HANGUP = re.compile(
    r"(再见|拜拜|挂了|挂断|结束通话|没事了|没别的了|就这样|先这样)"
)

_STATUS = re.compile(
    r"(进度|在忙什么|在干什么|干到哪|到哪了|怎么样了|好了没|完成了(吗|没)|"
    r"几个(任务|活)|什么情况|现在在)"
)

# 确认/否决只在有待确认任务时才参与匹配，见 classify()。
#
# 这两条的正确性是安全边界的一部分：把「不可以」读成同意，等于替用户批准了
# 一次危险操作。所以做了两重防护 ——
#   1. 否决模式显式覆盖「不+肯定词」的各种说法；
#   2. 肯定模式加否定字的逆序断言，即便漏了某种说法，只要前面有否定字就不认。
_NEGATIONS = "不别甭勿没"
_APPROVE = re.compile(
    rf"(?<![{_NEGATIONS}])(可以|好的|好吧|行吧|^行$|继续|确认|同意|批准|没问题|去吧|执行)"
)
_DENY = re.compile(
    r"(不要|不行|不可以|不用|不继续|不确认|不同意|不批准|不执行|"
    r"别|取消|算了|停|放弃|否决|拒绝)"
)


@dataclass(frozen=True, slots=True)
class Decision:
    intent: Intent
    # 派活时是原话，其余为空
    instruction: str = ""
    # 只有 CHOOSE 用：按的哪个数字，从 1 起，和电话上按的键一致
    choice_index: int | None = None
    # 只有英文口头的 AUTO / PLAN 用（2026-11-28）：说的是「打开」还是「关掉」。None = 切换
    # （按键 5 / 4 的老语义）。
    enable: bool | None = None


# 按键快捷指令。
#
# 加它的直接原因：语音确认在电话里太不可靠 —— 8kHz 窄带 + 回声 + 端点检测，
# 「可以」这两个字有太多种听错的方式，而放行危险操作恰恰是最不能听错的一步。
# 按键走的是 DTMF 信令，不经过 ASR，要么收到要么没收到，没有中间地带。
_BASE_HOTKEYS: dict[str, Intent] = {
    "1": Intent.APPROVE,
    "2": Intent.DENY,
    "3": Intent.STATUS,
    "4": Intent.PLAN,
    "5": Intent.AUTO,
    "0": Intent.REPEAT,
    "*": Intent.HANGUP,
}

HOTKEY_HELP = t("hotkey_help", LANG_ZH)

# App（持续通话 / 会话页）上念「要你批准」时末尾的按键提示（2026-09-28 晚）。
# App 这条路上批准**只认按键**（见 DialogRouter 的 voice_decisions），所以
# 提示只说决定用的那三个键，不念 3/4/0/星号那一整张表。固定句，进 TTS 缓存。
APP_DECISION_HELP = t("app_decision_help", LANG_ZH)

# App 路径上任务在等你决定时说出口的话（2026-09-28 晚）：不派活、不当批准，
# 告诉用户该怎么做。持续通话里门关着到不了这里；按住说话（老 App、或者打断
# 没成功时）才会走到。固定句，进 TTS 缓存。
WAITING_IGNORES_VOICE = t("waiting_ignores_voice", LANG_ZH)

# 决定下来之后紧跟着念的那句确认（2026-09-29）。App 路径：不管决定是屏幕按钮、
# 拨号键还是按 5 开自动，正在念的「要你批准」立刻停，接着念这一句，然后按会话的
# 真实状态走（接着干活 / 念下一条汇报）。固定句，进 TTS 缓存。
DECISION_CONFIRM_ALLOW = t("confirm_allow", LANG_ZH)
# 拒绝 = 这个任务终止、回到等新指令（2026-09-29，用户定的规则：拒绝即终止，
# 换方法由用户开口）。念完门直接开（listening），不经过「在干活」。
DECISION_CONFIRM_DENY = t("confirm_deny", LANG_ZH)
DECISION_CONFIRM_AUTO = t("confirm_auto", LANG_ZH)
# 按 5 把自动批准关掉（2026-09-30）。关闭不是对挂着的请求做决定：它继续等你按
# 1 / 2，所以这句不说「继续干活」。固定句，进 TTS 缓存。
AUTO_OFF_CONFIRM = t("auto_off_confirm", LANG_ZH)
DECISION_CONFIRM_CHOICE = t("confirm_choice", LANG_ZH)
# 只知道「那条请求已经不在等了」、不知道是怎么决定的（老 task-server 只报会话
# 状态、或者是别的设备上决定的）。
DECISION_CONFIRM_GENERIC = t("confirm_generic", LANG_ZH)

_DECISION_CONFIRMATIONS = {
    "allow": DECISION_CONFIRM_ALLOW,
    "allow_always": DECISION_CONFIRM_ALLOW,
    "deny": DECISION_CONFIRM_DENY,
    "auto": DECISION_CONFIRM_AUTO,
    "choice": DECISION_CONFIRM_CHOICE,
}


def decision_confirmation(kind: str | None, lang: str = LANG_ZH) -> str | None:
    """决定的种类 → 确认句。``cancel``（按住打断）不念：用户正拿着话筒说新指令。"""
    if kind == "cancel":
        return None
    return localize(_DECISION_CONFIRMATIONS.get(kind or "", DECISION_CONFIRM_GENERIC), lang)


@dataclass(frozen=True, slots=True)
class DecisionMade:
    """这次按键做成了一个决定（App 路径拿它换成固定确认句、撤回过时的播报）。

    ``task_id`` 为 ``None`` 表示「挂着的全批了」（按 5 开自动批准）。
    ``remaining``：决定完之后还有几个在等你。
    """

    task_id: str | None
    kind: str
    remaining: int = 0


# 汇报的结束语。电话里没有进度条，用户分不清"念完了"和"线路断了" ——
# 反馈里那句"有的时候在汇报中途就结束"，有一部分其实是正常念完的短汇报。
REPORT_DONE = t("report_done", LANG_ZH)


def finish_report(text: str, lang: str = LANG_ZH) -> str:
    """给汇报稿加上结束语。已经有了就不再叠加。"""
    done = t("report_done", lang)
    text = text.strip()
    if not text:
        return done
    if text.endswith(done):
        return text
    return f"{text} {done}"


def _help(text: str | None, lang: str, default_key: str = "hotkey_help") -> str:
    """按键提示：没给就是这门语言的通用按键表；给的是中文固定句就换成同一句的英文。"""
    return t(default_key, lang) if text is None else localize(text, lang)


def _choice_picks(options, lang: str) -> str:
    sep = ", " if is_en(lang) else "，"
    return sep.join(t("choice_key", lang, i=i, option=option) for i, option in enumerate(options, 1))


# task-server 里三种"等用户拍板"的状态到 PendingDecision.kind 的映射，和
# task_server/api.py 的 _DECISION_KIND 是同一套值。用字典而不是 if/elif
# 链，理由也一样：漏映射一种新状态时 .get() 返回 None，播报就会落到终态
# 兜底分支，不会悄悄把新的停顿类型糊弄成老文案。
#
# 曾经只在 __main__.py 里放一份，render_announcement 挪过来之后也要用它，
# 两处各写一份就是等着它们哪天对不上。
WAITING_KIND = {
    "needs_confirm": "confirm",
    "needs_plan": "plan",
    "needs_choice": "choice",
}


def _decision_text(
    decision: PendingDecision, *, confirm_help: str | None = None, lang: str = LANG_ZH
) -> str:
    if decision.kind == "choice":
        if not decision.options:
            # 正常的 choice 决策服务端至少会给一个选项——options 为空说明
            # 调用方没能拿到这次播报对应任务的完整决策（比如队首另有别的
            # 任务在冷却重试），只好用摘要拼了个空壳。这时绝不能摆出"选一个"
            # 的架势却一个选项都报不出来，也不能引导按 0 重听——重听只会
            # 听到同样残缺的这句，是死胡同。明说发生了什么、该怎么办。
            return t("choice_incomplete", lang, prompt=decision.prompt)
        keys = _choice_picks(decision.options, lang)
        return t("choice_keys", lang, prompt=decision.prompt, keys=keys)
    if decision.kind == "plan":
        return t("plan_announce", lang, prompt=decision.prompt)
    # confirm：1/2 就是通用意义上的批准/否决，没有专属措辞，念通用按键表即可
    # （App 路径换成只说决定键的 APP_DECISION_HELP）。
    return f"{decision.prompt} {_help(confirm_help, lang)}"


def decision_announcement(
    decision: PendingDecision,
    *,
    sign_off: bool = True,
    confirm_help: str | None = None,
    lang: str = LANG_ZH,
) -> str:
    """把一个待决策拼成能念的播报稿。

    每个数字的含义都逐个念出来，不用 HOTKEY_HELP 那种固定串 —— 按键含义
    是随决策类型变的（choice 挂着时 1234 临时变成选项），用户记不住这张
    动态表，也不该记。三种 kind 都在这里收口。

    **住在 dialog.py 而不是 __main__.py**：按 0 重听要按 kind 重拼一次这段话
    （见 ``_act`` 的 REPEAT 分支），而 ``__main__`` 反过来 import 了 dialog，
    放在那边会成环。两处各写一份更糟——它和 ``hotkeys_for`` 说的是同一张
    动态按键表，分开写就是等着它们哪天对不上。

    ``sign_off=False`` 给呼入开场白用：那句话不是一段汇报（不封锁指令），
    后面还要接别的内容，中间插一句"汇报完毕"会让用户以为可以挂了。
    """
    text = _decision_text(decision, confirm_help=confirm_help, lang=lang)
    return finish_report(text, lang) if sign_off else text


def resolve_decision(
    item: PendingAnnouncement, pending: PendingDecision | None = None
) -> PendingDecision | None:
    """这条播报要不要拼决策提示，拼哪一份。

    终态播报（done/failed）不需要决策提示，返回 ``None``。等待类
    （confirm/plan/choice）优先用调用方手上那份完整的 ``PendingDecision``——
    通常是 ``DialogRouter.arm()`` 从 ``/pending-decision`` 拉到的那份，带着
    choice 的具体选项——前提是它确实指向这条播报（服务端那个接口只报队首
    那一个，可能对不上正在念的这条）。对不上就退化成只有
    ``item.announcement`` 当 prompt 的空壳：``decision_announcement`` 会在
    choice 报不出选项时明说，而不是摆出选一个的架势却什么都报不出来。
    """
    kind = WAITING_KIND.get(item.status)
    if kind is None:
        return None
    if pending is not None and pending.task_id == item.task_id:
        return pending
    return PendingDecision(
        kind=kind, task_id=item.task_id, prompt=item.announcement,
        options=(), count=1,
    )


def render_announcement(
    item: PendingAnnouncement,
    *,
    pending: PendingDecision | None = None,
    sign_off: bool = True,
    confirm_help: str | None = None,
    lang: str = LANG_ZH,
) -> str:
    """一条待播报项该念的完整稿子——电话回拨和 App 回拨共用这一份规则。

    ``lang``（2026-11-28）：这条连接的语言——结束语、按键提示用它；稿子正文是
    task-server 按任务的语言拼好的，原样念。

    ``confirm_help``：「要你批准」末尾念哪句按键提示。App 路径传
    :data:`APP_DECISION_HELP`（批准只认按键，只说 1 / 2 / 5）。

    M6 验收暴露的坑就在这里：WS 回拨（``ws_server.AppClient.play_report``）
    原来直接把 ``item.announcement`` 原文念出去，电话那边
    （``__main__._opening`` / ``_backlog_line``）走的却是这一套——没有
    「汇报完毕」结束语，等待类也没拼按键提示。稿子该长什么样的规则只能有
    一份，写两遍迟早会在某个 kind 上分叉。

    ``sign_off=False`` 给还要在外层拼别的内容的调用方用（折叠了别的结果的
    电话回拨、呼入开场白里的 backlog 行）——它们各自统一收一次尾，这里不
    重复加。
    """
    decision = resolve_decision(item, pending)
    if decision is None:
        return finish_report(item.announcement, lang) if sign_off else item.announcement
    return decision_announcement(
        decision, sign_off=sign_off, confirm_help=confirm_help, lang=lang
    )


def waiting_notice(
    decision: PendingDecision | None, waiting: int, *, lead: str = "有", lang: str = LANG_ZH
) -> str:
    """开场白里"还有几个在等你"那句话，连同当下挂着的那个决策该怎么念。

    不能只念一句固定的 HOTKEY_HELP：挂着的若是 choice，按键表里 1234 已经
    被改写成了选项，念"按 1 批准"等于让用户在一个选项都没听过的情况下按 1
    定下一条不可逆的分支；想按 4 切 plan 模式的还会得到"只有 2 个选项"。
    """
    if not waiting:
        return ""
    if decision is None:
        head = t("waiting_notice", lang, lead=lead, count=waiting, noun=t("noun_confirm", lang))
        return f"{head}{t('hotkey_help', lang)}"
    # plan/choice 不是"确认"，是"决定"——用户听到"确认"会以为按 1 就完事了。
    noun = t("noun_confirm" if decision.kind == "confirm" else "noun_decide", lang)
    return (
        t("waiting_notice", lang, lead=lead, count=waiting, noun=noun)
        + decision_announcement(decision, sign_off=False, lang=lang)
    )


def hotkeys_for(kind: str | None) -> dict[str, Intent]:
    """按当前挂着的决策类型给出按键表。

    电话上只有 12 个键，1/2/3/5/0/* 早占满了常用意图，装不下"选选项"。
    用户选的方案是临时占用 1234：choice 挂着时那个窗口里"批准/否决"本来
    就无事可批，1 的原义是空的，用来选选项不算真的抢了什么。0 和 * 任何
    时候都保留 —— 电话上听不懂时得有条退路，不能连挂断都要看状态。
    """
    keys = dict(_BASE_HOTKEYS)
    if kind == "choice":
        for digit in "1234":
            keys[digit] = Intent.CHOOSE
    elif kind == "plan":
        keys["7"] = Intent.READ_PLAN
    return keys


def hotkey_help_for(decision: PendingDecision | None, lang: str = LANG_ZH) -> str:
    """把当前按键表念成一句能听懂的话。

    按键含义随挂着的决策类型变 —— 用户记不住这张动态表，也不该去记，
    所以每次播报都要把当下 1234（以及 7）具体是什么意思念一遍，不能用
    一句放之四海而皆准的固定文案糊弄过去。
    """
    if decision is not None and decision.kind == "choice":
        return t("help_choice", lang, picks=_choice_picks(decision.options, lang))
    if decision is not None and decision.kind == "plan":
        return t("help_plan", lang)
    return t("hotkey_help", lang)


# ── 英文规则（2026-11-28，英文支持）─────────────────────────────
#
# 和中文那套同一个姿态，逐条对应：
#
# - **挂断最先判**；**否决先于批准**；批准 / 否决 / 选项只在有待决策时才参与匹配。
# - **否定词一票否决批准**：句子里有 not / never / n't / no 之类，哪怕同时说了
#   「okay」也绝不当批准——命中否决词就是否决，没命中就是 UNCLEAR（再问一遍），
#   相当于中文那条「肯定词前面有否定字就不认」，只是英文的否定不一定紧挨着
#   （「I do not think you should approve」），所以按整句判。
# - **不做模糊匹配**：只认整词（``\b``），「approval」「yesterday」「cancelled」里
#   的 approve / yes / cancel 都不算。
#
# 比中文多的一条：挂断、问进度、重听、开关这几类要**整句就是这个意思**（去掉首尾的
# 客套和垫词之后整句匹配），不在句子里找关键词。英文的 bye / status / progress /
# repeat 在编程指令里太常见了（「add a progress bar」「show the status code」「say
# goodbye on exit」），那些一律当派活。
#
# 识别结果是小写 / 大小写混着、带标点的（手机本机识别会加标点），先归一化：
# 小写、弯引号换直引号、除撇号外的标点换成空格。

_EN_PUNCT = re.compile(r"[^\w\s]+")
_EN_SPACES = re.compile(r"\s+")


def normalize_en(text: str) -> str:
    """英文识别结果 → 小写、去掉撇号（don't → dont）、别的标点换空格、单空格。

    撇号直接去掉而不是保留：识别结果里 ``don't`` / ``dont`` / ``don’t`` 三种都见得到，
    规则只写一种写法最不容易漏。
    """
    text = text.lower().replace("\u2019", "").replace("\u2018", "").replace("'", "")
    text = _EN_PUNCT.sub(" ", text)
    return _EN_SPACES.sub(" ", text).strip()


# 挂断 / 问进度 / 重听 / 听计划：**整句**得就是这个意思（去掉首尾的客套和垫词之后
# fullmatch），不在长句里找关键词——见上面「只认短句」那条的理由。
_EN_HANGUP = re.compile(
    r"(hang up|hangup|hang up (the|this) call|good ?bye|bye( bye)?|end (the |this )?call|"
    r"thats all|that is all|thats it|nothing else|were done|im done|we are done|i am done)"
)
_EN_STATUS = re.compile(
    r"((give me |get me |any |an? |the )*(status|progress)( update| report| check)?|"
    r"any (updates?|news)( yet)?|"
    r"(whats|what is) (the )?(status|progress)|(hows|how is) (the )?(status|progress|it going|it coming)|"
    r"(whats|what is) (happening|going on)|what are you (doing|working on|up to)|"
    r"(are you|is it) (done|finished)( yet)?|how far along are you|where are you at|how many tasks( are there)?)"
)
_EN_REPEAT = re.compile(
    r"(say (that|it) again|repeat( that| it)?|come again|pardon( me)?|what did you say|one more time)"
)
_EN_READ_PLAN = re.compile(r"read (me )?(out )?the (full |whole |entire )?plan( to me)?")
# 首尾可以去掉的客套 / 垫词（多词的放前面，先剥长的）。
_EN_EDGE_PHRASES = (
    "thank you", "thanks", "you can", "can you", "could you", "would you", "for now", "right now",
    "then", "now", "please", "ok", "okay", "alright", "all right", "great", "cool", "so", "well",
    "sorry", "hey", "um", "uh", "er", "erm", "just", "and",
)


def _en_core(norm: str) -> str:
    """剥掉首尾的客套和垫词：「ok thanks bye」→「bye」，「so whats the status now」→「whats the status」。"""
    core = f" {norm} "
    changed = True
    while changed:
        changed = False
        for phrase in _EN_EDGE_PHRASES:
            if core.startswith(f" {phrase} "):
                core = core[len(phrase) + 1:]
                changed = True
            if core.endswith(f" {phrase} "):
                core = core[: -(len(phrase) + 1)]
                changed = True
    return core.strip()


# 否定：出现在句子任何位置都让「批准」作废。
_EN_NEGATION = re.compile(
    r"\b(no|not|never|nope|nah|dont|doesnt|didnt|cant|cannot|wont|shouldnt|mustnt|isnt|"
    r"arent|wasnt|without)\b"
)
_EN_DENY = re.compile(
    r"\b(no|nope|nah|deny|denied|reject|rejected|refuse|decline|dont|do not|stop|cancel|"
    r"abort|never ?mind|forget it|not yet|not now|negative|hold off|skip it|no way)\b"
)
_EN_APPROVE = re.compile(
    r"\b(yes|yeah|yep|yup|sure|ok|okay|approve|approved|go ahead|allow|allowed|do it|continue|"
    r"confirm|confirmed|proceed|sounds good|alright|all right|carry on|go for it|affirmative)\b"
)
# 「no problem」「no worries」嘴上是同意，字面上带着 no：不当批准也不当否决，再问一遍。
_EN_YES_WITH_NO = re.compile(r"\bno (problem|worries)\b")
# 开关：必须点名是哪个开关、说清开还是关，整句就是这个意思才认（不认「turn it on」，
# 也不认「add a toggle to turn on auto approve」）。
_EN_AUTO_NAME = r"(the )?auto ?(approve|approval|approving)( mode)?"
_EN_PLAN_NAME = r"(the )?plan(ning)? mode"


def _switch_patterns(name: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    on = re.compile(
        rf"((turn|switch) on {name}|(turn|switch) {name} on|(enable|activate|start) {name}|{name} on)"
    )
    off = re.compile(
        rf"((turn|switch) off {name}|(turn|switch) {name} off|(disable|deactivate|stop) {name}|{name} off)"
    )
    return on, off


_EN_AUTO_ON, _EN_AUTO_OFF = _switch_patterns(_EN_AUTO_NAME)
_EN_PLAN_ON, _EN_PLAN_OFF = _switch_patterns(_EN_PLAN_NAME)

_EN_CARDINALS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}
_EN_ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
    "1st": 1, "2nd": 2, "3rd": 3, "4th": 4, "5th": 5,
}
_EN_NUMBER = r"(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)"
_EN_CHOICE_LEAD = re.compile(
    rf"\b(option|number|choice|choose|pick|select|press|go with) (number )?{_EN_NUMBER}\b"
)
_EN_FILLERS = frozenset({"um", "uh", "er", "erm", "umm", "uhh", "please", "ok", "okay", "just"})
# 「the second one」「that one」里的 one 是代词，不是数字一。
_EN_ONE_PRONOUN_BEFORE = frozenset({"the", "this", "that", "which", "last", "other", *_EN_ORDINALS})


def _en_number(word: str) -> int | None:
    if word.isdigit():
        return int(word)
    return _EN_CARDINALS.get(word)


def parse_choice_en(norm: str) -> int | str | None:
    """「option two」「the second one」「2」→ 2。没说到选项 → None；说了不止一个 → ``"ambiguous"``。

    只认三种说法：序数词（first / second …）、「option / number / pick … + 数」、整句
    （去掉 um / please 这类垫词之后）就是一个数。别处出现的数（「two files」）不算选项，
    但只要句子里认出了选项、又出现了**别的**数（「option two or three」），就是没说清。
    """
    words = norm.split()
    numbers: set[int] = set()
    for i, word in enumerate(words):
        if word in _EN_ORDINALS:
            numbers.add(_EN_ORDINALS[word])
        elif word == "one" and i > 0 and words[i - 1] in _EN_ONE_PRONOUN_BEFORE:
            continue
        else:
            value = _en_number(word)
            if value is not None:
                numbers.add(value)

    picked = any(word in _EN_ORDINALS for word in words) or bool(_EN_CHOICE_LEAD.search(norm))
    core = [w for w in words if w not in _EN_FILLERS and w != "the"]
    if len(core) == 1 and _en_number(core[0]) is not None:
        picked = True
    if not picked or not numbers:
        return None
    if len(numbers) > 1:
        return "ambiguous"
    return numbers.pop()


def _classify_en(text: str, *, awaiting_confirmation: bool, choice_options: int) -> Decision:
    cleaned = text.strip()
    norm = normalize_en(cleaned)
    if not norm:
        return Decision(Intent.DISPATCH, "")
    core = _en_core(norm)
    negated = bool(_EN_NEGATION.search(norm))

    if _EN_HANGUP.fullmatch(core):
        return Decision(Intent.HANGUP)
    if negated and _EN_HANGUP.fullmatch(_en_core(_EN_NEGATION.sub(" ", norm).strip())):
        # 「don't hang up」：不挂，也不派活（把这句话交给 agent 没有意义），什么都不说。
        return Decision(Intent.DISPATCH, "")

    if awaiting_confirmation:
        if choice_options and not negated and not _EN_DENY.search(norm):
            picked = parse_choice_en(norm)
            if picked == "ambiguous":
                return Decision(Intent.UNCLEAR)
            if isinstance(picked, int):
                return Decision(Intent.CHOOSE, choice_index=picked)
        if _EN_YES_WITH_NO.search(norm):
            return Decision(Intent.UNCLEAR)
        # 否决优先于批准，和中文同一个理由：「don't continue」里含 continue。
        if _EN_DENY.search(norm):
            return Decision(Intent.DENY)
        if _EN_APPROVE.search(norm):
            if negated:
                # 肯定词 + 否定词、又没命中否决的说法（「I'm not sure, okay」）：不猜，再问。
                return Decision(Intent.UNCLEAR)
            return Decision(Intent.APPROVE)

    if not negated:
        for intent, on, off in (
            (Intent.AUTO, _EN_AUTO_ON, _EN_AUTO_OFF),
            (Intent.PLAN, _EN_PLAN_ON, _EN_PLAN_OFF),
        ):
            if on.fullmatch(core):
                return Decision(intent, enable=True)
            if off.fullmatch(core):
                return Decision(intent, enable=False)

    if _EN_READ_PLAN.fullmatch(core):
        return Decision(Intent.READ_PLAN)
    if _EN_REPEAT.fullmatch(core):
        return Decision(Intent.REPEAT)
    if _EN_STATUS.fullmatch(core):
        return Decision(Intent.STATUS)

    return Decision(Intent.DISPATCH, cleaned)


def classify(
    text: str,
    *,
    awaiting_confirmation: bool = False,
    lang: str = LANG_ZH,
    choice_options: int = 0,
) -> Decision:
    """判断用户这句话想干什么。

    ``lang``（2026-11-28）：``en`` 走上面那套英文规则；``choice_options``：挂着的是
    多选问题时有几个选项（只有英文规则认口头选项，中文那套照旧只认按键）。
    """
    if is_en(lang):
        return _classify_en(
            text, awaiting_confirmation=awaiting_confirmation, choice_options=choice_options
        )
    cleaned = text.strip()
    if not cleaned:
        return Decision(Intent.DISPATCH, "")

    if _HANGUP.search(cleaned):
        return Decision(Intent.HANGUP)

    # 否决优先于确认：「不用了」里含「用」，「不行」里含「行」，
    # 先判否决才不会把拒绝读成同意。
    if awaiting_confirmation:
        if _DENY.search(cleaned):
            return Decision(Intent.DENY)
        if _APPROVE.search(cleaned):
            return Decision(Intent.APPROVE)

    if _STATUS.search(cleaned):
        return Decision(Intent.STATUS)

    return Decision(Intent.DISPATCH, cleaned)


# 一通电话里连着念几条请求（2026-12-29）：下一条开念这么久之内按的键，仍算答上一条。
KEY_FOCUS_GRACE = 2.0
# 按键做完决定这么久之内又按一下，算连按，不落到下一条请求头上。
KEY_REPEAT_GRACE = 3.0


class DialogRouter:
    """把识别出的文本变成对 task-server 的动作，并给出要念的回复。

    作为 :class:`~voice_gateway.session.CallSession` 的 responder 使用。
    """

    def __init__(
        self,
        client: TaskClient,
        caller_id: str,
        agent_session_id: str | None = None,
        *,
        voice_decisions: bool = True,
    ) -> None:
        self._client = client
        self._caller_id = caller_id
        # 说出口的话能不能当成批准 / 否决（2026-09-28 晚）。
        #
        # **App 路径关掉**（ws_server 传 False）：等你批准时语音门本来就关着，
        # 决定只认拨号键、屏幕按钮和自动模式——真机上说的「批准。」被当成新
        # 指令派了出去、排在等批准的任务后面，那种事不许再有。关掉之后说的
        # 话一律按原来的规则走（问进度 / 挂断 / 派活），不再去猜是不是批准。
        #
        # SIP 电话那条老路保持原样（默认 True）：电话上没有屏幕按钮，
        # 「可以」「不行」仍是它的一种决定方式。
        self._voice_decisions = voice_decisions
        # 「这条连接绑着的会话此刻在等你决定吗」（ws_server 接 AppClient.agent_status）。
        # 在等的话说出口的话**不派活**：派出去也只会排在那个等批准的任务后面，
        # 用户点完批准之后才一条条冒出来——真机上「批准。」「嗯。」就是这么
        # 变成两个任务的。只在 voice_decisions=False（App）时生效。
        self.awaiting_decision: Callable[[], bool] | None = None
        # 刚按住打断、取消已经发出去了：下一句是新指令，照派不误——那一刻
        # task-server 的会话状态可能还没从 waiting 翻过来（事件流晚几百毫秒）。
        self._interrupted = False
        # 绑定的 agent 会话变了就喊一声。App 没发过 session_open 就直接派活时，
        # 会话是服务端替它选的——不回一帧告诉它绑到了哪个，App 的终端页就不知道
        # 该订哪条 transcript。
        self.on_agent_session: Callable[[str], Awaitable[None]] | None = None
        # 派活时带上的 agent 会话（task-server 的 Session）。
        #
        # **可变**：App 一条连接可以中途 session_open 切到别的会话，切完之后
        # 派的活就归新的那个。电话路径永远是 None —— 那条路没有选会话的 UI，
        # 留空让 task-server 落到「最近活跃」的会话，行为和 M3 之前一致。
        self.agent_session_id = agent_session_id
        # 当前挂着的决策：口头确认 / 计划待批 / 多选问题，三选一，同时只挂一个
        # （执行器那边也是"一个任务同时只挂一个决策"）。按键表就是照这个
        # 派生的，见 hotkeys_for。
        self.pending: PendingDecision | None = None
        # 这通电话里最近念的那条请求（2026-12-29）：几条请求连着念时，按键落在它身上。
        self.focus_task_id: str | None = None
        # 上一条念的是哪条、什么时候换的；上一次按键做决定是什么时候（见 _key_target）。
        self._focus_before: str | None = None
        self._focus_since = 0.0
        self._key_decided_at: float | None = None
        self.should_hang_up = False
        self._last_spoken: str | None = None
        # 最近一次按键做成的决定（2026-09-29）。ws_server 读完就清：拿它把
        # task-server 那句回执换成固定确认句，并撤回正在念的那条「要你批准」。
        self.last_decision: DecisionMade | None = None
        # 说出口的「进度怎么样了」用哪份话术（2026-10-01）：App 路径接成 KeyDesk 的
        # 按会话进度（和按 3 同一份）；不接就是老的全局 /status（SIP 电话）。
        self.progress_text: Callable[[], Awaitable[str]] | None = None
        # 决策处理期间再按键的挡板。电话上听不到反馈就会重复按，
        # 而重复的那几下曾经答"没有需要确认的任务"—— 明明刚批准成功。
        self._deciding = False
        # 这条连接的语言（2026-11-28）：zh / en。ws_server 在 hello / set_language 时设。
        # 决定用哪套意图规则、回话说哪种话；task-server 的回话由 TaskClient 的请求头管。
        self.lang = LANG_ZH

    @property
    def pending_task_id(self) -> str | None:
        """向后兼容：`session.py`、`__main__.py` 和一部分老测试还在读它。

        单纯从 `self.pending` 派生，不是独立状态——两个字段各说各的会有
        一个是假的那一刻。
        """
        return self.pending.task_id if self.pending else None

    @pending_task_id.setter
    def pending_task_id(self, task_id: str | None) -> None:
        """向后兼容旧的直接赋值写法（测试里还有 `router.pending_task_id = ...`）。

        只用来表达"挂着一个口头确认"——真正的按键路径（plan/choice）
        靠 `arm()` 从服务端整体取回 `PendingDecision`，带着 prompt/options，
        不是这里能凭空拼出来的。
        """
        self.pending = (
            None
            if task_id is None
            else PendingDecision(kind="confirm", task_id=task_id, prompt="", options=(), count=1)
        )

    def focus_on(self, task_id: str) -> None:
        """电话里开念这条请求了：之后的按键归它（刚开念那一会儿除外，见 _key_target）。"""
        if task_id != self.focus_task_id:
            self._focus_before, self._focus_since = self.focus_task_id, time.monotonic()
        self.focus_task_id = task_id

    def _key_target(self) -> str | None:
        """这一下按键是答哪条请求的。下一条刚开念时按的，答的还是上一条：他来不及听清新的那条。"""
        if self._focus_before and time.monotonic() - self._focus_since < KEY_FOCUS_GRACE:
            return self._focus_before
        return self.focus_task_id

    def _answers_unheard(self, target: str | None) -> bool:
        """``target`` 已经定了、手上换成了别的请求，而这一下紧跟着刚才那次决定：多半是连按，
        不能拿去批一条他没听过的。"""
        if target is None or self.pending is None or self.pending.task_id == target:
            return False
        now = time.monotonic()
        just_decided = self._key_decided_at is not None and now - self._key_decided_at < KEY_REPEAT_GRACE
        return just_decided or target != self.focus_task_id

    async def arm(self, focus: str | None = None) -> int:
        """从服务端拉取待决策状态，返回还有几个在等。

        每通电话开始都要做。待决策状态一度只存在于发起回拨的那次通话里，
        用户挂断后重新打进来就是新的 router，「可以」永远匹配不到放行分支 ——
        实测四个任务因此卡死，用户说了确认也没人接。三种决策（confirm /
        plan / choice）统一走这一个查询，不必先猜是哪种再分别去问。
        """
        focus = focus or self.focus_task_id
        try:
            if focus:
                pending = await self._client.pending_decision(focus)
            else:
                pending = await self._client.pending_decision()
        except TaskServerError as exc:
            log.warning("拉取待决策状态失败", error=str(exc))
            return 0
        self.pending = pending
        return pending.count if pending else 0

    async def handle_dtmf(self, digit: str) -> str | None:
        """处理按键。

        按键不经过 ASR，收到就是收到 —— 这正是它比语音确认可靠的地方。
        按键表随当前挂着的决策改写：没有多选问题时 1 是批准，choice 挂着
        时 1234 临时变成选项。
        """
        target: str | None = None
        if not self._voice_decisions:
            # App 路径：屏幕上的批准按钮也能把请求批掉，手上这份 pending 可能
            # 早就过期了（拿着它按 1 只会换回一个 409 和「后台服务连不上」）。
            # 按键前重新问一次服务端，一次本机 GET。
            target = self._key_target()
            await self.arm(target)
        kind = self.pending.kind if self.pending else None
        intent = hotkeys_for(kind).get(digit)
        if intent is None:
            log.info("未绑定的按键", digit=digit, kind=kind)
            return t("key_unbound", self.lang, help=hotkey_help_for(self.pending, self.lang))

        if intent in (Intent.APPROVE, Intent.DENY, Intent.CHOOSE):
            if self._answers_unheard(target):
                log.info("连按 / 按晚了：那条已经定了，下一条还没听清，这一下不算", digit=digit)
                return None
            if self._deciding:
                # 上一次按键还在处理。这里必须明确说"正在处理"，
                # 而不是让它走下去答"没有需要确认的任务"——那会让用户
                # 以为刚才那下没按上，其实已经批准了。
                return t("deciding", self.lang)
        if intent in (Intent.APPROVE, Intent.DENY) and self.pending is None:
            # 按键之前先问一次服务端：任务可能是刚刚才进入待确认的。
            # CHOOSE 不需要这一步——能拿到 CHOOSE 这个 intent 本身就
            # 意味着上面 hotkeys_for(kind) 用的是非 None 的 "choice" kind，
            # 也就是 self.pending 当时已经不是 None 了。
            await self.arm()
            if self.pending is None:
                return t("no_pending", self.lang)

        log.info("按键指令", digit=digit, intent=intent.name)
        choice_index = int(digit) if intent is Intent.CHOOSE else None
        reply = await self._dispatch(Decision(intent, choice_index=choice_index))
        if intent in (Intent.APPROVE, Intent.DENY, Intent.CHOOSE):
            self._key_decided_at = time.monotonic()
        return reply

    async def __call__(self, text: str) -> str | None:
        if not has_words(text):
            log.info("只有标点，不当指令", text=said(text, 60))
            return None
        text = strip_leading_junk(text)
        awaiting = self._voice_decisions and self.pending_task_id is not None
        choices = (
            len(self.pending.options)
            if awaiting and self.pending is not None and self.pending.kind == "choice"
            else 0
        )
        decision = classify(
            text, awaiting_confirmation=awaiting, lang=self.lang, choice_options=choices
        )
        if decision.intent in (Intent.AUTO, Intent.PLAN) and not self._voice_decisions:
            # 英文口头开关（2026-11-28）和批准同一道闸：App 这条路上说出口的话不碰开关
            # （打开自动批准等于把挂着的全批了），照中文的老规矩当派活。
            decision = Decision(Intent.DISPATCH, text.strip())
        log.info("意图", intent=decision.intent.name, text=said(text, 60), lang=self.lang)
        return await self._dispatch(decision)

    async def _dispatch(self, decision: Decision) -> str | None:
        try:
            reply = await self._act(decision)
        except TaskServerError as exc:
            log.warning("task-server 调用失败", error=str(exc))
            return t("task_server_down", self.lang)
        if reply:
            self._last_spoken = reply
        return reply

    async def _act(self, decision: Decision) -> str | None:
        if decision.intent is Intent.HANGUP:
            self.should_hang_up = True
            return t("hangup", self.lang)

        if decision.intent is Intent.STATUS:
            if self.progress_text is not None:
                return await self.progress_text()
            return (await self._client.status()).spoken

        if decision.intent is Intent.UNCLEAR:
            # 只有英文规则会给（2026-11-28）：没听清是哪个决定，pending 原样留着，再问一遍。
            if self.pending is not None and self.pending.kind == "choice":
                return t("unclear_choice", self.lang, help=hotkey_help_for(self.pending, self.lang))
            return t("unclear_decision", self.lang)

        if decision.intent in (Intent.AUTO, Intent.PLAN) and decision.enable is not None:
            # 英文口头开关说了「打开 / 关掉」（2026-11-28）：服务端只有「切换」，先看现在
            # 是什么。已经是那样就不切；查不到就不切（切了可能正好反着来），让用户按键。
            current = (
                await self._auto_state() if decision.intent is Intent.AUTO else await self._plan_state()
            )
            if current is None:
                return t("mode_unknown", self.lang)
            if current == decision.enable:
                if decision.intent is Intent.PLAN:
                    return t("plan_already", self.lang)
                return t("auto_already_on" if current else "auto_already_off", self.lang)

        if decision.intent is Intent.AUTO:
            had_pending = self.pending is not None
            reply = await self._client.toggle_auto()
            # 打开时可能顺带批准了一批，重新对准剩下的（正常应该是 0 个）；
            # 关闭时服务端不动挂着的请求，这里重新对准也还是它。
            remaining = await self.arm()
            now_on = await self._auto_state()
            if now_on is None:
                # 问不到现在开没开：照念服务端那句（它是按真实结果说的），
                # 不编一个决定出来。
                return reply.spoken
            if not now_on:
                # 关掉了（2026-09-30）：挂着的请求原样留着等你决定，不算一次决定。
                return t("auto_off_confirm", self.lang)
            if had_pending:
                # 挂着的那些被一并批掉了：这是一次决定。
                self.last_decision = DecisionMade(None, "auto", remaining)
            return reply.spoken

        if decision.intent is Intent.PLAN:
            reply = await self._client.toggle_plan()
            # 和 auto 互斥，开关动作可能连带改变了当前挂着的是什么
            # （比如联动关掉 auto 后攒着的批量被放行了），重新对齐一次。
            await self.arm()
            return reply.spoken

        if decision.intent is Intent.READ_PLAN:
            # 读不是决策：念完之后 pending 原样留着，用户还要按 1 批准或
            # 2 否决——这正是它和 APPROVE/DENY/CHOOSE 的区别，不能清空。
            if self.pending is None or self.pending.kind != "plan":
                return t("no_plan", self.lang)
            # 服务端给的是已经过 to_speech 清洗、也已经限过长度的那一份
            # （TaskView.plan_speech）——原始 plan_text 是 Markdown，标题、
            # 列表符号、反引号、完整路径直接丢给 TTS 就是灾难。这里只补上
            # 结束语：这也是一段汇报，用户得知道它念完了。
            text = await self._client.plan_text(self.pending.task_id)
            if not text:
                return t("plan_empty", self.lang)
            return finish_report(text, self.lang)

        if decision.intent is Intent.REPEAT:
            # 优先重念"要你拍板的是什么"。用户按 0 通常是没听清这个，而不是
            # 想再听一遍系统刚说的那句客套话。
            #
            # 必须走 self.pending 而不是 /pending-confirmation：那个端点只报
            # needs_confirm，choice/plan 挂着时它返回 None，于是退回
            # _last_spoken——而开场播报是 CallSession 直接念的、从没经过
            # _dispatch，此刻 _last_spoken 是 None，用户听到"刚才没说什么。"
            # 而播报里明写着"按 0 重听"。
            if self.pending is None:
                # 可能这通电话还没 arm 过（比如没接决策回拨、直接打进来按 0）
                await self.arm()
            if self.pending is not None:
                if self.pending.kind == "confirm":
                    # confirm 保持原有措辞
                    return t(
                        "repeat_confirm", self.lang,
                        prompt=self.pending.prompt, help=t("hotkey_help", self.lang),
                    )
                return decision_announcement(self.pending, lang=self.lang)
            return self._last_spoken or t("nothing_said", self.lang)

        if decision.intent in (Intent.APPROVE, Intent.DENY):
            # choice 挂着时"可以/算了"不是批准也不是否决。
            #
            # classify() 的 awaiting_confirmation 由 pending_task_id 派生，
            # 而它对 choice 同样为真，所以语音说"可以"会走到这里。放行下去
            # 的话：pending 先被清空，approve() 撞上服务端的
            # _APPROVABLE_STATUSES（不含 needs_choice）拿到 409，用户听到的
            # 是"抱歉，后台服务连不上"——而且待决策已经没了，紧接着按 1 会
            # 再来一次 409。所以在这里就地拦下，并且**保留** pending。
            if self.pending is not None and self.pending.kind == "choice":
                if not self.pending.options:
                    return t("choice_needs_keys_incomplete", self.lang)
                return t("choice_needs_keys", self.lang, help=hotkey_help_for(self.pending, self.lang))

            task_id = self.pending.task_id if self.pending else None
            self.pending = None
            if task_id is None:
                return t("no_pending", self.lang)

            self._deciding = True
            try:
                reply = (
                    await self._client.approve(task_id)
                    if decision.intent is Intent.APPROVE
                    else await self._client.deny(task_id)
                )
                # 可能不止一个在排队 —— 处理完立刻问下一个，
                # 否则用户得挂断重拨才能批准第二个。
                remaining = await self.arm()
            finally:
                self._deciding = False
            self.last_decision = DecisionMade(
                task_id, "allow" if decision.intent is Intent.APPROVE else "deny", remaining
            )

            if remaining:
                return t(
                    "remaining", self.lang, reply=reply.spoken, count=remaining,
                    help=hotkey_help_for(self.pending, self.lang),
                )
            return reply.spoken

        if decision.intent is Intent.CHOOSE:
            # 正常走到这里，self.pending 应该是 kind == "choice"（见
            # handle_dtmf：CHOOSE 这个 intent 只有 hotkeys_for("choice")
            # 才会给出）；这里再判一次纯粹是防御性兜底，不当真实业务分支。
            #
            # 按错键完全可能选到一个不存在的选项——比如只有两个选项却
            # 按了 4——这时绝不能把 pending 清空，否则这个任务就永远
            # 卡住了，只能提示范围让用户重按。
            pending = self.pending
            if pending is None or pending.kind != "choice":
                return t("no_choice", self.lang)
            options = pending.options
            index = decision.choice_index
            if index is None or not (1 <= index <= len(options)):
                return t("choice_range", self.lang, count=len(options))

            task_id = pending.task_id
            self._deciding = True
            try:
                reply = await self._client.choose(task_id, index)
                remaining = await self.arm()
            finally:
                self._deciding = False
            self.last_decision = DecisionMade(task_id, "choice", remaining)

            if remaining:
                return t(
                    "remaining", self.lang, reply=reply.spoken, count=remaining,
                    help=hotkey_help_for(self.pending, self.lang),
                )
            return reply.spoken

        if not decision.instruction:
            return None
        interrupted, self._interrupted = self._interrupted, False
        if not self._voice_decisions and not interrupted and self._is_awaiting_decision():
            log.info("任务在等你决定，这句话不派活", text=said(decision.instruction, 40))
            return t("waiting_ignores_voice", self.lang)
        reply = await self._client.dispatch(
            decision.instruction, self._caller_id, self.agent_session_id
        )
        # 服务端可能替我们选了会话（不带 session_id 派活时）。记下来，之后
        # 这条连接的字幕、transcript 都对准同一个会话。
        if reply.agent_session_id and reply.agent_session_id != self.agent_session_id:
            self.agent_session_id = reply.agent_session_id
            if self.on_agent_session is not None:
                await self.on_agent_session(reply.agent_session_id)
        return reply.spoken

    async def _plan_state(self) -> bool | None:
        """plan 模式此刻开着没；问不到是 None。"""
        probe = getattr(self._client, "plan_enabled", None)
        if probe is None:
            return None
        try:
            return bool(await probe())
        except TaskServerError:
            return None

    async def _auto_state(self) -> bool | None:
        """自动批准此刻开着没；问不到是 None（调用方别编一个结果出来）。"""
        probe = getattr(self._client, "auto_enabled", None)
        if probe is None:
            return None
        try:
            return bool(await probe())
        except TaskServerError:
            return None

    def take_decision(self) -> DecisionMade | None:
        """取走最近一次按键做成的决定（取一次就清）。"""
        decision, self.last_decision = self.last_decision, None
        return decision

    def note_interrupted(self) -> None:
        """按住打断停任务成功了：下一句话是新指令，不因「还在等批准」被挡。"""
        self._interrupted = True

    def _is_awaiting_decision(self) -> bool:
        if self.awaiting_decision is None:
            return False
        try:
            return bool(self.awaiting_decision())
        except Exception:
            log.exception("awaiting_decision 钩子失败，按没在等处理")
            return False

    def expect_confirmation(self, task_id: str) -> None:
        """告知路由器现在有个任务在等口头放行。

        回拨播报「要我继续吗？」之后调用，这样接下来的「可以」才会被当成放行。
        """
        self.pending_task_id = task_id
