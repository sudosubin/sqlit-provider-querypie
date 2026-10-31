import pytest
from sqlit.domains.connections.domain.passwords import needs_db_password
from sqlit.domains.connections.providers.catalog import get_provider
from sqlit.domains.query.app.query_service import QueryKind


def test_results_and_catalogs(provider, config_factory, fake_server):
    adapter = provider.connection_factory
    config = config_factory(adapter.engine)
    connection = adapter.connect(config)
    assert not needs_db_password(config)
    assert not provider.capabilities.supports_indexes
    assert not hasattr(connection, "cursor")
    sql = "-- comment\nSELECT '한글; $HOME `literal`'"
    assert adapter.execute_query(connection, sql, 3) == (
        ["sql", "database", "nullable"],
        [(sql, "example_db", None)],
        False,
    )
    assert adapter.execute_query(connection, "SELECT 1", 1)[2] is False
    assert adapter.execute_query(connection, "SELECT MANY", 3) == (
        ["number"],
        [(0,), (1,), (2,)],
        True,
    )
    assert adapter.execute_non_query(connection, "UPDATE items SET value = 'ok'") == 3
    assert (
        provider.dialect.classify_query("INSERT INTO items VALUES (1) RETURNING id")
        == QueryKind.RETURNS_ROWS
    )
    assert adapter.get_databases(connection) == ["example_db", "other_db"]
    expected = (
        [("public", "items"), ("audit", "items")]
        if adapter.engine == "postgresql"
        else [("", "items")]
    )
    assert adapter.get_tables(connection) == expected
    schema = "audit" if adapter.engine == "postgresql" else ""
    columns = adapter.get_columns(connection, 'item"`name', "other_db", schema)
    assert [(column.name, column.data_type, column.is_primary_key) for column in columns] == [
        ("id", "bigint", False),
        ("value", "text", False),
    ]
    assert adapter.get_views(connection) == []
    structure = [call for call in fake_server.calls if call["event"] == "structure"][-1]
    assert structure["database"] == "other_db"
    assert structure["table"] == ('audit.item"`name' if schema else 'item"`name')
    connection.close()
    with pytest.raises(RuntimeError, match="closed"):
        adapter.execute_query(connection, "SELECT 1")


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


def test_postgresql_schema_filter_and_default_cap(config_factory, fake_server):
    adapter = get_provider("querypie_postgresql").connection_factory
    connection = adapter.connect(config_factory(querypie_schema="audit"))
    assert adapter.get_tables(connection) == [("audit", "items")]
    assert not any(call["event"] == "schemas" for call in fake_server.calls)
    assert adapter.execute_query(connection, "SELECT 1")[2] is False
    assert fake_server.queries()[-1]["limit"] == 1000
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
