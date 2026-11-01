from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from importlib.metadata import distribution
from pathlib import Path

import pytest

from fake_server import FakeServer

_config_dir = tempfile.TemporaryDirectory(prefix="sqlit-querypie-tests-")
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
    from sqlit_provider_querypie import auth, session_cache

    monkeypatch.setattr(auth, "CONFIG_DIR", tmp_path / "sqlit")
    monkeypatch.setattr(session_cache, "CONFIG_DIR", tmp_path / "sqlit")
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
def installed_cli(tmp_path_factory):
    root = tmp_path_factory.mktemp("wheel-install")
    project = Path(__file__).resolve().parents[1]
    subprocess.run(
        [
            sys.executable,
            "-m",
            "build",
            "--wheel",
            "--no-isolation",
            str(project),
            "--outdir",
            str(root / "dist"),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(root / "env")], check=True)
    bin_dir = root / "env" / "bin"
    python = bin_dir / "python"
    site = (
        root
        / "env"
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    site.mkdir(parents=True, exist_ok=True)
    paths = [str(distribution("sqlit-tui").locate_file(""))]
    paths += [path for path in sys.path if path.endswith("site-packages") and path not in paths]
    (site / "00_test_dependencies.pth").write_text("\n".join(paths) + "\n")
    wheel = next((root / "dist").glob("*.whl"))
    subprocess.run(
        [sys.executable, "-m", "pip", "--python", str(python), "install", "--no-deps", str(wheel)],
        check=True,
        capture_output=True,
    )
    entry = next(e for e in distribution("sqlit-tui").entry_points if e.name == "sqlit")
    module, function = entry.value.split(":")
    script = bin_dir / "sqlit"
    script.write_text(
        f"#!{python}\nfrom {module} import {function}\nraise SystemExit({function}())\n"
    )
    script.chmod(0o755)
    return {
        "python": python,
        "sqlit": Path(os.environ.get("SQLIT_TEST_BIN_DIR", bin_dir)) / "sqlit",
    }
