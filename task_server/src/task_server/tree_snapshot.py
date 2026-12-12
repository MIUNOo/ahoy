# SPDX-License-Identifier: AGPL-3.0-only
"""Bash 改的文件：命令前后各给工作目录拍一张「轻量快照」，比出增删改（2026-10-03）。

用户原话：「显示改动的功能，删除文件没有显示，这是要修复的」——agent 用
``rm`` 删了两个文件，transcript 里一行都没有。Edit / Write 有入参里的路径，
Bash 没有：``rm``、``sed -i``、``mv``、``git checkout -- .``、跑个脚本，改了
哪些文件只有文件系统知道。所以这里不猜命令，看目录：

- **快照只记 stat**：路径 → ``(大小, mtime_ns, inode)``。不读内容，几千个文件
  几十毫秒（实测数字见决策记录）。跳过 ``.git``、``node_modules``、``.venv``、
  ``__pycache__``、构建目录这些——它们要么不是用户写的，要么一跑测试就刷一屏。
- **有上限**：文件数、深度、耗时三样封顶。超了就**降级**成只看命令里点名的
  那些路径（``rm a.txt b/``——``a.txt`` 和 ``b/`` 下面的文件），大仓库里
  ``rm hello.txt`` 照样看得见。
- **删掉的文件内容从哪来**（stat 快照里没有内容）：
  1. :class:`ContentCache`：命令里点名的文件命令跑之前先读一份；小文件顺手
     读一些（每次有预算）；Edit / Write / 上一次 Bash 之后读到的内容也记着。
     按 stat 对得上才用——对不上说明中间又被改过，那份内容不算数。
  2. git：工作目录在 git 仓库里、而且这个文件命令跑之前和 index 里记的 stat
     （大小 + mtime）一模一样——说明它当时就是 index 里那份，从 index 取。
     这是 git 自己判断「文件没改过」用的同一条依据。
  3. 都拿不到：只报「已删除（N 字节）」。
- ``mv`` 不换 inode、不改 mtime：删掉的和新出现的两个路径 stat 三样都相同，
  就是重命名。
"""

from __future__ import annotations

import fnmatch
import glob
import os
import shlex
import subprocess
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import structlog

log = structlog.get_logger(__name__)

# ── 上限 ────────────────────────────────────────────────

# 整棵树最多看这么多个文件 / 这么深 / 这么久，超了就降级成只看点名的路径。
MAX_SCAN_FILES = 20_000
MAX_SCAN_DEPTH = 24
MAX_SCAN_SECONDS = 0.4
# 命令里点名的目录（``rm -rf build2/``）最多展开这么多个文件。
MAX_NAMED_FILES = 2_000
# 命令里最多认这么多个像路径的词。
MAX_NAMED_TOKENS = 200

# 内容缓存：总量、单个文件、每次 Bash 前「顺手读」的预算。
CACHE_MAX_BYTES = 32 * 1024 * 1024
SWEEP_FILE_BYTES = 256 * 1024
SWEEP_BUDGET_BYTES = 4 * 1024 * 1024
SWEEP_BUDGET_SECONDS = 0.1
# 点名的文件读之前的预算（单个文件的上限跟 diffs.MAX_FILE_BYTES 一样是 1MB）。
NAMED_BUDGET_BYTES = 16 * 1024 * 1024
NAMED_FILE_BYTES = 1_000_000

# 这些目录不进快照：版本库元数据、依赖、虚拟环境、缓存、构建产物。
SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".cache",
        ".gradle",
        ".idea",
        ".next",
        ".nuxt",
        ".turbo",
        ".parcel-cache",
        ".build",
        ".swiftpm",
        "build",
        "dist",
        "DerivedData",
        "Pods",
        "target",
        "coverage",
        "htmlcov",
        ".terraform",
    }
)
SKIP_DIR_SUFFIXES = (".egg-info",)
SKIP_FILES = frozenset({".DS_Store"})
SKIP_FILE_PATTERNS = ("*.pyc", "*.pyo", "*.swp", "*.swo", "*~", ".coverage", ".coverage.*")

