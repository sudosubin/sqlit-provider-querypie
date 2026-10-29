"""Activate only for the stock sqlit console scripts."""

import sys
from pathlib import Path

if Path(sys.argv[0]).name in {"sqlit", "sqlit-tui", ".sqlit-wrapped", "sqlit.exe", "sqlit-tui.exe"}:
    from .bootstrap import install

    install()
