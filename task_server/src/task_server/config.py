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
    # 用哪个 claude / codex 命令行。2026-11-15 起**不用配**：默认名字交给 local_cli.discover
    # 自动找（PATH、Homebrew、~/.local/bin、npm 全局、nvm、volta、bun、桌面 App 自带的）。
    # 只有想钉死某一个时才在 .env 里写绝对路径；写了但不存在会直接报错，不会悄悄换一个。
    # （Agent SDK 自带的那份 CLI 没登录，所以 claude 这里不留空。）
    claude_bin: str = "claude"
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
    # 日志里记不记对话内容（2026-11-30，开源前）：派给 agent 的指令、会话标题、agent 的提问。
    # 默认不记，只记长度（`<hidden, 42 chars>`），见 :mod:`task_server.logredact`。
    # 和网关共用 .env 里同一个 LOG_CONVERSATION。
    log_conversation: bool = False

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
