import pytest
from sqlit.domains.connections.providers.catalog import get_provider


def test_first_connect_logs_in_and_warm_connect_reuses_auth(config_factory, fake_server):
    adapter = get_provider("querypie_postgresql").connection_factory
    config = config_factory()
    adapter.normalize_config(config)
    adapter.validate_config(config)
    assert fake_server.calls == []
    first = adapter.connect(config)
    second = adapter.connect(config)
    assert len([call for call in fake_server.calls if call["event"] == "login"]) == 1
    first.close()
    second.close()


def test_empty_and_duplicate_columns_preserve_values(config_factory, fake_server):
    adapter = get_provider("querypie_postgresql").connection_factory
    connection = adapter.connect(config_factory())
    assert adapter.execute_query(connection, "SELECT EMPTY", 10) == (["id", "value"], [], False)
    assert adapter.execute_query(connection, "SELECT DUPLICATE", 10) == (
        ["value", "value"],
        [(7, None)],
        False,
    )
    connection.close()


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; SELECT 2",
        "-- comments only",
        "BEGIN/* comment */;",
        "/* leading */BEGIN;",
        "START TRANSACTION",
        "COMMIT",
        "ROLLBACK TO SAVEPOINT point",
        "ABORT",
        "PREPARE TRANSACTION 'transaction-id'",
        "SAVEPOINT point",
        "SET search_path = audit",
        "USE other_db",
    ],
)
def test_unsupported_sql_is_rejected_before_submission(sql, config_factory, fake_server):
    adapter = get_provider("querypie_postgresql").connection_factory
    connection = adapter.connect(config_factory())
    with pytest.raises(ValueError):
        adapter.execute_non_query(connection, sql)
    assert fake_server.queries() == []
    connection.close()
