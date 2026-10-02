"""文件改动的 diff：工具执行前后各读一次文件，算出带真实行号的改动。

用户要在手机上看「agent 到底改了什么」（2026-10-02）。Edit 工具的入参只有
``old_string`` / ``new_string``，没有行号，替换的是第几处也不知道——照着入参
拼出来的 diff 是猜的。所以这里不看入参，看文件：

- ``PreToolUse`` hook 里读一次（**之前**），按 ``tool_use_id`` 记下来；
- ``PostToolUse`` hook 里再读一次（**之后**），两份一比就是真实的 unified diff，
  行号、hunk 都是文件里的真位置。PostToolUse 只在工具成功时才来，被拒绝、
  执行失败、被打断的那几次自然没有 diff。
- 工具结果回到消息流时才把 diff 发出去（``settle``）：失败的结果（``is_error``）
  直接丢掉快照。万一某个 CLI 版本没发 PostToolUse，``settle`` 在成功的结果上
  现读一次兜底。

**线上只走摘要**。transcript 事件 ``file_diff`` 里是文件名、``+/−``、前十几行
预览；完整 diff 存在 ``file_diffs`` 表里，App 点「全屏查看」时才按 ``diff_id``
取（``GET /sessions/{id}/diffs/{diff_id}``）。

**敏感文件**（:class:`SensitiveRules`）：只报「改了几行」，内容一个字都不出
这台机器——不进预览、不进 ``file_diffs`` 表、也不进 tool_use 的入参和
tool_result 的正文（见 :func:`redact_input` 和 runner 里的处理）。

一行 diff 的线上形状是一个四元数组（比对象省一半字节，几千行的 diff 差得出来）::

    [kind, old_no, new_no, text]

``kind``：``" "`` 上下文、``"+"`` 新增、``"-"`` 删除、``"@"`` hunk 分隔（此时
``old_no`` / ``new_no`` 是这一段的起始行号，``text`` 是标签——notebook 是
「cell 3」，普通文件为空）。删除行 ``new_no`` 为 null，新增行 ``old_no`` 为 null。
"""

from __future__ import annotations

import difflib
import fnmatch
import json
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog

log = structlog.get_logger(__name__)

# ── 上限 ────────────────────────────────────────────────

# 完整 diff 里每个 hunk 带几行上下文。和 git 默认一致。
CONTEXT_LINES = 3
# 预览只带一行上下文：手机上原地展开那十几行要尽量留给真改动。
PREVIEW_CONTEXT = 1
# 预览最多几行（含 hunk 分隔）。
PREVIEW_ROWS = 14
# 预览里单行最多几个字：一行压缩过的 JS 能有几万字，预览只要认得出是哪一行。
PREVIEW_LINE_CHARS = 240
# 文件超过这么大就不读内容、不算 diff，只报大小变化。
MAX_FILE_BYTES = 1_000_000
# 完整 diff 的上限。WS 单帧要留在 1MB 以内（URLSessionWebSocketTask 默认上限），
# 几千行已经远超手机上会看的量。
MAX_ROWS = 4000
MAX_LINE_CHARS = 1000
MAX_DIFF_CHARS = 400_000
# 行数超过这个就让 difflib 开 autojunk——不开时最坏是平方级。
_AUTOJUNK_LINES = 4000

HIDDEN_TEXT = "（敏感文件，内容已隐藏）"

# ── 敏感文件 ────────────────────────────────────────────

# 默认规则。不含 "/" 的规则比文件名（不分大小写），含 "/" 的比整条路径。
#
# 用户原话里举了 ``*key*``，这里刻意收窄成几种「key 是名字的一段」的写法：
# 裸 ``*key*`` 会把 ``keyboard.swift``、``monkey_patch.py`` 都藏起来——藏错一个
# 普通源码文件，用户就看不到它的改动，而那正是这个功能要给他看的东西。
DEFAULT_SENSITIVE_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.env",
    ".envrc",
    "*.pem",
    "*.key",
    "*.p8",
    "*.p12",
    "*.pfx",
    "*.keystore",
    "*.jks",
    "*.mobileprovision",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    "*_key",
    "*_key.*",
    "*-key",
    "*-key.*",
    "*apikey*",
    "*api_key*",
    "*api-key*",
    "*secret*",
    "*credential*",
    "*password*",
    "*token*.json",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    "local.xcconfig",
    "*/.ssh/*",
    "*/.aws/*",
    "*/.gnupg/*",
)

