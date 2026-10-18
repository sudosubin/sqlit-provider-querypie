import base64
import struct

import httpx
import pytest

from sqlit_provider_querypie.client import QueryPieClient
from sqlit_provider_querypie.grpcweb import GrpcError, decode_frames
from sqlit_provider_querypie.proto import querypie_pb2 as pb


def rpc_response(*messages, code="0", message="", headers=None):
    frames = []
    for message_object in messages:
        payload = message_object.SerializeToString()
        frames.append(struct.pack(">BI", 0, len(payload)) + payload)
    trailer = f"grpc-status: {code}\r\ngrpc-message: {message}\r\n".encode()
    frames.append(struct.pack(">BI", 128, len(trailer)) + trailer)
    return httpx.Response(200, headers=headers, content=base64.b64encode(b"".join(frames)))


def make_client(responses):
    requests = []
    responses = iter(responses)

    def handler(request):
        requests.append(request)
        result = next(responses)
        if isinstance(result, Exception):
            raise result
        return result

    client = QueryPieClient(
        "https://qp.invalid", httpx.Cookies(), "window", transport=httpx.MockTransport(handler)
    )
    return client, requests


def request_message(request, message_type):
    return message_type.FromString(decode_frames(request.content)[0][1])


def test_open_session_preserves_opaque_credentials_and_database_window():
    client, requests = make_client(
        [
            rpc_response(
                pb.ClusterGroupsResponse(
                    roots=[
                        pb.ClusterGroupNode(
                            entries=[
                                pb.EntryWrap(
                                    item=pb.Item(name="main", uuid="cluster", id=8, db_type=3)
                                )
                            ]
                        )
                    ]
                )
            ),
            rpc_response(
                pb.InstancesResponse(
                    instances=[
                        pb.InstanceWrap(
                            instance=pb.Instance(
                                uuid="instance", id=9, host="database.internal", port=5432
                            )
                        )
                    ]
                )
            ),
            rpc_response(
                pb.GetConnectionForDisplayResponse(
                    role=b"opaque-role",
                    conn=pb.ConnSection(db_account=b"opaque-account", db_name="default"),
                )
            ),
            rpc_response(pb.OpenResponse(session="session", db="default")),
            rpc_response(pb.DatabaseChangeResponse()),
        ]
    )
    opened = client.open_session("main", "postgresql")
    assert (opened.session, opened.db, opened.instance_uuid, opened.db_type) == (
        "session",
        "default",
        "instance",
        3,
    )
    client.change_database(opened.instance_uuid, "other")
    request = request_message(requests[3], pb.OpenRequest)
    assert request.connection.role == b"opaque-role"
    assert request.connection.db_account == b"opaque-account"
    assert request.connection.host == "database.internal"
    assert request.connection.port == 5432
    change = request_message(requests[4], pb.DatabaseChangeRequest)
    assert (change.session, change.connection_uuid, change.database_name) == (
        "",
        "instance",
        "other",
    )
    assert {request.headers["x-querypie-window-id"] for request in requests} == {"window"}
    client.close()


def test_refresh_rotates_tokens_with_correct_cookie_paths():
    client, requests = make_client(
        [
            rpc_response(
                headers=[
                    ("set-cookie", "qp_access_token=new; Path=/; Secure; HttpOnly"),
                    (
                        "set-cookie",
                        "qp_refresh_token=rotated; Path=/engine-grpc/api.user.AccountService/RefreshToken; Secure; HttpOnly",
                    ),
                ]
            )
        ]
    )
    cookies = httpx.Cookies()
    cookies.set(
        "qp_refresh_token",
        "old",
        domain="qp.invalid",
        path="/engine-grpc/api.user.AccountService/RefreshToken",
    )
    client.set_cookies(cookies)
    result = client.refresh_access_token()
    assert "qp_refresh_token=old" in requests[0].headers["cookie"]
    assert {(cookie.name, cookie.value) for cookie in result.jar} == {
        ("qp_access_token", "new"),
        ("qp_refresh_token", "rotated"),
    }
    client.close()


def test_refresh_without_token_does_not_send_request():
    client, requests = make_client([])
    with pytest.raises(GrpcError, match="no refresh token"):
        client.refresh_access_token()
    assert requests == []
    client.close()


def test_catalog_requests_preserve_database_schema_and_table_names():
    client, requests = make_client(
        [
            rpc_response(pb.NameListResponse(names=["db", "other"])),
            rpc_response(pb.NameListResponse(names=["public", "audit"])),
            rpc_response(pb.NameListResponse(names=["items"])),
            rpc_response(pb.ScriptResponse(script="CREATE TABLE items(id int)")),
            rpc_response(
                pb.StructureResponse(
                    data_table=pb.DictionaryDataTable(
                        columns=["ColumnName", "DataType"],
                        rows=[pb.DictionaryDataTableRow(values=["id", "int"])],
                    )
                )
            ),
        ]
    )
    assert client.get_databases("session", "db") == ["db", "other"]
    assert client.get_schemas("session", "db") == ["public", "audit"]
    assert client.get_tables("session", "db", "audit") == ["items"]
    assert client.get_table_script("session", "db", "audit.items").startswith("CREATE TABLE")
    structure = client.get_table_structure("session", "db", "audit.items")
    assert structure.headers == ["ColumnName", "DataType"]
    assert structure.rows == [["id", "int"]]
    table_request = request_message(requests[2], pb.GetTablesRequest)
    assert (table_request.session, table_request.db, table_request.schema) == (
        "session",
        "db",
        "audit",
    )
    assert request_message(requests[4], pb.GetTableScriptRequest).table == "audit.items"
    client.close()
