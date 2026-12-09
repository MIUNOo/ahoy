# SPDX-License-Identifier: AGPL-3.0-only
"""Windows 上的命令审查（2026-12-09，Windows 移植第一期）。

:mod:`task_server.policy` 的红线正则、``codex_runner`` 的外壳拆包都按 POSIX shell 的写法来；Windows 上
agent 发出来的可能是 PowerShell 或 cmd 的命令。第一期**不做完整的 PowerShell 解析**，只保证两件事：

1. **红线**（:func:`find_red_lines`）：明显毁东西的 Windows 写法直接拒绝，自动批准也批不掉——

   - 磁盘：``format X:``、``diskpart``、``Format-Volume`` / ``Clear-Disk`` / ``Initialize-Disk`` /
     ``Remove-Partition``、``bcdedit``、``vssadmin delete``、``wbadmin delete``、``cipher /w``；
   - 关机重启：``Stop-Computer``、``Restart-Computer``（``shutdown`` 在通用红线里）；
   - 注册表：``reg delete``、对 ``HKLM:`` / ``HKCU:`` 等的 ``Remove-Item`` / ``Remove-ItemProperty``；
   - 递归删除大范围目录：``Remove-Item``（及别名 ``rm`` / ``ri`` / ``del`` / ``erase`` / ``rd`` / ``rmdir``）
     带 ``-Recurse``（或 Git Bash 的 ``rm -rf``），目标是盘符根、盘符下的顶层目录、系统目录、
     用户目录（到「文档」那一层）、``..``、``~``、``$env:USERPROFILE`` 这类；
   - cmd 的 ``rd /s /q``（不看目标）、``rd /s`` 大范围目录、``del /s``（不看目标）；
   - 改系统目录的权限：``takeown`` / ``icacls`` / ``cacls`` / ``Set-Acl`` 指向上面那些大范围目录；
   - 下载了直接执行：``iex`` / ``Invoke-Expression`` 和下载命令出现在同一条里，``curl … | powershell``，
     ``mshta http…``、``regsvr32 /i:http…``；
   - 看不出要做什么的：``powershell -EncodedCommand``（含各种缩写）、``FromBase64String`` 配 ``iex``；
   - 关系统防护：``Set-MpPreference -Disable…``、``netsh advfirewall … state off``。

2. **拿不准就问人**（:func:`unwrap`、:func:`plain`）：Codex 那条线上，自动放行只留给
   「拆得开外壳、里面是一条不带任何元字符、不带绝对路径和 ``..`` 的命令，并且命中白名单规则」
   这一种；别的一律落到「要用户批准」。Codex 自己说「这条只读」的结论在 Windows 上不采信。

**没覆盖的**（都落在「要用户批准」里，不会被自动放行，但也不会被红线拦下）：通过变量、别名、
脚本文件、.NET 方法（``[IO.Directory]::Delete``）、WMI / CIM、``Start-Process`` 间接做的破坏；
字符串拼接或转义（反引号、``^``）绕开关键字；PowerShell 的参数绑定细节。红线是兜底，不是沙箱。
"""

from __future__ import annotations

import re

# ── 分词 ────────────────────────────────────────────────

_TOKEN = re.compile(r'"[^"]*"|\'[^\']*\'|[^\s"\']+(?:"[^"]*"|\'[^\']*\')?|\S+')
_SEPARATORS = frozenset(";&|\n\r(){}")
MAX_NESTING = 3


def segments(text: str) -> list[str]:
    """按 ``;``、``&``、``|``、换行、括号切成一条条命令；引号里的不切。"""
    out: list[str] = []
    current: list[str] = []
    quote = ""
    for ch in text or "":
        if quote:
            current.append(ch)
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
            current.append(ch)
        elif ch in _SEPARATORS:
            out.append("".join(current))
            current = []
        else:
            current.append(ch)
    out.append("".join(current))
    return [seg for seg in out if seg.strip()]


def tokens(text: str) -> list[str]:
    """按空白切，引号里的算一个词。引号本身留着（调用方自己去）。"""
    return _TOKEN.findall(text or "")


def _bare(token: str) -> str:
    return token.strip().strip("\"'").strip()


def _command_name(token: str) -> str:
    """``"C:\\Windows\\System32\\cmd.exe"`` → ``cmd``。"""
    name = _bare(token).replace("/", "\\").rsplit("\\", 1)[-1].lower()
    for ext in (".exe", ".com", ".cmd", ".bat"):
        if name.endswith(ext):
            return name[: -len(ext)]
    return name


# ── 大范围目录 ──────────────────────────────────────────

