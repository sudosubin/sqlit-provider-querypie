from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlit.domains.connections.app.session import ConnectionSession
from sqlit.domains.connections.domain.config import TunnelConfig
from sqlit.domains.connections.domain.passwords import needs_db_password
from sqlit.domains.connections.providers.catalog import get_provider
from sqlit.domains.query.app.query_service import QueryKind


@pytest.fixture
def adapter():
    return get_provider("querypie_postgresql").connection_factory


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
    other = adapter.connect(provider.apply_database_override(config, "other_db"))
    columns = adapter.get_columns(other, 'item"`name', None, schema)
    assert [(column.name, column.data_type, column.is_primary_key) for column in columns] == [
        ("id", "bigint", False),
        ("value", "text", False),
    ]
    assert adapter.get_views(connection) == []
    structure = [call for call in fake_server.calls if call["event"] == "structure"][-1]
    assert structure["database"] == "other_db"
    assert structure["table"] == ('audit.item"`name' if schema else 'item"`name')
    other.close()
    connection.close()
    with pytest.raises(RuntimeError, match="closed"):
        adapter.execute_query(connection, "SELECT 1")


def test_first_connect_logs_in_and_warm_connect_reuses_auth(config_factory, fake_server):
    provider = get_provider("querypie_postgresql")
    adapter = provider.connection_factory
    config = config_factory()
    provider.config_validator.validate(config)
    assert fake_server.calls == []
    first = adapter.connect(config)
    second = adapter.connect(config)
    assert len([call for call in fake_server.calls if call["event"] == "login"]) == 1
    assert len([call for call in fake_server.calls if call["event"] == "connections"]) == 2
    first.close()
    second.close()


def test_rejected_stored_token_refreshes_before_session_open(config_factory, fake_server, adapter):
    fake_server.credentials["https://example.invalid:8443"] = fake_server.cookies("expired")
    fake_server.mode = "refresh"
    connection = adapter.connect(config_factory())
    assert len([call for call in fake_server.calls if call["event"] == "refresh"]) == 1
    assert len([call for call in fake_server.calls if call["event"] == "login"]) == 0
    assert len([call for call in fake_server.calls if call["event"] == "open"]) == 1
    assert len([call for call in fake_server.calls if call["event"] == "connections"]) == 3
    assert adapter.execute_query(connection, "SELECT 1")[1] == [("SELECT 1", "example_db", None)]
    assert len(fake_server.queries()) == 1
    connection.close()


def test_session_open_persists_rotated_cookie(config_factory, fake_server, adapter):
    fake_server.mode = "rotate_on_open"
    first = adapter.connect(config_factory())
    assert fake_server.credentials[first.origin].get("qp_access_token") == "rotated-access-token"
    second = adapter.connect(config_factory())
    assert len([call for call in fake_server.calls if call["event"] == "login"]) == 1
    assert len([call for call in fake_server.calls if call["event"] == "connections"]) == 2
    first.close()
    second.close()


def test_stale_active_session_is_reopened_once(config_factory, fake_server, adapter):
    connection = adapter.connect(config_factory())
    old_session = connection.session.session
    fake_server.mode = "parse_stale_once"
    assert adapter.execute_query(connection, "SELECT 1")[1] == [("SELECT 1", "example_db", None)]
    assert connection.session.session != old_session
    connection.close()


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


def test_concurrent_connections_share_login_but_not_windows(config_factory, fake_server):
    adapter = get_provider("querypie_postgresql").connection_factory
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(adapter.connect, config_factory()) for _ in range(2)]
        connections = [future.result(timeout=5) for future in futures]
    assert len([call for call in fake_server.calls if call["event"] == "login"]) == 1
    opened = [call for call in fake_server.calls if call["event"] == "open"]
    assert len({call["session"] for call in opened}) == 2
    assert len({call["window_id"] for call in opened}) == 2
    for connection in connections:
        connection.close()


def test_database_override_and_connections_do_not_share_session(config_factory, fake_server):
    provider = get_provider("querypie_postgresql")
    adapter = provider.connection_factory
    config = config_factory()
    override = provider.apply_database_override(config, "other_db")
    assert config.tcp_endpoint.database == "example_db"
    first, second = adapter.connect(config), adapter.connect(override)
    adapter.execute_query(first, "SELECT 1")
    adapter.execute_query(second, "SELECT 2")
    assert [call["database"] for call in fake_server.queries()] == ["example_db", "other_db"]
    assert len({call["session"] for call in fake_server.queries()}) == 2
    with pytest.raises(ValueError, match="switch the sqlit connection"):
        adapter.get_columns(first, "items", "other_db", "audit")
    adapter.get_columns(second, "items", None, "audit")
    adapter.execute_query(first, "SELECT 3")
    assert fake_server.queries()[-1]["database"] == "example_db"
    first.close()
    closed = len([call for call in fake_server.calls if call["event"] == "close"])
    first.close()
    assert len([call for call in fake_server.calls if call["event"] == "close"]) == closed
    assert adapter.execute_query(second, "SELECT 4")[1] == [("SELECT 4", "other_db", None)]
    second.close()


def test_sqlit_switch_database_reopens_querypie_connection(config_factory, fake_server):
    with ConnectionSession.create(config_factory()) as session:
        first = session.connection
        session.switch_database("other_db")
        assert first.client.closed
        assert session.connection is not first
        assert session.config.tcp_endpoint.database == "other_db"
        assert session.provider.connection_factory.execute_query(session.connection, "SELECT 1")[
            1
        ] == [("SELECT 1", "other_db", None)]
        session.provider.connection_factory.get_columns(session.connection, "items", None, "audit")
        assert [call["database"] for call in fake_server.queries()] == ["other_db"]
        assert [call["database"] for call in fake_server.calls if call["event"] == "structure"] == [
            "other_db"
        ]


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


