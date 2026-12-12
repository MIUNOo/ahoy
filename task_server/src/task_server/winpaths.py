# SPDX-License-Identifier: AGPL-3.0-only
"""Windows 上「这个文件夹能不能加进白名单」的判断（2026-12-09，Windows 移植第一期）。

:mod:`task_server.allowlist` 里那几张系统目录表全是 POSIX 的（``/System``、``/usr``、``/Users``…），
搬到 Windows 上一条都对不上：``C:\\Windows``、``C:\\Program Files``、别的用户的目录都拦不住。这里是
Windows 的那一份。**只做字符串判断**（全部用 ``ntpath``），不碰文件系统，所以在 macOS / Linux 上
也能测；解析符号链接、目录联接（junction）、8.3 短名这些要问文件系统的事，由调用方
（:func:`task_server.allowlist.check_addable`）先 ``resolve(strict=True)`` 做完，再把真实路径交过来。

两步：

1. :func:`clean` —— 路径**还没碰文件系统之前**的卫生检查。拿不准的写法一律拒绝：
   设备路径（``\\\\.\\``、``\\\\?\\Volume{…}``、``\\\\?\\GLOBALROOT``）、备用数据流（``C:\\x:stream``、
   ``::$DATA``）、盘符相对路径（``C:foo``）、不带盘符的路径、保留设备名（``NUL``、``COM1``…）、
   以点或空格结尾的路径段（Win32 会悄悄去掉它们，``C:\\Windows.`` 就是 ``C:\\Windows``）。
   ``\\\\?\\C:\\…`` 和 ``\\\\?\\UNC\\server\\share\\…`` 这两种长路径前缀去掉后按普通路径处理。
2. :func:`classify` —— 真实路径属于哪一类：

   ========================================  =========================
   盘符根（任何盘）                           拒绝（``path_is_root``）
   用户目录本身、它的所有上层                 拒绝（``path_is_home_or_above``）
   ``%SystemRoot%``、Program Files（两个）、  拒绝（``path_is_system``，整棵树）
   ``ProgramData``、回收站、系统卷信息…
   ``C:\\Users`` 下别人的目录（含 Public）     拒绝（``path_is_system``，整棵树）
   UNC：本机回环、管理共享（``C$``）、WSL      拒绝（``path_is_system``）
   用户目录里的 ``AppData``、``.ssh`` 等       拒绝（``path_is_sensitive``，整棵树）
   用户目录的直接子目录；文档 / 桌面 / 下载 /  「很宽」（要在电脑上再确认一次）
   图片 / 音乐 / 视频 / OneDrive 之内（包括
   被重定向到别处的）；UNC 共享的根
   其余                                       可以加
   ========================================  =========================

比较一律不分大小写（``ntpath.normcase``）。拿不准就拒绝。
"""

from __future__ import annotations

import ntpath
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

# 和 allowlist.py 里的 CODE_* 同值（那边导入这里，这里不能反过来导入）。
CODE_NOT_FOUND = "path_missing"
CODE_NOT_DIR = "path_not_dir"
CODE_ROOT = "path_is_root"
CODE_HOME = "path_is_home_or_above"
CODE_SYSTEM = "path_is_system"
CODE_SENSITIVE = "path_is_sensitive"

# 每个盘上都按这个名字拒绝的系统目录（整棵树）。带盘符的真实位置另从环境变量取（WinEnv）。
# ``PROGRA~1`` 这些是 8.3 短名：正常情况下 resolve() 已经把短名换成长名，这里再兜一层。
SYSTEM_DIR_NAMES = (
    "Windows", "Windows.old", "Program Files", "Program Files (x86)", "ProgramData",
    "$Recycle.Bin", "System Volume Information", "Recovery", "Documents and Settings",
    "$WinREAgent", "$Windows.~BT", "$Windows.~WS", "$SysReset", "PerfLogs", "Boot", "EFI",
    "MSOCache", "Config.Msi", "WindowsApps", "WpSystem",
)
_SHORT_SYSTEM_NAME = re.compile(r"^(progra~\d+|window~\d+|docume~\d+|system~\d+|recycl~\d+)$", re.I)
# 像 8.3 短名的路径段（``PROGRA~1``、``ALICE~1.DAT``）。
_SHORT_NAME = re.compile(r"^[^\s\\/:*?\"<>|]{1,8}~\d{1,4}(\.[^\s\\/:*?\"<>|.]{0,3})?$")