# 模板文件不算敏感：``.env.example`` 就是给人看的，藏起来反而碍事。
SAFE_SUFFIXES: tuple[str, ...] = (".example", ".sample", ".template", ".dist")


def parse_patterns(text: str) -> tuple[str, ...]:
    """把配置里的一串规则（逗号或分号分隔）拆成元组。"""
    parts = text.replace(";", ",").split(",")
    return tuple(p.strip() for p in parts if p.strip())


@dataclass(frozen=True, slots=True)
class SensitiveRules:
    patterns: tuple[str, ...] = DEFAULT_SENSITIVE_PATTERNS

    @classmethod
    def from_config(cls, override: str = "", extra: str = "") -> SensitiveRules:
        """``override`` 非空就整个替换默认规则，``extra`` 追加在后面。"""
        base = parse_patterns(override) if override.strip() else DEFAULT_SENSITIVE_PATTERNS
        return cls(patterns=base + parse_patterns(extra))

    def matches(self, path: str | Path) -> bool:
        text = str(path).replace("\\", "/")
        lowered = text.lower()
        name = lowered.rsplit("/", 1)[-1]
        if name.endswith(SAFE_SUFFIXES):
            return False
        for pattern in self.patterns:
            p = pattern.lower()
            if "/" in p:
                if fnmatch.fnmatchcase(lowered, p):
                    return True
            elif fnmatch.fnmatchcase(name, p):
                return True
        return False


# 带路径的工具 → 入参里哪个键是路径。NotebookEdit 用的是 notebook_path。
PATH_KEYS = ("file_path", "notebook_path")
# 会改文件的工具。和 policy.WRITING_TOOLS 一致，单列一份免得循环引用。
DIFF_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit"})
# 这些入参键里装的是文件内容，敏感文件要把它们换掉。
_CONTENT_KEYS = ("old_string", "new_string", "content", "new_source", "edits")


def target_path(tool_input: dict[str, Any]) -> str | None:
    for key in PATH_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def redact_input(tool_input: dict[str, Any], rules: SensitiveRules) -> dict[str, Any]:
    """敏感文件的工具入参：路径留着，内容换成一句「已隐藏」。

    不是敏感文件就原样返回（同一个对象，不拷贝）。
    """
    path = target_path(tool_input)
    if path is None or not rules.matches(path):
        return tool_input
    cleaned = dict(tool_input)
    for key in _CONTENT_KEYS:
        if key in cleaned:
            cleaned[key] = HIDDEN_TEXT
    return cleaned


# ── 快照 ────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Snapshot:
    exists: bool
    data: bytes | None = None
    size: int = 0
    too_large: bool = False


MISSING = Snapshot(exists=False)


def take_snapshot(path: str | Path) -> Snapshot:
    p = Path(path)
    try:
        if not p.is_file():
            return MISSING
        size = p.stat().st_size
        if size > MAX_FILE_BYTES:
            return Snapshot(exists=True, size=size, too_large=True)
        data = p.read_bytes()
        return Snapshot(exists=True, data=data, size=len(data))
    except OSError:
        log.debug("读快照失败", path=str(path), exc_info=True)
        return MISSING


def _decode(snapshot: Snapshot) -> str | None:
    """文本内容；二进制返回 None。不存在的文件当空文本。"""
    if not snapshot.exists:
        return ""
    data = snapshot.data or b""
    if b"\x00" in data[:8192]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


# ── 算 diff ─────────────────────────────────────────────

Row = list  # [kind, old_no, new_no, text]


@dataclass(slots=True)
class DiffBody:
    """两份文本比出来的东西。"""

    added: int = 0
    removed: int = 0
    rows: list[Row] = field(default_factory=list)
    preview: list[Row] = field(default_factory=list)
    preview_more: int = 0
    truncated: bool = False
    omitted_rows: int = 0
    cells: list[str] = field(default_factory=list)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass(frozen=True, slots=True)
