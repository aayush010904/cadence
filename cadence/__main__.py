"""Module entry point allowing `python -m cadence`."""

from __future__ import annotations

import sys

from cadence.main import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
