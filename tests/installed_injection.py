"""Delay test doubles until console wrappers have populated their import paths."""

import importlib.abc
import importlib.machinery
import sys
from pathlib import Path


def install(log_path):
    log = Path(log_path)
    target = "sqlit_provider_querypie.connection"

    def deny_external_effects(event, args):
        if event in {"socket.connect", "subprocess.Popen", "os.system", "os.posix_spawn"}:
            raise AssertionError(f"Installed integration tests forbid {event}")

    sys.addaudithook(deny_external_effects)

    def inject():
        from fake_server import FakeServer

        from sqlit_provider_querypie import auth, connection

        FakeServer(log).install(setattr)
        assert connection.QueryPieClient.__module__ == "fake_server"
        assert auth._CredentialStore.__module__ == "fake_server"
        assert auth._login.__module__ == "fake_server"
        log.with_suffix(".injected").write_text("installed")

    class Loader(importlib.abc.Loader):
        def __init__(self, original):
            self.original = original

        def create_module(self, spec):
            return self.original.create_module(spec)

        def exec_module(self, module):
            self.original.exec_module(module)
            inject()

    class Finder(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path, target=None):
            if fullname == "sqlit_provider_querypie.login":
                raise AssertionError("Installed integration tests forbid real WebView login")
            if fullname != "sqlit_provider_querypie.connection":
                return None
            spec = importlib.machinery.PathFinder.find_spec(fullname, path)
            if spec is None or spec.loader is None:
                raise ImportError(fullname)
            spec.loader = Loader(spec.loader)
            return spec

    sys.meta_path.insert(0, Finder())
    if target in sys.modules:
        inject()