# 一个文件的 stat 指纹：(大小, mtime_ns, inode)。
Sig = tuple[int, int, int]


def _skip_dir(name: str) -> bool:
    return name in SKIP_DIRS or name.endswith(SKIP_DIR_SUFFIXES)


def _skip_file(name: str) -> bool:
    if name in SKIP_FILES:
        return True
    return any(fnmatch.fnmatchcase(name, p) for p in SKIP_FILE_PATTERNS)


def file_sig(path: str) -> Sig | None:
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    if not _is_regular(st.st_mode):
        return None
    return (st.st_size, st.st_mtime_ns, st.st_ino)


def _is_regular(mode: int) -> bool:
    import stat as _stat

    return _stat.S_ISREG(mode)


# ── 命令里点名的路径 ────────────────────────────────────

_GLOB_CHARS = set("*?[")
_REDIRECT_PREFIXES = ("&>>", "&>", "2>>", "2>", "1>>", "1>", ">>", ">", "<")


def named_paths(command: str, workdir: Path) -> list[str]:
    """命令里像路径的那些词 → 工作目录里的绝对路径（存不存在都算）。

    只是个**提示**：降级模式靠它看点名的文件，内容缓存靠它决定先读哪些。
    认错了没关系（``s/foo/bar/`` 拼出来的路径不存在，前后都 stat 不到，比不出
    改动）；认漏了也没关系（完整快照照样看得到，只是内容可能没留住）。
    """
    root = os.path.normpath(str(workdir))
    real_root = os.path.realpath(root)
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        tokens = command.split()
    found: list[str] = []
    seen: set[str] = set()

    def add(path: str) -> None:
        if path not in seen and len(found) < MAX_NAMED_TOKENS:
            seen.add(path)
            found.append(path)

    for raw in tokens:
        token = raw
        for prefix in _REDIRECT_PREFIXES:
            if token.startswith(prefix):
                token = token[len(prefix):]
                break
        if not token or token.startswith("-") or token.isdigit() or set(token) <= set(";&|()<>"):
            continue
        if "=" in token and not token.startswith(("/", ".")) and "/" not in token.split("=", 1)[0]:
            continue  # VAR=value
        token = os.path.expanduser(token)
        if any(c in _GLOB_CHARS for c in token):
            pattern = token if os.path.isabs(token) else os.path.join(root, token)
            for match in glob.iglob(pattern):
                if len(found) >= MAX_NAMED_TOKENS:
                    break
                _maybe_add(os.path.normpath(match), root, real_root, add)
            continue
        candidate = token if os.path.isabs(token) else os.path.join(root, token)
        _maybe_add(os.path.normpath(candidate), root, real_root, add)
    return found


def _maybe_add(path: str, root: str, real_root: str, add) -> None:
    if path.startswith(real_root + os.sep) and real_root != root:
        path = root + path[len(real_root):]
    if path.startswith(root + os.sep):
        add(path)


# ── 快照 ────────────────────────────────────────────────


@dataclass(slots=True)
class TreeSnapshot:
    """工作目录某一刻的 stat 快照。

    ``complete=False`` 表示整棵树太大没走完，``entries`` 里只有点名路径下的文件——
    比的时候也只比那些（见 :func:`compare`）。
    """

    entries: dict[str, Sig] = field(default_factory=dict)
    complete: bool = True
    roots: tuple[str, ...] = ()
    files_seen: int = 0
    elapsed: float = 0.0


