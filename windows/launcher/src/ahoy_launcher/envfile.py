# SPDX-License-Identifier: AGPL-3.0-only
"""Reading and changing the ``.env`` the services read.

The services load ``.env`` with pydantic-settings, which parses it with python-dotenv. This module
reads it with the same parser, so the launcher sees exactly what the services will see.

Writing is the delicate part, because ``ALLOWED_DIRS`` is a safety boundary and the file format has
traps: a value is cut at `` #`` (comment), ``${NAME}`` is expanded, quotes change the meaning. A
folder called ``C:\\work\\app #2`` would silently become ``C:\\work\\app``: a different folder that
nobody chose. So every write is checked by parsing the new file again; if a value does not come back
character for character, nothing is written and :class:`EnvValueError` is raised.

Lines the launcher does not manage (comments, other keys) are kept as they are.
"""

from __future__ import annotations

import os
import re
import secrets
import tempfile
from collections.abc import Mapping
from pathlib import Path

from dotenv import dotenv_values

KEY_TOKEN = "WS_AUTH_TOKEN"
KEY_ALLOWED_DIRS = "ALLOWED_DIRS"
KEY_TASK_HOST = "TASK_SERVER_HOST"
KEY_TASK_PORT = "TASK_SERVER_PORT"
KEY_WS_HOST = "WS_HOST"
KEY_WS_PORT = "WS_PORT"

DEFAULT_TASK_PORT = 8091
DEFAULT_WS_PORT = 8092
LOOPBACK = "127.0.0.1"

_HEADER = """\
# Ahoy settings. Created by the Ahoy launcher; the two Ahoy services read this file when they start.
# You may add other options from .env.example in the Ahoy repository; the launcher keeps them.
# WS_AUTH_TOKEN is the secret the phone uses to connect. Do not share this file.
# ALLOWED_DIRS is managed by "Ahoy folders" in the Start Menu (folders separated by ;).
"""


class EnvValueError(ValueError):
    """A value cannot be stored in ``.env`` without changing its meaning."""

    def __init__(self, key: str, value: str) -> None:
        super().__init__(f"{key} cannot be stored in the settings file as written")
        self.key = key
        self.value = value


def read(path: Path) -> dict[str, str]:
    """The file as the services parse it. A missing file is an empty one."""
    try:
        if not path.is_file():
            return {}
        values = dotenv_values(path, encoding="utf-8")
    except OSError:
        return {}
    return {key: (value or "") for key, value in values.items()}


def effective(values: Mapping[str, str], key: str, default: str = "", environ: Mapping[str, str] | None = None) -> str:
    """The value a service ends up with: a process environment variable wins over ``.env``."""
    env = os.environ if environ is None else environ
    for name, value in env.items():
        if name.upper() == key.upper() and value.strip():
            return value.strip()
    for name, value in values.items():
        if name.upper() == key.upper() and value.strip():
            return value.strip()
    return default


def port(values: Mapping[str, str], key: str, default: int, environ: Mapping[str, str] | None = None) -> int:
    raw = effective(values, key, str(default), environ)
    try:
        number = int(raw)
    except ValueError:
        return default
    return number if 1 <= number <= 65535 else default


def _line_key(line: str) -> str | None:
    match = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
    return match.group(1) if match else None


def _merge(text: str, updates: Mapping[str, str]) -> str:
    lines = text.splitlines()
    done: set[str] = set()
    out: list[str] = []
    wanted = {key.upper(): key for key in updates}
    for line in lines:
        key = _line_key(line)
        name = wanted.get(key.upper()) if key else None
        if name is None:
            out.append(line)
        elif name not in done:
            out.append(f"{name}={updates[name]}")
            done.add(name)
        # a second line for the same key is dropped: the last one would win and undo the change
    for name in updates:
        if name not in done:
            out.append(f"{name}={updates[name]}")
    return "\n".join(out) + "\n"


def set_values(path: Path, updates: Mapping[str, str]) -> None:
    """Set keys in ``.env``, keeping every other line. All or nothing.

    Raises :class:`EnvValueError` when a value would not be read back exactly as given.
    """
    for key, value in updates.items():
        if "\n" in value or "\r" in value or "\x00" in value or value != value.strip():
            raise EnvValueError(key, value)
    try:
        old = path.read_text(encoding="utf-8") if path.is_file() else _HEADER
    except UnicodeDecodeError:
        old = path.read_text(encoding="utf-8", errors="replace")
    new = _merge(old, updates)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".env.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(new)
        parsed = dotenv_values(tmp, encoding="utf-8")
        for key, value in updates.items():
            if (parsed.get(key) or "") != value:
                raise EnvValueError(key, value)
        _restrict(tmp)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _restrict(path: str) -> None:
    """Only the current user may read the file (it holds the connection secret)."""
    try:
        from task_server.fsperm import restrict_to_user

        restrict_to_user(path)
    except Exception:  # the file is in the user's own profile either way
        pass


def new_token() -> str:
    return secrets.token_urlsafe(32)


def ensure_defaults(path: Path) -> list[str]:
    """First run (or a damaged file): make sure the settings the launcher relies on exist.

    Returns the keys that were added. Existing values are never overwritten: a token that the phone
    already knows must survive reinstalling.
    """
    values = read(path)
    updates: dict[str, str] = {}
    if not values.get(KEY_TOKEN, "").strip():
        updates[KEY_TOKEN] = new_token()
    # A phone can only reach the gateway on a non-loopback address.
    if KEY_WS_HOST not in values:
        updates[KEY_WS_HOST] = "0.0.0.0"
    # The task server runs the agent: it must never listen on the network.
    if not values.get(KEY_TASK_HOST, "").strip():
        updates[KEY_TASK_HOST] = LOOPBACK
    if KEY_ALLOWED_DIRS not in values:
        updates[KEY_ALLOWED_DIRS] = ""
    if updates:
        set_values(path, updates)
    return list(updates)
