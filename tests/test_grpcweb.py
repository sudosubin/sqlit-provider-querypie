import base64
import struct
from urllib.parse import quote

import httpx
import pytest

from sqlit_provider_querypie import grpcweb
from sqlit_provider_querypie.grpcweb import (
    GrpcError,
    GrpcWebTransport,
    ProtocolError,
    decode_frames,
    encode_frame,
)
from sqlit_provider_querypie.proto import querypie_pb2 as pb


def wire_frame(payload, flag=0):
    return base64.b64encode(struct.pack(">BI", flag, len(payload)) + payload)


def test_independently_padded_chunks_and_binary_frame_boundaries():
    body = wire_frame(b"one") + wire_frame(b"two") + wire_frame(b"grpc-status: 0\r\n", 128)
    assert decode_frames(body) == [(0, b"one"), (0, b"two"), (128, b"grpc-status: 0\r\n")]
    raw = struct.pack(">BI", 0, 6) + b"abcdef"
    assert decode_frames(base64.b64encode(raw[:2]) + base64.b64encode(raw[2:])) == [(0, b"abcdef")]


@pytest.mark.parametrize(
    "body,message",
    [
        (b"!bad!", "Base64"),
        (base64.b64encode(b"\x00"), "frame header"),
        (base64.b64encode(struct.pack(">BI", 0, 3) + b"x"), "frame payload"),
        (wire_frame(b"x", 1), "frame flag"),
        (wire_frame(b"x", 129), "frame flag"),
    ],
)
def test_rejects_malformed_or_compressed_frames(body, message):
    with pytest.raises(ProtocolError, match=message):
        decode_frames(body)


def test_transport_sends_request_and_preserves_cookie_scope_and_rotation():
    cookies = httpx.Cookies()
    cookies.set("qp_access_token", "access", domain="qp.invalid", path="/")
    cookies.set(
        "qp_refresh_token",
        "refresh",
        domain="qp.invalid",
        path="/engine-grpc/api.user.AccountService/RefreshToken",
    )
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            200,
            headers={"set-cookie": "qp_access_token=rotated; Secure; HttpOnly; Path=/"},
            content=wire_frame(b"grpc-status: 0\r\n", 128),
        )

    transport = GrpcWebTransport(
        "https://qp.invalid", cookies, "window", transport=httpx.MockTransport(handler)
    )
    transport.call("common.connection.ConnectionService/getUserClusterGroups", pb.ParseRequest())
    transport.call("api.user.AccountService/RefreshToken", pb.RefreshTokenRequest())
    assert requests[0].headers["x-querypie-window-id"] == "window"
    assert requests[0].headers["content-type"] == "application/grpc-web-text"
    assert requests[0].content == encode_frame(b"")
    assert "qp_refresh_token" not in requests[0].headers["cookie"]
    assert "qp_refresh_token=refresh" in requests[1].headers["cookie"]
    assert "qp_access_token=rotated" in requests[1].headers["cookie"]
    transport.close()
    transport.close()


@pytest.mark.parametrize("location", ["header", "trailer"])
def test_structured_grpc_errors_preserve_status_detail_and_domain(location):
    detail = pb.CommonError(
        code=10308,
        message=pb.StringValue(value="privilege has deactivated"),
        source=pb.StringValue(value="ENGINE"),
    )
    encoded = quote(base64.b64encode(detail.SerializeToString()).decode(), safe="")
    headers = {"grpc-status": "7", "grpc-message": encoded} if location == "header" else {}
    content = (
        wire_frame(f"grpc-status: 7\r\ngrpc-message: {encoded}\r\n".encode(), 128)
        if location == "trailer"
        else b""
    )
    transport = GrpcWebTransport(
        "https://qp.invalid",
        httpx.Cookies(),
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, headers=headers, content=content)
        ),
    )
    with pytest.raises(GrpcError) as captured:
        transport.call("test", pb.RefreshTokenRequest())
    assert captured.value.code == "7"
    assert captured.value.app_code == 10308
    assert captured.value.domain == "ENGINE"
    assert captured.value.message == "privilege has deactivated"
    assert not captured.value.is_auth_expired
    transport.close()


@pytest.mark.parametrize(
    "content,headers,message",
    [
        (wire_frame(b""), {}, "completion status"),
        (wire_frame(b"bad trailer", 128), {}, "Malformed"),
        (wire_frame(b"grpc-status: 0", 128) + wire_frame(b"late"), {}, "final trailer"),
    ],
)
def test_transport_rejects_incomplete_responses(content, headers, message):
    transport = GrpcWebTransport(
        "https://qp.invalid",
        httpx.Cookies(),
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, headers=headers, content=content)
        ),
    )
    with pytest.raises(ProtocolError, match=message):
        transport.call("test", pb.RefreshTokenRequest())
    transport.close()


def test_auth_and_session_error_classification():
    assert GrpcError("16", "Unauthenticated").is_auth_expired
    assert GrpcError("2", "NO_USER").is_auth_expired
    assert GrpcError("10", "SessionNotFound").is_session_not_found
    assert not GrpcError("7", "Permission denied").is_auth_expired


def test_keepalive_stream_cannot_extend_request_indefinitely(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(grpcweb.time, "monotonic", lambda: now[0])
    streamed = []
    closed = []

    class KeepAlive(httpx.SyncByteStream):
        def __iter__(self):
            for index in range(5):
                now[0] += 6
                streamed.append(index)
                yield wire_frame(b"")

        def close(self):
            closed.append(True)

    transport = GrpcWebTransport(
        "https://qp.invalid",
        httpx.Cookies(),
        timeout=10,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                stream=KeepAlive(),
                headers={"set-cookie": "qp_access_token=rotated; Secure; Path=/"},
            )
        ),
    )
    with pytest.raises(httpx.ReadTimeout, match="deadline") as captured:
        transport.call("engine.sql.SQLService/execute", pb.ExecuteRequest())
    assert captured.value.request.url.path.endswith("/execute")
    assert streamed == [0, 1]
    assert closed == [True]
    assert transport.cookies.get("qp_access_token") == "rotated"
    transport.close()


@pytest.mark.parametrize(
    "origin",
    [
        "http://qp.invalid",
        "https://user:secret@qp.invalid",
        "https://qp.invalid/path",
        "https://qp.invalid?x=1",
    ],
)
def test_invalid_origins_are_rejected(origin):
    with pytest.raises(ValueError, match="origin"):
        GrpcWebTransport(origin, httpx.Cookies())