_SYSTEM_VARS = (
    "systemroot", "windir", "programfiles", "programfiles(x86)", "programw6432", "programdata",
    "allusersprofile", "systemdrive", "homedrive", "commonprogramfiles", "public",
)
_PROFILE_VARS = ("userprofile", "homepath", "home", "appdata", "localappdata", "onedrive")
_SYSTEM_TOP = frozenset({
    "windows", "program files", "program files (x86)", "programdata", "$recycle.bin",
    "system volume information", "recovery", "boot", "efi", "documents and settings",
})
_VAR = re.compile(
    r"^(?:\$env:|\$\{env:|%|\$\{?)(?P<name>[a-z_()0-9]+)(?:\}|%)?(?P<rest>.*)$", re.I
)


def _rest_parts(rest: str) -> list[str]:
    return [p for p in rest.replace("/", "\\").split("\\") if p and p != "*" and p != "."]


def broad_target(token: str) -> bool:
    """命令里的一个参数是不是「大范围目录」。只看字面，宁可多认。"""
    text = _bare(token)
    if not text or text.startswith("-"):
        return False
    low = text.lower().replace("/", "\\")
    if low in ("\\", "\\*", "~", "~\\", "~\\*", "*:", "..") or low.startswith("..\\"):
        return True
    if low.startswith(("\\\\?\\", "\\\\.\\")):
        return True  # 设备路径：看不懂就当它大
    if low.startswith("~\\"):
        return len(_rest_parts(low[2:])) <= 1
    m = _VAR.match(low)
    if m and (low.startswith(("$", "%"))):
        name, parts = m.group("name"), _rest_parts(m.group("rest"))
        if name in _SYSTEM_VARS:
            return True
        if name in _PROFILE_VARS:
            return len(parts) <= 1
        return False
    if low.startswith("\\\\"):
        # UNC：\\server\share 整个共享。
        return len(_rest_parts(low[2:])) <= 2
    drive = re.match(r"^([a-z]):(\\.*)?$", low)
    if drive is None:
        # Git Bash 的写法：/c/Users/alice → C:\Users\alice；别的 POSIX 绝对路径只看顶层。
        msys = re.match(r"^\\([a-z])(\\.*)?$", low)
        if msys:
            drive_rest = msys.group(2) or ""
        elif low.startswith("\\"):
            return len(_rest_parts(low)) <= 1
        else:
            return False
    else:
        drive_rest = drive.group(2) or ""
    parts = _rest_parts(drive_rest)
    if len(parts) <= 1:
        return True  # 盘符根、盘符下的顶层目录
    if parts[0] in _SYSTEM_TOP or re.match(r"^progra~\d$", parts[0]):
        return True
    if parts[0] == "users":
        return len(parts) <= 3  # C:\Users\alice\Documents 这一层为止
    return False


# ── 红线 ────────────────────────────────────────────────

_B = r"(?:^|[\s;&|(){}'\"`=])"  # 前面是开头、空白或分隔符

_ENCODED_FLAG = "|".join(
    sorted(
        {"encodedcommand"[:n] for n in range(1, 15)} | {"ec"}
        | {"encodedarguments"[:n] for n in range(8, 17)} | {"ea"},
        key=len, reverse=True,
    )
)
_DOWNLOADERS = (
    r"iwr|irm|invoke-webrequest|invoke-restmethod|curl(?:\.exe)?|wget(?:\.exe)?|start-bitstransfer|"
    r"bitsadmin|net\.webclient|downloadstring|downloadfile|downloaddata|certutil|https?://|ftp://"
)

