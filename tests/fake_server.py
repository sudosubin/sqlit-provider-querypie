"""Deterministic client boundary for host integration tests; never opens a socket."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx


class FakeServer:
    def __init__(self, log: Path | None = None):
        self.log = log
        self.calls = []
        self.credentials = {}
        self.mode = ""
        self.default_database = "connection_default"
        self.clients = []
        self._lock = threading.Lock()
        self._next_session = 0

    def record(self, event, **data):
        entry = {"event": event, **data}
        with self._lock:
            self.calls.append(entry)
            if self.log:
                with self.log.open("a") as output:
                    output.write(json.dumps(entry) + "\n")

    def queries(self):
        return [call for call in self.calls if call["event"] == "query"]

    def cookies(self, token="valid"):
        cookies = httpx.Cookies()
        cookies.set("qp_access_token", token, domain="example.invalid", path="/")
        cookies.set(
            "qp_refresh_token",
            "refresh",
            domain="example.invalid",
            path="/engine-grpc/api.user.AccountService/RefreshToken",
        )
        return cookies

    def install(self, patch):
        """Patch only in the test process (or a temporary sitecustomize module)."""
        from sqlit_provider_querypie import auth, connection
        from sqlit_provider_querypie.client import OpenedSession
        from sqlit_provider_querypie.grpcweb import GrpcError
        from sqlit_provider_querypie.results import ColumnInfo, QueryResult

        state = self

        class CredentialStore:
            def __init__(self, origin):
                self.origin = origin

            def load(self):
                if state.log:
                    cache = state.log.with_suffix(".credentials.json")
                    if cache.exists():
                        records = json.loads(cache.read_text()).get(self.origin, [])
                        return auth._cookies_from_records(records, self.origin)
                return state.credentials.get(self.origin, httpx.Cookies())

            def save(self, cookies):
                state.credentials[self.origin] = cookies
                if state.log:
                    cache = state.log.with_suffix(".credentials.json")
                    data = json.loads(cache.read_text()) if cache.exists() else {}
                    data[self.origin] = auth._cookie_records(cookies)
                    cache.write_text(json.dumps(data))

        def login(origin):
            state.record("login", origin=origin)
            if state.mode == "cancelled":
                raise auth.LoginCancelled("Login cancelled")
            if state.mode == "login_denied":
                raise auth.AuthError("Login denied")
            return state.cookies()

        class Client:
            def __init__(self, origin, cookies, window_id, timeout=120, **kwargs):
                self.origin = origin
                self.cookies = cookies
                self.window_id = window_id
                self.closed = False
                self.sessions = []
                state.clients.append(self)

            def set_cookies(self, cookies):
                self.cookies = cookies

            def connections(self):
                state.record("connections", origin=self.origin)
                if self.cookies.get("qp_access_token") not in {"valid", "rotated-access-token"}:
                    raise GrpcError("16", "Session expired")
                if state.mode == "rotate_on_open":
                    self.cookies = state.cookies("rotated-access-token")
                return [
                    SimpleNamespace(
                        name="Example [main] 'quoted'",
                        cluster_uuid=f"cluster-{engine}",
                        cluster_id=index,
                        db_type=db_type,
                        engine=engine,
                        deactivated=state.mode == "denied",
                    )
                    for index, (engine, db_type) in enumerate(
                        [("mysql", 1), ("postgresql", 3)], start=1
                    )
                ]

            def refresh_access_token(self):
                state.record("refresh")
                if state.mode == "refresh":
                    self.cookies = state.cookies()
                    return self.cookies
                raise GrpcError("16", "Refresh token expired")

            def open_session(self, name, engine):
                self.connections()
                if state.mode == "denied":
                    raise RuntimeError("privilege has deactivated")
                with state._lock:
                    state._next_session += 1
                    session = f"session-{state._next_session}"
                self.sessions.append(session)
                state.record(
                    "open", session=session, name=name, engine=engine, window_id=self.window_id
                )
                return OpenedSession(
                    session,
                    state.default_database,
                    f"instance-{session}",
                    3 if engine == "postgresql" else 1,
                )

            def change_database(self, instance_uuid, db):
                state.record("database", instance=instance_uuid, database=db)

            def get_databases(self, session, db):
                state.record("databases", session=session, database=db)
                return ["example_db", "other_db"]

            def get_schemas(self, session, db):
                state.record("schemas", session=session, database=db)
                return ["public", "audit"]

            def get_tables(self, session, db, schema=""):
                state.record("tables", session=session, database=db, schema=schema)
                return ["items"]

            def get_table_structure(self, session, db, table):
                from sqlit_provider_querypie.client import TableStructure

                state.record("structure", session=session, database=db, table=table)
                return TableStructure(
                    ["ColumnName", "DataType"], [["id", "bigint"], ["value", "text"]]
                )

            def query(self, session, db, sql, limit, dialect):
                state.record(
                    "query", session=session, database=db, sql=sql, limit=limit, dialect=dialect
                )
                if state.mode in {"parse_stale", "parse_stale_once"}:
                    from sqlit_provider_querypie.client import QueryError

                    if state.mode == "parse_stale_once":
                        state.mode = ""
                    raise QueryError("parse", GrpcError("10", "SessionNotFound"))
                if state.mode == "stale":
                    from sqlit_provider_querypie.client import QueryError

                    raise QueryError("execute", GrpcError("10", "SessionNotFound"))
                if state.mode == "fetch_expired":
                    from sqlit_provider_querypie.client import QueryError

                    raise QueryError("fetch", GrpcError("16", "Access token expired"))
                if state.mode == "timeout":
                    from sqlit_provider_querypie.client import QueryError

                    raise QueryError("execute", httpx.ReadTimeout("execution timed out"))
                if "WHERE 1 = 0" in sql or sql == "SELECT EMPTY":
                    return QueryResult([ColumnInfo("id", "bigint"), ColumnInfo("value", "text")])
                if sql == "SELECT DUPLICATE":
                    return QueryResult(
                        [ColumnInfo("value", "bigint"), ColumnInfo("value", "text")], [(7, None)]
                    )
                if sql == "SELECT MANY":
                    rows = [(number,) for number in range(5)]
                    return QueryResult(
                        [ColumnInfo("number", "bigint")], rows[:limit], truncated=len(rows) > limit
                    )
                if sql.lstrip().upper().startswith(("SELECT", "WITH", "--", "/*")) or (
                    "RETURNING" in sql.upper()
                ):
                    return QueryResult(
                        [
                            ColumnInfo("sql", "text"),
                            ColumnInfo("database", "text"),
                            ColumnInfo("nullable", "text"),
                        ],
                        [(sql, db, None)],
                    )
                return QueryResult(affected_rows=3)

            def close(self):
                if not self.closed:
                    state.record("close", sessions=self.sessions)
                    self.closed = True

        patch(auth, "_CredentialStore", CredentialStore)
        patch(auth, "_login", login)
        patch(auth, "QueryPieClient", Client)
        patch(connection, "QueryPieClient", Client)
        return self
