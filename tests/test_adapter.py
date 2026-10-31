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
