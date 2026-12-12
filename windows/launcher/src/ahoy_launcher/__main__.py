# SPDX-License-Identifier: AGPL-3.0-only
"""``python -m ahoy_launcher``: see :mod:`ahoy_launcher.app`."""

import sys

from .app import main

if __name__ == "__main__":
    sys.exit(main())