class _Line:
    text: str
    # notebook 用：这一行属于哪个 cell、是 cell 里第几行（cell 标题行为 0）
    label: str = ""
    no: int | None = None


def _plain_lines(text: str) -> list[_Line]:
    return [_Line(t) for t in text.splitlines()]


def _notebook_lines(text: str) -> list[_Line] | None:
    """把 .ipynb 摊成「每个 cell 一段」的文本。输出（outputs）不看，只看源码。"""
    if not text.strip():
        return []
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    cells = doc.get("cells") if isinstance(doc, dict) else None
    if not isinstance(cells, list):
        return None
    lines: list[_Line] = []
    for index, cell in enumerate(cells):
        if not isinstance(cell, dict):
            continue
        label = f"cell {index + 1}"
        kind = cell.get("cell_type") or "?"
        lines.append(_Line(f"# ── {label} · {kind} ──", label, None))
        source = cell.get("source") or ""
        if isinstance(source, list):
            source = "".join(str(s) for s in source)
        for no, line in enumerate(str(source).splitlines(), start=1):
            lines.append(_Line(line, label, no))
    return lines


def _number(lines: list[_Line], index: int, notebook: bool) -> int | None:
    if notebook:
        return lines[index].no
    return index + 1


def _rows(
    a: list[_Line],
    b: list[_Line],
    groups: Iterable[list[tuple[str, int, int, int, int]]],
    notebook: bool,
    line_limit: int,
) -> list[Row]:
    rows: list[Row] = []
    for group in groups:
        _, i1, _, j1, _ = group[0]
        if notebook:
            # notebook 的行号是 cell 内的，分隔条报的是「第几个 cell」：取这一段
            # 里第一处真改动所在的 cell（开头那几行上下文可能还在上一个 cell）。
            label = ""
            for tag, ci1, ci2, cj1, cj2 in group:
                if tag != "equal":
                    changed = b[cj1:cj2] + a[ci1:ci2]
                    label = changed[0].label if changed else ""
                    break
            rows.append(["@", None, None, label])
        else:
            rows.append(["@", i1 + 1, j1 + 1, ""])
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                for i, j in zip(range(i1, i2), range(j1, j2), strict=True):
                    rows.append(
                        [" ", _number(a, i, notebook), _number(b, j, notebook),
                         _clip(b[j].text, line_limit)]
                    )
                continue
            if tag in ("replace", "delete"):
                for i in range(i1, i2):
                    rows.append(["-", _number(a, i, notebook), None, _clip(a[i].text, line_limit)])
            if tag in ("replace", "insert"):
                for j in range(j1, j2):
                    rows.append(["+", None, _number(b, j, notebook), _clip(b[j].text, line_limit)])
    return rows


def diff_texts(before: str, after: str, *, notebook: bool = False) -> DiffBody:
    """两段文本 → :class:`DiffBody`（完整行 + 预览 + 计数）。"""
    a = b = None
    if notebook:
        a, b = _notebook_lines(before), _notebook_lines(after)
    if a is None or b is None:
        notebook = False
        a, b = _plain_lines(before), _plain_lines(after)

    matcher = difflib.SequenceMatcher(
        None,
        [line.text for line in a],
        [line.text for line in b],
        autojunk=len(a) + len(b) > _AUTOJUNK_LINES,
    )
    body = DiffBody()
    cells: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            body.removed += i2 - i1
        if tag in ("replace", "insert"):
            body.added += j2 - j1
        if notebook and tag != "equal":
            for line in a[i1:i2] + b[j1:j2]:
                if line.label and line.label not in cells:
                    cells.append(line.label)
    body.cells = cells

    full = _rows(a, b, matcher.get_grouped_opcodes(CONTEXT_LINES), notebook, MAX_LINE_CHARS)
    kept: list[Row] = []
    chars = 0
    for row in full:
        if len(kept) >= MAX_ROWS or chars + len(row[3]) > MAX_DIFF_CHARS:
            body.truncated = True
            body.omitted_rows = len(full) - len(kept)
            break
        kept.append(row)
        chars += len(row[3])
    body.rows = kept

    preview = _rows(
        a, b, matcher.get_grouped_opcodes(PREVIEW_CONTEXT), notebook, PREVIEW_LINE_CHARS
    )[:PREVIEW_ROWS]
    body.preview = preview
    shown = sum(1 for row in preview if row[0] in ("+", "-"))
    body.preview_more = max(0, body.added + body.removed - shown)
    return body


