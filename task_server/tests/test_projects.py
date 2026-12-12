# SPDX-License-Identifier: AGPL-3.0-only
"""选项目（2026-11-28，docs/2026-11-28-选项目.md）：活白名单、项目索引、按 id 建会话、访问申请。

所有测试都在 tmp 目录里：HOME 被换成假的，``~/.claude`` / ``~/.codex`` 是假的，**不碰真实的**。
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from private_files import assert_private

from task_server.access_requests import (
    STATE_ADDED,
    STATE_ALLOWED_ONCE,
    STATE_DENIED,
    STATE_EXPIRED,
    STATE_PENDING,
    AccessRequests,
)
from task_server.allowlist import (
    CODE_BROAD,
    CODE_FROM_ENV,
    CODE_HOME,
    CODE_NOT_DIR,
    CODE_NOT_FOUND,
    CODE_ROOT,
    CODE_SENSITIVE,
    CODE_SYSTEM,
    AllowList,
    AllowlistError,
    CODE_NO_ACCESS,
    check_addable,
)
from task_server.api import ActiveProject, create_app
from task_server.events import EVENT_ACCESS_REQUEST, EVENT_PROJECT_ACCESS
from task_server.executor import TaskExecutor
from task_server.policy import PolicyViolation, resolve_workdir
from task_server.projects import Favorites, ProjectIndex, clean_cwd, project_id, read_git_branch
from task_server.store import TaskStore

# 用 chmod 000 造一个「进程不许看」的目录：Windows 上 chmod 只管只读位，锁不住；root 也锁不住。
CANNOT_LOCK_DIRS = os.name == "nt" or os.geteuid() == 0
CANNOT_LOCK_REASON = "chmod 000 锁不住目录（Windows 的 chmod 只管只读位；root 不受目录权限限制）"

TOKEN = "t" * 40
CONSOLE = {"X-Console-Token": TOKEN}


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = (tmp_path / "home").resolve()
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))  # Windows 的 Path.home() 看这个
    return h


@pytest.fixture
def code(home):
    """白名单里的那个文件夹：~/dev/code（深度 2，不算「很宽」）。"""
    c = home / "dev" / "code"
    (c / "demo").mkdir(parents=True)
    return c


@pytest.fixture
def outside(home):
    """白名单之外、但真实存在的项目。"""
    p = home / "other" / "foo"
    p.mkdir(parents=True)
    return p


def _pid(items: list[dict], name: str) -> str:
    return next(i["id"] for i in items if i["name"] == name)


def _git(path: Path, head: str = "ref: refs/heads/main\n") -> Path:
    (path / ".git").mkdir(parents=True, exist_ok=True)
    (path / ".git" / "HEAD").write_text(head)
    return path


# ───────────────────────── 白名单本身 ─────────────────────────


class TestAllowListCrud:
    def test_add_remove_and_persist(self, tmp_path, code, outside):
        f = tmp_path / "data" / "allowed_dirs.json"
        al = AllowList(f, env=[code])
        entry = al.add(outside)
        assert entry.source == "managed" and entry.removable
        assert outside in al.dirs()
        # 重新读文件也在（重启不丢）
        assert outside in AllowList(f, env=[code]).dirs()
        al.remove(outside)
        assert outside not in al.dirs()
        assert outside not in AllowList(f, env=[code]).dirs()
        assert_private(f)

    def test_add_is_idempotent_and_dedupes_env(self, tmp_path, code):
        al = AllowList(tmp_path / "a.json", env=[code])
        al.add(code)
        al.add(code)
        assert len(al.entries()) == 1 and al.entries()[0].source == "env"

    def test_env_entries_cannot_be_removed(self, tmp_path, code):
        al = AllowList(tmp_path / "a.json", env=[code])
        with pytest.raises(AllowlistError) as e:
            al.remove(code)
        assert e.value.code == CODE_FROM_ENV

    def test_remove_unknown(self, tmp_path, code):
        with pytest.raises(AllowlistError):
            AllowList(tmp_path / "a.json", env=[code]).remove("/nope")

    def test_external_edit_is_hot_reloaded(self, tmp_path, code, outside):
        f = tmp_path / "a.json"
        al = AllowList(f, env=[code])
        assert outside not in al.dirs()
        f.write_text(json.dumps({"dirs": [{"path": str(outside), "added_at": "x"}], "pad": "y" * 7}))
        assert outside in al.dirs()  # 没重启、没重建对象

    def test_corrupt_file_means_empty_not_open(self, tmp_path, code):
        f = tmp_path / "a.json"
        f.write_text("{not json")
        al = AllowList(f, env=[])
        assert al.dirs() == [] and al.is_empty()

    def test_env_is_read_live(self, tmp_path, code, outside):
        box = [code]
        al = AllowList(None, env=lambda: box)
        assert al.dirs() == [code]
        box.append(outside)
        assert outside in al.dirs()


class TestCheckAddable:
    def test_normal_project_is_fine(self, code):
        resolved, warnings = check_addable(code)
        assert resolved == code and warnings == []

    @pytest.mark.parametrize(
        "raw,code_",
        [("/", CODE_ROOT), ("/System", CODE_SYSTEM), ("/usr/bin", CODE_SYSTEM), ("/etc", CODE_SYSTEM)],
    )
    def test_system_paths_refused(self, raw, code_, home):
        if os.name == "nt":
            pytest.skip("这几条是 macOS / Linux 的系统目录；Windows 的那张表在 test_winpaths.py 里测")
        if not Path(raw).exists():
            pytest.skip(f"这个系统上没有 {raw}（macOS 和 Linux 的系统目录不完全一样）")
        with pytest.raises(AllowlistError) as e:
            check_addable(raw)
        assert e.value.code == code_

    def test_home_and_ancestors_refused(self, home):
        for p in (home, home.parent, home.parent.parent):
            with pytest.raises(AllowlistError) as e:
                check_addable(p)
            assert e.value.code in (CODE_HOME, CODE_ROOT)

    def test_symlink_to_home_refused(self, home, tmp_path):
        link = tmp_path / "innocent"
        link.symlink_to(home)
        with pytest.raises(AllowlistError) as e:
            check_addable(link)
        assert e.value.code == CODE_HOME

    def test_sensitive_home_dirs_refused_including_children(self, home):
        (home / ".ssh" / "keys").mkdir(parents=True)
        # 放应用数据的那棵树：macOS 是 ~/Library，Windows 是 ~\AppData。
        app_data = home / ("AppData" if os.name == "nt" else "Library") / "Mail"
        app_data.mkdir(parents=True)
        for p in (home / ".ssh", home / ".ssh" / "keys", app_data):
            with pytest.raises(AllowlistError) as e:
                check_addable(p)
            assert e.value.code == CODE_SENSITIVE

    def test_broad_needs_confirmation(self, home, tmp_path):
        (home / "Documents").mkdir()
        resolved, warnings = check_addable(home / "Documents")
        assert warnings == ["broad"]
        al = AllowList(tmp_path / "a.json", env=[])
        with pytest.raises(AllowlistError) as e:
            al.add(home / "Documents")
        assert e.value.code == CODE_BROAD
        al.add(home / "Documents", confirm_broad=True)
        assert al.dirs()

    def test_missing_and_file(self, home):
        with pytest.raises(AllowlistError) as e:
            check_addable(home / "nope")
        assert e.value.code == CODE_NOT_FOUND
        f = home / "f.txt"
        f.write_text("x")
        with pytest.raises(AllowlistError) as e:
            check_addable(f)
        assert e.value.code == CODE_NOT_DIR

    def test_desktop_subfolder_is_addable_after_confirmation(self, home, tmp_path):
        # 2026-12-07 真机：把桌面上的一个文件夹加进来被「拒绝」。服务端的规矩是「桌面 / 文稿 / 下载里的
        # 任何位置都只是警告」——确认之后能加，不是硬拒绝。
        proj = home / "Desktop" / "my-project"
        proj.mkdir(parents=True)
        resolved, warnings = check_addable(proj)
        assert resolved == proj and warnings == ["broad"]
        al = AllowList(tmp_path / "a.json", env=[])
        al.add(proj, confirm_broad=True)
        assert al.allows(proj) and not al.allows(home / "Desktop")

    @pytest.mark.skipif(CANNOT_LOCK_DIRS, reason=CANNOT_LOCK_REASON)
    def test_unreadable_folder_is_not_reported_as_missing(self, home):
        # 文件夹在、但这个进程不许看（权限 / macOS 隐私保护）：以前报成「不存在」。
        locked = home / "Desktop"
        (locked / "proj").mkdir(parents=True)
        locked.chmod(0o000)
        try:
            with pytest.raises(AllowlistError) as e:
                check_addable(locked / "proj")
            assert e.value.code == CODE_NO_ACCESS
        finally:
            locked.chmod(0o700)

    @pytest.mark.skipif(
        os.name == "nt",
        reason="测的是 macOS 的临时目录（/private/var/folders 下）不算系统目录；这里的假用户目录在 tmp_path 里，"
        "旁边的目录在 Windows 的表里等于「别人的用户目录」，本来就该拒绝（见 test_winpaths.py）",
    )
    def test_pytest_style_tmp_dirs_are_not_system(self, tmp_path, home):
        # macOS 的临时目录在 /private/var/folders 下：/var 只拒绝它自己，不拒绝整棵树。
        d = tmp_path / "proj"
        d.mkdir()
        check_addable(d)


class TestLiveResolve:
    def test_new_dir_is_usable_without_restart_and_removal_closes_it(self, tmp_path, code, outside):
        al = AllowList(tmp_path / "a.json", env=[code])
        with pytest.raises(PolicyViolation) as e:
            resolve_workdir(outside, al.dirs())
        assert e.value.code == "workdir_not_allowed"
        al.add(outside)
        assert resolve_workdir(outside, al.dirs()) == outside
        al.remove(outside)
        with pytest.raises(PolicyViolation):
            resolve_workdir(outside, al.dirs())

    def test_dotdot_and_symlink_escapes(self, tmp_path, code, outside):
        al = AllowList(tmp_path / "a.json", env=[code])
        with pytest.raises(PolicyViolation):
            resolve_workdir(code / "demo" / ".." / ".." / ".." / "other" / "foo", al.dirs())
        link = code / "sneaky"
        link.symlink_to(outside)
        with pytest.raises(PolicyViolation):
            resolve_workdir(link, al.dirs())

    def test_tilde_expands_on_the_server(self, home, code):
        assert resolve_workdir("~/dev/code/demo", [code]) == code / "demo"

    def test_empty_means_nothing_allowed(self, code):
        with pytest.raises(PolicyViolation) as e:
            resolve_workdir(code, [])
        assert e.value.code == "no_allowed_dirs"

    def test_once_grant_is_scoped_consumed_and_expires(self, tmp_path, code, outside):
        clock = Clock()
        al = AllowList(tmp_path / "a.json", env=[code], clock=clock)
        other = outside.parent / "bar"
        other.mkdir()
        al.grant_once(outside, ttl=60)
        assert al.has_once(outside) and not al.has_once(other)
        assert al.consume_once(outside) and not al.consume_once(outside)
        al.grant_once(outside, ttl=60)
        clock.advance(61)
        assert not al.has_once(outside)

    def test_session_grant_persists_and_only_covers_that_session(self, tmp_path, code, outside):
        f = tmp_path / "a.json"
        al = AllowList(f, env=[code])
        al.bind_session("s1", outside)
        assert outside in al.dirs("s1") and outside not in al.dirs("s2") and outside not in al.dirs()
        assert outside in AllowList(f, env=[code]).dirs("s1")
        assert AllowList(f, env=[code]).prune_sessions([]) == 1


# ───────────────────────── 项目索引 ─────────────────────────


def _claude_session(root: Path, proj: str, cwd: str, mtime: float, name: str = "a.jsonl") -> Path:
    d = root / proj
    d.mkdir(parents=True, exist_ok=True)
    f = d / name
    f.write_text(
        json.dumps({"type": "summary"}) + "\n" + "not json\n" + json.dumps({"cwd": cwd, "type": "user"}) + "\n"
    )
    os.utime(f, (mtime, mtime))
    return f


def _codex_session(root: Path, day: str, cwd: object, mtime: float) -> Path:
    d = root / day
    d.mkdir(parents=True, exist_ok=True)
    f = d / "rollout-1.jsonl"
    f.write_text(
        json.dumps({"type": "session_meta", "payload": {"cwd": cwd, "base_instructions": "x" * 5000}}) + "\n"
    )
    os.utime(f, (mtime, mtime))
    return f


@pytest.fixture
def world(tmp_path, home, code, outside):
    store = TaskStore(tmp_path / "tasks.db")
    al = AllowList(tmp_path / "data" / "allowed_dirs.json", env=[code])
    claude, codex = home / ".claude" / "projects", home / ".codex" / "sessions"
    claude.mkdir(parents=True)
    codex.mkdir(parents=True)
    clock = Clock()
    idx = ProjectIndex(
        store, al, Favorites(tmp_path / "data" / "fav.json"),
        claude_root=lambda: claude, codex_root=lambda: codex, now=clock,
    )
    yield type("W", (), dict(store=store, al=al, idx=idx, claude=claude, codex=codex, clock=clock))
    store.close()


class TestProjectIndex:
    def test_merge_dedupe_sources_and_recency(self, world, code, outside):
        _claude_session(world.claude, "-x", str(outside), 2000)
        _claude_session(world.claude, "-y", str(code / "demo"), 3000)
        _codex_session(world.codex, "2026/11/27", str(outside), 5000)  # 同一个路径：并起来
        world.store.create_session(str(code / "demo"), "t")
        _git(code / "demo")
        items, default_id = world.idx.build()
        by_name = {i["name"]: i for i in items}
        assert set(by_name) == {"foo", "demo", "code"}  # code：名单里的文件夹本身
        foo = by_name["foo"]
        assert foo["sources"] == ["claude", "codex"] and foo["last_used"] == 5000
        assert foo["allowed"] is False and foo["access"] == "none"
        assert foo["path"] == "~/other/foo"
        demo = by_name["demo"]
        assert demo["allowed"] and demo["access"] == "listed" and demo["branch"] == "main"
        assert "session" in demo["sources"] and "git" in demo["sources"]
        assert default_id == demo["id"]
        assert len({i["id"] for i in items}) == len(items)

    def test_sorted_recent_first_then_git_only_by_name(self, world, code, outside):
        _claude_session(world.claude, "-a", str(outside), 100)
        _claude_session(world.claude, "-b", str(code / "demo"), 900)
        (code / "zzz").mkdir()
        _git(code / "zzz")
        (code / "aaa").mkdir()
        _git(code / "aaa")
        items, _ = world.idx.build()
        assert [i["name"] for i in items] == ["demo", "foo", "aaa", "code", "zzz"]
        assert items[2]["last_used"] is None

    def test_untrusted_cwds_are_dropped(self, world, home, code):
        bad = ["relative/path", "~/dev/code", "/does/not/exist", "/", str(home), "/etc", 42, None,
               str(home / ".ssh"), "x\x00y"]
        (home / ".ssh").mkdir()
        for n, cwd in enumerate(bad):
            _claude_session(world.claude, f"-{n}", cwd, 1000 + n)  # type: ignore[arg-type]
            _codex_session(world.codex, f"2026/11/{n:02d}", cwd, 1000 + n)
        # 一个指向文件的 cwd
        f = code / "afile"
        f.write_text("x")
        _claude_session(world.claude, "-file", str(f), 1)
        items, _ = world.idx.build()
        assert [i["name"] for i in items] == ["code"]  # 只剩名单里的文件夹本身，坏的一条没进

    def test_clean_cwd_resolves_symlinks(self, home, code, outside):
        link = home / "alias"
        link.symlink_to(outside)
        assert clean_cwd(str(link)) == outside

    def test_git_scan_depth_skips_and_no_symlinks(self, world, code, outside):
        _git(code / "a")
        _git(code / "g1" / "g2" / "deep")  # 深度 3：能找到
        _git(code / "g1" / "g2" / "g3" / "too_deep")  # 深度 4：不找
        _git(code / "node_modules" / "pkg")
        _git(code / ".hidden" / "repo")
        _git(code / "venv" / "lib")
        _git(code / "a" / "nested")  # 仓库里面的嵌套仓库不枚举
        (code / "linked").symlink_to(outside)  # 符号链接不跟：不能借它走出白名单
        _git(outside)
        items, _ = world.idx.build()
        names = sorted(i["name"] for i in items)
        assert names == ["a", "code", "deep"]

    def test_git_scan_is_cached_until_refresh(self, world, code):
        _git(code / "first")
        assert [i["name"] for i in world.idx.build()[0]] == ["code", "first"]
        _git(code / "second")
        assert [i["name"] for i in world.idx.build()[0]] == ["code", "first"]
        assert sorted(i["name"] for i in world.idx.build(refresh=True)[0]) == ["code", "first", "second"]
        _git(code / "third")
        world.clock.advance(301)
        assert "third" in [i["name"] for i in world.idx.build()[0]]

    def test_outside_allowed_dirs_is_never_enumerated(self, world, code, outside):
        _git(outside)
        _git(outside / "child")
        # 只能从会话 / 历史里冒出来，不会被扫出来
        assert [i["name"] for i in world.idx.build(refresh=True)[0]] == ["code"]

    def test_branch_reading(self, tmp_path):
        r = _git(tmp_path / "r", "ref: refs/heads/feat/x\n")
        assert read_git_branch(r) == "feat/x"
        d = _git(tmp_path / "d", "0123456789abcdef\n")
        assert read_git_branch(d) == "0123456"
        assert read_git_branch(tmp_path) is None
        wt = tmp_path / "wt"
        wt.mkdir()
        real = tmp_path / "gitdirs" / "wt"
        real.mkdir(parents=True)
        (real / "HEAD").write_text("ref: refs/heads/side\n")
        (wt / ".git").write_text(f"gitdir: {real}\n")
        assert read_git_branch(wt) == "side"

    def test_favorites_persist_and_survive_missing_history(self, world, tmp_path, code):
        _git(code / "demo")
        items, _ = world.idx.build()
        pid = _pid(items, "demo")
        path = world.idx.path_for_id(pid)
        world.idx.favorites.set(path, True)
        assert Favorites(tmp_path / "data" / "fav.json").has(path)
        assert [i["favorite"] for i in world.idx.build()[0]] == [False, True]  # code, demo
        world.idx.favorites.set(path, False)
        assert [i["favorite"] for i in world.idx.build()[0]] == [False, False]

    def test_id_lookup_only_knows_indexed_projects(self, world, code, outside):
        _git(code / "demo")
        items, _ = world.idx.build()
        assert world.idx.path_for_id(_pid(items, "demo")) == code / "demo"
        assert world.idx.path_for_id("p_" + "0" * 16) is None
        assert world.idx.path_for_id("../../etc") is None
        assert world.idx.path_for_id(project_id(outside)) is None  # 哈希对得上也不行：没进过索引

    def test_once_grant_shows_as_allowed(self, world, outside):
        _claude_session(world.claude, "-o", str(outside), 10)
        world.al.grant_once(outside)
        item = world.idx.build()[0][0]
        assert item["allowed"] and item["access"] == "once"


class TestAllowedFoldersAreProjects:
    """名单里的每个文件夹自己就是一个项目，有没有对话历史都一样（2026-12-11）。

    实机上报的：Windows 上在启动器里选了文件夹，手机新建会话时却选不到它，除非之前在里面跑过
    Claude Code / Codex。原因不在 Windows：索引只收「有历史的」和「名单底下的 git 仓库」，名单里
    那个文件夹本身——不是仓库、没人在里面聊过——哪一路都不沾。Mac 控制台加的文件夹同样如此。
    """

    def test_env_folder_without_history_or_git_is_listed(self, world, code):
        # 报上来的那个情形：文件夹只来自 ALLOWED_DIRS，里面没有 .git，没有任何 agent 的历史。
        items, default_id = world.idx.build()
        assert [i["name"] for i in items] == ["code"]
        item = items[0]
        assert item["allowed"] is True and item["access"] == "listed"
        assert item["path"] == "~/dev/code"
        assert item["last_used"] is None and item["sources"] == ["allowed"]
        assert item["branch"] is None and item["favorite"] is False and item["pinned"] is False
        assert default_id is None
        assert world.idx.path_for_id(item["id"]) == code

    def test_console_added_folder_shows_at_once_and_leaves_at_once(self, world, home):
        # Mac 控制台那条路（本机接口 → allowed_dirs.json）。扫描缓存是热的也得立刻跟上：名单是活的。
        world.idx.build()
        fresh = home / "work" / "fresh"
        fresh.mkdir(parents=True)
        world.al.add(fresh)
        by_name = {i["name"]: i for i in world.idx.build()[0]}
        assert by_name["fresh"]["allowed"] and by_name["fresh"]["sources"] == ["allowed"]
        world.al.remove(fresh)
        assert "fresh" not in [i["name"] for i in world.idx.build()[0]]
        assert world.idx.path_for_id(by_name["fresh"]["id"]) is None

    def test_history_keeps_its_recency_and_goes_first(self, world, code, home):
        other = home / "work" / "other"
        other.mkdir(parents=True)
        world.al.add(other)
        _claude_session(world.claude, "-c", str(code), 700)
        _git(code / "demo")
        items, _ = world.idx.build()
        assert [i["name"] for i in items] == ["code", "demo", "other"]  # 有历史的在前，其余按名字
        assert items[0]["last_used"] == 700 and items[0]["sources"] == ["claude", "allowed"]
        assert items[1]["sources"] == ["git"] and items[2]["sources"] == ["allowed"]
        assert len({i["id"] for i in items}) == 3

    def test_folder_that_is_a_repo_is_one_item(self, world, code):
        _git(code)
        items, _ = world.idx.build()
        assert [(i["name"], i["sources"], i["branch"]) for i in items] == [("code", ["git", "allowed"], "main")]

    def test_other_spellings_of_one_folder_are_one_item(self, tmp_path, home, code):
        link = home / "dev" / "alias"
        link.symlink_to(code, target_is_directory=True)
        al = AllowList(None, env=[Path(str(code) + os.sep), link, code / "demo" / ".."])
        store = TaskStore(tmp_path / "t.db")
        try:
            idx = ProjectIndex(store, al, claude_root=lambda: home / "nope", codex_root=lambda: home / "nope")
            items, _ = idx.build()
            assert [(i["name"], i["path"]) for i in items] == [("code", "~/dev/code")]
        finally:
            store.close()

    def test_missing_or_dangerous_entries_are_not_offered(self, tmp_path, home, code):
        # .env 是手写的，名单本身不校验。删掉了的不给；根、主目录、密钥目录这类哪怕写进去了也不给
        # （和别的来源同一道硬拒绝）。
        (home / ".ssh").mkdir()
        f = code / "file.txt"
        f.write_text("x")
        al = AllowList(None, env=[code / "gone", f, home, home / ".ssh"])
        store = TaskStore(tmp_path / "t.db")
        try:
            idx = ProjectIndex(store, al, claude_root=lambda: home / "nope", codex_root=lambda: home / "nope")
            assert idx.build()[0] == []
        finally:
            store.close()

    def test_only_the_list_decides_never_history_or_requests(self, world, code, outside):
        # 边界没动：名单之外的，有历史就还是 allowed=false；没历史就根本不出现。「允许一次」的票、
        # 会话名下的授权都不是「名单里的文件夹」，不会因此多出一个项目。
        _claude_session(world.claude, "-o", str(outside), 10)
        sibling = outside.parent / "bar"
        sibling.mkdir()
        world.al.grant_once(sibling)
        world.al.bind_session("s_1", sibling)
        by_name = {i["name"]: i for i in world.idx.build()[0]}
        assert set(by_name) == {"code", "foo"}
        assert by_name["foo"]["allowed"] is False and by_name["foo"]["sources"] == ["claude"]

    def test_allowed_folders_survive_the_item_cap(self, world, code, monkeypatch):
        monkeypatch.setattr("task_server.projects.MAX_ITEMS", 3)
        for n in range(6):
            d = code / f"used{n}"
            d.mkdir()
            _claude_session(world.claude, f"-u{n}", str(d), 1000 + n)
        items, _ = world.idx.build()
        assert [i["name"] for i in items] == ["used5", "used4", "code"]
        assert world.idx.path_for_id(items[-1]["id"]) == code

    @pytest.mark.skipif(os.name != "nt", reason="Windows 的路径写法")
    def test_windows_spellings(self, tmp_path, home):
        # 盘符大小写、正反斜杠、末尾的分隔符、大小写不同的历史记录：都是同一个文件夹，只出一条；
        # 发给手机的路径是正斜杠。
        real = home / "dev" / "My Project"
        real.mkdir(parents=True)
        drive, rest = os.path.splitdrive(str(real))
        spellings = [
            drive.lower() + rest.replace("\\", "/") + "/",
            drive.upper() + rest.upper() + "\\",
            str(real),
        ]
        claude = home / ".claude" / "projects"
        _claude_session(claude, "C--x", drive.lower() + rest.lower(), 500)
        store = TaskStore(tmp_path / "t.db")
        try:
            for spelling in spellings:
                al = AllowList(None, env=[Path(spelling)])
                idx = ProjectIndex(store, al, claude_root=lambda: home / "nope", codex_root=lambda: home / "nope")
                items, _ = idx.build()
                assert [(i["name"], i["path"], i["sources"]) for i in items] == [
                    ("My Project", "~/dev/My Project", ["allowed"])
                ], spelling
                assert idx.path_for_id(items[0]["id"]) == real
            al = AllowList(None, env=[Path(spellings[0])])
            idx = ProjectIndex(store, al, claude_root=lambda: claude, codex_root=lambda: home / "nope")
            items, _ = idx.build()
            assert [(i["name"], i["path"], i["sources"], i["last_used"], i["allowed"]) for i in items] == [
                ("My Project", "~/dev/My Project", ["claude", "allowed"], 500, True)
            ]
        finally:
            store.close()

    @pytest.mark.skipif(os.name != "nt", reason="Windows 的短文件名")
    def test_windows_short_name(self, tmp_path, home):
        import ctypes

        real = home / "dev" / "A Long Folder Name"
        real.mkdir(parents=True)
        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.windll.kernel32.GetShortPathNameW(str(real), buf, len(buf))
        short = buf.value if n else ""
        if not short or short.lower() == str(real).lower():
            pytest.skip("这个卷没开 8.3 短文件名")
        store = TaskStore(tmp_path / "t.db")
        try:
            idx = ProjectIndex(
                store, AllowList(None, env=[Path(short)]),
                claude_root=lambda: home / "nope", codex_root=lambda: home / "nope",
            )
            items, _ = idx.build()
            assert [(i["name"], i["path"]) for i in items] == [("A Long Folder Name", "~/dev/A Long Folder Name")]
        finally:
            store.close()

    def test_path_outside_home_is_sent_whole(self, tmp_path, tmp_path_factory, home):
        # 不在主目录底下的（Windows 上的 D:\\work\\foo）：整条路径发过去，Windows 上换成正斜杠。
        # 不能放在 tmp_path 里：假主目录的旁边，在 Windows 的表里等于「别人的用户目录」，本来就拒绝。
        d = tmp_path_factory.mktemp("elsewhere").resolve() / "proj"
        d.mkdir()
        store = TaskStore(tmp_path / "t.db")
        try:
            idx = ProjectIndex(
                store, AllowList(None, env=[d]),
                claude_root=lambda: home / "nope", codex_root=lambda: home / "nope",
            )
            items, _ = idx.build()
            assert [i["name"] for i in items] == ["proj"]
            assert items[0]["path"] == str(d.resolve()).replace("\\", "/") and "\\" not in items[0]["path"]
        finally:
            store.close()


# ───────────────────────── HTTP ─────────────────────────


@pytest.fixture
def env(tmp_path, home, code, outside, monkeypatch):
    clock = Clock()
    store = TaskStore(tmp_path / "tasks.db")
    al = AllowList(tmp_path / "data" / "allowed_dirs.json", env=[code], clock=clock)
    executor = TaskExecutor(store, allowed_dirs=al, timeout_seconds=5)

    async def idle():
        await asyncio.Event().wait()

    monkeypatch.setattr(executor, "run_forever", idle)
    claude, codex = home / ".claude" / "projects", home / ".codex" / "sessions"
    claude.mkdir(parents=True)
    codex.mkdir(parents=True)
    idx = ProjectIndex(
        store, al, Favorites(tmp_path / "fav.json"),
        claude_root=lambda: claude, codex_root=lambda: codex, now=clock,
    )
    access = AccessRequests(al, executor.bus, clock=clock)
    app = create_app(
        store, executor, ActiveProject(None, al),
        allowlist=al, projects=idx, access=access, console_token=TOKEN,
    )
    events: list = []
    orig = executor.bus.publish

    def spy(type_, data):
        events.append((type_, data))
        return orig(type_, data)

    monkeypatch.setattr(executor.bus, "publish", spy)
    with TestClient(app, client=("127.0.0.1", 50000)) as c:
        c.claude, c.al, c.idx, c.access, c.clock = claude, al, idx, access, clock
        c.events, c.store, c.executor, c.app = events, store, executor, app
        yield c
    store.close()


def _outside_id(env, outside) -> str:
    _claude_session(env.claude, "-o", str(outside), 10)
    items = env.get("/projects?refresh=true").json()["items"]
    return next(i["id"] for i in items if i["name"] == outside.name)


class TestProjectsEndpoint:
    def test_list_has_no_absolute_paths(self, env, code, outside, home):
        _git(code / "demo")
        _claude_session(env.claude, "-o", str(outside), 10)
        body = env.get("/projects?refresh=true").json()
        assert {i["name"] for i in body["items"]} == {"demo", "foo", "code"}
        assert str(home) not in json.dumps(body)
        assert "projects" in env.get("/health").json()["capabilities"]

    def test_favorite_roundtrip(self, env, code):
        _git(code / "demo")
        pid = _pid(env.get("/projects?refresh=true").json()["items"], "demo")
        assert env.put(f"/projects/{pid}/favorite", json={"on": True}).json() == {"id": pid, "favorite": True}
        assert [i["favorite"] for i in env.get("/projects").json()["items"]] == [False, True]  # code, demo
        assert env.put("/projects/p_0000000000000000/favorite", json={"on": True}).status_code == 404


class TestCreateSessionByProject:
    def test_by_id_allowed(self, env, code):
        _git(code / "demo")
        pid = _pid(env.get("/projects?refresh=true").json()["items"], "demo")
        r = env.post("/sessions", json={"project_id": pid})
        assert r.status_code == 200 and r.json()["workdir"] == str(code / "demo")

    def test_allowed_folder_without_history_can_start_a_session(self, env, code, home):
        # 报上来的那个情形走到底：列表里有它 → 用它的 id 建会话 → 工作目录就是它。
        (code / "demo").rmdir()
        body = env.get("/projects").json()
        assert [(i["name"], i["allowed"], i["path"]) for i in body["items"]] == [("code", True, "~/dev/code")]
        assert str(home) not in json.dumps(body)
        r = env.post("/sessions", json={"project_id": body["items"][0]["id"]})
        assert r.status_code == 200 and r.json()["workdir"] == str(code)

    def test_console_added_folder_can_start_a_session_without_refresh(self, env, home):
        env.get("/projects")  # 扫描缓存热了
        fresh = home / "work" / "fresh"
        fresh.mkdir(parents=True)
        assert env.post("/allowed-dirs", json={"path": str(fresh)}, headers=CONSOLE).status_code == 200
        items = env.get("/projects").json()["items"]
        pid = next(i["id"] for i in items if i["name"] == "fresh")
        r = env.post("/sessions", json={"project_id": pid})
        assert r.status_code == 200 and r.json()["workdir"] == str(fresh)
        # 从名单里拿掉：它还在列表里只因为刚在里面建过会话，但已经不算允许，再建就是 403。
        assert env.delete("/allowed-dirs", params={"path": str(fresh)}, headers=CONSOLE).status_code == 200
        item = next(i for i in env.get("/projects").json()["items"] if i["name"] == "fresh")
        assert item["allowed"] is False and item["sources"] == ["session"]
        r = env.post("/sessions", json={"project_id": pid})
        assert r.status_code == 403 and r.json()["code"] == "workdir_not_allowed"

    def test_by_id_wins_over_workdir(self, env, code):
        _git(code / "demo")
        pid = _pid(env.get("/projects?refresh=true").json()["items"], "demo")
        r = env.post("/sessions", json={"project_id": pid, "workdir": "/etc"})
        assert r.status_code == 200 and r.json()["workdir"] == str(code / "demo")

    def test_unknown_id_zh_and_en(self, env):
        r = env.post("/sessions", json={"project_id": "p_" + "a" * 16})
        assert r.status_code == 404 and r.json()["code"] == "project_unknown" and "刷新" in r.json()["detail"]
        r = env.post("/sessions", json={"project_id": "p_" + "a" * 16}, headers={"X-Speech-Lang": "en"})
        assert "Refresh" in r.json()["detail"]

    def test_not_allowed_has_code_and_request_hint(self, env, outside):
        pid = _outside_id(env, outside)
        r = env.post("/sessions", json={"project_id": pid})
        body = r.json()
        assert r.status_code == 403 and body["code"] == "workdir_not_allowed"
        assert body["can_request"] is True and body["project_id"] == pid
        assert "~/other/foo" in body["detail"] and str(outside.parent.parent) not in body["detail"]
        r = env.post("/sessions", json={"project_id": pid}, headers={"X-Speech-Lang": "en"})
        assert "allowed folders" in r.json()["detail"]

    def test_workdir_fallback_and_errors(self, env, code, outside):
        assert env.post("/sessions", json={"workdir": str(code / "demo")}).status_code == 200
        r = env.post("/sessions", json={"workdir": "~/dev/code/demo"})  # ~ 由服务端展开
        assert r.status_code == 200 and r.json()["workdir"] == str(code / "demo")
        r = env.post("/sessions", json={"workdir": str(code / "gone")})
        assert r.status_code == 404 and r.json()["code"] == "workdir_missing"
        f = code / "f.txt"
        f.write_text("x")
        r = env.post("/sessions", json={"workdir": str(f)})
        assert r.status_code == 400 and r.json()["code"] == "workdir_not_dir"
        r = env.post("/sessions", json={"workdir": "relative/dir"})
        assert r.status_code == 400 and r.json()["code"] == "workdir_not_absolute"
        r = env.post("/sessions", json={"workdir": str(outside)})
        assert r.status_code == 403 and r.json()["code"] == "workdir_not_allowed"

    def test_no_allowed_dirs_is_a_clear_403(self, env, code):
        env.al._env = []
        r = env.post("/sessions", json={"workdir": str(code)})
        assert r.status_code == 403 and r.json()["code"] == "no_allowed_dirs"
        assert env.get("/health").json()["allowed_dirs"] == 0


class TestAccessRequestLifecycle:
    def _ask(self, env, outside, **kw):
        pid = _outside_id(env, outside)
        return pid, env.post("/projects/access-requests", json={"project_id": pid}, **kw)

    def test_pending_then_allow_once_then_session_survives(self, env, outside):
        pid, r = self._ask(env, outside)
        body = r.json()
        assert body["state"] == STATE_PENDING and body["id"] == pid and str(outside) not in json.dumps(body)
        rid = body["request_id"]
        # Mac 控制台看到的
        pending = env.get("/projects/access-requests", headers=CONSOLE).json()["requests"]
        assert [p["id"] for p in pending] == [rid] and pending[0]["path"] == "~/other/foo"
        assert any(t == EVENT_ACCESS_REQUEST for t, _ in env.events)
        # 还没批：建不了
        assert env.post("/sessions", json={"project_id": pid}).status_code == 403
        done = env.post(f"/projects/access-requests/{rid}/resolve", json={"decision": "allow_once"}, headers=CONSOLE)
        assert done.json()["state"] == STATE_ALLOWED_ONCE
        evt = [d for t, d in env.events if t == EVENT_PROJECT_ACCESS][-1]
        assert evt["request_id"] == rid and evt["state"] == STATE_ALLOWED_ONCE and str(outside) not in json.dumps(evt)
        # 允许一次：建一次会话
        made = env.post("/sessions", json={"project_id": pid})
        assert made.status_code == 200
        sid = made.json()["id"]
        # 票被消耗：再建一个就不行了
        assert env.post("/sessions", json={"project_id": pid}).status_code == 403
        # 但这个会话自己以后每一轮都还有效（执行器的校验用的就是这个）
        assert outside in env.executor.allowlist.dirs(sid)
        assert outside not in env.executor.allowlist.dirs()
        resolve_workdir(outside, env.executor.allowlist.dirs(sid))

    def test_once_grant_expires(self, env, outside):
        pid, r = self._ask(env, outside)
        env.post(f"/projects/access-requests/{r.json()['request_id']}/resolve",
                 json={"decision": "allow_once"}, headers=CONSOLE)
        env.clock.advance(11 * 60)
        assert env.post("/sessions", json={"project_id": pid}).status_code == 403

    def test_add_to_list(self, env, outside):
        pid, r = self._ask(env, outside)
        done = env.post(f"/projects/access-requests/{r.json()['request_id']}/resolve",
                        json={"decision": "add_to_list"}, headers=CONSOLE)
        assert done.json()["state"] == STATE_ADDED
        assert env.post("/sessions", json={"project_id": pid}).status_code == 200
        assert env.post("/sessions", json={"project_id": pid}).status_code == 200  # 名单里的：不限次
        again = env.post("/projects/access-requests", json={"project_id": pid}).json()
        assert again["state"] == STATE_ADDED  # 已经在名单里：直接告诉它
        assert any(d["source"] == "managed" for d in env.get("/allowed-dirs", headers=CONSOLE).json()["dirs"])

    def test_deny_cooldown_and_message_language(self, env, outside):
        pid, r = self._ask(env, outside, headers={"X-Speech-Lang": "en"})
        done = env.post(f"/projects/access-requests/{r.json()['request_id']}/resolve",
                        json={"decision": "deny"}, headers=CONSOLE)
        assert done.json()["state"] == STATE_DENIED
        evt = [d for t, d in env.events if t == EVENT_PROJECT_ACCESS][-1]
        assert "denied" in evt["message"]
        again = env.post("/projects/access-requests", json={"project_id": pid})
        assert again.status_code == 429 and again.json()["code"] == "access_cooldown"
        env.clock.advance(121)
        assert env.post("/projects/access-requests", json={"project_id": pid}).status_code == 200

    def test_dedupe_pending_and_limit(self, env, home):
        first = None
        for n in range(3):
            d = home / "other" / f"p{n}"
            d.mkdir(parents=True, exist_ok=True)
            r = env.post("/projects/access-requests", json={"path": str(d)}).json()
            first = first or r
        dup = env.post("/projects/access-requests", json={"path": str(home / "other" / "p0")}).json()
        assert dup["request_id"] == first["request_id"]
        assert len(env.get("/projects/access-requests", headers=CONSOLE).json()["requests"]) == 3
        d4 = home / "other" / "p4"
        d4.mkdir()
        r = env.post("/projects/access-requests", json={"path": str(d4)})
        assert r.status_code == 429 and r.json()["code"] == "access_too_many"

    def test_rate_limit(self, env, home):
        env.access._rate_max = 2
        env.access._max_pending = 99
        for n in range(3):
            d = home / "other" / f"r{n}"
            d.mkdir(parents=True, exist_ok=True)
            r = env.post("/projects/access-requests", json={"path": str(d)})
        assert r.status_code == 429 and r.json()["code"] == "access_rate"

    def test_expiry_pushes_event_and_blocks_nothing(self, env, outside):
        pid, r = self._ask(env, outside)
        rid = r.json()["request_id"]
        env.clock.advance(5 * 60 + 1)
        assert env.get("/projects/access-requests", headers=CONSOLE).json()["requests"] == []
        evt = [d for t, d in env.events if t == EVENT_PROJECT_ACCESS][-1]
        assert evt["request_id"] == rid and evt["state"] == STATE_EXPIRED
        # 过期后再点没用，也不会放行
        late = env.post(f"/projects/access-requests/{rid}/resolve", json={"decision": "add_to_list"}, headers=CONSOLE)
        assert late.json()["state"] == STATE_EXPIRED
        assert env.post("/sessions", json={"project_id": pid}).status_code == 403

    def test_resolve_is_idempotent(self, env, outside):
        _, r = self._ask(env, outside)
        rid = r.json()["request_id"]
        env.post(f"/projects/access-requests/{rid}/resolve", json={"decision": "deny"}, headers=CONSOLE)
        again = env.post(f"/projects/access-requests/{rid}/resolve", json={"decision": "add_to_list"}, headers=CONSOLE)
        assert again.json()["state"] == STATE_DENIED
        assert not env.al.allows(outside)

    def test_forbidden_paths_cannot_even_be_requested(self, env, home):
        for p in (str(home), "/", "/etc", str(home / ".ssh")):
            (home / ".ssh").mkdir(exist_ok=True)
            r = env.post("/projects/access-requests", json={"path": p})
            assert r.status_code in (403, 404), p
        assert env.get("/projects/access-requests", headers=CONSOLE).json()["requests"] == []

    def test_missing_path_request(self, env, home):
        r = env.post("/projects/access-requests", json={"path": str(home / "nope")})
        assert r.status_code == 404

    def test_bad_decision(self, env, outside):
        _, r = self._ask(env, outside)
        bad = env.post(f"/projects/access-requests/{r.json()['request_id']}/resolve",
                       json={"decision": "approve_forever"}, headers=CONSOLE)
        assert bad.status_code == 422


class TestAllowedDirsApiAndLocalOnly:
    def test_crud(self, env, outside):
        listing = env.get("/allowed-dirs", headers=CONSOLE).json()
        assert listing["count"] == 1 and listing["dirs"][0]["source"] == "env" and not listing["dirs"][0]["removable"]
        added = env.post("/allowed-dirs", json={"path": str(outside)}, headers=CONSOLE).json()
        assert added["count"] == 2
        assert env.post("/sessions", json={"workdir": str(outside)}).status_code == 200  # 热生效
        gone = env.delete("/allowed-dirs", params={"path": str(outside)}, headers=CONSOLE).json()
        assert gone["count"] == 1
        assert env.post("/sessions", json={"workdir": str(outside)}).status_code == 403
        r = env.delete("/allowed-dirs", params={"path": env.get("/allowed-dirs", headers=CONSOLE).json()["dirs"][0]["path"]}, headers=CONSOLE)
        assert r.status_code == 409 and r.json()["code"] == "path_from_env"

    def test_denylist_and_broad_over_http(self, env, home):
        # 根目录按这个系统的写法来（Windows 上是当前盘的 X:\，一个光秃秃的 "/" 在那里不是合法的绝对路径）。
        for bad in (os.path.abspath(os.sep), str(home)):
            r = env.post("/allowed-dirs", json={"path": bad}, headers=CONSOLE)
            assert r.status_code == 403, bad
        (home / "Documents").mkdir()
        r = env.post("/allowed-dirs", json={"path": str(home / "Documents")}, headers=CONSOLE)
        assert r.status_code == 409 and r.json()["needs_confirm"] is True
        r = env.post("/allowed-dirs", json={"path": str(home / "Documents"), "confirm_broad": True}, headers=CONSOLE)
        assert r.status_code == 200
        chk = env.post("/allowed-dirs/check", json={"path": str(home / "Documents")}, headers=CONSOLE).json()
        assert chk["warnings"] == ["broad"]

    def test_desktop_subfolder_over_http_check_then_confirm(self, env, home):
        # Mac 控制台的两步：预检（回 broad 警告，不是错误）→ 带 confirm_broad 再加。按钮和拖进来走的是同一条路。
        proj = home / "Desktop" / "my-project"
        proj.mkdir(parents=True)
        chk = env.post("/allowed-dirs/check", json={"path": str(proj)}, headers=CONSOLE)
        assert chk.status_code == 200 and chk.json()["warnings"] == ["broad"]
        r = env.post("/allowed-dirs", json={"path": str(proj)}, headers=CONSOLE)
        assert r.status_code == 409 and r.json()["code"] == "path_is_broad" and r.json()["needs_confirm"] is True
        r = env.post("/allowed-dirs", json={"path": str(proj), "confirm_broad": True}, headers=CONSOLE)
        assert r.status_code == 200 and env.al.allows(proj)

    @pytest.mark.skipif(CANNOT_LOCK_DIRS, reason=CANNOT_LOCK_REASON)
    def test_unreadable_folder_says_so_over_http(self, env, home):
        locked = home / "Desktop"
        (locked / "proj").mkdir(parents=True)
        locked.chmod(0o000)
        try:
            for path in ("/allowed-dirs/check", "/allowed-dirs"):
                r = env.post(path, json={"path": str(locked / "proj")}, headers=CONSOLE)
                assert r.status_code == 403 and r.json()["code"] == "path_no_access", r.text
                assert "不存在" not in r.json()["detail"]
        finally:
            locked.chmod(0o700)
        assert not env.al.allows(locked / "proj")

    def test_a_token_from_another_data_dir_is_what_console_only_means(self, env, tmp_path):
        """「这个操作只能在这台 Mac 的控制台上做」对一台真 Mac 控制台只有一种来法：它带的口令不是应答的
        这个进程手里的那份——另一份任务服务占着端口，或者数据目录在进程启动之后被换过（2026-12-07 真机）。
        服务端这道检查不放宽；Mac 那边据此说真实原因（``ConsoleRejection``）。"""
        from task_server.api import load_console_token

        other = load_console_token(tmp_path / "another-install" / "data" / "console_token")
        assert other != TOKEN
        r = env.post("/allowed-dirs/check", json={"path": "/tmp"}, headers={"X-Console-Token": other})
        assert r.status_code == 403 and r.json()["code"] == "console_only"
        # 口令对了就过：桌面上的文件夹并不在「只能在控制台做」的理由里。
        assert env.get("/allowed-dirs", headers=CONSOLE).status_code == 200

    MANAGEMENT = [
        ("get", "/allowed-dirs", None),
        ("post", "/allowed-dirs", {"path": "/tmp"}),
        ("post", "/allowed-dirs/check", {"path": "/tmp"}),
        ("delete", "/allowed-dirs?path=/tmp", None),
        ("get", "/projects/access-requests", None),
        ("post", "/projects/access-requests/ar_1/resolve", {"decision": "allow_once"}),
    ]

    @pytest.mark.parametrize("method,path,body", MANAGEMENT)
    def test_management_needs_the_token(self, env, method, path, body):
        kw = {"json": body} if body is not None else {}
        for headers in ({}, {"X-Console-Token": "wrong"}, {"X-Console-Token": TOKEN[:-1]}):
            r = getattr(env, method)(path, headers=headers, **kw)
            assert r.status_code == 403 and r.json()["code"] == "console_only"
        assert not env.al.allows("/tmp")

    @pytest.mark.parametrize("method,path,body", MANAGEMENT)
    def test_management_rejects_non_loopback_proxies_and_browsers(self, env, method, path, body):
        kw = {"json": body} if body is not None else {}
        for extra in ({"X-Forwarded-For": "1.2.3.4"}, {"Origin": "https://evil.example"},
                      {"Sec-Fetch-Site": "cross-site"}):
            r = getattr(env, method)(path, headers={**CONSOLE, **extra}, **kw)
            assert r.status_code == 403, extra
        remote = TestClient(env.app, client=("192.168.1.50", 4000))
        r = getattr(remote, method)(path, headers=CONSOLE, **kw)
        assert r.status_code == 403
        assert not env.al.allows("/tmp")

    def test_phone_facing_endpoints_need_no_token_but_cannot_grant(self, env, outside):
        """手机经网关能调的只有：列表、收藏、申请、建会话。申请本身不改变任何放行结果。"""
        pid = _outside_id(env, outside)
        assert env.post("/projects/access-requests", json={"project_id": pid}).status_code == 200
        assert not env.al.allows(outside) and not env.al.has_once(outside)

    def test_console_token_file_is_private_and_stable(self, tmp_path):
        from task_server.api import load_console_token

        p = tmp_path / "d" / "console_token"
        t1 = load_console_token(p)
        assert len(t1) >= 32
        assert_private(p)
        assert load_console_token(p) == t1

    def test_app_without_token_is_unreachable(self, tmp_path, env):
        # 没显式给口令的 app（单测默认）：随机口令，谁也猜不到
        from task_server.api import create_app as ca

        app2 = ca(env.store, env.executor)
        with TestClient(app2, client=("127.0.0.1", 1)) as c:
            assert c.get("/allowed-dirs", headers=CONSOLE).status_code == 403


class TestOnceGrantedSessionKeepsWorking:
    """用「允许一次」建出来的会话，每一轮开跑前执行器都要重新校验 workdir —— 它得一直有效。"""

    async def test_turn_runs_in_granted_workdir_and_policy_includes_it(
        self, tmp_path, home, code, outside, monkeypatch, fake_agent
    ):
        from task_server import executor as executor_module
        from task_server.store import TaskStatus

        async def fake_run_task(instruction, policy, **kwargs):
            seen.append(policy)
            return await fake_agent.run(instruction, policy, **kwargs)

        seen: list = []
        monkeypatch.setattr(executor_module, "run_task", fake_run_task)
        store = TaskStore(tmp_path / "t.db")
        al = AllowList(tmp_path / "a.json", env=[code])
        ex = TaskExecutor(store, allowed_dirs=al, timeout_seconds=60)
        granted = store.create_session(str(outside), "x")
        stranger = store.create_session(str(outside), "y")
        al.bind_session(granted.id, outside)
        ok = store.create(instruction="干活", workdir=str(outside), caller_id="1", session_id=granted.id)
        bad = store.create(instruction="干活", workdir=str(outside), caller_id="1", session_id=stranger.id)
        await ex.run_once()
        await ex.run_once()
        assert store.get(ok.id).status is TaskStatus.DONE
        assert store.get(bad.id).status is TaskStatus.FAILED  # 别的会话借不了这个授权
        assert outside in seen[0].dir_whitelist and seen[0].workdir == outside
        store.close()

    async def test_removing_a_listed_folder_stops_existing_sessions_next_turn(
        self, tmp_path, home, code, outside, monkeypatch, fake_agent
    ):
        from task_server import executor as executor_module
        from task_server.store import TaskStatus

        async def fake_run_task(instruction, policy, **kwargs):
            return await fake_agent.run(instruction, policy, **kwargs)

        monkeypatch.setattr(executor_module, "run_task", fake_run_task)
        store = TaskStore(tmp_path / "t.db")
        al = AllowList(tmp_path / "a.json", env=[code])
        al.add(outside)
        ex = TaskExecutor(store, allowed_dirs=al, timeout_seconds=60)
        s = store.create_session(str(outside), "x")
        t1 = store.create(instruction="a", workdir=str(outside), caller_id="1", session_id=s.id)
        await ex.run_once()
        assert store.get(t1.id).status is TaskStatus.DONE
        al.remove(outside)
        t2 = store.create(instruction="b", workdir=str(outside), caller_id="1", session_id=s.id)
        await ex.run_once()
        assert store.get(t2.id).status is TaskStatus.FAILED
        store.close()
