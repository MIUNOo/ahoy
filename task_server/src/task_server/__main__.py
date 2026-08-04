"""task-server 进程入口。

跑在 Windows 宿主机上 —— 它要 spawn ``claude`` CLI，而 Claude Code 装在那边，
直接操作 F: 盘下的项目也比跨 /mnt/f 快得多。
"""

from __future__ import annotations

import logging
import sys

import structlog
import uvicorn

from .api import ActiveProject, create_app
from .config import settings
from .executor import TaskExecutor
from .store import TaskStore

log = structlog.get_logger(__name__)


def configure_logging(level: str) -> None:
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=level.upper())
    for noisy in ("uvicorn.access", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="%H:%M:%S"),
            structlog.dev.ConsoleRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelName(level.upper())
        ),
        cache_logger_on_first_use=True,
    )


def main() -> None:
    configure_logging(settings.log_level)

    allowed = settings.allowed_dir_list
    if not allowed:
        log.error("未配置 ALLOWED_DIRS，拒绝启动 —— 不设边界等于把 shell 挂在电话线上")
        raise SystemExit(1)

    store = TaskStore(settings.db_path)
    executor = TaskExecutor(
        store,
        allowed_dirs=allowed,
        claude_bin=settings.claude_bin,
        timeout_seconds=settings.task_timeout_seconds,
    )
    active = ActiveProject(settings.db_path.parent / "active_project.txt")
    app = create_app(store, executor, active)

    log.info(
        "启动 task-server",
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