# 用户目录里放凭据 / 应用数据的地方：整棵树都不许加。和 macOS 那张表同一个意思（Library → AppData）。
HOME_SENSITIVE = (".ssh", ".gnupg", ".aws", ".kube", ".docker", "AppData")
# 用户目录下这些文件夹太宽（里头什么都有）：它们自己和里面的子目录都只是警告级。
HOME_BROAD_NAMES = (
    "Documents", "Desktop", "Downloads", "Pictures", "Music", "Videos", "Movies",
    "iCloudDrive", "iCloud Drive", "Dropbox", "Google Drive",
)
# ``OneDrive``、``OneDrive - Contoso`` 都算。
HOME_BROAD_PREFIXES = ("OneDrive",)

_RESERVED = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$"}
    | {f"com{i}" for i in range(10)} | {f"lpt{i}" for i in range(10)}
    | {"com\u00b9", "com\u00b2", "com\u00b3", "lpt\u00b9", "lpt\u00b2", "lpt\u00b3"}
)
_DRIVE_ABS = re.compile(r"^[A-Za-z]:\\")
# UNC 的主机名：这些指回本机（或 WSL 的文件系统），拿它绕过盘符那几张表。
_LOCAL_SERVERS = frozenset({"localhost", ".", "?", "::1", "0.0.0.0", "wsl$", "wsl.localhost"})


