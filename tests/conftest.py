from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from fake_server import FakeServer

_config_dir = tempfile.TemporaryDirectory(prefix="sqlit-querypie-tests-")
os.environ["SQLIT_CONFIG_DIR"] = _config_dir.name

from sqlit_provider_querypie.bootstrap import install

install()

from sqlit.domains.connections.domain.config import ConnectionConfig, TcpEndpoint
from sqlit.domains.connections.providers.catalog import get_provider

_real_cli = Path(shutil.which("querypie") or "/nonexistent/querypie").resolve()


@pytest.fixture(autouse=True)
def forbid_real_cli(monkeypatch):
    original = subprocess.Popen

    def guarded(args, *positional, **kwargs):
        executable = str(args[0])
        resolved = Path(shutil.which(executable) or executable).resolve()
        assert resolved != _real_cli, "Tests must never execute the real QueryPie CLI"
        return original(args, *positional, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", guarded)


@pytest.fixture
def fake_server(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    from sqlit_provider_querypie import auth

    monkeypatch.setattr(auth, "CONFIG_DIR", tmp_path / "sqlit")
    return FakeServer().install(monkeypatch.setattr)


@pytest.fixture(params=["mysql", "postgresql"])
def provider(request):
    return get_provider(f"querypie_{request.param}")


@pytest.fixture
def config_factory():
    def make(engine="postgresql", **options):
        return ConnectionConfig(
            name="querypie",
            db_type=f"querypie_{engine}",
            endpoint=TcpEndpoint(host="example.invalid:8443", database="example_db"),
            options={
                "querypie_connection": "Example [main] 'quoted'",
                "querypie_timeout": "2",
                **options,
            },
        )

    return make