def _walk(
    top: str, entries: dict[str, Sig], *, max_files: int, max_depth: int, deadline: float
) -> bool:
    """把 ``top`` 下的普通文件记进 ``entries``。走完返回 True，超限返回 False。"""
    stack: list[tuple[str, int]] = [(top, 0)]
    while stack:
        current, depth = stack.pop()
        try:
            it = os.scandir(current)
        except OSError:
            continue
        with it:
            for entry in it:
                name = entry.name
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if _skip_dir(name):
                            continue
                        if depth + 1 > max_depth:
                            return False
                        stack.append((entry.path, depth + 1))
                        continue
                    if not entry.is_file(follow_symlinks=False) or _skip_file(name):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if st.st_ino == 0:
                        # Windows：scandir 带回来的 stat 里 inode 恒为 0，和 file_sig（os.stat）对不上，
                        # 重命名也认不出来。多问一次拿真的文件号（慢一些，超时就按老规矩降级）。
                        st = os.stat(entry.path, follow_symlinks=False)
                except OSError:
                    continue
                entries[entry.path] = (st.st_size, st.st_mtime_ns, st.st_ino)
                if len(entries) > max_files:
                    return False
        # >=：Windows 的单调时钟一格约 16 毫秒，预算为 0 时「此刻」可能还等于起点。
        if time.monotonic() >= deadline:
            return False
    return True


def scan_tree(
    workdir: Path,
    roots: Iterable[str] = (),
    *,
    max_files: int | None = None,
    max_depth: int | None = None,
    max_seconds: float | None = None,
    named_only: bool = False,
) -> TreeSnapshot:
    """拍一张快照。``roots`` 是命令里点名的路径——整棵树走不完时只看它们。

    ``named_only``：已经知道这棵树走不完（这一轮前面试过），直接只看点名的。
    """
    if named_only:
        started = time.monotonic()
        roots = tuple(roots)
        entries = _named_entries(roots)
        return TreeSnapshot(
            entries=entries, complete=False, roots=roots, files_seen=len(entries),
            elapsed=time.monotonic() - started,
        )
    max_files = MAX_SCAN_FILES if max_files is None else max_files
    max_depth = MAX_SCAN_DEPTH if max_depth is None else max_depth
    max_seconds = MAX_SCAN_SECONDS if max_seconds is None else max_seconds
    started = time.monotonic()
    top = os.path.normpath(str(workdir))
    roots = tuple(roots)
    entries: dict[str, Sig] = {}
    complete = _walk(
        top, entries, max_files=max_files, max_depth=max_depth,
        deadline=started + max_seconds,
    )
    seen = len(entries)
    if not complete:
        entries = _named_entries(roots)
    else:
        # 点名的单个文件即使在跳过的目录里（``rm build/out.txt``）也算——
        # 用户亲口点的名。``.git`` 里面的除外。
        for path in roots:
            if path in entries or f"{os.sep}.git{os.sep}" in path + os.sep:
                continue
            sig = file_sig(path)
            if sig is not None:
                entries[path] = sig
    return TreeSnapshot(
        entries=entries, complete=complete, roots=roots, files_seen=seen,
        elapsed=time.monotonic() - started,
    )


def _named_entries(roots: Iterable[str]) -> dict[str, Sig]:
    entries: dict[str, Sig] = {}
    for path in roots:
        if os.path.isdir(path) and not os.path.islink(path):
            sub: dict[str, Sig] = {}
            _walk(path, sub, max_files=MAX_NAMED_FILES, max_depth=MAX_SCAN_DEPTH,
                  deadline=time.monotonic() + MAX_SCAN_SECONDS)
            entries.update(sub)
        else:
            sig = file_sig(path)
            if sig is not None:
                entries[path] = sig
        if len(entries) > MAX_NAMED_FILES:
            break
    return entries


def _under(path: str, roots: Iterable[str]) -> bool:
    return any(path == r or path.startswith(r + os.sep) for r in roots)


