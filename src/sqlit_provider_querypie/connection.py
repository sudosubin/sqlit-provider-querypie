"""Own one QueryPie window/database session for one sqlit connection."""

from __future__ import annotations

import hashlib
import json
import math
from threading import RLock
from uuid import uuid4

from .auth import AuthManager, _cookie_records, normalize_origin
from .client import QueryError, QueryPieClient
from .grpcweb import GrpcError
from .session_cache import SessionLease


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
        self._lease = None
        self.auth = AuthManager(self.origin, self.timeout)
        self._cookies = self.auth.ensure_authenticated()
        self.client = self._new_client()
        self.session = None
        self.database = config.tcp_endpoint.database or ""
        try:
            self._lease = SessionLease.acquire(
                self.origin,
                config.get_option("querypie_connection"),
                self.engine,
                self.database,
            )
            self._read(self._open)
        except BaseException:
            self.close()
            raise

    def _new_client(self, window_id=None):
        self.window_id = window_id or uuid4().hex
        return QueryPieClient(self.origin, self._cookies, self.window_id, self.timeout)

    def _auth_digest(self):
        records = _cookie_records(self._cookies)
        return hashlib.sha256(json.dumps(records, sort_keys=True).encode()).hexdigest()

    def _open(self):
        name = self.config.get_option("querypie_connection")
        if self._lease is not None:
            cached = self._lease.load(self._auth_digest(), name)
            if cached is not None:
                opened, window_id = cached
                self.client.close()
                self.client = self._new_client(window_id)
                self.session = opened
                self.database = self.database or opened.db
                return
        opened = self.client.open_session(name, self.engine)
        database = self.database or opened.db
        if database and database != opened.db:
            self.client.change_database(opened.instance_uuid, database)
        self.session = opened
        self.database = database
        if self._lease is not None and opened.connection_name == name:
            try:
                self._lease.save(opened, self._auth_digest(), self.window_id)
            except OSError:
                pass  # Session reuse is optional when sqlit's config dir is read-only.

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
        if self._lease is not None:
            try:
                self._lease.invalidate()
            except OSError:
                pass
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

    def _in_database(self, database, operation):
        with self._lock:
            if self._closed:
                raise RuntimeError("QueryPie connection is closed")
            if database and database != self.database:
                # A different database must not mutate this window's active session.
                other = QueryPieConnection(
                    self.config.with_endpoint(database=database), self.engine
                )
                try:
                    return operation(other)
                finally:
                    other.close()
            return operation(self)

    def query(self, sql, limit, database=None):
        def run(connection):
            def execute():
                return connection.client.query(
                    connection.session.session,
                    connection.database,
                    sql,
                    limit,
                    connection.session.db_type,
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
                connection._recover(error.cause)
                return execute()

        return self._in_database(database, run)

    def get_databases(self):
        return self._in_database(
            None,
            lambda connection: connection._read(
                lambda: connection.client.get_databases(
                    connection.session.session, connection.database
                )
            ),
        )

    def get_schemas(self, database=None):
        return self._in_database(
            database,
            lambda connection: connection._read(
                lambda: connection.client.get_schemas(
                    connection.session.session, connection.database
                )
            ),
        )

    def get_tables(self, database=None, schema=""):
        return self._in_database(
            database,
            lambda connection: connection._read(
                lambda: connection.client.get_tables(
                    connection.session.session, connection.database, schema
                )
            ),
        )

    def get_table_structure(self, table, database=None):
        return self._in_database(
            database,
            lambda connection: connection._read(
                lambda: connection.client.get_table_structure(
                    connection.session.session, connection.database, table
                )
            ),
        )

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed = True
                try:
                    self.client.close()
                finally:
                    if self._lease is not None:
                        self._lease.release()
