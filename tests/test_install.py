import json
import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "name,active",
    [
        ("sqlit.exe", True),
        ("sqlit-tui.exe", True),
        ("unrelated.py", False),
    ],
)
def test_console_alias_autoload_during_interpreter_startup(name, active, installed_cli, tmp_path):
    script = tmp_path / name
    script.write_text(
        "import sys\n"
        "from sqlit.domains.connections.providers.catalog import get_supported_db_types\n"
        f"assert ('querypie_mysql' in get_supported_db_types()) is {active!r}\n"
        "assert 'sqlit_provider_querypie.login' not in sys.modules\n"
    )
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    subprocess.run([str(installed_cli["python"]), str(script)], check=True, env=env)


def test_bootstrap_is_scoped_guarded_and_keeps_source_unchanged(installed_cli):
    script = """
import hashlib
from pathlib import Path
import sqlit
from sqlit.domains.connections.domain import config
from sqlit.domains.connections.providers.catalog import get_supported_db_types
from sqlit_provider_querypie.bootstrap import install
root = Path(sqlit.__file__).parent
def hashes():
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*.py')}
assert not any(kind.startswith('querypie_') for kind in get_supported_db_types())
before, original = hashes(), config.DatabaseType
version = sqlit.__version__
sqlit.__version__ = '9.9.9'
try:
    install()
except RuntimeError as error:
    assert '1.6.4' in str(error)
else:
    raise AssertionError('unsupported host accepted')
assert config.DatabaseType is original
sqlit.__version__ = version
install()
state = config.DatabaseType, config.DATABASE_TYPE_DISPLAY_ORDER
install()
assert state == (config.DatabaseType, config.DATABASE_TYPE_DISPLAY_ORDER)
assert {'querypie_mysql', 'querypie_postgresql'} <= set(get_supported_db_types())
assert before == hashes()
"""
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    subprocess.run(
        [str(installed_cli["python"]), "-c", script],
        check=True,
        env=env,
        cwd=installed_cli["python"].parent,
    )


def test_stock_console_script_autoload_and_execution(
    provider, config_factory, installed_cli, tmp_path
):
    config = config_factory(provider.connection_factory.engine)
    injected = tmp_path / "test_injection"
    injected.mkdir()
    for name in ("fake_server.py", "installed_injection.py"):
        injected.joinpath(name).write_text(Path(__file__).with_name(name).read_text())
    log = tmp_path / "calls.jsonl"
    marker = log.with_suffix(".injected")
    injected.joinpath("sitecustomize.py").write_text(
        f"from installed_injection import install\ninstall({str(log)!r})\n"
    )
    env = dict(
        os.environ,
        SQLIT_CONFIG_DIR=str(tmp_path / "config"),
        PYTHONPATH=str(injected),
    )

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def run(*args, check=True):
        marker.unlink(missing_ok=True)
        result = subprocess.run(
            [str(installed_cli["sqlit"]), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        details = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        assert marker.exists(), f"Test doubles were not installed. {details}"
        if check:
            assert result.returncode == 0, details
        return result

    run(
        "connections",
        "add",
        config.db_type,
        "--name",
        "example",
        "--server",
        "example.invalid",
        "--querypie-connection",
        config.get_option("querypie_connection"),
        "--database",
        "example_db",
        "--querypie-timeout",
        "2",
    )
    assert "QueryPie" in run("connections", "list").stdout
    assert calls() == []
    for sql in ("SELECT '한글; literal'", "INSERT INTO items VALUES (1) RETURNING id"):
        result = json.loads(
            run(
                "query", "-c", "example", "-q", sql, "--database", "other_db", "--format", "json"
            ).stdout
        )
        assert result == [{"sql": sql, "database": "other_db", "nullable": None}]
    opened = [call for call in calls() if call["event"] == "open"]
    assert len(opened) == 2
    assert opened[0]["window_id"] != opened[1]["window_id"]
    assert not (tmp_path / "config" / "querypie" / "sessions").exists()
    assert "3" in run("query", "-c", "example", "-q", "UPDATE items SET value = 'ok'").stdout
    before = len([call for call in calls() if call["event"] == "query"])
    error = run("query", "-c", "example", "-q", "SELECT 1; SELECT 2", check=False)
    assert error.returncode != 0 and "one statement" in error.stdout + error.stderr
    assert len([call for call in calls() if call["event"] == "query"]) == before
    assert len([call for call in calls() if call["event"] == "login"]) == 1


@pytest.mark.parametrize("order", ["redis_first", "querypie_first"])
def test_redis_plugin_coexistence(order, installed_cli):
    redis_src = Path(__file__).resolve().parents[2] / "sqlit-provider-redis" / "src"
    if not redis_src.is_dir():
        pytest.skip("Redis plugin sibling is not present")
    script = f"""
import sys
sys.path.insert(0, {str(redis_src)!r})
from sqlit_provider_querypie.bootstrap import install as querypie
from sqlit_provider_redis.bootstrap import install as redis
first, second = (redis, querypie) if {order!r} == 'redis_first' else (querypie, redis)
first()
second()
from sqlit.domains.connections.domain.config import DatabaseType
from sqlit.domains.connections.ui.screens.connection import DatabaseType as ui_type
from sqlit.domains.connections.ui.connection_form import DatabaseType as form_type
for enum in (DatabaseType, ui_type, form_type):
    for kind in ('querypie_mysql', 'querypie_postgresql', 'redis', 'valkey'):
        assert enum(kind).value == kind
from sqlit.domains.shell.app.main import SSMSTUI
assert SSMSTUI.__module__ == 'sqlit_provider_redis.tui'
"""
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    subprocess.run([str(installed_cli["python"]), "-c", script], check=True, env=env)