# ── 一次改动 ────────────────────────────────────────────


@dataclass(slots=True)
class FileDiff:
    """一次改动：``summary`` 是线上的事件正文，``rows`` 是要存起来按需取的完整 diff。

    ``rows is None`` 表示没有可看的完整 diff（敏感、二进制、太大）。
    """

    diff_id: str
    summary: dict[str, Any]
    rows: list[Row] | None


def _display_path(path: str, workdir: Path | None) -> str:
    p = Path(path)
    if workdir is not None:
        try:
            return str(p.resolve().relative_to(workdir.resolve()))
        except (ValueError, OSError):
            pass
        try:
            return str(p.relative_to(workdir))
        except ValueError:
            pass
    return str(p)


def build_diff(
    path: str,
    before: Snapshot,
    after: Snapshot,
    *,
    workdir: Path | None,
    rules: SensitiveRules,
    tool: str = "",
    tool_use_id: str | None = None,
) -> FileDiff | None:
    """前后两份快照 → 一次改动。没变化返回 None。"""
    if before.exists == after.exists and before.data == after.data and before.size == after.size:
        if not (before.too_large or after.too_large):
            return None
    display = _display_path(path, workdir)
    name = display.rsplit("/", 1)[-1]
    directory = display[: -len(name)] if len(display) > len(name) else ""
    if not before.exists:
        change = "created"
    elif not after.exists:
        change = "deleted"
    else:
        change = "modified"

    summary: dict[str, Any] = {
        "diff_id": uuid.uuid4().hex[:16],
        "tool": tool,
        "tool_use_id": tool_use_id,
        "path": display,
        "name": name,
        "dir": directory,
        "change": change,
        "added": 0,
        "removed": 0,
        "sensitive": False,
        "binary": False,
        "too_large": False,
        "truncated": False,
        "notebook": False,
        "preview": [],
        "preview_more": 0,
        "has_full": False,
        "size_before": before.size,
        "size_after": after.size,
    }

    if before.too_large or after.too_large:
        summary["too_large"] = True
        return FileDiff(summary["diff_id"], summary, None)

    old, new = _decode(before), _decode(after)
    if old is None or new is None:
        summary["binary"] = True
        return FileDiff(summary["diff_id"], summary, None)
    if old == new:
        return None

    notebook = name.lower().endswith(".ipynb")
    body = diff_texts(old, new, notebook=notebook)
    summary["added"] = body.added
    summary["removed"] = body.removed
    if notebook and body.cells:
        summary["notebook"] = True
        summary["cells"] = body.cells

    if rules.matches(path):
        # 只留计数。预览、完整行、cell 名都不出去。
        summary["sensitive"] = True
        summary.pop("cells", None)
        summary["notebook"] = False
        return FileDiff(summary["diff_id"], summary, None)

    summary["preview"] = body.preview
    summary["preview_more"] = body.preview_more
    summary["truncated"] = body.truncated
    if body.truncated:
        summary["omitted_rows"] = body.omitted_rows
    summary["has_full"] = True
    return FileDiff(summary["diff_id"], summary, body.rows)


# ── 一轮任务里的跟踪 ────────────────────────────────────


@dataclass(slots=True)
class _Pending:
    path: str
    tool: str
    before: Snapshot
    diff: FileDiff | None = None
    after_taken: bool = False


