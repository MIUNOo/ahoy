# SPDX-License-Identifier: AGPL-3.0-only
"""跨重启保留的运行时开关。"""

from __future__ import annotations

from pathlib import Path

import structlog

log = structlog.get_logger(__name__)


class _Switch:
    """可落盘、可互斥的开关。

    落盘是因为用户选的是开关式而非限时：「手动关闭前一直生效」就意味着重启
    也得记着，否则服务一重启它悄悄变回默认，用户还以为开着。
    """

    _log_label = "开关"
    # 还原责任交给子类：拼标签会把 AutoMode 原有的告警文案带偏
    # （"自动批准仍处于..." 被拼成 "自动批准开关仍处于..."），线上日志字符串
    # 变了，运维按老文案 grep 会突然搜不到。子类各自声明自己的原文。
    _restore_warning = "开关仍处于打开状态（上次没关）"

    def __init__(self, state_file: Path | None = None) -> None:
        self._state_file = state_file
        self._enabled = False
        self._peer: _Switch | None = None
        self._load()

    @property
    def enabled(self) -> bool:
        return self._enabled

    def excludes(self, other: _Switch) -> None:
        """声明与另一个开关互斥。两边都要调，才是双向互斥。"""
        self._peer = other

    def set(self, enabled: bool) -> bool:
        self._enabled = enabled
        self._save()
        # 只在「打开」时去关对方。关闭时不动对方，否则关掉一个会莫名
        # 打开另一个。
        if enabled and self._peer is not None and self._peer.enabled:
            self._peer.set(False)
        log.info(self._log_label, enabled=enabled)
        return self._enabled

    def toggle(self) -> bool:
        return self.set(not self._enabled)

    def _load(self) -> None:
        if self._state_file is None or not self._state_file.exists():
            return
        try:
            self._enabled = self._state_file.read_text(encoding="utf-8").strip() == "on"
        except OSError:
            return
        if self._enabled:
            log.warning(self._restore_warning)

    def _save(self) -> None:
        if self._state_file is None:
            return
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            self._state_file.write_text(
                "on" if self._enabled else "off", encoding="utf-8"
            )
        except OSError as exc:
            log.warning(f"保存{self._log_label}失败，重启后会丢", error=str(exc))


class AutoMode(_Switch):
    """自动批准开关。

    打开之后，任务再要求授权时不再回拨询问，直接放行续跑。适合「我现在就要
    它一口气干完」的场景。

    **落盘保存**：用户选的是开关式而不是限时 —— 「手动关闭前一直生效」就意味着
    重启也得记着，否则服务一重启它就悄悄变回询问模式，用户还以为开着。

    这是整套安全设计里唯一可以摘掉口头确认的开关，所以：
    - 目录白名单（ALLOWED_DIRS）依然生效，auto 不放宽它；
    - 死循环保护依然生效，批准了还是执行不了的任务照样会被判失败，
      否则 auto 模式下一个解决不了的任务会无限重跑；
    - 每通电话的开场白都会提醒它开着，因为没有到期时间，很容易忘。
    """

    _log_label = "自动批准开关"
    _restore_warning = "自动批准仍处于打开状态（上次没关）"


class PlanMode(_Switch):
    """plan 模式开关。

    打开之后，派活不再直接动手，而是先出一份计划回拨念给用户听，按 1 批准了
    才真正执行。和 auto 互斥 —— 一个是「先给我看清楚」，另一个是「别问我」。

    只读性不靠这个开关保证，靠 SDK 原生的 ``permission_mode="plan"``：那个模式
    下文件改动**永远**不会被自动批准，哪怕 allow 规则匹配也照样落到权限回调。
    M2 之前是靠一份手工维护的只读工具集（PLAN_TOOLS）撑着这句话，那份表已经
    退役——加法维护一份子集迟早会漏，而 SDK 管的是"这一类动作"不是"这几个名字"。
    """

    _log_label = "plan 模式开关"
    _restore_warning = "plan 模式仍处于打开状态（上次没关）"


def build_switches(data_dir: Path) -> tuple[AutoMode, PlanMode]:
    """造出两个开关并接成互斥。

    单独提出来是为了能测：接线漏掉的话，互斥只在单测里成立，电话上
    完全不生效——而这种缺陷从任何单个开关的测试里都看不出来（两个开关各自
    的 ``excludes()`` 单测都会照样通过）。生产入口（``__main__.py``）必须
    调用这个工厂，不能自己裸接线。
    """
    auto = AutoMode(data_dir / "auto_mode.txt")
    plan = PlanMode(data_dir / "plan_mode.txt")
    auto.excludes(plan)
    plan.excludes(auto)
    return auto, plan
