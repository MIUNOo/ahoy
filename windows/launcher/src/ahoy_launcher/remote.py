# SPDX-License-Identifier: AGPL-3.0-only
"""The remote service (``voice_gateway.iroh_bridge``): how the iPhone reaches this computer away from home.

It runs next to the task service and the gateway, but Ahoy does not depend on it. It is started
after the two are up, nothing waits for it, and when it stops it is started again after a pause
while everything else keeps running. Without it the pairing code is the same as before: it works on
the same network.

The service writes what the launcher needs to know (its iroh endpoint id, whether it is online) into
a status file. That file counts only while the process that wrote it is alive.
"""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass

from . import procs
from .paths import Paths

ONLINE, STARTING, OFF = "online", "starting", "off"

RESTART_SECONDS = (5.0, 15.0, 60.0, 300.0)  # the pause before each new try; the last one repeats
STEADY_SECONDS = 600.0                      # ran this long: the next problem starts at the first pause again
WAIT_FOR_ID_SECONDS = 15.0


@dataclass(frozen=True, slots=True)
class Peer:
    """What the pairing code carries besides the address on the local network."""

    endpoint_id: str
    relay_url: str | None  # the user's own relay; None = the public ones


def _status_file(paths: Paths):
    from voice_gateway import iroh_bridge

    return iroh_bridge.status_path(paths.root)


def _status(paths: Paths) -> dict | None:
    """The status file, if the process that wrote it is still running."""
    try:
        data = json.loads(_status_file(paths).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get("pid")
    return data if isinstance(pid, int) and procs.pid_alive(pid) else None


def peer(paths: Paths) -> Peer | None:
    """The endpoint id for the pairing code; None when the remote service is not running."""
    from voice_gateway import pair

    status = _status(paths) or {}
    endpoint_id = pair.normalize_endpoint_id(str(status.get("endpoint_id") or ""))
    if endpoint_id is None:
        return None
    return Peer(endpoint_id, pair.normalize_relay(str(status.get("relay_url") or "")))


def state(paths: Paths) -> str:
    status = _status(paths)
    if status is None or not status.get("endpoint_id"):
        return OFF
    return ONLINE if status.get("online") is True else STARTING


class RemoteService:
    """Starts the remote service and starts it again when it stops. Used by one thread at a time."""

    def __init__(self, paths: Paths, *, version: str, build: str,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.paths = paths
        self._version = version
        self._build = build
        self._clock = clock
        self._service: procs.Service | None = None
        self._started = 0.0
        self._tries = 0
        self._retry_at: float | None = None

    def processes(self) -> list[procs.Service]:
        return [self._service] if self._service is not None else []

    def start(self, job: procs.KillOnCloseJob | None) -> None:
        self._tries = 0
        self._launch(job)

    def _launch(self, job: procs.KillOnCloseJob | None) -> None:
        self._retry_at = None
        if procs.REMOTE_SPEC is None:
            return
        self._forget_status()
        self._started = self._clock()
        try:
            self._service = procs.start_service(
                self.paths, procs.REMOTE_SPEC, version=self._version, build=self._build, job=job)
        except OSError:
            self._service = None
            self._plan_retry()

    def _plan_retry(self) -> float:
        pause = RESTART_SECONDS[min(self._tries, len(RESTART_SECONDS) - 1)]
        self._tries += 1
        self._retry_at = self._clock() + pause
        return pause

    def poll(self, job: procs.KillOnCloseJob | None, log: Callable[[str], None]) -> bool:
        """Look after the process. True when it changed (the state file names its pid)."""
        from voice_gateway import iroh_bridge

        service = self._service
        if service is None:
            if self._retry_at is None or self._clock() < self._retry_at:
                return False
            self._launch(job)
            return self._service is not None
        if service.alive():
            return False
        self._service = None
        if self._clock() - self._started >= STEADY_SECONDS:
            self._tries = 0
        if service.exit_code == iroh_bridge.EXIT_NOT_CONFIGURED:
            log(f"!! The remote service cannot run with the current settings (see {service.spec.name}.log). "
                "Ahoy works on the same network.")
        else:
            pause = self._plan_retry()
            log(f"!! The remote service stopped (exit code {service.exit_code}, see {service.spec.name}.log). "
                f"Starting it again in {int(pause)} seconds.")
        return True

    def stopped(self) -> None:
        """The process was ended together with the services."""
        self._service = None
        self._retry_at = None
        self._forget_status()

    def _forget_status(self) -> None:
        # Otherwise the file of an earlier run could name a pid that another program has by now.
        with contextlib.suppress(OSError):
            _status_file(self.paths).unlink()

    def state(self) -> str:
        found = state(self.paths)
        service = self._service
        if found == OFF and service is not None and service.alive():
            return STARTING
        return found

    def wait_for_id(self, timeout: float = WAIT_FOR_ID_SECONDS,
                    sleep: Callable[[float], None] = time.sleep) -> Peer | None:
        """The endpoint id, waiting a little for a service that has just been started."""
        deadline = time.monotonic() + timeout
        while True:
            found = peer(self.paths)
            service = self._service
            if found or service is None or not service.alive() or time.monotonic() >= deadline:
                return found
            sleep(0.2)
