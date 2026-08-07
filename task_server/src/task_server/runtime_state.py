"""跨重启保留的运行时开关。"""

from __future__ import annotations

from pathlib import Path

import structlog

log = structlog.get_logger(__name__)


class AutoMode:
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

    def __init__(self, state_file: Path | None = None) -> None:
        self._state_file = state_file
        self._enabled = False
        self._load()

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set(self, enabled: bool) -> bool:
        self._enabled = enabled
        self._save()
        log.info("自动批准开关", enabled=enabled)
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
            log.warning("自动批准仍处于打开状态（上次没关）")

    def _save(self) -> None:
        if self._state_file is None:
            return
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            self._state_file.write_text(
                "on" if self._enabled else "off", encoding="utf-8"
            )
        except OSError as exc:
            log.warning("保存自动批准开关失败，重启后会丢", error=str(exc))
