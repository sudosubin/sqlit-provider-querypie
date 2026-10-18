"""Direct QueryPie connection, catalog, and SQL APIs."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from http.cookies import SimpleCookie
from typing import TypeVar

import httpx
from google.protobuf.message import DecodeError, Message

from .grpcweb import GrpcError, GrpcWebTransport, ProtocolError
from .proto import querypie_pb2 as pb

_ZERO_UUID = "00000000-0000-0000-0000-000000000000"
_Message = TypeVar("_Message", bound=Message)


@dataclass(frozen=True)
class Connection:
    name: str
    cluster_uuid: str
    cluster_id: int
    db_type: int
    deactivated: bool = False

    @property
    def engine(self) -> str:
        return {1: "mysql", 3: "postgresql", 13: "mongodb"}.get(self.db_type, "unknown")


@dataclass(frozen=True)
class OpenedSession:
    session: str
    db: str
    instance_uuid: str
    db_type: int


@dataclass(frozen=True)
class TableStructure:
    headers: list[str]
    rows: list[list[str]]


class QueryPieClient:
    def __init__(
        self,
        origin: str,
        cookies: httpx.Cookies,
        window_id: str = "",
        timeout: float = 120,
        *,
        transport: httpx.BaseTransport | None = None,
    ):
        self._transport = GrpcWebTransport(origin, cookies, window_id, timeout, transport=transport)

    @property
    def cookies(self) -> httpx.Cookies:
        return self._transport.cookies

    def set_cookies(self, cookies: httpx.Cookies) -> None:
        self._transport.set_cookies(cookies)

    def close(self) -> None:
        self._transport.close()

    def _unary(self, method: str, request: Message, response_type: type[_Message]) -> _Message:
        frames = self._transport.call(method, request)
        if len(frames) > 1:
            raise ProtocolError(f"QueryPie unary method {method} returned multiple messages")
        try:
            return response_type.FromString(frames[0] if frames else b"")
        except DecodeError as error:
            raise ProtocolError(f"Malformed QueryPie response for {method}") from error

    def refresh_access_token(self) -> httpx.Cookies:
        if not any(c.name == "qp_refresh_token" and c.value for c in self.cookies.jar):
            raise GrpcError("16", "QueryPie authentication expired: no refresh token")
        self._transport.call("api.user.AccountService/RefreshToken", pb.RefreshTokenRequest())
        for header in self._transport.last_set_cookies:
            cookie = SimpleCookie()
            cookie.load(header)
            if "qp_access_token" in cookie and cookie["qp_access_token"].value:
                return self.cookies
        raise GrpcError("16", "QueryPie authentication expired: refresh returned no access token")

    def connections(self) -> list[Connection]:
        response = self._unary(
            "common.connection.ConnectionService/getUserClusterGroups",
            pb.GetUserClusterGroupsRequest(root=_ZERO_UUID),
            pb.ClusterGroupsResponse,
        )
        return [
            Connection(item.name, item.uuid, item.id, item.db_type, item.deactivated)
            for root in response.roots
            for entry in root.entries
            if entry.HasField("item")
            for item in [entry.item]
            if item.name and item.uuid
        ]

    def open_session(self, name: str, engine: str) -> OpenedSession:
        connections = self.connections()
        exact = [connection for connection in connections if connection.name == name]
        matches = exact or [c for c in connections if name.lower() in c.name.lower()]
        if engine:
            matches = [connection for connection in matches if connection.engine == engine.lower()]
        if not matches:
            raise ValueError(f"QueryPie connection {name!r} was not found")
        if len(matches) != 1:
            choices = ", ".join(f"{c.name} ({c.engine})" for c in matches)
            raise ValueError(f"QueryPie connection {name!r} is ambiguous: {choices}")
        connection = matches[0]
        if connection.deactivated:
            raise GrpcError("7", "QueryPie connection access has expired", app_code=10308)
        instances = self._unary(
            "common.connection.ConnectionService/getUserInstances",
            pb.GetUserInstancesRequest(root=_ZERO_UUID, cluster_uuid=connection.cluster_uuid),
            pb.InstancesResponse,
        )
        if not instances.instances or not instances.instances[0].HasField("instance"):
            raise ProtocolError(f"QueryPie connection {connection.name!r} has no instances")
        instance = instances.instances[0].instance
        display = self._unary(
            "common.connection.ConnectionService/getConnectionForDisplay",
            pb.GetConnectionForDisplayRequest(mode=3, instance_uuid=instance.uuid),
            pb.GetConnectionForDisplayResponse,
        )
        opened = self._unary(
            "engine.session.SessionService/open",
            pb.OpenRequest(
                flag1=2,
                instance_uuid=instance.uuid,
                db_name=display.conn.db_name,
                connection=pb.OpenConnection(
                    flag1=connection.db_type,
                    instance_uuid=instance.uuid,
                    host=display.conn.host or instance.host,
                    port=display.conn.port or instance.port,
                    flag7=1,
                    db_name=display.conn.db_name,
                    cluster_name=connection.name,
                    instance_id=instance.id,
                    instance_uuid2=instance.uuid,
                    cluster_id=connection.cluster_id,
                    cluster_uuid=connection.cluster_uuid,
                    role=display.role,
                    flag43=1,
                    db_account=display.conn.db_account,
                ),
                client_uuid=str(uuid.uuid4()),
                instance_uuid2=instance.uuid,
                flag23=3,
            ),
            pb.OpenResponse,
        )
        if not opened.session:
            raise ProtocolError("QueryPie open returned no session")
        return OpenedSession(opened.session, opened.db, instance.uuid, connection.db_type)

    def change_database(self, instance_uuid: str, db: str) -> None:
        # QueryPie binds this selection to the request's window ID, not the session field.
        self._unary(
            "engine.transaction.TransactionService/changeDatabase",
            pb.DatabaseChangeRequest(connection_uuid=instance_uuid, database_name=db),
            pb.DatabaseChangeResponse,
        )

    def get_databases(self, session: str, db: str) -> list[str]:
        response = self._unary(
            "engine.dictionary.database.DatabaseDictionaryService/getDatabases",
            pb.GetDatabasesRequest(session=session, db=db),
            pb.NameListResponse,
        )
        return list(response.names)

    def get_schemas(self, session: str, db: str) -> list[str]:
        response = self._unary(
            "engine.dictionary.database.DatabaseDictionaryService/getSchemas",
            pb.GetSchemasRequest(session=session, db=db),
            pb.NameListResponse,
        )
        return list(response.names)

    def get_tables(self, session: str, db: str, schema: str = "") -> list[str]:
        response = self._unary(
            "engine.dictionary.table.TableDictionaryService/getTables",
            pb.GetTablesRequest(session=session, db=db, schema=schema, flag=1),
            pb.NameListResponse,
        )
        return list(response.names)

    def get_table_script(self, session: str, db: str, table: str) -> str:
        return self._unary(
            "engine.dictionary.table.TableDictionaryService/getTableScript",
            pb.GetTableScriptRequest(session=session, db=db, table=table, flag=1),
            pb.ScriptResponse,
        ).script

    def get_table_structure(self, session: str, db: str, table: str) -> TableStructure:
        response = self._unary(
            "engine.dictionary.table.TableDictionaryService/getTableStructure",
            pb.GetTableScriptRequest(session=session, db=db, table=table, flag=1),
            pb.StructureResponse,
        )
        if not response.HasField("data_table"):
            raise ProtocolError("QueryPie table structure returned no table")
        return TableStructure(
            list(response.data_table.columns),
            [list(row.values) for row in response.data_table.rows],
        )
