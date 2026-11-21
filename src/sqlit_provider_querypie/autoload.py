"""Activate only for the stock sqlit console scripts."""

import sys
from pathlib import Path

if Path(sys.argv[0]).name in {"sqlit", "sqlit-tui", ".sqlit-wrapped", "sqlit.exe", "sqlit-tui.exe"}:
    import sqlit

    from .bootstrap import install, is_tested

    if not is_tested(sqlit.__version__):
        print(
            f"sqlit-provider-querypie is untested with sqlit {sqlit.__version__}; "
            "QueryPie may misbehave.",
            file=sys.stderr,
        )
    try:
        install()
    except Exception as error:
        # A host this shim cannot patch keeps working without QueryPie.
        print(f"QueryPie providers disabled: {error}", file=sys.stderr)
