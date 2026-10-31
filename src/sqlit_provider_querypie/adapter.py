"""Adapt the in-process QueryPie client to sqlit's provider contracts."""

from __future__ import annotations

import math

import sqlparse
from sqlit.domains.connections.providers.adapters.base import ColumnInfo
from sqlit.domains.connections.providers.catalog import get_provider
from sqlit.domains.query.app.multi_statement import split_statements
from sqlit.domains.query.app.query_service import KeywordQueryAnalyzer
from sqlit.domains.query.editing.comments import is_comment_only_statement

from .auth import normalize_origin
from .connection import QueryPieConnection
from .grpcweb import ProtocolError


def _validate_sql(sql: str) -> None:
    statements = [part for part in split_statements(sql) if not is_comment_only_statement(part)]
    if len(statements) != 1:
        raise ValueError("QueryPie supports one statement per call.")
    first = sqlparse.parse(statements[0])[0].token_first(skip_cm=True)
    if first is not None and first.value.upper().split()[0] in {
        "BEGIN",
        "START",
        "COMMIT",
        "END",
        "ROLLBACK",
        "ABORT",
        "SAVEPOINT",
        "RELEASE",
        "PREPARE",
        "SET",
        "USE",
    }:
        # The known web protocol does not establish transaction/session-control semantics.
        raise ValueError(
            "QueryPie transaction and session-control statements are unsupported; "
            "use connection settings."
        )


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
        if self.engine == "mysql" and config.get_option("querypie_schema"):
            raise ValueError("MySQL uses the Database field instead of a separate schema.")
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
        _validate_sql(query)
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
        selected = connection.config.get_option("querypie_schema")
        schemas = (
            [selected]
            if selected
            else (connection.get_schemas(database) if self.engine == "postgresql" else [""])
        )
        return [
            (schema, table)
            for schema in schemas
            for table in connection.get_tables(database, schema)
        ]

    def get_views(self, connection, database=None):
        return []

    def get_columns(self, connection, table, database=None, schema=None):
        # The structure RPC accepts a table name but has no separate schema field.
        target = f"{schema}.{table}" if schema else table
        result = connection.get_table_structure(target, database)
        headers = [header.casefold().replace("_", "") for header in result.headers]
        try:
            name_index = headers.index("columnname")
            type_index = headers.index("datatype")
        except ValueError:
            raise ProtocolError("QueryPie table structure has no column name/type fields") from None
        if any(len(row) <= max(name_index, type_index) for row in result.rows):
            raise ProtocolError("QueryPie table structure row does not match its fields")
        return [ColumnInfo(name=row[name_index], data_type=row[type_index]) for row in result.rows]
