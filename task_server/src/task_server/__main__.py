# SPDX-License-Identifier: AGPL-3.0-only
"""task-server 进程入口。

跑在 Windows 宿主机上 —— 它要 spawn ``claude`` CLI，而 Claude Code 装在那边，
直接操作 F: 盘下的项目也比跨 /mnt/f 快得多。
"""

from __future__ import annotations

import logging
import sys

import structlog
import uvicorn

from . import servicelog
from .access_requests import AccessRequests
from .allowlist import AllowList
from .api import ActiveProject, create_app, load_console_token
from .buildinfo import service_info
from .config import settings
from .diffs import SensitiveRules
from .executor import TaskExecutor
from .local_cli import LocalAgents
from .projects import Favorites, ProjectIndex
from .providers import CodexLogin, ProviderRegistry, system_key_store
from .runtime_state import build_switches
from .store import TaskStore
from .titles import TitleSources

log = structlog.get_logger(__name__)


def _log_stream():
    """日志往哪写。

    作为计划任务跑时用的是 pythonw.exe（没有控制台，所以不会被 logoff 的
    控制台关闭事件杀掉），而 pythonw 下 ``sys.stdout`` 是 None ——
    直接把它交给 basicConfig 会在启动瞬间抛异常，且因为没有控制台，
    这个异常谁也看不见，表现为"服务起不来但没有任何线索"。
    """
    if sys.stdout is not None:
        return sys.stdout
    path = settings.db_path.parent / "task-server.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    return open(path, "a", encoding="utf-8", buffering=1)


def _console_renderer() -> structlog.dev.ConsoleRenderer:
    """日志那一行怎么渲染。

    有标准输出时用 structlog 自己的默认：macOS / Linux 上带颜色（和以前写死 ``colors=True`` 一样）；
    Windows 上装了 colorama 才带。以前在 Windows 上也写死 ``colors=True``，没装 colorama 时 structlog
    直接抛 ``SystemError``，服务起不来——从源码跑时没露出来，是因为 pytest 顺带装了 colorama；
    安装包里只有运行时依赖，一启动就撞上（2026-12-11）。没有标准输出（pythonw）时日志进文件，不要颜色。
    """
    if sys.stdout is None:
        return structlog.dev.ConsoleRenderer(colors=False)
    return structlog.dev.ConsoleRenderer()


def configure_logging(level: str) -> None:
    logging.basicConfig(format="%(message)s", stream=_log_stream(), level=level.upper())
    for noisy in ("uvicorn.access", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    structlog.configure(
        logger_factory=structlog.stdlib.LoggerFactory(),
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="%H:%M:%S"),
            _console_renderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelName(level.upper())
        ),
        cache_logger_on_first_use=True,
    )


def main() -> None:
    # AHOY_LOG_FILE 设了（Ahoy.app 包里的 LaunchAgent）就自己写日志文件；没设照旧 stdout（2026-12-06）。
    servicelog.prepare_stdio()
    servicelog.redirect_from_env()
    configure_logging(settings.log_level)

    data_dir = settings.db_path.parent
    # 允许的文件夹（2026-11-28，选项目）：.env 的 ALLOWED_DIRS 只是「初始名单」，再加上 Mac 控制台
    # 管理的 data/allowed_dirs.json，改了立刻生效。两边都空 = **照样启动但锁着**：任何会话都建不了、
    # 任何任务都被拒，直到在 Mac 控制台里加一个文件夹。不再拒绝启动——否则全新安装永远没法
    # 打开控制台去加第一个文件夹；边界没有放宽（空名单什么都不放行）。
    allowlist = AllowList(data_dir / "allowed_dirs.json")
    allowed = allowlist.dirs()
    if not allowed:
        # 英文在前（2026-12-12）：全新安装第一次启动就会写这一行，Windows 窗口的失败卡片会引它。
        log.warning(
            "No allowed folders yet: no task can run until one is added in the Ahoy app on this computer "
            "/ 允许的文件夹为空：任务服务锁着，请在 Mac 控制台「允许的文件夹」里添加一个"
        )

    store = TaskStore(settings.db_path)
    # 用工厂而不是各自 new 一个：裸接线没法测，互斥就只在单测里成立，
    # 电话上完全不生效——这条坑 Task 1 就留下了，这里补上。
    auto, plan = build_switches(settings.db_path.parent)
    codex_login = CodexLogin(settings.codex_bin)
    executor = TaskExecutor(
        store,
        allowed_dirs=allowlist,
        claude_bin=settings.claude_bin,
        codex_bin=settings.codex_bin,
        task_model=settings.task_model,
        timeout_seconds=settings.task_timeout_seconds,
        auto_mode=auto,
        plan_mode=plan,
        sensitive=SensitiveRules.from_config(
            settings.diff_sensitive_patterns, settings.diff_sensitive_extra
        ),
        # 多接口（2026-11-05）：非机密配置在 data/providers.json，Key 在登录钥匙串
        # （Windows 上是凭据管理器，见 providers.system_key_store）。
        # Codex（2026-11-14）：本机 codex login 的状态只看 `codex login status`，不读凭据。
        providers=ProviderRegistry(
            settings.db_path.parent / "providers.json",
            system_key_store(),
            codex_login=codex_login,
            # 2026-11-15：Claude / Codex 的命令行自动找、登录状态、一键「连接」（local_cli.py）。
            local=LocalAgents(
                claude_bin=settings.claude_bin,
                codex_bin=settings.codex_bin,
                codex_state=codex_login.state,
                codex_forget=codex_login.forget,
            ),
        ),
        # 会话标题用概括出来的那个（2026-11-08，见 titles.py）。
        titles=TitleSources(),
    )
    active = ActiveProject(data_dir / "active_project.txt", allowlist)
    app = create_app(
        store,
        executor,
        active,
        allowlist=allowlist,
        projects=ProjectIndex(store, allowlist, Favorites(data_dir / "project_favorites.json")),
        access=AccessRequests(allowlist, executor.bus),
        # Mac 控制台读这个文件拿口令（0600）；网关不读。
        console_token=load_console_token(data_dir / "console_token"),
    )

    log.info(
        "启动 task-server",
        **service_info(),
        host=settings.task_server_host,
        port=settings.task_server_port,
        allowed_dirs=[str(p) for p in allowed],
    )
    uvicorn.run(
        app,
        host=settings.task_server_host,
        port=settings.task_server_port,
        log_config=None,
    )


if __name__ == "__main__":
    main()