@dataclass(slots=True)
class TreeChanges:
    created: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    # (旧路径, 新路径)
    renamed: list[tuple[str, str]] = field(default_factory=list)
    # 整棵树没走完：只比了点名的路径，别处可能还有改动
    partial: bool = False
    # 之前走得完、之后走不完——这一步多出来一大堆文件
    exploded: bool = False

    @property
    def count(self) -> int:
        return len(self.created) + len(self.deleted) + len(self.modified) + len(self.renamed)


def compare(before: TreeSnapshot, after: TreeSnapshot) -> TreeChanges:
    """两张快照 → 增删改 + 重命名。"""
    changes = TreeChanges()
    if before.complete and after.complete:
        keys = before.entries.keys() | after.entries.keys()
    else:
        changes.partial = True
        changes.exploded = before.complete and not after.complete
        roots = before.roots or after.roots
        keys = {
            k for k in before.entries.keys() | after.entries.keys() if _under(k, roots)
        }
    for path in sorted(keys):
        b = before.entries.get(path)
        a = after.entries.get(path)
        if b == a:
            continue
        if b is None:
            changes.created.append(path)
        elif a is None:
            changes.deleted.append(path)
        else:
            changes.modified.append(path)
    # mv：inode、大小、mtime 都没变，只是换了个路径。
    by_sig = {}
    for path in changes.deleted:
        by_sig.setdefault(before.entries[path], path)
    for new in list(changes.created):
        old = by_sig.pop(after.entries[new], None)
        if old is not None:
            changes.created.remove(new)
            changes.deleted.remove(old)
            changes.renamed.append((old, new))
    return changes


# ── 内容缓存 ────────────────────────────────────────────


class ContentCache:
    """路径 → (stat 指纹, 内容)。只有指纹对得上时才交出内容。"""

    def __init__(self, max_bytes: int = CACHE_MAX_BYTES) -> None:
        self._max = max_bytes
        self._data: dict[str, tuple[Sig, bytes]] = {}
        self._bytes = 0

    def __len__(self) -> int:
        return len(self._data)

    @property
    def total_bytes(self) -> int:
        return self._bytes

    def get(self, path: str, sig: Sig | None) -> bytes | None:
        hit = self._data.get(path)
        if hit is None or sig is None or hit[0] != sig:
            return None
        return hit[1]

    def has(self, path: str, sig: Sig) -> bool:
        hit = self._data.get(path)
        return hit is not None and hit[0] == sig

    def put(self, path: str, sig: Sig | None, data: bytes | None) -> None:
        if sig is None or data is None:
            return
        old = self._data.pop(path, None)
        if old is not None:
            self._bytes -= len(old[1])
        if self._bytes + len(data) > self._max:
            return
        self._data[path] = (sig, data)
        self._bytes += len(data)

    def read(self, path: str, sig: Sig, limit: int) -> int:
        """读一份进缓存，返回读了多少字节（没读返回 0）。"""
        if sig[0] > limit or self.has(path, sig):
            return 0
        try:
            with open(path, "rb") as f:
                data = f.read(limit + 1)
        except OSError:
            return 0
        if len(data) != sig[0] or file_sig(path) != sig:
            return 0  # 读的时候正好在变，这份不算数
        self.put(path, sig, data)
        return len(data)

    def warm(self, snapshot: TreeSnapshot, named: Iterable[str]) -> None:
        """命令跑之前：点名的文件全读（有预算），再顺手读一些最近改过的小文件。"""
        budget = NAMED_BUDGET_BYTES
        for path in named:
            if budget <= 0:
                break
            if os.path.isdir(path):
                targets = [(p, s) for p, s in snapshot.entries.items() if _under(p, (path,))]
            else:
                sig = snapshot.entries.get(path) or file_sig(path)
                targets = [(path, sig)] if sig else []
            for p, s in targets[:MAX_NAMED_FILES]:
                budget -= self.read(p, s, NAMED_FILE_BYTES)
                if budget <= 0:
                    break
        deadline = time.monotonic() + SWEEP_BUDGET_SECONDS
        budget = SWEEP_BUDGET_BYTES
        recent = sorted(snapshot.entries.items(), key=lambda kv: kv[1][1], reverse=True)
        for path, sig in recent:
            if budget <= 0 or self._bytes >= self._max or time.monotonic() > deadline:
                break
            if sig[0] <= SWEEP_FILE_BYTES:
                budget -= self.read(path, sig, SWEEP_FILE_BYTES)


