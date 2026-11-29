from __future__ import annotations

import os
import sys
import sysconfig
import tempfile
from pathlib import Path

import pytest

from fake_server import FakeServer

# Isolate upstream module-level config paths before importing sqlit.
_config_dir = tempfile.TemporaryDirectory(prefix="sqlit-provider-querypie-tests-")
os.environ["SQLIT_CONFIG_DIR"] = _config_dir.name

from sqlit_provider_querypie.bootstrap import install

install()

from sqlit.domains.connections.domain.config import ConnectionConfig, TcpEndpoint
from sqlit.domains.connections.providers.catalog import get_provider
from sqlit.domains.connections.store.memory import InMemoryConnectionStore
from sqlit.domains.query.store.memory import InMemoryHistoryStore
from sqlit.domains.shell.store.settings import SettingsStore
from sqlit.shared.app.runtime import RuntimeConfig
from sqlit.shared.app.services import build_app_services


@pytest.fixture
def fake_server(tmp_path, monkeypatch):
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


@pytest.fixture
def services(tmp_path):
    def build(connections):
        settings = SettingsStore(file_path=tmp_path / "settings.json")
        settings.save_all(
            {
                "theme": "textual-ansi",
                "process_worker": False,
                "process_worker_warm_on_idle": False,
                "allow_plaintext_credentials": True,
            }
        )
        return build_app_services(
            RuntimeConfig(project_dir=tmp_path, settings_path=tmp_path / "settings.json"),
            settings_store=settings,
            connection_store=InMemoryConnectionStore(connections),
            history_store=InMemoryHistoryStore(),
            docker_detector=lambda: (None, []),
        )

    return build


@pytest.fixture(scope="session")
def installed_cli():
    """The environment under test: the package must be installed in it (editable or wheel)."""
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    return {
        "python": Path(sys.executable),
        "sqlit": Path(sysconfig.get_path("scripts")) / "sqlit",
        "env": env,
    }
