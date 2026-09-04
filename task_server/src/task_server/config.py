"""task-server 配置。所有值来自进程环境变量或仓库根目录的 .env。"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


def _repo_root() -> Path:
    override = os.environ.get("SPEECH2AGENT_ROOT")
    if override:
        return Path(override)
    for parent in Path(__file__).resolve().parents:
        if (parent / ".env.example").exists():
            return parent
    return Path.cwd()


REPO_ROOT = _repo_root()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    task_server_host: str = "0.0.0.0"
    task_server_port: int = 8091

    task_db_path: str = "./data/tasks.db"
    # Agent SDK 自带一份 CLI，留空就用它。这台机器上 /opt/homebrew/bin/claude
    # 是已登录的那一个，所以默认还是指向系统里的 claude（见 runner.resolve_cli_path）。
    claude_bin: str = "claude"
    task_timeout_seconds: int = 900

    # Asterisk ARI，用于任务完成后回拨
    ari_url: str = "http://127.0.0.1:8088/ari"
    ari_user: str = "speech2agent"
    ari_password: str = ""
    sip_user_ext: str = "1000"

    # 安全边界：agent 只允许在这些目录下工作
    allowed_dirs: str = ""

    log_level: str = "INFO"

    @property
    def db_path(self) -> Path:
        p = Path(self.task_db_path)
        return p if p.is_absolute() else (REPO_ROOT / p).resolve()

    @property
    def allowed_dir_list(self) -> list[Path]:
        return [Path(d.strip()) for d in self.allowed_dirs.split(";") if d.strip()]


settings = Settings()