SIMPLE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(_B + r"diskpart(?:\.exe)?\b", re.I), "磁盘级操作"),
    (re.compile(_B + r"format(?:\.com)?\s+(?:/\S+\s+)*[a-z]:", re.I), "磁盘级操作"),
    (re.compile(r"\b(format-volume|clear-disk|initialize-disk|remove-partition|set-disk)\b", re.I), "磁盘级操作"),
    (re.compile(_B + r"(bcdedit|bootrec|bootsect)(?:\.exe)?\b", re.I), "磁盘级操作"),
    (re.compile(_B + r"(vssadmin|wbadmin)(?:\.exe)?\s+delete\b", re.I), "磁盘级操作"),
    (re.compile(_B + r"cipher(?:\.exe)?\s+[^;&|\n]*/w", re.I), "磁盘级操作"),
    (re.compile(r"\b(stop-computer|restart-computer)\b", re.I), "关机或重启"),
    (re.compile(_B + r"reg(?:\.exe)?\s+delete\b", re.I), "删除注册表"),
    (
        re.compile(
            _B + r"(remove-item|remove-itemproperty|clear-item|ri|rp|rm|rmdir|rd|del|erase)\s[^;|\n]*"
            r"\b(hklm|hkcu|hkcr|hku|hkcc|registry::)",
            re.I,
        ),
        "删除注册表",
    ),
    (
        re.compile(r"\b(powershell|pwsh)(?:\.exe)?\b[^|;&\n]*\s[-/](?:" + _ENCODED_FLAG + r")(?=[\s:]|$)", re.I),
        "编码过的命令（看不出要做什么）",
    ),
    (
        re.compile(
            r"(?:" + _DOWNLOADERS + r")[^\n]*\|\s*&?\s*\"?(?:[a-z]:[^|\n\"]*\\)?"
            r"(powershell|pwsh|cmd|bash|sh|python|node)(?:\.exe)?\b",
            re.I,
        ),
        "下载内容并直接执行",
    ),
    (re.compile(_B + r"mshta(?:\.exe)?\s+\S*(https?:|javascript:|vbscript:)", re.I), "下载内容并直接执行"),
    (re.compile(_B + r"regsvr32(?:\.exe)?\s[^;&|\n]*/i:\s*https?:", re.I), "下载内容并直接执行"),
    (re.compile(r"\bset-mppreference\b[^;|\n]*-disable", re.I), "关闭系统防护"),
    (re.compile(_B + r"netsh(?:\.exe)?\s+advfirewall\s[^;&|\n]*\bstate\s+off\b", re.I), "关闭系统防护"),
)

_IEX = re.compile(_B + r"(iex|invoke-expression)\b", re.I)
_DOWNLOAD = re.compile(r"(?:^|[\s;&|(){}'\"`=\[.:])(?:" + _DOWNLOADERS + r")", re.I)
_BASE64 = re.compile(r"frombase64string", re.I)

_PS_DELETERS = frozenset({"remove-item", "ri", "rm", "rmdir", "rd", "del", "erase"})
# cmd 家的命令：``/s``、``/grant`` 这种以斜杠开头的词是开关，不是路径。
_SLASH_SWITCH_TOOLS = frozenset({"rd", "rmdir", "del", "erase", "takeown", "icacls", "cacls", "xcacls"})
_SLASH_SWITCH = re.compile(r"^/[^/\\]*$")
_CMD_RD = frozenset({"rd", "rmdir"})
_CMD_DEL = frozenset({"del", "erase"})
_ACL_TOOLS = frozenset({"takeown", "icacls", "cacls", "xcacls", "set-acl"})

_PS_RECURSE = re.compile(r"^-r(?:e(?:c(?:u(?:r(?:s(?:e)?)?)?)?)?)?$", re.I)
_POSIX_RECURSE = re.compile(r"^(?:-(?=[a-z]*r)[rfvdi]{1,5}|--recursive)$", re.I)  # -r、-rf、-fr、-R
_SLASH_S = re.compile(r"(?:^|[^\w])/s(?![\w])", re.I)
_SLASH_Q = re.compile(r"(?:^|[^\w])/q(?![\w])", re.I)

DELETE_BROAD = "递归删除大范围目录"
DELETE_TREE = "不加确认地删除整棵目录树"
ACL_BROAD = "改系统目录或整盘的权限"
DOWNLOAD_EXEC = "下载内容并直接执行"
ENCODED = "编码过的命令（看不出要做什么）"


def _values(args: list[str]) -> list[str]:
    """参数里可能是路径的那些词；``-Path:C:\\x`` 这种写法把冒号后面的值也算上。"""
    out: list[str] = []
    for arg in args:
        bare = _bare(arg)
        if bare.startswith("-") and ":" in bare:
            out.append(bare.split(":", 1)[1])
        else:
            out.append(arg)
    return out


def _segment_hits(segment: str) -> list[str]:
    words = tokens(segment)
    names = [_command_name(w) for w in words]
    hits: list[str] = []
    for i, name in enumerate(names):
        raw_args = words[i + 1:]
        args = _values(raw_args)
        if name in _SLASH_SWITCH_TOOLS:
            args = [a for a in args if not _SLASH_SWITCH.match(_bare(a))]
        rest = " ".join(raw_args)
        if name in _CMD_RD and _SLASH_S.search(rest):
            if _SLASH_Q.search(rest) or any(broad_target(a) for a in args):
                hits.append(DELETE_TREE)
        if name in _CMD_DEL and _SLASH_S.search(rest):
            hits.append(DELETE_TREE)
        if name in _PS_DELETERS:
            flags = [_bare(a).split(":", 1)[0] for a in raw_args if _bare(a).startswith("-")]
            recurse = any(_PS_RECURSE.match(f) or _POSIX_RECURSE.match(f) for f in flags)
            if recurse and any(broad_target(a) for a in args):
                hits.append(DELETE_BROAD)
        if name in _ACL_TOOLS and any(broad_target(a) for a in args):
            hits.append(ACL_BROAD)
    return hits


