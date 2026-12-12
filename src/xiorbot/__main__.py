"""Entry point for `python -m xiorbot`."""

from __future__ import annotations

import sys

from xiorbot.cli import main

if __name__ == "__main__":
    sys.exit(main())
