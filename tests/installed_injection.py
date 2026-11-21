"""Install test doubles in the console-script process from a temporary sitecustomize."""

import sys
from pathlib import Path


def install(log_path):
    log = Path(log_path)

    def deny_external_effects(event, args):
        if event in {"socket.connect", "subprocess.Popen", "os.system", "os.posix_spawn"}:
            raise AssertionError(f"Installed integration tests forbid {event}")

    sys.addaudithook(deny_external_effects)

    from fake_server import FakeServer

    FakeServer(log).install(setattr)
    log.with_suffix(".injected").write_text("installed")
