# SPDX-License-Identifier: AGPL-3.0-only
"""会话标题：用「概括出来的」那个，不用首条指令截一截（2026-11-08）。

以前会话标题就是 :func:`task_server.store.auto_title`——首条指令的前 30 个字。
App 列表里一排「帮我看一下这个目录下面有哪些文件然后……」，认不出哪个是哪个。

标题从两个地方来：

1. **Claude Code 自己起的**（``aiTitle``）。CLI 在每段对话的第一句话发出去时，顺手
   用小模型起一个短标题，写进它那份会话 jsonl（``{"type":"ai-title",...}``）。
   SDK 的 :func:`claude_agent_sdk.get_session_info` 读得到（``custom_title``：用户在
   终端里 ``/rename`` 过的优先，其次就是它）。只读文件头尾，几毫秒。
2. **第三方接口的会话自己起**。CLI 起标题的那个请求带 ``output_format=json_schema``
   （结构化输出），Kimi / DeepSeek 这些兼容接口不认 → CLI 静默放弃，jsonl 里就没有
   ``ai-title``（实测 Kimi 会话一条都没有）。这种会话由我们拿这家的**小模型**发一个
   最普通的 ``/v1/messages`` 请求（不要 JSON，只要一行字），和 [测试] 按钮走同一个口子。

谁用：:class:`task_server.executor.TaskExecutor` 每一轮收场后在后台读（CLI 写标题是
异步的，读不到隔几秒再读一次；Claude 会话只跟 CLI 的标题走，不自己起；第三方会话每个
只起一次，2026-11-09），拿到了就写回 ``sessions.title``（``title_source = 'ai'``）并推一条会话事件——App 列表和会话页
标题当场跟着变。用户自己起的名字（``title_source = 'user'``）永远不动。
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import structlog

from .store import TITLE_MAX_CHARS

log = structlog.get_logger(__name__)

# 起标题请求的超时。在后台跑，慢一点没人等，但也别挂着不放。
GENERATE_TIMEOUT_SECONDS = 30.0
# 喂给小模型的首条指令最多多少字。起个标题用不着整篇。
PROMPT_MAX_CHARS = 2000

TITLE_SYSTEM_PROMPT = (
    "你给一段编程助手的对话起标题。根据用户发给助手的第一条指令，写一个简短的标题，"
    "概括这件事要做什么。用指令本身的语言：中文不超过 15 个字，英文不超过 6 个词。"
    "代码里的名字、文件名照原样保留。只输出标题本身——不加引号、书名号、句号，不解释。"
)

# 模型爱加的包装：引号、书名号、「标题：」前缀、结尾的句号。
_WRAPPERS = "\"'“”‘’「」『』《》`*#"
_PREFIX = re.compile(r"^(标题|会话标题|title)\s*[:：]\s*", re.I)
_TRAILING = re.compile(r"[。．.!！?？,，;；:：\s]+$")


def clean_title(raw: str | None) -> str | None:
    """把模型 / CLI 给的标题收拾成一行能放进列表的字。收拾完是空的就当没有。"""
    if not raw:
        return None
    line = next((part.strip() for part in raw.splitlines() if part.strip()), "")
    line = _PREFIX.sub("", line).strip()
    # 「xx」。 这种：句号在引号外面，引号里面还可能再有一个——剥到不再变为止。
    while True:
        stripped = _TRAILING.sub("", line.strip().strip(_WRAPPERS).strip())
        if stripped == line:
            break
        line = stripped
    line = " ".join(line.split())
    if not line:
        return None
    return line[:TITLE_MAX_CHARS]


def read_cli_title(claude_session_id: str, workdir: str) -> str | None:
    """Claude Code 给这段对话起的标题（读它的会话 jsonl）。没有 / 读不了 → None。

    阻塞读文件：调用方放到线程里跑。只认 ``custom_title``（aiTitle / 用户 rename）——
    ``summary`` 在没有标题时回落成首条 prompt，那正是我们不想要的。
    """
    try:
        from claude_agent_sdk import get_session_info

        info = get_session_info(claude_session_id, directory=workdir)
    except Exception:  # SDK 版本不对、文件坏了：没有标题而已，别让收场失败
        log.warning("读 Claude Code 的会话标题失败", exc_info=True)
        return None
    if info is None:
        return None
    return clean_title(info.custom_title)


def _text_of(body: Any) -> str:
    """``/v1/messages`` 响应里的文字块拼起来（思考块之类的跳过）。"""
    if not isinstance(body, dict):
        return ""
    parts = []
    for block in body.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
    return "".join(parts)


async def generate_title(launch, instruction: str, *, transport=None) -> str | None:
    """拿这家第三方接口的小模型给一条指令起标题。失败一律 None（标题不是要紧事）。

    ``launch`` 是 :class:`task_server.providers.Launch`：地址、Key 都在它的 env 里，
    Key 只进请求头，不进日志。
    """
    import httpx

    env = launch.env
    base_url = env.get("ANTHROPIC_BASE_URL") or launch.provider.base_url
    key = env.get("ANTHROPIC_AUTH_TOKEN") or ""
    model = (env.get("ANTHROPIC_SMALL_FAST_MODEL") or launch.model or "").split("[", 1)[0]
    text = instruction.strip()[:PROMPT_MAX_CHARS]
    if not base_url or not key or not model or not text:
        return None
    headers = {
        "authorization": f"Bearer {key}",
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    body = {
        "model": model,
        # 有的家默认带思考，思考也吃 max_tokens：给宽一点，标题本身才十几个字。
        "max_tokens": 512,
        "system": TITLE_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": f"第一条指令：\n{text}"}],
    }
    url = f"{base_url.rstrip('/')}/v1/messages"
    try:
        async with httpx.AsyncClient(
            timeout=GENERATE_TIMEOUT_SECONDS, transport=transport
        ) as http:
            response = await http.post(url, headers=headers, json=body)
    except httpx.HTTPError as exc:
        log.info("起会话标题：连不上", provider=launch.provider.id, error=exc.__class__.__name__)
        return None
    if response.status_code >= 400:
        log.info("起会话标题：接口报错", provider=launch.provider.id, status=response.status_code)
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    return clean_title(_text_of(payload))


@dataclass(frozen=True, slots=True)
class TitleSources:
    """执行器从哪拿标题。线上就是上面两个函数；测试换成假的（不读 ~/.claude、不联网）。"""

    read_cli: Callable[[str, str], str | None] = read_cli_title
    generate: Callable[..., Awaitable[str | None]] = generate_title


__all__ = [
    "TITLE_SYSTEM_PROMPT",
    "TitleSources",
    "clean_title",
    "generate_title",
    "read_cli_title",
]
