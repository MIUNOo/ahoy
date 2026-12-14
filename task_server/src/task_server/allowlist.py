# SPDX-License-Identifier: AGPL-3.0-only
"""允许的文件夹：.env 的 ``ALLOWED_DIRS`` + Mac 上管理的名单 + 「允许一次」（2026-11-28，选项目）。

目录白名单是安全边界：agent 只能在这些目录之下读写。以前它只来自 ``.env``，改一次要
重启；现在它是**活的**——

- **env**：``ALLOWED_DIRS``（现在只是「初始名单」）。在 Mac 控制台里只读，不能经 API 删。
- **managed**：Mac 控制台经本机接口添加 / 删除的，存在 ``data/allowed_dirs.json``，改完立刻
  生效（不重启）；文件被外部改了也会跟上（按 mtime 重读）。
- **once**：Mac 上点了「允许一次」的路径。只在内存里、只对这一个真实路径、有时限，被**一次**
  建会话消耗掉。
- **session grant**：用「允许一次」建出来的会话，自己的目录要在它**以后每一轮**都继续有效
  （执行器每轮开跑前都会重新校验 workdir），所以建会话时把这个路径记在会话名下，落进同一个
  json 文件，重启不丢。它只对这一个会话有效，不进全局名单。

**所有咨询白名单的地方都该问这里的 ``dirs()``**，不要自己再去读 ``settings.allowed_dirs``。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import structlog

from . import winpaths
from .fsperm import restrict_to_user
from .policy import contains, guarded_path, inside_install_dir

log = structlog.get_logger(__name__)

SOURCE_ENV = "env"
SOURCE_MANAGED = "managed"

# 「允许一次」多久不用就作废。
ONCE_TTL_SECONDS = 10 * 60

# 添加时的拒绝原因（AllowlistError.code）。
CODE_NOT_FOUND = "path_missing"
CODE_NOT_DIR = "path_not_dir"
# 文件夹在，但任务服务这个进程读不了它（2026-12-07）：权限不够，或 macOS 的隐私保护（桌面 / 文稿 / 下载）
# 没放行。以前和「不存在」混在一起报，人照着「不存在」去找永远找不到原因。
CODE_NO_ACCESS = "path_no_access"
CODE_ROOT = "path_is_root"
CODE_HOME = "path_is_home_or_above"
CODE_SYSTEM = "path_is_system"
CODE_SENSITIVE = "path_is_sensitive"
CODE_AHOY = "path_is_ahoy"  # Ahoy 自己的安装文件夹（或它里面），见 policy.install_dir
CODE_BROAD = "path_is_broad"  # 只是警告级：加 confirm_broad 就放行
CODE_FROM_ENV = "path_from_env"
CODE_NOT_LISTED = "path_not_listed"

# 整棵树都不许加的系统目录（真实路径；macOS 的 /etc 是 /private/etc，两种写法都列）。
_SYSTEM_TREES = (
    "/System", "/Library", "/usr", "/bin", "/sbin", "/etc", "/private/etc", "/dev",
    "/Applications", "/opt", "/boot", "/proc", "/sys", "/lib", "/cores",
)
# 只有**这一层本身**不许加，里面的子目录可以：很多真实项目在 /Volumes/外置盘/ 或 /var/folders 下。
_SYSTEM_EXACT = (
    "/", "/Users", "/home", "/Volumes", "/private", "/var", "/private/var",
    "/tmp", "/private/tmp", "/mnt", "/media", "/Network", "/root",
)
# 主目录里放凭据 / 系统数据的地方：连里面的子目录也不许加。
_HOME_SENSITIVE = (".ssh", ".gnupg", ".aws", ".kube", ".docker", "Library", ".Trash")
# 主目录下这些「文件夹」太宽（里头什么都有），只是警告级。
_HOME_BROAD_NAMES = ("Documents", "Desktop", "Downloads", "Pictures", "Movies", "Music", "iCloud Drive")


class AllowlistError(Exception):
    """名单操作失败。``code`` 机器可读；``path`` 是出错的路径（本机接口里用，不发给手机）。"""

    def __init__(self, code: str, message: str = "", *, path: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.path = path


@dataclass(frozen=True, slots=True)
class Entry:
    path: Path
    source: str  # env | managed
    added_at: str | None = None

    @property
    def removable(self) -> bool:
        return self.source == SOURCE_MANAGED


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _key(path: Path) -> str:
    return os.path.normcase(str(path))


def abbreviate(path: Path | str) -> str:
    """``/Users/me/code/foo`` → ``~/code/foo``。发给手机的路径一律走这个。"""
    p = str(path)
    home = str(Path.home())
    if os.name == "nt":
        # Windows：发给手机的一律正斜杠（``~/code/foo``、``D:/work/foo``），手机按 "/" 取最后一段当名字；
        # 手机原样发回来，这边的 Path 两种斜杠都认。盘符大小写不分。
        p, home = p.replace("\\", "/"), home.replace("\\", "/")
        if p.lower() == home.lower():
            return "~"
        if p.lower().startswith(home.lower() + "/"):
            return "~" + p[len(home):]
        return p
    if p == home:
        return "~"
    if p.startswith(home + os.sep):
        return "~" + p[len(home):]
    return p


def check_addable(requested: str | Path) -> tuple[Path, list[str]]:
    """一个路径能不能加进名单。返回 ``(真实路径, 警告列表)``，不行就抛 :class:`AllowlistError`。

    **拒绝**（硬的，``confirm_broad`` 也不行）：
    ``/``、主目录本身和它的所有上层（``/Users``、``/home``…）、系统目录（``/System``、``/usr``、
    ``/etc``、``/Applications``…整棵树；``/Volumes``、``/var``、``/tmp`` 这些只拒绝它们自己）、
    主目录里放凭据和系统数据的地方（``~/.ssh``、``~/.aws``、``~/Library``…整棵树）。
    **警告**（``warnings=["broad"]``，调用方要带 ``confirm_broad`` 才放行）：主目录的**直接子目录**
    （``~/Documents``、``~/code``——里头什么都有的那种）、``/Volumes/<盘>`` 整个盘。
    判断一律基于 ``resolve()`` 之后的真实路径，所以符号链接指到主目录也拦得住。
    """
    raw = str(requested).strip()
    if not raw:
        raise AllowlistError(CODE_NOT_FOUND, path=raw)
    windows = os.name == "nt"
    if windows:
        raw = _clean_windows(raw)
    try:
        resolved = Path(raw).expanduser().resolve(strict=True)
    except PermissionError as exc:
        # EACCES / EPERM：路径在不在都说不准，只知道这个进程不许看。不是「不存在」。
        raise AllowlistError(CODE_NO_ACCESS, path=raw) from exc
    except (OSError, RuntimeError) as exc:
        raise AllowlistError(CODE_NOT_FOUND, path=raw) from exc
    try:
        is_dir = resolved.is_dir()
    except PermissionError as exc:
        raise AllowlistError(CODE_NO_ACCESS, path=str(resolved)) from exc
    if not is_dir:
        raise AllowlistError(CODE_NOT_DIR, path=str(resolved))
    if inside_install_dir(resolved):
        raise AllowlistError(CODE_AHOY, path=str(resolved))
    if windows:
        return _check_windows(resolved)

    if str(resolved) == os.sep:
        raise AllowlistError(CODE_ROOT, path=str(resolved))
    try:
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        home = Path.home()
    # 主目录本身，以及它的任何上层目录（把上层加进来等于把整个主目录加进来）。
    if contains(resolved, home):
        raise AllowlistError(CODE_HOME, path=str(resolved))
    for tree in _SYSTEM_TREES:
        if contains(Path(tree), resolved):
            raise AllowlistError(CODE_SYSTEM, path=str(resolved))
    for exact in _SYSTEM_EXACT:
        if _key(resolved) == _key(Path(exact)) or _key(resolved) == _key(Path(exact).resolve()):
            raise AllowlistError(CODE_SYSTEM, path=str(resolved))
    for name in _HOME_SENSITIVE:
        if contains(home / name, resolved):
            raise AllowlistError(CODE_SENSITIVE, path=str(resolved))

    warnings: list[str] = []
    if contains(home, resolved):
        rel = resolved.relative_to(home)
        if len(rel.parts) == 1 or (rel.parts and rel.parts[0] in _HOME_BROAD_NAMES):
            warnings.append("broad")
    else:
        parts = resolved.parts
        if len(parts) == 3 and parts[1] == "Volumes":
            warnings.append("broad")
    return resolved, warnings


def _clean_windows(raw: str) -> str:
    """Windows：路径碰文件系统之前先过一遍 :func:`winpaths.clean`（设备路径、数据流、末尾的点…）。

    ``~`` 开头的先展开成用户目录再查（``~other`` 展开成别人的目录，后面那张表会拒绝）。
    """
    try:
        return winpaths.clean(os.path.expanduser(raw) if raw.startswith("~") else raw)
    except winpaths.Refused as exc:
        raise AllowlistError(exc.code, path=raw) from exc


def _check_windows(resolved: Path) -> tuple[Path, list[str]]:
    """Windows 的那张表（见 :mod:`task_server.winpaths`）。``resolved`` 已经解析过联接和符号链接。"""
    text = winpaths.long_name(winpaths.strip_long_prefix(str(resolved)))
    try:
        home = str(Path.home().resolve())
    except (OSError, RuntimeError):
        home = str(Path.home())
    home = winpaths.long_name(winpaths.strip_long_prefix(home))
    code, broad = winpaths.classify(text, winpaths.detect(home))
    if code is not None:
        raise AllowlistError(code, path=text)
    return Path(text), (["broad"] if broad else [])


class AllowList:
    """活的目录白名单。线程安全（执行器的工作线程和 API 都会读）。"""

    def __init__(
        self,
        path: Path | None = None,
        env: Callable[[], Iterable[Path]] | Iterable[Path] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._path = path
        self._env = env
        self._clock = clock
        self._lock = threading.RLock()
        self._managed: list[Entry] = []
        self._session_grants: dict[str, str] = {}
        self._once: dict[str, tuple[Path, float]] = {}
        self._stamp: tuple[int, int] | None = None
        self._load()

    @classmethod
    def static(cls, dirs: Iterable[Path]) -> "AllowList":
        """只有一份固定目录、不落盘的名单（测试和老调用方传一个 ``list[Path]`` 时用）。"""
        return cls(None, list(dirs))

    # ── env ────────────────────────────────────────────

    def env_dirs(self) -> list[Path]:
        src = self._env
        if src is None:
            from .config import settings  # 延迟导入：测试里会 monkeypatch settings

            return list(settings.allowed_dir_list)
        items = src() if callable(src) else src
        return [Path(p) for p in items]

    # ── 文件 ───────────────────────────────────────────

    def _file_stamp(self) -> tuple[int, int] | None:
        if self._path is None:
            return None
        try:
            st = self._path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _load(self) -> None:
        with self._lock:
            self._stamp = self._file_stamp()
            self._managed, self._session_grants = [], {}
            if self._path is None or self._stamp is None:
                return
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                # 坏文件当空名单：宁可少放，不可乱放。
                log.warning("allowed_dirs.json 读不了，按空名单处理", error=str(exc))
                return
            if not isinstance(data, dict):
                return
            for row in data.get("dirs") or []:
                if isinstance(row, dict) and isinstance(row.get("path"), str) and row["path"]:
                    self._managed.append(
                        Entry(Path(row["path"]), SOURCE_MANAGED, str(row.get("added_at") or "") or None)
                    )
            grants = data.get("session_grants")
            if isinstance(grants, dict):
                self._session_grants = {
                    str(k): str(v) for k, v in grants.items() if isinstance(v, str) and v
                }

    def _refresh(self) -> None:
        """文件被别处改了（Mac 上手改、另一个进程）就重读。"""
        if self._path is not None and self._file_stamp() != self._stamp:
            self._load()

    def _save(self) -> None:
        if self._path is None:
            return
        payload = {
            "version": 1,
            "dirs": [
                {"path": str(e.path), "added_at": e.added_at} for e in self._managed
            ],
            "session_grants": self._session_grants,
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".allowed_dirs.", dir=str(self._path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            restrict_to_user(tmp)
            os.replace(tmp, self._path)
        except BaseException:
            with _suppress():
                os.unlink(tmp)
            raise
        self._stamp = self._file_stamp()

    # ── 读 ─────────────────────────────────────────────

    def entries(self) -> list[Entry]:
        """env 在前、managed 在后，去重（同一路径只留 env 那条）。"""
        with self._lock:
            self._refresh()
            out: list[Entry] = []
            seen: set[str] = set()
            for p in self.env_dirs():
                k = _key(_real(p))
                if k not in seen:
                    seen.add(k)
                    out.append(Entry(p, SOURCE_ENV))
            for e in self._managed:
                k = _key(_real(e.path))
                if k not in seen:
                    seen.add(k)
                    out.append(e)
            return out

    def dirs(self, session_id: str | None = None) -> list[Path]:
        """当前生效的白名单目录。``session_id`` 给了，再加上这个会话自己的「允许一次」目录。"""
        with self._lock:
            out = [e.path for e in self.entries()]
            if session_id:
                grant = self._session_grants.get(session_id)
                if grant:
                    out.append(Path(grant))
            return out

    def is_empty(self) -> bool:
        return not self.entries()

    def allows(self, path: str | Path) -> bool:
        """这个路径（解析后）在全局名单之内吗？不看 once / 会话授权。"""
        candidate = guarded_path(path)  # Windows：设备路径之类拿不准的写法不算在名单里
        if candidate is None:
            return False
        try:
            target = candidate.expanduser().resolve()
        except (OSError, RuntimeError):
            return False
        for allowed in self.dirs():
            if contains(_real(allowed), target):
                return True
        return False

    # ── 写（managed）──────────────────────────────────

    def add(self, requested: str | Path, *, confirm_broad: bool = False) -> Entry:
        resolved, warnings = check_addable(requested)
        if "broad" in warnings and not confirm_broad:
            raise AllowlistError(CODE_BROAD, path=str(resolved))
        with self._lock:
            self._refresh()
            for e in self.entries():
                if _key(_real(e.path)) == _key(resolved):
                    return e  # 已经在名单里：幂等
            entry = Entry(resolved, SOURCE_MANAGED, _now_iso())
            self._managed.append(entry)
            self._save()
            log.info("允许的文件夹：添加", path=str(resolved), broad=bool(warnings))
            return entry

    def remove(self, requested: str | Path) -> None:
        raw = str(requested).strip()
        try:
            target = _key(Path(raw).expanduser().resolve())
        except (OSError, RuntimeError):
            target = _key(Path(raw))
        with self._lock:
            self._refresh()
            for e in self.env_dirs():
                if _key(_real(e)) == target:
                    raise AllowlistError(CODE_FROM_ENV, path=raw)
            kept = [e for e in self._managed if _key(_real(e.path)) != target and _key(e.path) != _key(Path(raw))]
            if len(kept) == len(self._managed):
                raise AllowlistError(CODE_NOT_LISTED, path=raw)
            self._managed = kept
            self._save()
            log.info("允许的文件夹：移除", path=raw)

    # ── 允许一次 ───────────────────────────────────────

    def grant_once(self, path: Path, ttl: float = ONCE_TTL_SECONDS) -> float:
        """给这个真实路径一张「建一次会话」的票，返回过期时刻。"""
        with self._lock:
            self._sweep_once()
            expires = self._clock() + ttl
            self._once[_key(path)] = (path, expires)
            log.info("允许一次：已授予", path=str(path), ttl=ttl)
            return expires

    def has_once(self, path: Path) -> bool:
        with self._lock:
            self._sweep_once()
            return _key(path) in self._once

    def consume_once(self, path: Path) -> bool:
        """用掉这张票。没有（或过期了）返回 False。"""
        with self._lock:
            self._sweep_once()
            return self._once.pop(_key(path), None) is not None

    def _sweep_once(self) -> None:
        now = self._clock()
        for k in [k for k, (_, exp) in self._once.items() if exp <= now]:
            del self._once[k]

    # ── 会话授权（用「允许一次」建出来的会话）──────────

    def bind_session(self, session_id: str, path: Path) -> None:
        with self._lock:
            self._refresh()
            self._session_grants[session_id] = str(path)
            self._save()

    def session_grant(self, session_id: str) -> str | None:
        with self._lock:
            self._refresh()
            return self._session_grants.get(session_id)

    def prune_sessions(self, valid_ids: Iterable[str]) -> int:
        """会话没了（库里查不到）就把它名下的授权也扔掉。启动时调一次。"""
        valid = set(valid_ids)
        with self._lock:
            self._refresh()
            dead = [sid for sid in self._session_grants if sid not in valid]
            for sid in dead:
                del self._session_grants[sid]
            if dead:
                self._save()
            return len(dead)


def _real(p: Path) -> Path:
    try:
        return p.expanduser().resolve()
    except (OSError, RuntimeError):
        return p.expanduser()


class _suppress:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return True