# ── git index 兜底 ──────────────────────────────────────


def _git(workdir: Path, args: list[str], stdin: bytes | None = None) -> bytes | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(workdir), *args],
            input=stdin,
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _parse_ls_debug(out: bytes) -> dict[str, tuple[int, int, int, int]]:
    """``git ls-files --debug -z`` → 路径 → (mtime 秒, mtime 纳秒, 大小, inode)。"""
    result: dict[str, tuple[int, int, int, int]] = {}
    chunks = out.split(b"\0")
    name = chunks[0]
    for chunk in chunks[1:]:
        lines = chunk.split(b"\n")
        fields: dict[str, str] = {}
        for line in lines[:-1]:
            for part in line.decode("utf-8", "replace").strip().split("\t"):
                if ":" in part:
                    k, v = part.split(":", 1)
                    fields[k.strip()] = v.strip()
        try:
            sec, nsec = (int(x) for x in fields["mtime"].split(":"))
            result[name.decode("utf-8", "surrogateescape")] = (
                sec, nsec, int(fields["size"]), int(fields.get("ino", "0")),
            )
        except (KeyError, ValueError):
            pass
        name = lines[-1]
    return result


def git_index_contents(workdir: Path, wanted: dict[str, Sig]) -> dict[str, bytes]:
    """命令跑之前和 git index 一模一样的那些文件，从 index 取回内容。

    「一模一样」= index 里记的大小、mtime（秒 + 纳秒；git 没存纳秒时只比秒）、
    inode 都和我们之前的 stat 对得上。git 自己判断文件有没有改过用的就是这几样。
    """
    if not wanted:
        return {}
    top = _git(workdir, ["rev-parse", "--show-toplevel"])
    if not top:
        return {}
    repo = os.path.realpath(top.decode().strip())
    rel: dict[str, str] = {}  # 仓库内相对路径 → 我们的路径
    for path in wanted:
        real = os.path.realpath(os.path.dirname(path))
        full = os.path.join(real, os.path.basename(path))
        if full.startswith(repo + os.sep):
            rel[os.path.relpath(full, repo)] = path
    if not rel:
        return {}
    out = _git(
        Path(repo), ["ls-files", "--debug", "-z", "--full-name", "--", *rel.keys()]
    )
    if out is None:
        return {}
    clean: list[str] = []
    for name, (sec, nsec, size, ino) in _parse_ls_debug(out).items():
        ours = rel.get(name)
        if ours is None:
            continue
        o_size, o_mtime, o_ino = wanted[ours]
        o_sec, o_nsec = divmod(o_mtime, 1_000_000_000)
        if size != o_size or sec != o_sec or (nsec and nsec != o_nsec) or (ino and ino != o_ino):
            continue
        clean.append(name)
    if not clean:
        return {}
    batch = "".join(f":{name}\n" for name in clean).encode()
    out = _git(Path(repo), ["cat-file", "--batch"], stdin=batch)
    if out is None:
        return {}
    found: dict[str, bytes] = {}
    pos = 0
    for name in clean:
        nl = out.find(b"\n", pos)
        if nl < 0:
            break
        header = out[pos:nl].split()
        pos = nl + 1
        if len(header) != 3 or header[1] != b"blob":
            continue  # "<name> missing"
        size = int(header[2])
        data = out[pos:pos + size]
        pos += size + 1
        if len(data) == wanted[rel[name]][0]:
            found[rel[name]] = data
    return found