@pytest.mark.parametrize(
    "mode,message",
    [
        ("cancelled", "cancelled"),
        ("login_denied", "denied"),
        ("denied", "deactivated"),
    ],
)
def test_login_cancellation_and_denied_access_stop_connection(
    mode,
    message,
    config_factory,
    fake_server,
):
    fake_server.mode = mode
    adapter = get_provider("querypie_postgresql").connection_factory
    with pytest.raises(RuntimeError, match=message):
        adapter.connect(config_factory())
    assert fake_server.queries() == []
    assert len([call for call in fake_server.calls if call["event"] == "login"]) <= 1


@pytest.mark.parametrize("mode", ["stale", "timeout", "fetch_expired"])
def test_execution_errors_never_replay_sql(mode, config_factory, fake_server):
    adapter = get_provider("querypie_postgresql").connection_factory
    connection = adapter.connect(config_factory())
    fake_server.mode = mode
    with pytest.raises(RuntimeError):
        adapter.execute_non_query(connection, "UPDATE items SET value = 'once'")
    assert len(fake_server.queries()) == 1
    connection.close()


def test_parse_session_recovery_is_bounded(config_factory, fake_server):
    adapter = get_provider("querypie_postgresql").connection_factory
    connection = adapter.connect(config_factory())
    fake_server.mode = "parse_stale"
    with pytest.raises(RuntimeError, match="SessionNotFound"):
        adapter.execute_query(connection, "SELECT 1")
    queries = fake_server.queries()
    assert len(queries) == 2
    assert queries[0]["session"] != queries[1]["session"]
    connection.close()


def test_recovery_preserves_resolved_database_when_server_default_changes(
    config_factory,
    fake_server,
):
    adapter = get_provider("querypie_postgresql").connection_factory
    fake_server.default_database = "original_default"
    connection = adapter.connect(config_factory().with_endpoint(database=""))
    fake_server.default_database = "changed_default"
    fake_server.mode = "parse_stale_once"
    assert adapter.execute_query(connection, "SELECT 1")[1] == [
        ("SELECT 1", "original_default", None)
    ]
    assert [call["database"] for call in fake_server.queries()] == [
        "original_default",
        "original_default",
    ]
    assert any(
        call["event"] == "database" and call["database"] == "original_default"
        for call in fake_server.calls
    )
    connection.close()


def test_stale_session_recovery_preserves_rotated_http_cookies(config_factory, fake_server):
    adapter = get_provider("querypie_postgresql").connection_factory
    connection = adapter.connect(config_factory())
    original_client = fake_server.clients[-1]
    # HTTPX updates its own jar when an intervening RPC returns Set-Cookie.
    original_client.set_cookies(fake_server.cookies("rotated-access-token"))
    fake_server.mode = "parse_stale_once"
    assert adapter.execute_query(connection, "SELECT 1")[1] == [("SELECT 1", "example_db", None)]
    reopened_client = fake_server.clients[-1]
    assert reopened_client is not original_client
    assert original_client.closed
    assert reopened_client.cookies.get("qp_access_token") == "rotated-access-token"
    assert len([call for call in fake_server.calls if call["event"] == "login"]) == 1
    connection.close()


@pytest.mark.parametrize("failing_operation", ["open_session", "change_database"])
def test_failed_recovery_closes_connection_and_refuses_later_queries(
    failing_operation,
    config_factory,
    fake_server,
    monkeypatch,
):
    adapter = get_provider("querypie_postgresql").connection_factory
    connection = adapter.connect(config_factory())
    fake_server.mode = "parse_stale_once"

    def denied(*args):
        raise RuntimeError("database access was revoked")

    monkeypatch.setattr(type(fake_server.clients[-1]), failing_operation, denied)
    with pytest.raises(RuntimeError, match="database access was revoked"):
        adapter.execute_query(connection, "SELECT 1")
    assert all(client.closed for client in fake_server.clients)
    assert len(fake_server.queries()) == 1
    with pytest.raises(RuntimeError, match="closed"):
        adapter.execute_query(connection, "SELECT 2")
    assert len(fake_server.queries()) == 1
    connection.close()


def test_configuration_validation(config_factory, fake_server):
    adapter = get_provider("querypie_postgresql").connection_factory
    config = config_factory()
    for field, value in [
        ("host", "https://user:secret@example.invalid"),
        ("port", "443"),
        ("password", "secret"),
        ("password_command", "echo secret"),
    ]:
        with pytest.raises(ValueError):
            adapter.validate_config(config.with_endpoint(**{field: value}))
    for timeout in (0, "0", "-1", "nan", "inf"):
        with pytest.raises(ValueError):
            adapter.validate_config(config_factory(querypie_timeout=timeout))
    config.tunnel = TunnelConfig(enabled=True, host="bastion")
    with pytest.raises(ValueError, match="SSH"):
        adapter.validate_config(config)
    assert fake_server.calls == []


@pytest.mark.parametrize("limit", [0, -1, True, 2**31])
def test_invalid_row_limit_is_rejected(limit, config_factory, fake_server):
    adapter = get_provider("querypie_postgresql").connection_factory
    connection = adapter.connect(config_factory())
    with pytest.raises(ValueError, match="row limit"):
        adapter.execute_query(connection, "SELECT 1", limit)
    assert fake_server.queries() == []
    connection.close()
