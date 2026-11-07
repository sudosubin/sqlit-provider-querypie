import base64
import struct

import httpx
import msgpack
import pytest

from sqlit_provider_querypie.client import ColumnInfo, QueryError, QueryPieClient
from sqlit_provider_querypie.grpcweb import GrpcError, ProtocolError, decode_frames
from sqlit_provider_querypie.proto import querypie_pb2 as pb


def rpc_response(*messages, code="0", message="", headers=None):
    frames = []
    for message_object in messages:
        payload = message_object.SerializeToString()
        frames.append(struct.pack(">BI", 0, len(payload)) + payload)
    trailer = f"grpc-status: {code}\r\ngrpc-message: {message}\r\n".encode()
    frames.append(struct.pack(">BI", 128, len(trailer)) + trailer)
    return httpx.Response(200, headers=headers, content=base64.b64encode(b"".join(frames)))


def parsed_response(statements=1):
    return rpc_response(
        pb.ParseResponse(
            parsed_sql=[
                pb.RpcParsedSql(sql_id=f"handle{index}", sql=[pb.SqlSentence(sql="SELECT 1")])
                for index in range(statements)
            ]
        )
    )


def execute_response(columns=(), affected=None, wrapped=False):
    payload = pb.ExecutionPayload(
        sql_id="handle0", executed=pb.CommandExecutedState(columns=columns)
    )
    if affected is not None:
        payload.complete.CopyFrom(pb.CommandCompleteState(affected_rows=affected))
    group = pb.ExecutionPayloadGroup(payloads=[payload])
    return rpc_response(pb.KeepAliveExecutionPayloadGroup(data=group) if wrapped else group)


def table_response(columns, rows):
    block = msgpack.packb(
        [{"v": [{"n": value is None, "v": value} for value in row]} for row in rows],
        use_bin_type=True,
    )
    return rpc_response(
        pb.GetDataTableResponse(
            table=pb.DataTable(handle="handle0", columns=columns, rows=[block], row_count=len(rows))
        )
    )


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


@pytest.mark.parametrize("row_count,truncated", [(2, False), (3, False), (4, True)])
def test_query_preserves_values_and_fetches_one_extra_row(row_count, truncated):
    columns = [
        pb.Column(name="duplicate", type="System.Int64"),
        pb.Column(name="duplicate", type="System.Object"),
    ]
    all_rows = [(2**60, None), (7, b"binary"), (8, False), (9, "한글")]
    client, requests = make_client(
        [
            parsed_response(),
            execute_response(columns),
            table_response(columns, all_rows[:row_count]),
        ]
    )
    result = client.query("session", "db", "SELECT 1", 3, 3)
    assert result.columns == [
        ColumnInfo("duplicate", "System.Int64"),
        ColumnInfo("duplicate", "System.Object"),
    ]
    assert result.rows == all_rows[: min(row_count, 3)]
    assert result.truncated is truncated
    assert result.affected_rows == -1
    assert request_message(requests[0], pb.ParseRequest).dialect == 3
    execute = request_message(requests[1], pb.ExecuteRequest)
    assert execute.row_limit == 4 and execute.use_limit
    assert execute.parsed_sql.sql_id == "handle0"
    assert request_message(requests[2], pb.GetDataTableRequest).row_count == 4
    client.close()


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("affected", [None, 0, 7])
def test_empty_result_retains_execute_columns_and_affected_rows(wrapped, affected):
    columns = [pb.Column(name="id", type="System.Int64")]
    client, _ = make_client(
        [
            parsed_response(),
            execute_response(columns, affected, wrapped),
            rpc_response(code="5", message="SqlResultsetNotFound"),
        ]
    )
    result = client.query("session", "db", "SELECT 1 WHERE false", 10, 3)
    assert result.columns == [ColumnInfo("id", "System.Int64")]
    assert result.rows == []
    assert result.affected_rows == (-1 if affected is None else affected)
    client.close()


@pytest.mark.parametrize("count", [0, 2])
def test_rejects_multiple_or_missing_parsed_statements_before_execute(count):
    client, requests = make_client([parsed_response(count)])
    with pytest.raises(QueryError, match="exactly one") as captured:
        client.query("session", "db", "SELECT 1; SELECT 2", 10, 3)
    assert captured.value.phase == "parse"
    assert len(requests) == 1
    client.close()


@pytest.mark.parametrize("phase", ["parse", "execute", "fetch"])
def test_auth_failure_reports_phase_without_replaying_sql(phase):
    responses = [parsed_response(), execute_response()]
    position = ["parse", "execute", "fetch"].index(phase)
    client, requests = make_client(
        responses[:position] + [rpc_response(code="16", message="expired")]
    )
    with pytest.raises(QueryError) as captured:
        client.query("session", "db", "UPDATE items SET value = 1", 10, 3)
    assert captured.value.phase == phase
    assert isinstance(captured.value.cause, GrpcError)
    assert captured.value.cause.is_auth_expired
    assert len(requests) == position + 1
    assert ("check its outcome" in str(captured.value)) is (phase != "parse")
    client.close()


def test_execute_timeout_never_retries():
    client, requests = make_client([parsed_response(), httpx.ReadTimeout("timed out")])
    with pytest.raises(QueryError, match="may have executed") as captured:
        client.query("session", "db", "UPDATE items SET value = 1", 10, 3)
    assert captured.value.phase == "execute"
    assert len(requests) == 2
    client.close()


def test_result_shape_error_is_not_silently_ignored():
    client, _ = make_client(
        [parsed_response(), execute_response(), table_response([pb.Column(name="id")], [(1, 2)])]
    )
    with pytest.raises(QueryError) as captured:
        client.query("session", "db", "SELECT 1", 10, 3)
    assert captured.value.phase == "fetch"
    assert isinstance(captured.value.cause, ProtocolError)
    client.close()


@pytest.mark.parametrize("lookup", ["main", "uuid:cluster"])
def test_open_session_preserves_opaque_credentials_and_database_window(lookup):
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
    opened = client.open_session(lookup, "postgresql")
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


@pytest.mark.parametrize("lookup", ["mai", "cluster", "uuid:other-cluster"])
def test_open_session_rejects_partial_names_and_unknown_uuids(lookup):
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
            )
        ]
    )
    with pytest.raises(ValueError, match="was not found"):
        client.open_session(lookup, "postgresql")
    assert len(requests) == 1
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


def test_parse_unknown_fields_are_forwarded_to_execute():
    unknown = b"\xa0\x06\x07"  # Field 100, currently absent from the captured schema.
    statement = pb.RpcParsedSql.FromString(
        pb.RpcParsedSql(sql_id="handle0").SerializeToString() + unknown
    )
    client, requests = make_client(
        [
            rpc_response(pb.ParseResponse(parsed_sql=[statement])),
            execute_response(affected=1),
            rpc_response(code="5", message="SqlResultsetNotFound"),
        ]
    )
    assert client.query("session", "db", "UPDATE items SET id=1", 1, 3).affected_rows == 1
    assert (
        request_message(requests[1], pb.ExecuteRequest)
        .parsed_sql.SerializeToString()
        .endswith(unknown)
    )
    client.close()


@pytest.mark.parametrize("limit", [0, -1, True, 2**31])
def test_invalid_row_limit_is_rejected_before_rpc(limit):
    client, requests = make_client([])
    with pytest.raises(ValueError, match="row limit"):
        client.query("session", "db", "SELECT 1", limit, 3)
    assert requests == []
    client.close()
