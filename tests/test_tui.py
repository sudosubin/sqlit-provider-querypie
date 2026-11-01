import sqlite3

from sqlit.domains.connections.domain.config import ConnectionConfig, FileEndpoint
from sqlit.domains.connections.ui.screens.connection import ConnectionScreen
from sqlit.domains.shell.app.main import SSMSTUI
from sqlit.shared.ui.screens.confirm import ConfirmScreen
from textual.widgets import Select


async def test_querypie_connection_form_sql_execution_and_transaction_guard(
    config_factory, fake_server, services
):
    config = config_factory()
    app = SSMSTUI(services=services([config]), startup_connection=config)
    async with app.run_test(size=(110, 45)) as pilot:
        for _ in range(50):
            if app.current_connection is not None:
                break
            await pilot.pause(0.05)
        assert app.current_provider.metadata.db_type == config.db_type
        assert app.query_input.language == "sql"
        screen = ConnectionScreen(config=config, editing=True)
        app.push_screen(screen)
        await pilot.pause()
        assert screen.query_one("#dbtype-select", Select).value == config.db_type
        saved = screen._get_config()
        assert saved.get_option("querypie_connection") == config.get_option("querypie_connection")
        assert saved.tcp_endpoint.password is None
        assert "password" not in screen._form.field_widgets
        assert "querypie_cli" not in screen._form.field_widgets
        screen.dismiss(None)
        await pilot.pause()

        app.query_input.text = "SELECT 'sql; input'"
        app.action_execute_query()
        await app.workers.wait_for_complete()
        assert app._last_result_rows == [("SELECT 'sql; input'", "example_db", None)]
        app.query_input.text = "INSERT INTO items VALUES (1) RETURNING id"
        app.action_execute_query()
        await app.workers.wait_for_complete()
        assert app._last_result_rows[0][0].endswith("RETURNING id")
        before = len(fake_server.queries())
        app.action_execute_query_atomic()
        await app.workers.wait_for_complete()
        assert len(fake_server.queries()) == before
        assert len([call for call in fake_server.calls if call["event"] == "login"]) == 1
        app.services.runtime.query_alert_mode = 1
        app.query_input.text = "DELETE FROM items"
        app.action_execute_query()
        await pilot.pause()
        assert isinstance(app.screen, ConfirmScreen)
        app.screen.dismiss(False)
        await pilot.pause()


async def test_sqlite_execution_is_unmodified(tmp_path, services):
    database = tmp_path / "sqlite.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, value TEXT)")
    config = ConnectionConfig(name="sqlite", db_type="sqlite", endpoint=FileEndpoint(str(database)))
    app = SSMSTUI(services=services([config]), startup_connection=config)
    async with app.run_test(size=(100, 40)) as pilot:
        for _ in range(50):
            if app.current_connection is not None:
                break
            await pilot.pause(0.05)
        app.query_input.text = "INSERT INTO items(value) VALUES ('ok') RETURNING id, value"
        app.action_execute_query()
        await app.workers.wait_for_complete()
        assert app._last_result_rows == [(1, "ok")]
