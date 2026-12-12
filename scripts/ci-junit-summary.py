# SPDX-License-Identifier: AGPL-3.0-only
"""Compact summary of pytest junit XML reports: totals, every failure, every skip.

    python scripts/ci-junit-summary.py report1.xml [report2.xml ...]

Exit code 1 if a report is missing, unreadable, or contains failures or errors; also
if a skip has no reason string. Used by ``.github/workflows/windows.yml`` so that one
CI run lists everything that needs fixing.
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from pathlib import Path

MAX_DETAIL_LINES = 8
MAX_FAILURES_SHOWN = 400


def _tail(text: str, limit: int = MAX_DETAIL_LINES) -> str:
    lines = [line.rstrip() for line in (text or "").splitlines() if line.strip()]
    return "\n".join("      " + line[:220] for line in lines[-limit:])


def summarize(path: Path) -> bool:
    """Print one report. Returns True when it is clean."""
    print(f"== {path.name}")
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as exc:
        print(f"   no usable report ({exc.__class__.__name__}): the suite did not finish")
        return False
    cases = list(root.iter("testcase"))
    failed: list[tuple[str, str, str]] = []
    skipped: list[tuple[str, str]] = []
    for case in cases:
        name = f"{case.get('classname', '')}::{case.get('name', '')}"
        for kind in ("failure", "error"):
            node = case.find(kind)
            if node is not None:
                failed.append((name, node.get("message") or "", node.text or ""))
        node = case.find("skipped")
        if node is not None:
            skipped.append((name, (node.get("message") or "").strip()))
    passed = len(cases) - len(failed) - len(skipped)
    print(f"   {len(cases)} tests: {passed} passed, {len(failed)} failed, {len(skipped)} skipped")
    ok = not failed
    for name, message, detail in failed[:MAX_FAILURES_SHOWN]:
        print(f"   FAIL {name}")
        print(f"      {message.strip().splitlines()[0][:300] if message.strip() else ''}")
        print(_tail(detail))
    if len(failed) > MAX_FAILURES_SHOWN:
        print(f"   ... and {len(failed) - MAX_FAILURES_SHOWN} more failures (see the junit artifact)")
    reasons: dict[str, list[str]] = {}
    for name, reason in skipped:
        reasons.setdefault(reason, []).append(name)
    for reason, names in sorted(reasons.items()):
        if not reason:
            ok = False
        print(f"   SKIP x{len(names)}: {reason or '(NO REASON GIVEN)'}")
        for name in names:
            print(f"      {name}")
    return ok


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    results = [summarize(Path(arg)) for arg in argv]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