def find_red_lines(text: str, _depth: int = 0) -> list[str]:
    """一段命令文本里的 Windows 红线，返回人话描述（去重、保序）。"""
    text = text or ""
    hits: list[str] = []

    def add(description: str) -> None:
        if description not in hits:
            hits.append(description)

    for pattern, description in SIMPLE_PATTERNS:
        if pattern.search(text):
            add(description)
    if _IEX.search(text):
        if _DOWNLOAD.search(text):
            add(DOWNLOAD_EXEC)
        if _BASE64.search(text):
            add(ENCODED)
    for segment in segments(text):
        for description in _segment_hits(segment):
            add(description)
        if _depth >= MAX_NESTING:
            continue
        # 引号里又是一条命令（``cmd /c "rd /s /q x"``、``powershell -Command "…"``）：拆开再看一遍。
        for word in tokens(segment):
            inner = _bare(word)
            if word[:1] in "\"'" and any(ch.isspace() for ch in inner):
                for description in find_red_lines(inner, _depth + 1):
                    add(description)
    return hits


# ── 拆外壳、判断「够不够简单」────────────────────────────

_POWERSHELLS = frozenset({"powershell", "pwsh"})
_POSIX_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "fish"})
# 不改变命令含义的开关；别的开关一出现就不拆（原样返回 → 不会被自动放行）。
_PS_HARMLESS = frozenset({"-noprofile", "-nop", "-nologo", "-nol", "-noninteractive", "-noni"})
_PS_COMMAND = frozenset({"-command", "-c"})
_CMD_HARMLESS = frozenset({"/d", "/s", "/q"})


def _strip_outer_quotes(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        inner = text[1:-1]
        if text[0] not in inner:
            return inner.strip()
    return text


def unwrap(command: str) -> str:
    """``powershell.exe -NoProfile -Command "git status"`` → ``git status``。认不出就原样返回。

    认得的外壳：``powershell`` / ``pwsh``（只带 ``-NoProfile`` / ``-NoLogo`` / ``-NonInteractive``，然后
    ``-Command``）、``cmd /c``、``bash -lc '…'``（Git Bash）。
    """
    text = (command or "").strip()
    matches = list(_TOKEN.finditer(text))
    if len(matches) < 3:
        return text
    name = _command_name(matches[0].group(0))
    words = [m.group(0) for m in matches]
    if name in _POWERSHELLS:
        i = 1
        while i < len(words) and _bare(words[i]).lower() in _PS_HARMLESS:
            i += 1
        if i < len(words) - 1 and _bare(words[i]).lower() in _PS_COMMAND:
            return _strip_outer_quotes(text[matches[i + 1].start():])
        return text
    if name == "cmd":
        i = 1
        while i < len(words) and _bare(words[i]).lower() in _CMD_HARMLESS:
            i += 1
        if i < len(words) - 1 and _bare(words[i]).lower() == "/c":
            return _strip_outer_quotes(text[matches[i + 1].start():])
        return text
    if name in _POSIX_SHELLS and len(words) == 3 and _bare(words[1]) in ("-c", "-lc", "-cl"):
        return _strip_outer_quotes(words[2])
    return text


_PLAIN = re.compile(r"^[A-Za-z0-9_./\\ =,+~\-]+$")


def plain(command: str) -> bool:
    """这条命令够不够简单到可以拿去对白名单规则。

    只许字母数字和 ``_ . / \\ = , + - ~`` 加空格：没有引号、管道、重定向、``;``、``&``、``$``、``%``、
    反引号、括号、``^``、``:``、``*``。再加上：没有哪个词以 ``/``、``\\``、``~`` 开头（绝对路径、cmd 的
    开关、用户目录；``HEAD~1`` 这种中间的 ``~`` 可以），没有 ``..``。不满足的不是「危险」，只是不
    自动放行——交给人。
    """
    text = (command or "").strip()
    if not text or not _PLAIN.match(text) or ".." in text:
        return False
    return not any(word.startswith(("/", "\\", "~")) for word in text.split())


__all__ = ["broad_target", "find_red_lines", "plain", "tokens", "unwrap"]