class Refused(Exception):
    """这个路径不许加。``code`` 是 allowlist 的 CODE_*。"""

    def __init__(self, code: str, path: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.path = path


def _fold(path: str) -> str:
    """可比较的形式：反斜杠、小写、折叠 ``.`` / ``..``、去掉末尾的分隔符（盘符根除外）。"""
    return ntpath.normcase(ntpath.normpath(path))


def contains(parent: str, child: str) -> bool:
    """``child`` 在 ``parent`` 之内（含它自己）。不分大小写。"""
    p, c = _fold(parent), _fold(child)
    if not p:
        return False
    return c == p or c.startswith(p if p.endswith("\\") else p + "\\")


def _parts(path: str) -> tuple[str, list[str]]:
    """``C:\\a\\b`` → (``c:``, [``a``, ``b``])；UNC → (``\\\\server\\share``, […])。已折叠大小写。"""
    drive, rest = ntpath.splitdrive(_fold(path))
    return drive, [p for p in rest.split("\\") if p]


def is_device_path(path: str) -> bool:
    """``\\\\?\\``、``\\\\.\\``、``\\??\\`` 开头（不分正反斜杠）。"""
    text = path.replace("/", "\\")
    return text.startswith(("\\\\?\\", "\\\\.\\", "\\??\\"))


def strip_long_prefix(path: str) -> str:
    """``\\\\?\\C:\\x`` → ``C:\\x``；``\\\\?\\UNC\\s\\share\\x`` → ``\\\\s\\share\\x``。别的设备路径原样返回。"""
    text = path.replace("/", "\\")
    if not text.startswith("\\\\?\\"):
        return path
    body = text[4:]
    if body[:4].upper() == "UNC\\":
        return "\\\\" + body[4:]
    if _DRIVE_ABS.match(body):
        return body
    return path


def clean(raw: str) -> str:
    """路径碰文件系统之前的检查（见模块说明）。返回规整后的写法，不行就抛 :class:`Refused`。"""
    text = raw.strip().replace("/", "\\")
    if not text or any(ord(ch) < 32 for ch in text):
        raise Refused(CODE_NOT_FOUND, raw)
    text = strip_long_prefix(text)
    if is_device_path(text):
        raise Refused(CODE_SYSTEM, raw)
    if text.startswith("\\\\"):
        drive, rest = ntpath.splitdrive(text)
        server, _, share = drive[2:].partition("\\")
        if not server or not share:
            raise Refused(CODE_NOT_FOUND, raw)
    elif _DRIVE_ABS.match(text):
        drive, rest = text[:2], text[2:]
    else:
        # 相对路径、``\foo``（跟着当前盘走）、``C:foo``（跟着那个盘的当前目录走）：都不收。
        raise Refused(CODE_NOT_FOUND, raw)
    # 盘符之后再出现冒号 = 备用数据流（``dir:stream``、``dir::$INDEX_ALLOCATION``）。
    if ":" in rest:
        raise Refused(CODE_NOT_DIR, raw)
    if any(ch in rest for ch in '<>"|?*'):
        raise Refused(CODE_NOT_FOUND, raw)
    for part in rest.split("\\"):
        if part in ("", ".", ".."):
            continue
        # Win32 会把末尾的点和空格去掉再开文件：``C:\Windows.``、``C:\Windows `` 都是 C:\Windows。
        if part != part.rstrip(". "):
            raise Refused(CODE_NOT_FOUND, raw)
        if part.split(".", 1)[0].strip().lower() in _RESERVED:
            raise Refused(CODE_SYSTEM, raw)
    return text


def guard(requested: str) -> str | None:
    """工具要读写的路径（:func:`task_server.policy.path_allowed`）先过这一道。返回拿去解析的写法，None = 拒绝。

    白名单比的是 ``resolve()`` 之后的字符串，所以凡是「Python 折叠出来的」和「Windows 真去开的」可能不是
    同一个文件的写法都不收：除了 ``\\\\?\\C:\\…`` / ``\\\\?\\UNC\\…`` 之外的设备路径；带长路径前缀又含 ``.`` / ``..`` /
    正斜杠的（这种前缀下 Windows 不折叠它们，当成字面的名字）。相对路径照常放过去（相对工作目录解析）。
    """
    text = str(requested)
    if any(ord(ch) < 32 for ch in text):
        return None
    if not is_device_path(text):
        return text
    stripped = strip_long_prefix(text)
    if is_device_path(stripped):
        return None
    body = text.replace("/", "\\")[4:]
    if "/" in text or any(part in (".", "..") for part in body.split("\\")):
        return None
    return stripped


@dataclass(frozen=True, slots=True)
class WinEnv:
    """这台机器上那几个位置（真实路径）。测试里手工造一份；线上用 :func:`detect`。"""

    home: str
    system_trees: tuple[str, ...] = ()
    # 放所有用户目录的地方（``C:\Users``）：里面除了自己的那个，别的一律不许加。
    profiles_dirs: tuple[str, ...] = ()
    # 被重定向到用户目录之外的 AppData（漫游配置）。
    sensitive_trees: tuple[str, ...] = ()
    # 文档 / 桌面 / 下载… 的真实位置（可能被重定向到 OneDrive 或别的盘）、OneDrive 的根。
    broad_trees: tuple[str, ...] = ()
    computer_names: tuple[str, ...] = ()


def _is_local_server(server: str, env: WinEnv) -> bool:
    name = server.lower().rstrip(".")
    if name in _LOCAL_SERVERS or name.startswith("127.") or name.endswith(".localhost"):
        return True
    short = name.split(".", 1)[0]
    return any(n and (name == n.lower() or short == n.lower()) for n in env.computer_names)


def classify(resolved: str, env: WinEnv) -> tuple[str | None, bool]:
    """真实路径 → ``(拒绝原因, 很宽)``。拒绝原因是 None 才看第二个值。"""
    text = strip_long_prefix(resolved)
    if is_device_path(text):
        return CODE_SYSTEM, False
    drive, parts = _parts(text)
    unc = drive.startswith("\\\\")
    if not unc and not re.fullmatch(r"[a-z]:", drive):
        return CODE_SYSTEM, False  # 认不出是哪个盘：不猜
    if unc:
        server, _, share = drive[2:].partition("\\")
        if _is_local_server(server, env) or share.endswith("$") or not share:
            return CODE_SYSTEM, False
    elif not parts:
        return CODE_ROOT, False

    home = env.home
    # 用户目录本身，以及它的任何上层目录（把上层加进来等于把整个用户目录加进来）。
    if home and contains(text, home):
        return CODE_HOME, False
    for tree in env.system_trees:
        if tree and contains(tree, text):
            return CODE_SYSTEM, False
    if parts:
        first = parts[0]
        if first in {n.lower() for n in SYSTEM_DIR_NAMES} or _SHORT_SYSTEM_NAME.match(first):
            return CODE_SYSTEM, False
    # resolve() 之后还留着 8.3 短名的样子：没解析成长名，不知道它到底是谁。
    if any(_SHORT_NAME.match(p) for p in parts):
        return CODE_SYSTEM, False
    in_home = bool(home) and contains(home, text)
    if not in_home:
        for base in env.profiles_dirs:
            if base and contains(base, text):
                return CODE_SYSTEM, False
        # 别的盘上长得像 ``X:\Users\<谁>`` 的：当作别人的用户目录。
        if not unc and len(parts) >= 1 and parts[0] == "users":
            return CODE_SYSTEM, False
    for name in HOME_SENSITIVE:
        if home and contains(ntpath.join(home, name), text):
            return CODE_SENSITIVE, False
    for tree in env.sensitive_trees:
        if tree and contains(tree, text):
            return CODE_SENSITIVE, False

    broad = False
    if in_home:
        rel = _parts(text)[1][len(_parts(home)[1]):]
        names = {n.lower() for n in HOME_BROAD_NAMES}
        if len(rel) == 1 or (rel and (rel[0] in names or rel[0].startswith(
                tuple(p.lower() for p in HOME_BROAD_PREFIXES)))):
            broad = True
    elif unc and not parts:
        broad = True  # 整个共享
    if not broad:
        broad = any(tree and contains(tree, text) for tree in env.broad_trees)
    return None, broad


# ── 这台机器的真实位置（只在 Windows 上有意义）──────────────


def _real(path: str) -> str:
    """真实路径（解析联接、短名）。解析不了就原样返回。"""
    try:
        return strip_long_prefix(os.path.realpath(path))
    except (OSError, ValueError):
        return path


def known_folders(environ: Mapping[str, str] | None = None) -> list[str]:
    """文档 / 桌面 / 下载 / 图片 / 音乐 / 视频此刻的真实位置（注册表里的 User Shell Folders）。

    这些文件夹可以被重定向（OneDrive「备份」、公司的文件夹重定向、手工挪到 D 盘），所以不能只按
    ``~\\Documents`` 这种名字认。读不到就是空表——名字那一套照样生效。
    """
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return []
    names = (
        "Personal", "Desktop", "My Pictures", "My Music", "My Video",
        "{374DE290-123F-4565-9164-39C4925E467B}",  # Downloads
    )
    out: list[str] = []
    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        )
    except OSError:
        return []
    with key:
        for name in names:
            try:
                value, _kind = winreg.QueryValueEx(key, name)
            except OSError:
                continue
            if isinstance(value, str) and value.strip():
                out.append(winreg.ExpandEnvironmentStrings(value.strip()))
    return out


