# SPDX-License-Identifier: AGPL-3.0-only
"""A notice at the tray icon when a session starts waiting for approval and nobody is looking.

The window asks for the sessions only while it is open. This is the small check that runs without
it: every few seconds, while the services run, the launcher asks the task service which requests
are waiting (one request on this computer) and decides which of them deserve a notice.

Rules, each with a test (``tests/test_notify.py``):

- **Once per request.** A request is announced at most once, whatever happens afterwards.
- **Not for what was answered at once.** A request must still be waiting at the next look before it
  is announced, so one that is answered on the iPhone within a few seconds says nothing here.
- **Not when the window is in front**, and not when the user switched the notices off. A request
  that was seen under either condition is not announced later either.
- **Nothing sensitive.** A notice carries the session's title and the tool's name, never the
  command, the file or any other argument: a notice can show on a locked screen.
- **Nothing while Ahoy is stopped**: the caller does not ask, and what was seen is forgotten.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass

INTERVAL_SECONDS = 3.0
SETTLE_LOOKS = 2            # a request is announced at the second look that finds it waiting
REMEMBERED = 500            # announced or skipped request ids that are kept


@dataclass(frozen=True, slots=True)
class Notice:
    request: str
    session: str
    kind: str               # confirm / plan / choice
    tool: str


class ApprovalWatch:
    """Which waiting requests get a notice. No clock, no network: :meth:`step` is given what is waiting."""

    def __init__(self, settle: int = SETTLE_LOOKS) -> None:
        self.settle = max(1, settle)
        self._looks: dict[str, int] = {}        # request id -> looks that found it waiting
        self._done: dict[str, None] = {}        # announced, or seen while it needed no notice

    def reset(self) -> None:
        """The services stopped: nothing is waiting any more."""
        self._looks.clear()

    def _finish(self, request_id: str) -> None:
        self._looks.pop(request_id, None)
        self._done[request_id] = None
        while len(self._done) > REMEMBERED:
            self._done.pop(next(iter(self._done)))

    def step(self, waiting: list[dict] | None, *, attended: bool, enabled: bool) -> list[Notice]:
        """One look. ``waiting`` is the list of requests that wait right now (None = could not ask)."""
        if waiting is None:
            return []
        now = {item["id"]: item for item in waiting if isinstance(item.get("id"), str)}
        for gone in [request_id for request_id in self._looks if request_id not in now]:
            self._looks.pop(gone)                # answered before anything was said
        notices: list[Notice] = []
        for request_id, item in now.items():
            if request_id in self._done:
                continue
            if attended or not enabled:
                self._finish(request_id)         # the user sees it in the window, or wants no notices
                continue
            self._looks[request_id] = self._looks.get(request_id, 0) + 1
            if self._looks[request_id] >= self.settle:
                self._finish(request_id)
                notices.append(Notice(request_id, item.get("session") or "", item.get("kind") or "confirm",
                                      item.get("tool") or ""))
        return notices


def notice_text(text: Callable[..., str], notice: Notice, title: str) -> tuple[str, str]:
    """``(title, body)`` of a notice. ``text(key, **values)`` looks a text up in the window's language."""
    name = title or text("session_untitled")
    if notice.kind == "choice":
        return text("notify_title_choice", title=name), text("notify_body_choice")
    if notice.kind == "plan":
        return text("notify_title", title=name), text("notify_body_plan")
    return text("notify_title", title=name), text("notify_body", tool=notice.tool or "?")


class Notifier:
    """The thread around :class:`ApprovalWatch`. Everything it needs is passed in, so that it can be tested."""

    def __init__(self, *, running: Callable[[], bool], waiting: Callable[[], list[dict] | None],
                 title_of: Callable[[str], str], attended: Callable[[], bool], enabled: Callable[[], bool],
                 show: Callable[[Notice, str], None], log: Callable[[str], None] = lambda text: None,
                 interval: float = INTERVAL_SECONDS) -> None:
        self.running, self.waiting, self.title_of = running, waiting, title_of
        self.attended, self.enabled, self.show, self.log = attended, enabled, show, log
        self.interval = interval
        self.watch = ApprovalWatch()
        self.asked = 0                           # how often the task service was asked (tests)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def look(self) -> list[Notice]:
        """One round: nothing is asked while Ahoy is stopped or while no notice could be wanted."""
        if not self.running():
            self.watch.reset()
            return []
        enabled, attended = self.enabled(), self.attended()
        self.asked += 1
        notices = self.watch.step(self.waiting(), attended=attended, enabled=enabled)
        for notice in notices:
            try:
                self.show(notice, self.title_of(notice.session))
            except Exception as exc:
                self.log(f"!! could not show a notice: {exc.__class__.__name__}")
        return notices

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="ahoy-notify", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.look()
            except Exception as exc:
                self.log(f"!! the check for waiting sessions failed: {exc.__class__.__name__}")

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(10)