class DiffTracker:
    """一轮任务里的所有文件改动。

    ``before`` / ``after`` 由 hook 调，``settle`` 由消息泵在工具结果到达时调，
    ``summary`` 在这一轮结束后调一次，给出「本次改动」的净结果。

    汇总**按文件合并、算净改动**：第一次改之前的样子 vs 这一轮结束时的样子。
    用户问的是「这次一共改了什么」，同一个文件先加三行再删两行，他要看的是
    最后多了一行，不是两段互相抵消的过程（过程在 transcript 里逐条都有）。
    改了又改回原样的文件不进汇总。
    """

    def __init__(self, workdir: Path | None, rules: SensitiveRules | None = None) -> None:
        self._workdir = workdir
        self._rules = rules or SensitiveRules()
        self._pending: dict[str, _Pending] = {}
        # 路径 → 这一轮第一次改它之前的样子
        self._first: dict[str, Snapshot] = {}
        self._edits: dict[str, int] = {}

    @property
    def rules(self) -> SensitiveRules:
        return self._rules

    def _key(self, path: str) -> str:
        p = Path(path)
        if not p.is_absolute() and self._workdir is not None:
            p = self._workdir / p
        return str(p)

    def before(self, tool_use_id: str | None, tool_name: str, tool_input: dict[str, Any]) -> None:
        if not tool_use_id or tool_name not in DIFF_TOOLS:
            return
        path = target_path(tool_input)
        if path is None:
            return
        key = self._key(path)
        self._pending[tool_use_id] = _Pending(key, tool_name, take_snapshot(key))

    def after(self, tool_use_id: str | None) -> None:
        pending = self._pending.get(tool_use_id or "")
        if pending is None or pending.after_taken:
            return
        pending.after_taken = True
        after = take_snapshot(pending.path)
        pending.diff = build_diff(
            pending.path,
            pending.before,
            after,
            workdir=self._workdir,
            rules=self._rules,
            tool=pending.tool,
            tool_use_id=tool_use_id,
        )
        if pending.diff is not None:
            self._first.setdefault(pending.path, pending.before)
            self._edits[pending.path] = self._edits.get(pending.path, 0) + 1

    def settle(self, tool_use_id: str | None, ok: bool) -> FileDiff | None:
        """工具结果到了：成功就交出这次的 diff，失败就把快照扔掉。"""
        pending = self._pending.pop(tool_use_id or "", None)
        if pending is None or not ok:
            return None
        if not pending.after_taken:
            # PostToolUse 没来（不该发生，兜底）：现在读。
            self._pending[tool_use_id or ""] = pending
            self.after(tool_use_id)
            self._pending.pop(tool_use_id or "", None)
        return pending.diff

    def leftovers(self) -> list[FileDiff]:
        """PostToolUse 已经来过、工具结果却没等到（这一轮被掐断）的那些改动。

        文件确实被改了，不报就等于瞒着。
        """
        found = [p.diff for p in self._pending.values() if p.after_taken and p.diff is not None]
        self._pending.clear()
        return found

    def summary(self) -> tuple[dict[str, Any], list[FileDiff]] | None:
        """这一轮的净改动：``(change_summary 事件正文, 每个文件的净 diff)``。"""
        files: list[dict[str, Any]] = []
        diffs: list[FileDiff] = []
        for path, first in self._first.items():
            diff = build_diff(
                path, first, take_snapshot(path), workdir=self._workdir, rules=self._rules
            )
            if diff is None:
                continue  # 改回原样了
            s = diff.summary
            files.append(
                {
                    "diff_id": s["diff_id"],
                    "path": s["path"],
                    "name": s["name"],
                    "dir": s["dir"],
                    "change": s["change"],
                    "added": s["added"],
                    "removed": s["removed"],
                    "sensitive": s["sensitive"],
                    "binary": s["binary"],
                    "too_large": s["too_large"],
                    "has_full": s["has_full"],
                    "edits": self._edits.get(path, 1),
                }
            )
            diffs.append(diff)
        if not files:
            return None
        payload = {
            "files": files,
            "added": sum(f["added"] for f in files),
            "removed": sum(f["removed"] for f in files),
        }
        return payload, diffs

    # ── SDK hook ──────────────────────────────────────

    async def pre_hook(self, input_data: dict[str, Any], tool_use_id: Any, context: Any):
        try:
            self.before(
                tool_use_id or input_data.get("tool_use_id"),
                input_data.get("tool_name") or "",
                input_data.get("tool_input") or {},
            )
        except Exception:  # 记 diff 失败不能拖垮工具调用
            log.warning("记改动前快照失败", exc_info=True)
        return {}

    async def post_hook(self, input_data: dict[str, Any], tool_use_id: Any, context: Any):
        try:
            self.after(tool_use_id or input_data.get("tool_use_id"))
        except Exception:
            log.warning("算 diff 失败", exc_info=True)
        return {}
