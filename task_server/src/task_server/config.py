# SPDX-License-Identifier: AGPL-3.0-only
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
    # Codex（2026-11-14）：会话选了「Codex (GPT)」时起的 codex 命令行。launchd 的 PATH 极简，
    # 裸名字找不到时会再看 /opt/homebrew/bin、/usr/local/bin（见 providers.resolve_codex_bin）。
    codex_bin: str = "codex"
    task_timeout_seconds: int = 900
    # 电话/App 这条线的模型不能跟着用户终端里的临时默认漂移：Agent SDK 每轮
    # 靠 resume= 续同一条会话，而恢复会话默认沿用它创建时的模型——用户在终端
    # 把默认切到过 Fable 5.1，那条会话就永远钉在 Fable 上，哪怕后来
    # ~/.claude/settings.json 早写回了别的模型，任务照样在
    # "Fable 5.1 requires usage credits" 上失败到死。显式传 model 能盖过被
    # resume 的会话原本的模型（CLI 文档实测确认），所以钉死在这里，不问
    # settings.json。留空 = 不传 --model，跟随用户当时的设置（不建议）。
    task_model: str = "opus"

    # Asterisk ARI，用于任务完成后回拨
    ari_url: str = "http://127.0.0.1:8088/ari"
    ari_user: str = "speech2agent"
    ari_password: str = ""
    sip_user_ext: str = "1000"

    # 安全边界：agent 只允许在这些目录下工作
    allowed_dirs: str = ""

    log_level: str = "INFO"

    # 文件改动展示里的敏感文件规则（2026-10-02，见 diffs.SensitiveRules）。
    # 逗号或分号分隔的 glob：不含 "/" 的比文件名，含 "/" 的比整条路径，不分大小写。
    # DIFF_SENSITIVE_PATTERNS 非空就**替换**默认规则；DIFF_SENSITIVE_EXTRA 追加。
    diff_sensitive_patterns: str = ""
    diff_sensitive_extra: str = ""

    @property
    def db_path(self) -> Path:
        p = Path(self.task_db_path)
        return p if p.is_absolute() else (REPO_ROOT / p).resolve()

    @property
    def allowed_dir_list(self) -> list[Path]:
        return [Path(d.strip()) for d in self.allowed_dirs.split(";") if d.strip()]


settings = Settings()