def detect(
    home: str,
    environ: Mapping[str, str] | None = None,
    folders: Iterable[str] | None = None,
    real=_real,
) -> WinEnv:
    """从环境变量和注册表拼出 :class:`WinEnv`。``home`` 是已经解析过的用户目录。"""
    env = os.environ if environ is None else environ

    def get(*names: str) -> list[str]:
        return [env[n] for n in names if env.get(n, "").strip()]

    system_drive = (env.get("SystemDrive") or "C:").rstrip("\\")
    system = get("SystemRoot", "windir", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432",
                 "ProgramData", "ALLUSERSPROFILE", "CommonProgramFiles", "CommonProgramFiles(x86)")
    system += [system_drive + "\\Windows", system_drive + "\\Program Files",
               system_drive + "\\Program Files (x86)", system_drive + "\\ProgramData"]
    profiles = [ntpath.dirname(home.rstrip("\\"))] if home else []
    profiles += [system_drive + "\\Users"]
    profiles += [ntpath.dirname(p.rstrip("\\")) for p in get("PUBLIC")]
    broad = list(known_folders(env) if folders is None else folders)
    broad += get("OneDrive", "OneDriveConsumer", "OneDriveCommercial")

    def norm(items: Iterable[str]) -> tuple[str, ...]:
        seen: dict[str, str] = {}
        for item in items:
            for candidate in (item, real(item)):
                text = (candidate or "").replace("/", "\\")
                if _DRIVE_ABS.match(text) or text.startswith("\\\\"):
                    seen.setdefault(_fold(text), text)
        return tuple(seen.values())

    return WinEnv(
        home=home,
        system_trees=norm(system),
        # 盘符根不能当「放用户目录的地方」（用户目录直接在盘根下时，dirname 就是盘根）。
        profiles_dirs=tuple(p for p in norm(profiles) if _parts(p)[1]),
        sensitive_trees=norm(get("APPDATA", "LOCALAPPDATA")),
        broad_trees=tuple(p for p in norm(broad) if _parts(p)[1]),
        computer_names=tuple(get("COMPUTERNAME")),
    )


def long_name(path: str) -> str:
    """8.3 短名 → 长名（``GetLongPathNameW``）。不是 Windows 或者失败就原样返回。"""
    if os.name != "nt":
        return path
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(32768)
        n = ctypes.windll.kernel32.GetLongPathNameW(path, buf, len(buf))  # type: ignore[attr-defined]
        return buf.value if 0 < n < len(buf) else path
    except Exception:
        return path


__all__ = [
    "HOME_BROAD_NAMES",
    "HOME_SENSITIVE",
    "SYSTEM_DIR_NAMES",
    "Refused",
    "WinEnv",
    "classify",
    "clean",
    "contains",
    "detect",
    "guard",
    "is_device_path",
    "known_folders",
    "long_name",
    "strip_long_prefix",
]
