# SPDX-License-Identifier: AGPL-3.0-only
r"""Windows 上「允许的文件夹」的拒绝表（2026-12-09，winpaths.py + allowlist.check_addable）。

两部分：

- **纯字符串的判断**（``winpaths.clean`` / ``classify`` / ``guard``）：全用 ``ntpath``，不碰文件系统，
  在 macOS / Linux 上也跑。路径都是占位的（``C:\Users\alice``）。
- **真文件系统**（文件末尾，只在 Windows 上跑）：``check_addable`` 对着真的 ``C:\Windows``、
  目录联接、8.3 短名、``\\?\`` 前缀、``\\localhost\C$``。

要钉住的规矩：盘符根、系统目录、别人的用户目录、用户目录本身及其上层、AppData 和密钥目录一律拒绝；
文档 / 桌面 / 下载这些要在电脑上再确认；大小写、斜杠方向、末尾的点和空格、数据流、设备路径都绕不过去。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path, PureWindowsPath

import pytest

from task_server import winpaths
from task_server.allowlist import (
    CODE_BROAD,
    CODE_HOME,
    CODE_NOT_DIR,
    CODE_NOT_FOUND,
    CODE_ROOT,
    CODE_SENSITIVE,
    CODE_SYSTEM,
    AllowList,
    AllowlistError,
    check_addable,
)
from task_server.winpaths import Refused, WinEnv, classify, clean, detect, guard

HOME = r"C:\Users\alice"
ENV = WinEnv(
    home=HOME,
    system_trees=(r"C:\Windows", r"C:\Program Files", r"C:\Program Files (x86)", r"C:\ProgramData"),
    profiles_dirs=(r"C:\Users",),
    sensitive_trees=(r"C:\Users\alice\AppData\Roaming", r"C:\Users\alice\AppData\Local"),
    broad_trees=(r"C:\Users\alice\OneDrive\Documents", r"D:\Redirected\Desktop"),
    computer_names=("DESKTOP-TEST",),
)


def verdict(path: str, env: WinEnv = ENV):
    return classify(path, env)


# ── clean：碰文件系统之前 ─────────────────────────────


class TestClean:
    @pytest.mark.parametrize("raw,want", [
        (r"C:\Users\alice\code", r"C:\Users\alice\code"),
        ("C:/Users/alice/code", r"C:\Users\alice\code"),
        (r"  D:\work\proj  ", r"D:\work\proj"),
        (r"\\?\C:\Users\alice\code", r"C:\Users\alice\code"),
        (r"\\?\UNC\nas\share\proj", r"\\nas\share\proj"),
        (r"\\nas\share\proj", r"\\nas\share\proj"),
        (r"C:\Users\alice\code\..\other", r"C:\Users\alice\code\..\other"),
    ])
    def test_accepted_forms(self, raw, want):
        assert clean(raw) == want

    @pytest.mark.parametrize("raw,code", [
        ("", CODE_NOT_FOUND),
        ("code", CODE_NOT_FOUND),                      # 相对路径
        (r"\Windows", CODE_NOT_FOUND),                 # 跟着当前盘走
        (r"C:Windows", CODE_NOT_FOUND),                # 跟着那个盘的当前目录走
        ("C:", CODE_NOT_FOUND),
        (r"\\server", CODE_NOT_FOUND),                 # 没有共享名
        ("C:\\a\x00b", CODE_NOT_FOUND),
        ("C:\\a\nb", CODE_NOT_FOUND),
        (r"C:\a\b?", CODE_NOT_FOUND),
        (r"C:\a\*", CODE_NOT_FOUND),
        # 末尾的点和空格：Win32 会去掉它们，C:\Windows. 就是 C:\Windows。
        (r"C:\Windows.", CODE_NOT_FOUND),
        (r"C:\Windows \System32", CODE_NOT_FOUND),
        (r"C:\Users\alice\code...", CODE_NOT_FOUND),
        (r"C:\Users.\alice", CODE_NOT_FOUND),
        # 备用数据流。
        (r"C:\Users\alice\code:secret", CODE_NOT_DIR),
        (r"C:\Windows::$DATA", CODE_NOT_DIR),
        (r"C:\Users\alice\code::$INDEX_ALLOCATION", CODE_NOT_DIR),
        # 设备路径。
        (r"\\.\C:\Windows", CODE_SYSTEM),
        (r"\\.\PhysicalDrive0", CODE_SYSTEM),
        (r"\\?\Volume{01234567-89ab-cdef-0123-456789abcdef}\Users", CODE_SYSTEM),
        (r"\\?\GLOBALROOT\Device\HarddiskVolume1", CODE_SYSTEM),
        (r"\??\C:\Windows", CODE_SYSTEM),
        ("//./C:/Windows", CODE_SYSTEM),
        # 保留设备名。
        (r"C:\Users\alice\NUL", CODE_SYSTEM),
        (r"C:\Users\alice\con.txt\x", CODE_SYSTEM),
        (r"C:\Users\alice\COM1", CODE_SYSTEM),
    ])
    def test_refused_forms(self, raw, code):
        with pytest.raises(Refused) as e:
            clean(raw)
        assert e.value.code == code


# ── classify：真实路径属于哪一类 ───────────────────────


class TestClassify:
    @pytest.mark.parametrize("path", [
        "C:\\", "c:\\", "D:\\", "Z:\\", "C:", "C:/",
    ])
    def test_drive_roots_refused(self, path):
        assert verdict(path) == (CODE_ROOT, False)

    @pytest.mark.parametrize("path", [
        r"C:\Windows", r"C:\WINDOWS", r"c:\windows\system32", r"C:\Windows\System32\drivers\etc",
        r"C:\Program Files", r"C:\Program Files\Git", r"C:\Program Files (x86)\Steam",
        r"C:\ProgramData", r"C:\ProgramData\Microsoft", r"C:\programdata\x",
        r"C:\$Recycle.Bin", r"C:\System Volume Information", r"C:\Recovery", r"C:\PerfLogs",
        r"C:\Documents and Settings",
        # 别的盘上的同名目录（另一套系统、备份）。
        r"D:\Windows", r"E:\Program Files\App", r"D:\ProgramData", r"D:\$RECYCLE.BIN\S-1-5-21",
        # 8.3 短名（正常情况下 resolve() 已经换成长名；这里兜底）。
        r"C:\PROGRA~1", r"C:\PROGRA~2\Steam", r"C:\progra~3\x",
        "C:/Windows/System32",
    ])
    def test_system_trees_refused(self, path):
        assert verdict(path) == (CODE_SYSTEM, False)

    @pytest.mark.parametrize("path", [r"C:\Users", r"c:\users", r"C:\Users\\", HOME, r"c:\USERS\ALICE", "C:/Users/alice/"])
    def test_home_and_users_dir_refused(self, path):
        assert verdict(path)[0] == CODE_HOME

    @pytest.mark.parametrize("path", [
        r"C:\Users\bob", r"C:\Users\bob\code\proj", r"C:\Users\Public", r"C:\Users\Public\Documents",
        r"C:\Users\Default", r"C:\Users\All Users", r"C:\Users\Administrator\Desktop",
        r"D:\Users\carol\code",
        r"C:\Users\alice2\code",     # 名字只是以 alice 开头，不是自己的目录
    ])
    def test_other_profiles_refused(self, path):
        assert verdict(path) == (CODE_SYSTEM, False)

    @pytest.mark.parametrize("path", [
        r"C:\Users\alice\AppData", r"C:\Users\alice\AppData\Roaming\npm", r"C:\Users\alice\appdata\local\Temp\x",
        r"C:\Users\alice\.ssh", r"C:\Users\alice\.ssh\keys", r"C:\Users\alice\.aws", r"C:\Users\alice\.gnupg",
        r"C:\Users\alice\.kube\cache", r"C:\Users\alice\.docker",
    ])
    def test_sensitive_home_trees_refused(self, path):
        assert verdict(path) == (CODE_SENSITIVE, False)

    def test_redirected_appdata_is_sensitive(self):
        env = WinEnv(home=HOME, sensitive_trees=(r"\\corp\profiles\alice\AppData\Roaming",))
        assert classify(r"\\corp\profiles\alice\AppData\Roaming\npm", env) == (CODE_SENSITIVE, False)

    @pytest.mark.parametrize("path", [
        r"C:\Users\alice\Documents", r"C:\Users\alice\Documents\proj\deep", r"C:\Users\alice\Desktop\x",
        r"C:\Users\alice\Downloads", r"C:\Users\alice\Pictures\a", r"C:\Users\alice\Music", r"C:\Users\alice\Videos\v",
        r"C:\Users\alice\OneDrive", r"C:\Users\alice\OneDrive - Contoso\Work\proj",
        r"C:\Users\alice\OneDrive\Documents\proj",   # 被 OneDrive 接管的「文档」
        r"C:\Users\alice\code",                      # 用户目录的直接子目录
        r"C:\Users\alice\source",
        r"D:\Redirected\Desktop", r"D:\Redirected\Desktop\proj",   # 重定向到别的盘的「桌面」
        r"c:\users\ALICE\documents\Proj",
    ])
    def test_broad_needs_confirmation(self, path):
        assert verdict(path) == (None, True)

    @pytest.mark.parametrize("path", [
        r"C:\Users\alice\code\proj", r"C:\Users\alice\source\repos\app", r"c:\users\alice\CODE\Proj",
        r"C:\code\proj", r"C:\dev", r"D:\work\proj", r"D:\Redirected\other",
        r"\\nas\share\proj", r"\\nas.example.internal\team\proj\sub",
    ])
    def test_ordinary_projects_are_addable(self, path):
        assert verdict(path) == (None, False)

    @pytest.mark.parametrize("path", [r"\\nas\share", "\\\\nas\\share\\", "//nas/share"])
    def test_unc_share_root_is_broad(self, path):
        assert verdict(path) == (None, True)

    @pytest.mark.parametrize("path", [
        r"\\localhost\C$\Windows", r"\\localhost\share\proj", r"\\127.0.0.1\share\proj", r"\\LOCALHOST\x\y",
        r"\\desktop-test\share\proj", r"\\DESKTOP-TEST.corp.example\share\proj",
        r"\\nas\C$\Users", r"\\nas\ADMIN$", r"\\nas\IPC$\x",
        r"\\wsl$\Ubuntu\home\alice", r"\\wsl.localhost\Ubuntu\etc",
        r"\\.\C:\Windows", r"\\?\Volume{0123}\x", r"\\?\GLOBALROOT\Device\x",
    ])
    def test_local_unc_admin_shares_and_devices_refused(self, path):
        assert verdict(path) == (CODE_SYSTEM, False)

    def test_long_path_prefix_is_seen_through(self):
        assert verdict(r"\\?\C:\Windows\System32") == (CODE_SYSTEM, False)
        assert verdict(r"\\?\C:\Users\alice\code\proj") == (None, False)
        assert verdict(r"\\?\UNC\nas\share\proj") == (None, False)
        assert verdict("\\\\?\\C:\\") == (CODE_ROOT, False)

    @pytest.mark.parametrize("path", [r"C:\Users\alice\code\LONGNA~1", r"D:\work\ABCDEF~2\proj"])
    def test_unresolved_short_names_refused(self, path):
        """resolve() 之后还像 8.3 短名的：没解析开，不知道它到底是谁。"""
        assert verdict(path) == (CODE_SYSTEM, False)

    def test_dot_dot_is_folded_before_judging(self):
        assert verdict(r"C:\Users\alice\code\..\..\bob\x") == (CODE_SYSTEM, False)
        assert verdict(r"C:\code\..\Windows") == (CODE_SYSTEM, False)
        assert verdict(r"C:\code\..") == (CODE_ROOT, False)

    def test_refusals_win_over_broad(self):
        """一个被重定向到奇怪位置的「文档」不能把拒绝变成「只是很宽」。"""
        env = WinEnv(home=HOME, system_trees=(r"C:\Windows",), profiles_dirs=(r"C:\Users",),
                     broad_trees=(r"C:\Windows\Docs", r"C:\Users\bob\Documents"))
        assert classify(r"C:\Windows\Docs\x", env) == (CODE_SYSTEM, False)
        assert classify(r"C:\Users\bob\Documents\x", env) == (CODE_SYSTEM, False)

    def test_home_on_another_drive(self):
        env = WinEnv(home=r"D:\Profiles\alice", system_trees=(r"C:\Windows",),
                     profiles_dirs=(r"D:\Profiles", r"C:\Users"))
        assert classify(r"D:\Profiles", env)[0] == CODE_HOME
        assert classify(r"D:\Profiles\bob\x", env) == (CODE_SYSTEM, False)
        assert classify(r"C:\Users\Public", env) == (CODE_SYSTEM, False)
        assert classify(r"C:\Users", env) == (CODE_SYSTEM, False)
        assert classify(r"D:\Profiles\alice\code", env) == (None, True)
        assert classify(r"D:\Profiles\alice\code\proj", env) == (None, False)

    def test_unknown_anchor_is_refused(self):
        assert verdict(r"\weird") == (CODE_SYSTEM, False)
        assert verdict("relative\\path") == (CODE_SYSTEM, False)


# ── detect：从环境变量拼出这台机器的位置 ────────────────


class TestDetect:
    ENVIRON = {
        "SystemDrive": "C:", "SystemRoot": r"C:\WINDOWS", "ProgramFiles": r"C:\Program Files",
        "ProgramFiles(x86)": r"C:\Program Files (x86)", "ProgramData": r"C:\ProgramData",
        "PUBLIC": r"C:\Users\Public", "APPDATA": r"\\corp\roam\alice\AppData\Roaming",
        "LOCALAPPDATA": r"C:\Users\alice\AppData\Local", "OneDrive": r"D:\Cloud\OneDrive",
        "COMPUTERNAME": "DESKTOP-TEST",
    }

    def env(self, **kw):
        return detect(HOME, self.ENVIRON, folders=kw.get("folders", [r"E:\Docs", r"C:\Users\alice\Desktop"]),
                      real=lambda p: p)

    def test_tables(self):
        env = self.env()
        assert classify(r"C:\Windows\Temp", env) == (CODE_SYSTEM, False)
        assert classify(r"C:\Users\bob", env) == (CODE_SYSTEM, False)
        assert classify(r"\\corp\roam\alice\AppData\Roaming\npm", env) == (CODE_SENSITIVE, False)
        assert classify(r"E:\Docs\proj", env) == (None, True)
        assert classify(r"D:\Cloud\OneDrive\proj", env) == (None, True)
        assert classify(r"\\desktop-test\share\x", env) == (CODE_SYSTEM, False)
        assert classify(r"E:\code\proj", env) == (None, False)

    def test_a_known_folder_at_a_drive_root_does_not_make_the_drive_broad_only(self):
        """「文档」被指到 E:\\ 整个盘：盘符根照样拒绝，盘里的东西不因此全变成「很宽」。"""
        env = self.env(folders=["E:\\"])
        assert classify("E:\\", env) == (CODE_ROOT, False)
        assert classify(r"E:\code\proj", env) == (None, False)

    def test_home_directly_under_a_drive_root(self):
        env = detect(r"D:\alice", self.ENVIRON, folders=[], real=lambda p: p)
        assert classify(r"D:\work\proj", env) == (None, False)
        assert classify(r"D:\alice", env)[0] == CODE_HOME
        assert classify(r"D:\alice\code\proj", env) == (None, False)

    def test_junk_environment_values_are_ignored(self):
        env = detect(HOME, {"SystemRoot": "not-a-path", "ProgramFiles": "", "APPDATA": "relative"},
                     folders=["%USERPROFILE%\\Documents", "x"], real=lambda p: p)
        # 环境变量是垃圾也不放行：盘符上的约定名字照样拒绝。
        assert classify(r"C:\Windows", env) == (CODE_SYSTEM, False)
        assert classify(r"C:\Users\bob", env) == (CODE_SYSTEM, False)


# ── guard：工具要读写的路径 ────────────────────────────


class TestGuard:
    def test_ordinary_paths_pass_through(self):
        for p in (r"C:\Users\alice\code\a.txt", "src/a.py", r"..\x", "~/x", r"\\nas\share\a"):
            assert guard(p) == p

    def test_long_prefix_is_stripped(self):
        assert guard(r"\\?\C:\Users\alice\code\a.txt") == r"C:\Users\alice\code\a.txt"
        assert guard(r"\\?\UNC\nas\share\a.txt") == r"\\nas\share\a.txt"

    @pytest.mark.parametrize("p", [
        r"\\.\C:\Windows\win.ini", r"\\.\pipe\x", r"\\?\Volume{0123}\x", r"\\?\GLOBALROOT\Device\x",
        r"\??\C:\x",
        # 长路径前缀下 Windows 不折叠 . 和 ..，Python 的 resolve() 会：两边看到的不是同一个文件。
        r"\\?\C:\Users\alice\code\..\..\bob\secret.txt", r"\\?\C:\Users\alice\code\.\a.txt",
        "\\\\?\\C:/Users/alice/code/a.txt",
        "C:\\a\x00b",
    ])
    def test_unanalysable_forms_refused(self, p):
        assert guard(p) is None


def test_pure_windows_path_agrees_on_anchors():
    """我们按 ntpath 拆的盘符 / 共享，和 pathlib 的 Windows 语义一致。"""
    for raw in (r"C:\Users\alice", r"\\nas\share\proj", "D:/work"):
        drive, parts = winpaths._parts(raw)
        assert PureWindowsPath(raw).drive.lower() == drive
        assert [p.lower() for p in PureWindowsPath(raw).parts[1:]] == parts


# ── 真文件系统（只在 Windows 上）───────────────────────

windows_only = pytest.mark.skipif(
    os.name != "nt", reason="要真的 Windows 文件系统：C:\\Windows、目录联接、8.3 短名、\\\\?\\ 前缀"
)


def refused(path, code=None):
    with pytest.raises(AllowlistError) as e:
        check_addable(path)
    if code is not None:
        assert e.value.code == code, f"{path}: {e.value.code}"
    return e.value.code


@windows_only
class TestRealWindows:
    def test_system_locations(self):
        root = os.environ["SystemRoot"]
        drive = os.environ.get("SystemDrive", "C:")
        refused(drive + "\\", CODE_ROOT)
        refused(drive + "/", CODE_ROOT)
        for p in (root, root.upper(), root.lower(), os.path.join(root, "System32"),
                  os.environ["ProgramFiles"], os.environ["ProgramData"]):
            refused(p, CODE_SYSTEM)
        if os.environ.get("ProgramFiles(x86)"):
            refused(os.environ["ProgramFiles(x86)"], CODE_SYSTEM)

    def test_spellings_that_reach_the_same_system_folder(self):
        root = os.environ["SystemRoot"]
        refused("\\\\?\\" + root, CODE_SYSTEM)
        refused("\\\\.\\" + root)
        refused(root + ".")
        refused(root + " ")
        refused(root + "::$INDEX_ALLOCATION")
        refused(root + ":stream")
        refused(root.replace("\\", "/"), CODE_SYSTEM)
        refused(os.path.join(root, "System32", "..", "System32"), CODE_SYSTEM)

    def test_short_names_resolve_to_the_long_ones(self):
        drive = os.environ.get("SystemDrive", "C:")
        short = drive + "\\PROGRA~1"
        if not os.path.isdir(short):
            pytest.skip("这个盘没开 8.3 短名（fsutil 8dot3name 关了），没有 PROGRA~1 可试")
        refused(short, CODE_SYSTEM)
        refused(short.lower() + "\\Common Files", CODE_SYSTEM)

    def test_profiles(self):
        home = Path.home()
        refused(home, CODE_HOME)
        refused(home.parent, CODE_HOME)
        refused(str(home).upper(), CODE_HOME)
        public = os.environ.get("PUBLIC")
        if public and os.path.isdir(public):
            refused(public, CODE_SYSTEM)
        appdata = os.environ.get("APPDATA")
        if appdata and os.path.isdir(appdata):
            refused(appdata, CODE_SENSITIVE)
        local = os.environ.get("LOCALAPPDATA")
        if local and os.path.isdir(os.path.join(local, "Temp")):
            refused(os.path.join(local, "Temp"), CODE_SENSITIVE)

    def test_tilde_expands_on_the_computer(self):
        refused("~", CODE_HOME)
        refused("~\\AppData", CODE_SENSITIVE)

    def test_localhost_admin_share(self):
        root = os.environ["SystemRoot"]
        drive = root[0]
        refused(f"\\\\localhost\\{drive}$\\{root[3:]}")
        refused(f"\\\\127.0.0.1\\{drive}$\\{root[3:]}")

    def test_junction_into_a_system_folder_is_resolved(self, tmp_path):
        """目录联接（mklink /J，不要管理员权限）指到系统目录：按它真正指的地方判。"""
        link = tmp_path / "innocent"
        done = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), os.environ["SystemRoot"]], capture_output=True, check=False
        )
        assert done.returncode == 0, done.stderr
        try:
            refused(link, CODE_SYSTEM)
            refused(link / "System32", CODE_SYSTEM)
        finally:
            os.rmdir(link)

    def test_junction_to_home_is_resolved(self, tmp_path):
        link = tmp_path / "myhome"
        done = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(Path.home())], capture_output=True, check=False
        )
        assert done.returncode == 0, done.stderr
        try:
            refused(link, CODE_HOME)
        finally:
            os.rmdir(link)

    def test_an_ordinary_project_outside_the_profile_is_addable(self, tmp_path):
        proj = tmp_path / "Proj"
        proj.mkdir()
        resolved, warnings = check_addable(proj)
        assert warnings == [] and resolved == proj.resolve()
        # 大小写、正斜杠、长路径前缀都落到同一个真实路径上。
        for spelling in (str(proj).upper(), str(proj).replace("\\", "/"), "\\\\?\\" + str(proj.resolve())):
            again, _ = check_addable(spelling)
            assert os.path.normcase(str(again)) == os.path.normcase(str(resolved))

    def test_allowlist_is_case_insensitive_and_blocks_siblings(self, tmp_path):
        proj = tmp_path / "Proj"
        (proj / "sub").mkdir(parents=True)
        (tmp_path / "Proj2").mkdir()
        al = AllowList(tmp_path / "a.json", env=[])
        al.add(proj)
        assert al.allows(str(proj).upper()) and al.allows(proj / "sub" / "new.txt")
        assert not al.allows(tmp_path / "Proj2") and not al.allows(tmp_path)
        assert not al.allows(proj / ".." / "Proj2")
        assert not al.allows("\\\\.\\" + str(proj))

    def test_known_folder_needs_confirmation(self, tmp_path):
        docs = Path.home() / "Documents"
        if not docs.is_dir():
            pytest.skip("这个账号没有 Documents 文件夹")
        _, warnings = check_addable(docs)
        assert warnings == ["broad"]
        al = AllowList(tmp_path / "a.json", env=[])
        with pytest.raises(AllowlistError) as e:
            al.add(docs)
        assert e.value.code == CODE_BROAD


@windows_only
class TestRealWindowsToolPaths:
    """工具要读写的路径（``policy.path_allowed`` / ``resolve_workdir``）对着真的文件系统。"""

    @pytest.fixture
    def proj(self, tmp_path):
        p = tmp_path / "Proj"
        (p / "src").mkdir(parents=True)
        (p / "src" / "a.txt").write_text("x")
        (tmp_path / "Other").mkdir()
        (tmp_path / "Other" / "secret.txt").write_text("s")
        return p.resolve()

    def test_inside_is_allowed_whatever_the_spelling(self, proj):
        from task_server.policy import path_allowed

        for spelling in (
            proj / "src" / "a.txt",
            str(proj / "src" / "a.txt").upper(),
            str(proj / "src" / "a.txt").replace("\\", "/"),
            proj / "src" / ".." / "src" / "new-file.txt",       # 还不存在的文件
            "\\\\?\\" + str(proj / "src" / "a.txt"),            # 长路径前缀，里面没有 . / ..
            str(proj / "src" / "a.txt") + ".",                  # Win32 会去掉末尾的点：还是同一个文件
        ):
            assert path_allowed(spelling, [proj]), spelling

    def test_outside_is_refused_whatever_the_spelling(self, proj, tmp_path):
        from task_server.policy import path_allowed

        root = os.environ["SystemRoot"]
        for spelling in (
            tmp_path / "Other" / "secret.txt",
            proj / ".." / "Other" / "secret.txt",
            str(proj) + "2",
            str(proj) + ":stream",
            os.path.join(root, "win.ini"),
            "\\\\.\\" + str(proj / "src" / "a.txt"),                       # 设备路径
            "\\\\?\\" + str(proj / "src" / ".." / ".." / "Other" / "secret.txt"),   # 长路径前缀 + ..
            "\\\\?\\GLOBALROOT\\Device\\HarddiskVolume1\\x",
            f"\\\\localhost\\{root[0]}$\\{root[3:]}\\win.ini",
        ):
            assert not path_allowed(spelling, [proj]), spelling

    def test_junction_inside_the_project_cannot_reach_outside(self, proj, tmp_path):
        """项目里有一个指到外面的目录联接：经它走的路径按真正落到的地方判。"""
        from task_server.policy import path_allowed

        link = proj / "escape"
        done = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(tmp_path / "Other")], capture_output=True, check=False
        )
        assert done.returncode == 0, done.stderr
        try:
            assert not path_allowed(link / "secret.txt", [proj])
            assert not path_allowed(link / "brand-new.txt", [proj])
            assert not path_allowed(link, [proj])
        finally:
            os.rmdir(link)

    def test_workdir_resolution(self, proj, tmp_path):
        from task_server.policy import PolicyViolation, resolve_workdir

        assert resolve_workdir(str(proj).upper(), [proj]) == proj
        assert resolve_workdir(str(proj / "src").replace("\\", "/"), [proj]) == proj / "src"
        for bad in (tmp_path / "Other", "\\\\.\\" + str(proj), os.environ["SystemRoot"],
                    "\\\\?\\" + str(proj / ".." / "Other")):
            with pytest.raises(PolicyViolation):
                resolve_workdir(bad, [proj])
