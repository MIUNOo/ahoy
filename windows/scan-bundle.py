# SPDX-License-Identifier: AGPL-3.0-only
"""Make sure a bundle (the staged files, or an installed copy) carries no settings or secrets,
and no copy of Claude Code.

    python windows/scan-bundle.py <folder>

Fails (exit code 1) when the folder contains

- a settings or credential file by name: ``.env`` in any form, ``console_token``, key stores and
  private-key files (``*.key``, ``*.p8``, ``*.p12``, ``*.pfx``, ``id_rsa`` ...), ``auth.json``,
  ``credentials.json``, a ``data`` folder of the services, a database, the remote service's key
  (``iroh.key``) or its status file;
- a ``.pem`` file that is not a public certificate bundle;
- Claude Code: a file named ``claude.exe`` or ``claude`` anywhere, or the folder
  ``claude_agent_sdk/_bundled`` with anything in it (the ``claude-agent-sdk`` wheel carries
  Anthropic's proprietary program there; Ahoy does not redistribute it, and the build removes it);
- the remote service's library without its licence files (``iroh/iroh_ffi.dll``: the wheel brings
  both), or a file in the ``iroh`` package that is not known to belong there;
- inside Ahoy's own packages: any file that is not source code, package metadata or one of the
  three files of the launcher's page (named one by one below), or any private key block.

Private-key blocks inside third-party packages are listed but do not fail the scan (some libraries
ship a test key); read the list. Prints what it checked. Runs on any Python 3.11+, no dependencies.
"""

from __future__ import annotations

import fnmatch
import sys
from pathlib import Path

FORBIDDEN_NAMES = (
    ".env", ".env.*", "*.env", "console_token", "*.key", "*.p8", "*.p12", "*.pfx", "*.jks", "*.keystore",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", "auth.json", "credentials.json", ".credentials.json",
    "*.db", "*.sqlite3", "allowed_dirs.json", "iroh-status.json", "providers.json", ".netrc", "*.mobileprovision",
)
# Python's own modules whose names merely look like the patterns above.
ALLOWED_NAMES: tuple[str, ...] = ()
OWN_PACKAGES = ("voice_gateway", "task_server", "ahoy_launcher")
OWN_SUFFIXES = (".py", ".pyc", ".typed")
OWN_FILES = ("build.json",)
# The page of the Ahoy window (ahoy_launcher.uiserver): exactly these, by path.
OWN_PAGE_FILES = ("ahoy_launcher/ui/page.html", "ahoy_launcher/ui/app.css", "ahoy_launcher/ui/app.js")
# Anthropic's Claude Code: the program by name, and the folder the claude-agent-sdk wheel keeps it in.
CLAUDE_CODE_NAMES = ("claude.exe", "claude", "claude.version")
CLAUDE_CODE_FOLDER = ("claude_agent_sdk", "_bundled")
# The iroh wheel (win_amd64): exactly these files, plus compiled Python.
IROH_FILES = ("__init__.py", "__init__.pyi", "iroh_ffi.dll", "iroh_ffi.py", "py.typed")
IROH_LICENCES = ("LICENSE-MIT", "LICENSE-APACHE")
PRIVATE_KEY = b"PRIVATE KEY-----"
MAX_CONTENT_BYTES = 4 * 1024 * 1024


def forbidden_name(name: str) -> bool:
    lowered = name.lower()
    if lowered in ALLOWED_NAMES:
        return False
    return any(fnmatch.fnmatchcase(lowered, pattern) for pattern in FORBIDDEN_NAMES)


def in_claude_code_folder(parts: tuple[str, ...]) -> bool:
    """Is this folder ``claude_agent_sdk/_bundled`` or inside it? (Python's own ``ensurepip/_bundled`` is not.)"""
    lowered = [part.lower() for part in parts]
    return any(tuple(lowered[index:index + 2]) == CLAUDE_CODE_FOLDER for index in range(len(lowered) - 1))


def own_package(path: Path, root: Path) -> str | None:
    parts = path.relative_to(root).parts
    for index, part in enumerate(parts[:-1]):
        if part == "site-packages" and index + 1 < len(parts) - 0:
            top = parts[index + 1]
            if top in OWN_PACKAGES:
                return top
    return None


def check_iroh(root: Path) -> list[str]:
    """What is wrong with the ``iroh`` packages under ``root`` (none there: nothing to say)."""
    problems = []
    for package in sorted(root.rglob("site-packages/iroh")):
        names = {path.name for path in package.iterdir() if path.name != "__pycache__"}
        where = package.relative_to(root).as_posix()
        problems += [f"missing in {where}: {name}" for name in sorted(set(IROH_FILES) - names)]
        problems += [f"unexpected file in {where}: {name}" for name in sorted(names - set(IROH_FILES))]
        licences = {path.name for path in package.parent.glob("iroh-*.dist-info/licenses/*")}
        problems += [f"licence file of iroh is missing: {name}" for name in IROH_LICENCES if name not in licences]
    return problems


def scan(root: Path) -> tuple[list[str], list[str], int]:
    problems: list[str] = []
    notes: list[str] = []
    count = 0
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_dir():
            if path.name == "data" and (path / "console_token").exists():
                problems.append(f"service data folder: {relative}")
            if in_claude_code_folder(path.parts):
                problems.append(f"Claude Code must not be included: folder {relative}")
            continue
        count += 1
        if path.name.lower() in CLAUDE_CODE_NAMES or in_claude_code_folder(path.parts[:-1]):
            problems.append(f"Claude Code must not be included: {relative}")
            continue
        if forbidden_name(path.name):
            problems.append(f"forbidden file name: {relative}")
            continue
        package = own_package(path, root)
        if package and "__pycache__" not in path.parts:
            if (path.suffix not in OWN_SUFFIXES and path.name not in OWN_FILES
                    and not relative.endswith(tuple("site-packages/" + name for name in OWN_PAGE_FILES))):
                problems.append(f"unexpected file in {package}: {relative}")
        try:
            if path.stat().st_size > MAX_CONTENT_BYTES and path.suffix != ".pem":
                continue
            content = path.read_bytes()
        except OSError as exc:
            problems.append(f"unreadable: {relative} ({exc.__class__.__name__})")
            continue
        if PRIVATE_KEY in content:
            if package or path.suffix == ".pem":
                problems.append(f"private key block: {relative}")
            else:
                notes.append(f"private key block in a third-party file (not Ahoy's): {relative}")
        elif path.suffix == ".pem" and b"-----BEGIN CERTIFICATE-----" not in content:
            problems.append(f".pem file that is not a certificate bundle: {relative}")
    problems += check_iroh(root)
    return problems, notes, count


def main(argv: list[str]) -> int:
    # The folder may have any name the user chose (Chinese, say); the console may not be able to show it.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    if len(argv) != 1:
        print(__doc__)
        return 2
    root = Path(argv[0])
    if not root.is_dir():
        print(f"not a folder: {root}")
        return 2
    problems, notes, count = scan(root)
    for note in notes:
        print(f"note: {note}")
    for problem in problems:
        print(f"PROBLEM: {problem}")
    if problems:
        print(f"Bundle scan FAILED: {len(problems)} problem(s) in {count} files under {root}")
        return 1
    print(f"Bundle scan passed: {count} files under {root}; no .env, token, key or credential file.")
    print("No Claude Code inside: no claude.exe and no claude_agent_sdk/_bundled folder.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
