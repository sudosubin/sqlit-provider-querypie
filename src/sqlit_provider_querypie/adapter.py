"""Adapt the in-process QueryPie client to sqlit's provider contracts."""

from __future__ import annotations

import math

from sqlit.domains.connections.providers.catalog import get_provider
from sqlit.domains.query.app.query_service import KeywordQueryAnalyzer

from .auth import normalize_origin
from .connection import QueryPieConnection


class QueryPieAdapter:
    name = "QueryPie"
    supports_multiple_databases = True
    supports_cross_database_queries = False
    supports_process_worker = False

    def __init__(self, engine):
        self.engine = engine
        self.default_schema = "public" if engine == "postgresql" else ""
        self.dialect = type(get_provider(engine).dialect)()
        self.dialect.classify_query = KeywordQueryAnalyzer().classify

    def validate_config(self, config):
        endpoint = config.tcp_endpoint
        if endpoint is None:
            raise ValueError("QueryPie requires a host endpoint.")
        normalize_origin(endpoint.host)
        if (
            endpoint.port
            or endpoint.username
            or endpoint.password is not None
            or endpoint.password_command
        ):
            raise ValueError(
                "QueryPie uses WebView authentication; include HTTPS ports in the host."
            )
        if config.tunnel and config.tunnel.enabled:
            raise ValueError("QueryPie uses HTTPS; SSH tunnels are unavailable.")
        timeout_option = config.get_option("querypie_timeout")
        timeout = float(120 if timeout_option is None or timeout_option == "" else timeout_option)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Request timeout must be a finite positive number.")
        name = config.get_option("querypie_connection")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("QueryPie Connection is required.")

    def normalize_config(self, config):
        self.validate_config(config)
        return config

    def apply_database_override(self, config, database):
        return config.with_endpoint(database=database)

    def connect(self, config):
        self.validate_config(config)
        return QueryPieConnection(config, self.engine)

    def _query(self, connection, query, max_rows=None, *, database=None):
        limit = 1000 if max_rows is None else max_rows
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 2**31 - 1:
            raise ValueError("QueryPie row limit must be between 1 and 2147483647.")
        return connection.query(query, limit, database=database)

    def execute_query(self, connection, query, max_rows=None):
        result = self._query(connection, query, max_rows)
        return [column.name for column in result.columns], result.rows, result.truncated

    def execute_non_query(self, connection, query):
        return self._query(connection, query).affected_rows

    def get_databases(self, connection):
        return connection.get_databases()

    def get_tables(self, connection, database=None):
        schemas = connection.get_schemas(database) if self.engine == "postgresql" else [""]
        return [
            (schema, table)
            for schema in schemas
            for table in connection.get_tables(database, schema)
        ]

    def get_views(self, connection, database=None):
        return []
