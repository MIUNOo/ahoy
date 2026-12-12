# SPDX-License-Identifier: AGPL-3.0-only
"""项目索引：手机「选项目」那张列表背后的数据（2026-11-28，docs/2026-11-28-选项目.md）。

合并几处来源，按真实路径去重、按最近使用排序：

- ``session``：会话表里的 workdir（最近活跃、置顶）。
- ``claude``：``~/.claude/projects/*/*.jsonl`` —— 读记录里的 ``cwd`` 字段（**不**去解码文件夹名，
  那个编码有损），时间用文件 mtime。
- ``codex``：``~/.codex/sessions/YYYY/MM/DD/*.jsonl`` 第一条 ``session_meta`` 的 ``payload.cwd``。
- ``git``：白名单目录底下发现的 git 仓库（深度 ≤3，不跟符号链接，限时，缓存 5 分钟）。
- ``favorite``：收藏过的（存在 ``data/project_favorites.json``）。
- ``allowed``：名单里的文件夹**本身**（``.env`` 的 ``ALLOWED_DIRS`` 和电脑上加的），有没有历史、是不是
  git 仓库都算一个项目（2026-12-11）。以前没有这一路：一个刚允许的、不是仓库、没人在里面聊过的
  文件夹哪一路都不沾，手机上就选不到它。每次现读，不走扫描缓存——名单是活的。

**cwd 字符串都是不可信的**（文件谁都能写）：必须是绝对路径、能 ``resolve`` 到真实存在的目录，
并且过得了 :func:`allowlist.check_addable` 的硬拒绝（根、主目录本身、系统目录、密钥目录）——
否则丢掉。来自 session / claude / codex 的、不在白名单里的会留着并标 ``allowed=false``（那是用户
真在里面干过活的地方，手机可以「申请」）；**白名单之外不会主动去枚举任何文件系统**——git 那一路
只走白名单目录。

发给手机的路径一律缩写成 ``~/…``。id 是不透明的哈希，服务端自己能从索引里反查出路径；手机永远
不需要（也不该）自己拼路径。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import structlog

from .allowlist import AllowList, AllowlistError, abbreviate, check_addable
from .store import TaskStore

log = structlog.get_logger(__name__)

SRC_SESSION = "session"
SRC_CLAUDE = "claude"
SRC_CODEX = "codex"
SRC_GIT = "git"
SRC_FAVORITE = "favorite"
SRC_ALLOWED = "allowed"

ACCESS_LISTED = "listed"
ACCESS_ONCE = "once"
ACCESS_NONE = "none"

SCAN_TTL_SECONDS = 300.0
SCAN_BUDGET_SECONDS = 3.0
MAX_CLAUDE_FILES = 200
MAX_CODEX_FILES = 200
MAX_REPOS = 500
GIT_MAX_DEPTH = 3
MAX_ITEMS = 300
# 一个 jsonl 文件头最多读这么多（codex 第一行的 base_instructions 就有几十 KB）。
_HEAD_BYTES = 1024 * 1024
_HEAD_LINES = 60

_SKIP_DIRS = frozenset(
    {"node_modules", ".build", "venv", ".venv", "Library", "__pycache__", "target", "build", "dist",
     "Pods", "DerivedData"}
)


def project_id(path: Path) -> str:
    """真实路径 → 稳定的不透明 id。"""
    digest = hashlib.sha256(os.path.normcase(str(path)).encode("utf-8")).hexdigest()
    return "p_" + digest[:16]


def _key(path: Path) -> str:
    return os.path.normcase(str(path))


def _iso_to_epoch(raw: str) -> float | None:
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def clean_cwd(raw: object) -> Path | None:
    """把一个不可信的 cwd 字符串变成「真实存在、可展示」的目录，不行返回 None。"""
    if not isinstance(raw, str) or not raw or "\x00" in raw or len(raw) > 4096:
        return None
    if not os.path.isabs(raw):
        return None  # 不展开 ~、不认相对路径：这是别人写进文件里的字符串
    try:
        resolved = Path(raw).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not resolved.is_dir():
        return None
    try:
        check_addable(resolved)  # 只借它的硬拒绝；broad 只是警告，不抛
    except AllowlistError:
        return None
    return resolved


def read_git_branch(path: Path) -> str | None:
    """读 ``.git/HEAD`` 得分支名（不起子进程）。游离 HEAD 给 7 位短 sha；不是仓库给 None。"""
    git = path / ".git"
    try:
        if git.is_file():  # worktree / submodule：``gitdir: <路径>``
            line = git.read_text(encoding="utf-8", errors="replace").strip()
            if not line.startswith("gitdir:"):
                return None
            gitdir = Path(line[len("gitdir:"):].strip())
            if not gitdir.is_absolute():
                gitdir = path / gitdir
        else:
            gitdir = git
        head = (gitdir / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if head.startswith("ref:"):
        ref = head[4:].strip()
        return ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
    return head[:7] or None


def _head_records(path: Path):
    """一个 jsonl 文件开头的几条记录（坏行跳过，读不动就停）。"""
    read = 0
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                read += len(line)
                if i >= _HEAD_LINES or read > _HEAD_BYTES:
                    return
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    yield rec
    except OSError:
        return


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


@dataclass(slots=True)
class _Found:
    path: Path
    sources: set[str] = field(default_factory=set)
    last_used: float | None = None
    pinned: bool = False

    def touch(self, source: str, when: float | None) -> None:
        self.sources.add(source)
        if when is not None and (self.last_used is None or when > self.last_used):
            self.last_used = when


class Favorites:
    """收藏夹，存 ``data/project_favorites.json``（按真实路径）。``path=None`` 就只在内存里。"""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._items: dict[str, str] = {}  # key → 真实路径
        if path is not None and path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                for row in data.get("favorites") or []:
                    p = row.get("path") if isinstance(row, dict) else None
                    if isinstance(p, str) and p:
                        self._items[_key(Path(p))] = p
            except (OSError, ValueError, AttributeError):
                log.warning("收藏夹读不了，按空的处理")

    def paths(self) -> list[Path]:
        with self._lock:
            return [Path(p) for p in self._items.values()]

    def has(self, path: Path) -> bool:
        with self._lock:
            return _key(path) in self._items

    def set(self, path: Path, on: bool) -> None:
        with self._lock:
            if on:
                self._items[_key(path)] = str(path)
            else:
                self._items.pop(_key(path), None)
            self._save()

    def _save(self) -> None:
        if self._path is None:
            return
        payload = {"favorites": [{"path": p} for p in self._items.values()]}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".favorites.", dir=str(self._path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self._path)


class ProjectIndex:
    """合并后的项目列表。慢的扫描（claude / codex / git）缓存 5 分钟，会话和收藏每次现算。"""

    def __init__(
        self,
        store: TaskStore,
        allowlist: AllowList,
        favorites: Favorites | None = None,
        *,
        claude_root: Callable[[], Path] | None = None,
        codex_root: Callable[[], Path] | None = None,
        now: Callable[[], float] = time.time,
        scan_ttl: float = SCAN_TTL_SECONDS,
        scan_budget: float = SCAN_BUDGET_SECONDS,
    ) -> None:
        self._store = store
        self._allow = allowlist
        self.favorites = favorites or Favorites()
        self._claude_root = claude_root or (lambda: Path.home() / ".claude" / "projects")
        self._codex_root = codex_root or (lambda: Path.home() / ".codex" / "sessions")
        self._now = now
        self._ttl = scan_ttl
        self._budget = scan_budget
        self._lock = threading.Lock()
        self._scan: dict[str, _Found] = {}
        self._scanned_at: float | None = None
        self._by_id: dict[str, Path] = {}

    # ── 扫描 ───────────────────────────────────────────

    def _add(self, found: dict[str, _Found], raw: object, source: str, when: float | None) -> None:
        path = clean_cwd(raw) if not isinstance(raw, Path) else clean_cwd(str(raw))
        if path is None:
            return
        f = found.setdefault(_key(path), _Found(path))
        f.touch(source, when)

    def _scan_claude(self, found: dict[str, _Found], deadline: float) -> None:
        root = self._claude_root()
        files: list[tuple[float, Path]] = []
        try:
            for proj in root.iterdir():
                if not proj.is_dir() or proj.is_symlink():
                    continue
                for f in proj.glob("*.jsonl"):
                    m = _mtime(f)
                    if m is not None:
                        files.append((m, f))
        except OSError:
            return
        files.sort(key=lambda x: x[0], reverse=True)
        for m, f in files[:MAX_CLAUDE_FILES]:
            if time.monotonic() > deadline:
                break
            for rec in _head_records(f):
                if "cwd" in rec:
                    self._add(found, rec.get("cwd"), SRC_CLAUDE, m)
                    break

    def _scan_codex(self, found: dict[str, _Found], deadline: float) -> None:
        root = self._codex_root()
        files: list[tuple[float, Path]] = []
        try:
            # YYYY/MM/DD/*.jsonl，路径名字典序 = 时间序；只取最新的一批再 stat。
            names = sorted(root.glob("*/*/*/*.jsonl"), reverse=True)[:MAX_CODEX_FILES]
        except OSError:
            return
        for f in names:
            m = _mtime(f)
            if m is not None:
                files.append((m, f))
        for m, f in files:
            if time.monotonic() > deadline:
                break
            for rec in _head_records(f):
                if rec.get("type") == "session_meta":
                    payload = rec.get("payload")
                    if isinstance(payload, dict):
                        self._add(found, payload.get("cwd"), SRC_CODEX, m)
                    break

    def _scan_git(self, found: dict[str, _Found], deadline: float) -> None:
        count = 0
        for root_entry in self._allow.dirs():
            try:
                root = root_entry.expanduser().resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            stack: list[tuple[Path, int]] = [(root, 0)]
            while stack:
                if time.monotonic() > deadline or count >= MAX_REPOS:
                    return
                d, depth = stack.pop()
                try:
                    entries = list(os.scandir(d))
                except OSError:
                    continue
                if any(e.name == ".git" for e in entries):
                    f = found.setdefault(_key(d), _Found(d))
                    f.sources.add(SRC_GIT)
                    count += 1
                    continue  # 仓库里面不再找嵌套仓库
                if depth >= GIT_MAX_DEPTH:
                    continue
                for e in entries:
                    name = e.name
                    if name.startswith(".") or name in _SKIP_DIRS:
                        continue
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append((Path(e.path), depth + 1))
                    except OSError:
                        continue

    def _rescan(self) -> None:
        deadline = time.monotonic() + self._budget
        found: dict[str, _Found] = {}
        self._scan_claude(found, deadline)
        self._scan_codex(found, deadline)
        self._scan_git(found, deadline)
        self._scan = found
        self._scanned_at = self._now()
        log.info("项目索引：重新扫描", count=len(found))

    # ── 合并 ───────────────────────────────────────────

    def build(self, refresh: bool = False) -> tuple[list[dict], str | None]:
        """``(items, default_id)``。同步、会碰磁盘，调用方放进线程里跑。"""
        with self._lock:
            stale = self._scanned_at is None or (self._now() - self._scanned_at) > self._ttl
            if refresh or stale:
                self._rescan()
            merged: dict[str, _Found] = {
                k: _Found(v.path, set(v.sources), v.last_used) for k, v in self._scan.items()
            }
            default_path: Path | None = None
            for s in self._store.list_sessions(include_archived=True):
                path = clean_cwd(s.workdir)
                if path is None:
                    continue
                when = _iso_to_epoch(s.last_active_at)
                f = merged.setdefault(_key(path), _Found(path))
                f.touch(SRC_SESSION, when)
                f.pinned = f.pinned or s.pinned
                if default_path is None and s.archived_at is None:
                    default_path = path
            for fav in self.favorites.paths():
                path = clean_cwd(str(fav))
                if path is not None:
                    merged.setdefault(_key(path), _Found(path)).sources.add(SRC_FAVORITE)

            # 名单里的文件夹本身。只读名单（env + 电脑上加的），不看「允许一次」和会话名下的授权；
            # 和别的来源过同一道 clean_cwd：不存在的、不是目录的、硬拒绝的（.env 是手写的，没人校验）不给。
            for entry in self._allow.entries():
                path = clean_cwd(str(entry.path.expanduser()))
                if path is not None:
                    merged.setdefault(_key(path), _Found(path)).sources.add(SRC_ALLOWED)

            items = [self._item(f) for f in merged.values()]
            items.sort(
                key=lambda i: (
                    i["last_used"] is None,
                    -(i["last_used"] or 0),
                    i["name"].lower(),
                )
            )
            if len(items) > MAX_ITEMS:
                # 太多就截掉最久没用的，但名单里的文件夹本身不截：用户亲手允许的，一定选得到。
                room = max(0, MAX_ITEMS - sum(1 for i in items if SRC_ALLOWED in i["sources"]))
                kept: list[dict] = []
                for i in items:
                    if SRC_ALLOWED in i["sources"]:
                        kept.append(i)
                    elif room > 0:
                        kept.append(i)
                        room -= 1
                items = kept
            by_id = {project_id(f.path): f.path for f in merged.values()}
            self._by_id = {i["id"]: by_id[i["id"]] for i in items}
            default_id = None
            if default_path is not None:
                pid = project_id(default_path)
                if pid in self._by_id:
                    default_id = pid
            return items, default_id

    def _item(self, f: _Found) -> dict:
        path = f.path
        if self._allow.allows(path):
            access = ACCESS_LISTED
        elif self._allow.has_once(path):
            access = ACCESS_ONCE
        else:
            access = ACCESS_NONE
        order = [SRC_SESSION, SRC_CLAUDE, SRC_CODEX, SRC_GIT, SRC_FAVORITE, SRC_ALLOWED]
        return {
            "id": project_id(path),
            "name": path.name or str(path),
            "path": abbreviate(path),
            "allowed": access != ACCESS_NONE,
            "access": access,
            "branch": read_git_branch(path),
            "last_used": int(f.last_used) if f.last_used is not None else None,
            "sources": [s for s in order if s in f.sources],
            "favorite": self.favorites.has(path),
            "pinned": f.pinned,
        }

    # ── 反查 ───────────────────────────────────────────

    def path_for_id(self, pid: str) -> Path | None:
        """id → 真实路径。只认索引里出现过的（手机拼不出一个能解析的 id）。"""
        if not isinstance(pid, str) or not pid.startswith("p_"):
            return None
        with self._lock:
            known = self._by_id.get(pid)
        if known is None:
            self.build()
            with self._lock:
                known = self._by_id.get(pid)
        if known is None:
            return None
        return known if known.is_dir() else None
