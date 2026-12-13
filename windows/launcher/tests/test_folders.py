# SPDX-License-Identifier: AGPL-3.0-only
"""Choosing folders: every candidate goes through the task server's allowlist check."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ahoy_launcher import folders
from task_server import allowlist, winpaths


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A made-up user folder, so no test depends on (or touches) the real one."""
    fake = tmp_path / "users" / "alice"
    (fake / "Documents" / "notes").mkdir(parents=True)
    (fake / "code" / "app").mkdir(parents=True)
    (fake / ".ssh").mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake))
    return fake


def test_a_project_folder_is_accepted_with_its_real_path(project, home):
    verdict = folders.check(str(project))
    assert verdict.ok and not verdict.broad
    assert os.path.samefile(verdict.path, project)


def test_a_project_inside_the_user_folder_is_accepted(home):
    verdict = folders.check(str(home / "code" / "app"))
    assert verdict.ok and not verdict.broad


def test_the_user_folder_and_folders_above_it_are_refused(home):
    for candidate in (home, home.parent):
        verdict = folders.check(str(candidate))
        assert not verdict.ok
        assert verdict.code in (allowlist.CODE_HOME, allowlist.CODE_SYSTEM)
        assert verdict.reason


def test_a_drive_root_is_refused():
    root = os.path.abspath(os.sep)
    verdict = folders.check(root)
    assert not verdict.ok and verdict.code == allowlist.CODE_ROOT
    assert "whole drive" in verdict.reason


def test_key_folders_are_refused(home):
    verdict = folders.check(str(home / ".ssh"))
    assert not verdict.ok and verdict.code == allowlist.CODE_SENSITIVE


def test_wide_folders_are_flagged_for_a_second_confirmation(home):
    for candidate in (home / "Documents", home / "code"):
        verdict = folders.check(str(candidate))
        assert verdict.ok and verdict.broad, candidate


def test_missing_folders_and_files_are_refused(project):
    assert folders.check(str(project / "nope")).code == allowlist.CODE_NOT_FOUND
    (project / "file.txt").write_text("x", encoding="utf-8")
    assert folders.check(str(project / "file.txt")).code == allowlist.CODE_NOT_DIR
    assert folders.check("").code == allowlist.CODE_NOT_FOUND
    assert folders.check("   ").code == allowlist.CODE_NOT_FOUND


def test_a_folder_with_a_semicolon_in_its_name_is_refused(project, home):
    odd = project / "a;b"
    odd.mkdir()
    verdict = folders.check(str(odd))
    assert not verdict.ok and verdict.reason == folders.REASON_SEPARATOR


def test_every_refusal_code_has_plain_words():
    codes = {
        value for name, value in vars(allowlist).items()
        if name.startswith("CODE_") and name not in ("CODE_BROAD", "CODE_FROM_ENV", "CODE_NOT_LISTED")
    }
    codes |= {value for name, value in vars(winpaths).items() if name.startswith("CODE_")}
    assert codes <= set(folders.REASONS), codes - set(folders.REASONS)


def test_list_helpers():
    assert folders.split(" C:\\a ; ;D:\\b;") == ["C:\\a", "D:\\b"]
    assert folders.join(["C:\\a", "D:\\b"]) == "C:\\a;D:\\b"
    here = os.path.abspath("x")
    assert folders.add([here], here) == [here]
    assert folders.add([here], os.path.join(here, ".")) == [here]
    assert folders.add([], here) == [here]
    assert folders.remove([here, "other"], here) == ["other"]


@pytest.mark.skipif(os.name != "nt", reason="the Windows table (drive letters, AppData, system folders)")
class TestOnWindows:
    def test_system_and_appdata_folders_are_refused(self):
        for variable, codes in (
            ("SystemRoot", {allowlist.CODE_SYSTEM}),
            ("ProgramFiles", {allowlist.CODE_SYSTEM}),
            ("LOCALAPPDATA", {allowlist.CODE_SENSITIVE}),
            ("APPDATA", {allowlist.CODE_SENSITIVE}),
            ("USERPROFILE", {allowlist.CODE_HOME}),
        ):
            verdict = folders.check(os.environ[variable])
            assert not verdict.ok and verdict.code in codes, (variable, verdict)
            assert verdict.reason

    def test_the_launchers_own_settings_folder_can_never_be_a_work_folder(self):
        from ahoy_launcher.paths import settings_root

        local = os.environ["LOCALAPPDATA"]
        root = settings_root({"LOCALAPPDATA": local})
        assert winpaths.contains(local, str(root)) and str(root) != local
        # Everything inside AppData is refused, so the settings folder is too (checked on a
        # folder that always exists there, without creating anything in the real profile).
        verdict = folders.check(os.path.join(local, "Temp"))
        assert not verdict.ok and verdict.code == allowlist.CODE_SENSITIVE

    def test_odd_spellings_are_refused(self, project):
        for raw in (str(project) + ".", str(project) + ":stream", "C:", "NUL"):
            assert not folders.check(raw).ok, raw


# ── the folder Ahoy is installed in ───────────────────


def test_the_install_folder_is_found_from_the_bundled_python_and_refused_as_a_work_folder(tmp_path, monkeypatch):
    from ahoy_launcher import paths

    install = tmp_path / "Apps" / "Ahoy 安装"
    (install / "python").mkdir(parents=True)
    assert paths.install_dir(str(install / "python")) is None          # no ahoy.ico next to it: not an install
    (install / "ahoy.ico").write_bytes(b"ico")
    assert paths.install_dir(str(install / "python")) == install
    assert paths.install_dir(str(tmp_path / "venv")) is None           # running from source

    monkeypatch.setattr(paths, "install_dir", lambda prefix=None: install)
    env: dict[str, str] = {}
    assert paths.announce_install_dir(env) == install and env == {paths.ENV_INSTALL_DIR: str(install)}
    kept = {paths.ENV_INSTALL_DIR: "X:\\elsewhere"}
    paths.announce_install_dir(kept)
    assert kept == {paths.ENV_INSTALL_DIR: "X:\\elsewhere"}

    monkeypatch.setenv(paths.ENV_INSTALL_DIR, str(install))
    for refused in (install, install / "python"):
        verdict = folders.check(str(refused))
        assert not verdict.ok and verdict.code == "path_is_ahoy" and "installed in" in verdict.reason
