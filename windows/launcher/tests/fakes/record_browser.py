# SPDX-License-Identifier: AGPL-3.0-only
"""Stands in for the browser in tests: appends the address it was asked to open to a file.

    python record_browser.py <file> <address>
"""

import sys

with open(sys.argv[1], "a", encoding="utf-8") as handle:
    handle.write(sys.argv[-1] + "\n")
