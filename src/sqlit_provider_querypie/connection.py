"""Own one QueryPie window/database session for one sqlit connection."""

from __future__ import annotations

import math
from contextlib import contextmanager
from threading import RLock
from uuid import uuid4

from .auth import AuthManager, normalize_origin
from .client import QueryError, QueryPieClient
from .grpcweb import GrpcError


def request_timeout(config) -> float:
    value = config.get_option("querypie_timeout")
    timeout = float(120 if value is None or value == "" else value)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Request timeout must be a finite positive number.")
    return timeout


class QueryPieConnection:
    def __init__(self, config, engine):
        self.config = config
        self.engine = engine
        self.origin = normalize_origin(config.tcp_endpoint.host)
        self.timeout = request_timeout(config)
        self._lock = RLock()
        self._closed = False
        self.auth = AuthManager(self.origin, self.timeout)
        self._cookies = self.auth.ensure_authenticated()
        self.client = self._new_client()
        self.session = None
        self.database = config.tcp_endpoint.database or ""
        try:
            self._read(self._open)
        except BaseException:
            self.close()
            raise

    def _new_client(self):
        self.window_id = uuid4().hex
        return QueryPieClient(self.origin, self._cookies, self.window_id, self.timeout)

    def _open(self):
        name = self.config.get_option("querypie_connection")
        opened = self.client.open_session(name, self.engine)
        database = self.database or opened.db
        if database and database != opened.db:
            self.client.change_database(opened.instance_uuid, database)
        self.session = opened
        self.database = database
        self.auth.save_updated_cookies(self._cookies, self.client.cookies)
        self._cookies = self.client.cookies

    def _recover(self, error):
        if error.is_auth_expired:
            self._cookies = self.auth.ensure_authenticated(rejected_cookies=self.client.cookies)
        elif error.is_session_not_found and self.session is not None:
            self._cookies = self.client.cookies
        else:
            raise error
        if self.session is None:
            self.client.set_cookies(self._cookies)
            return
        # Login can select another user; a new window must receive a fresh DB session.
        self.client.close()
        self.session = None
        try:
            self.client = self._new_client()
            self._open()
        except BaseException:
            # Never leave an old session bound to a new window after partial recovery.
            self.close()
            raise

    def _read(self, operation):
        """Only operations that cannot execute SQL may be replayed here."""
        try:
            return operation()
        except GrpcError as error:
            self._recover(error)
            return operation()

    @contextmanager
    def _in_database(self, database):
        with self._lock:
            if self._closed:
                raise RuntimeError("QueryPie connection is closed")
            if database and database != self.database:
                raise ValueError(
                    "QueryPie cannot inspect another database on this connection; "
                    "switch the sqlit connection first."
                )
            yield

    def query(self, sql, limit, database=None):
        with self._in_database(database):

            def execute():
                return self.client.query(
                    self.session.session,
                    self.database,
                    sql,
                    limit,
                    self.session.db_type,
                )

            try:
                return execute()
            except QueryError as error:
                # A failed fetch can follow a committed write; never replay execute.
                if (
                    error.phase != "parse"
                    or not isinstance(error.cause, GrpcError)
                    or not (error.cause.is_auth_expired or error.cause.is_session_not_found)
                ):
                    raise
                self._recover(error.cause)
                return execute()

    def get_databases(self):
        with self._in_database(None):
            return self._read(
                lambda: self.client.get_databases(self.session.session, self.database)
            )

    def get_schemas(self, database=None):
        with self._in_database(database):
            return self._read(lambda: self.client.get_schemas(self.session.session, self.database))

    def get_tables(self, database=None, schema=""):
        with self._in_database(database):
            return self._read(
                lambda: self.client.get_tables(self.session.session, self.database, schema)
            )

    def get_table_structure(self, table, database=None):
        with self._in_database(database):
            return self._read(
                lambda: self.client.get_table_structure(self.session.session, self.database, table)
            )

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed = True
                self.client.close()
