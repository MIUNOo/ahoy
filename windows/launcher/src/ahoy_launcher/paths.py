# SPDX-License-Identifier: AGPL-3.0-only
"""Where the launcher keeps things.

Program files live where the installer put them (``%LOCALAPPDATA%\\Programs\\Ahoy``) and are
replaced on every install. Everything the user owns lives in the *settings folder*, which the
installer never touches::

    %LOCALAPPDATA%\\Ahoy\\
        .env            settings the services read (they find it through SPEECH2AGENT_ROOT)
        data\\           the services' own data (database, console token, ...)
        logs\\           task-server.log, ws-gateway.log, iroh-bridge.log (+ *.start.log: output before logging is up)
        run\\            lock file, state of the running launcher, the pairing page (console
                        launcher), the browser profile of the Ahoy window
        ui.json         what the window remembers (first-close notice shown, phone seen)

``AHOY_HOME`` overrides the settings folder (tests, and people who want it elsewhere).

The settings folder is inside ``AppData``, which the folder allowlist refuses as an *agent work
folder*. That is intended: the agent must not be able to work in Ahoy's own files. The two rules
do not collide, because the services never ask the allowlist about their own data folder.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

ENV_HOME = "AHOY_HOME"
# The folder the program is installed in, for the services' folder check (task_server.policy): the
# agent must not work inside Ahoy's own program files, wherever the user chose to install them.
ENV_INSTALL_DIR = "AHOY_INSTALL_DIR"
SERVICES = ("task-server", "ws-gateway", "iroh-bridge")


def settings_root(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    override = (env.get(ENV_HOME) or "").strip()
    if override:
        return Path(override)
    local = (env.get("LOCALAPPDATA") or "").strip()
    if local:
        return Path(local) / "Ahoy"
    return Path.home() / ".ahoy"


@dataclass(frozen=True, slots=True)
class Paths:
    root: Path

    @property
    def env_file(self) -> Path:
        return self.root / ".env"

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def run(self) -> Path:
        return self.root / "run"

    @property
    def lock(self) -> Path:
        return self.run / "launcher.lock"

    @property
    def state(self) -> Path:
        return self.run / "state.json"

    @property
    def stop_request(self) -> Path:
        return self.run / "stop.request"

    @property
    def restart_request(self) -> Path:
        return self.run / "restart.request"

    @property
    def show_request(self) -> Path:
        """Left by a second start of the window launcher: "bring your window to the front"."""
        return self.run / "show.request"

    @property
    def pairing_page(self) -> Path:
        return self.run / "pairing.html"

    @property
    def ui_prefs(self) -> Path:
        """What the window remembers between runs (no secrets): see :mod:`ahoy_launcher.control`."""
        return self.root / "ui.json"

    @property
    def ui_profile(self) -> Path:
        """The browser profile of the Ahoy window (its size and position), apart from the user's own."""
        return self.run / "window-profile"

    def log_file(self, service: str) -> Path:
        return self.logs / f"{service}.log"

    def start_log_file(self, service: str) -> Path:
        return self.logs / f"{service}.start.log"

    def ensure(self) -> bool:
        """Create the folders. Returns True when the settings folder itself was created now."""
        created = not self.root.exists()
        for folder in (self.root, self.data, self.logs, self.run):
            folder.mkdir(parents=True, exist_ok=True)
        return created


def install_dir(prefix: str | None = None) -> Path | None:
    """Where Setup put the program: the folder that holds ``python\\`` and ``ahoy.ico``. None from source."""
    import sys

    python = Path(sys.prefix if prefix is None else prefix)
    root = python.parent
    if python.name.lower() == "python" and (root / "ahoy.ico").is_file():
        return root
    return None


def announce_install_dir(environ=None) -> Path | None:
    """Put the install folder into the environment of this process (the launcher checks folders
    itself) and so of the services it starts. An existing value is kept (tests)."""
    env = os.environ if environ is None else environ
    found = install_dir()
    if found is not None and not (env.get(ENV_INSTALL_DIR) or "").strip():
        env[ENV_INSTALL_DIR] = str(found)
    return found


def default_paths(environ: Mapping[str, str] | None = None) -> Paths:
    return Paths(settings_root(environ))


@dataclass(frozen=True, slots=True)
class BuildInfo:
    version: str
    build: str
    commit: str

    @property
    def label(self) -> str:
        text = self.version
        if self.build and self.build != "dev":
            text += f" (build {self.build}"
            text += f", {self.commit})" if self.commit else ")"
        return text


def build_info() -> BuildInfo:
    """What the installer was built from: ``build.json`` next to this file (written at build time)."""
    from . import __version__

    try:
        raw = json.loads((Path(__file__).with_name("build.json")).read_text(encoding="utf-8"))
        return BuildInfo(
            str(raw.get("version") or __version__), str(raw.get("build") or "dev"), str(raw.get("commit") or "")
        )
    except (OSError, ValueError, AttributeError):
        return BuildInfo(__version__, "dev", "")
