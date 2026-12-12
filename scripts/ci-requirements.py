# SPDX-License-Identifier: AGPL-3.0-only
"""Print the CI requirements of voice_gateway and task_server, one per line.

Reads both pyproject files (runtime + dev dependencies) and leaves out silero-vad:
CI installs it with ``--no-deps`` so PyTorch is not pulled in. Used by
``.github/workflows/windows.yml``.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    for pkg in ("voice_gateway", "task_server"):
        with open(ROOT / pkg / "pyproject.toml", "rb") as f:
            project = tomllib.load(f)["project"]
        for req in project["dependencies"] + project["optional-dependencies"]["dev"]:
            if not req.replace("_", "-").lower().startswith("silero-vad"):
                print(req)


if __name__ == "__main__":
    main()
