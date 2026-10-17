"""QueryPie's gRPC-Web text transport (independent of the gRPC runtime)."""

from __future__ import annotations

import base64
import binascii
import math
import struct
import time
from urllib.parse import unquote, urlsplit

import httpx
from google.protobuf.message import DecodeError, Message

from .proto import querypie_pb2 as pb


class ProtocolError(RuntimeError):
    """The server returned an incomplete or unsupported wire response."""


class GrpcError(RuntimeError):
    def __init__(self, code: str, message: str, app_code: int = 0, domain: str = ""):
        super().__init__(message)
        self.code = str(code)
        self.app_code = app_code
        self.message = message
        self.domain = domain

    @property
    def is_auth_expired(self) -> bool:
        message = self.message.lower()
        return self.code == "16" or any(
            marker in message for marker in ("access token expired", "invalid token", "no_user")
        )

    @property
    def is_session_not_found(self) -> bool:
        return self.code == "10" and "sessionnotfound" in self.message.lower()


def encode_frame(payload: bytes) -> bytes:
    return base64.b64encode(b"\0" + struct.pack(">I", len(payload)) + payload)


def decode_frames(body: bytes) -> list[tuple[int, bytes]]:
    # A streaming gRPC-Web response may concatenate independently padded Base64 chunks.
    body = b"".join(body.split())
    chunks: list[bytes] = []
    start = 0
    while start < len(body):
        padding = body.find(b"=", start)
        end = len(body) if padding < 0 else padding + 1
        if end < len(body) and body[end : end + 1] == b"=":
            end += 1
        try:
            chunks.append(base64.b64decode(body[start:end], validate=True))
        except (ValueError, binascii.Error) as error:
            raise ProtocolError("Invalid Base64 in gRPC-Web response") from error
        start = end

    raw = b"".join(chunks)
    frames: list[tuple[int, bytes]] = []
    offset = 0
    while offset < len(raw):
        if len(raw) - offset < 5:
            raise ProtocolError("Truncated gRPC-Web frame header")
        flag, length = struct.unpack_from(">BI", raw, offset)
        offset += 5
        if flag not in (0, 0x80):
            raise ProtocolError(f"Unsupported gRPC-Web frame flag: {flag}")
        if length > len(raw) - offset:
            raise ProtocolError("Truncated gRPC-Web frame payload")
        frames.append((flag, raw[offset : offset + length]))
        offset += length
    return frames


def _grpc_error(code: str, encoded_message: str) -> GrpcError:
    message = unquote(encoded_message)
    try:
        raw = base64.b64decode(message, validate=True)
        detail = pb.CommonError.FromString(raw)
    except (ValueError, binascii.Error, DecodeError):
        return GrpcError(code, message or f"QueryPie RPC failed (gRPC status {code})")
    if not detail.HasField("message"):
        return GrpcError(code, message or f"QueryPie RPC failed (gRPC status {code})")
    return GrpcError(code, detail.message.value, detail.code, detail.source.value)


class GrpcWebTransport:
    def __init__(
        self,
        origin: str,
        cookies: httpx.Cookies,
        window_id: str = "",
        timeout: float = 120,
        *,
        transport: httpx.BaseTransport | None = None,
    ):
        parts = urlsplit(origin)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.path not in ("", "/")
            or parts.query
            or parts.fragment
        ):
            raise ValueError(
                "QueryPie origin must be an HTTPS origin without credentials or a path"
            )
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("QueryPie timeout must be positive and finite")
        self.origin = origin.rstrip("/")
        self.window_id = window_id
        self.timeout = timeout
        self._http = httpx.Client(cookies=cookies, timeout=timeout, transport=transport)
        self.last_set_cookies: tuple[str, ...] = ()

    @property
    def cookies(self) -> httpx.Cookies:
        return self._http.cookies

    def set_cookies(self, cookies: httpx.Cookies) -> None:
        self._http.cookies = httpx.Cookies(cookies)

    def close(self) -> None:
        self._http.close()

    def call(self, method: str, request: Message) -> list[bytes]:
        headers = {
            "Content-Type": "application/grpc-web-text",
            "Accept": "application/grpc-web-text",
            "X-Grpc-Web": "1",
            "X-User-Agent": "grpc-web-javascript/0.1",
        }
        if self.window_id and method != "api.user.AccountService/RefreshToken":
            headers["X-QueryPie-Window-Id"] = self.window_id
        deadline = time.monotonic() + self.timeout
        with self._http.stream(
            "POST",
            f"{self.origin}/engine-grpc/{method}",
            content=encode_frame(request.SerializeToString()),
            headers=headers,
        ) as response:
            self.last_set_cookies = tuple(response.headers.get_list("set-cookie"))
            status = response.headers.get("grpc-status")
            if status is not None and status != "0":
                raise _grpc_error(status, response.headers.get("grpc-message", ""))
            if response.status_code == 401:
                raise GrpcError("16", "QueryPie authentication expired")
            response.raise_for_status()
            body = bytearray()
            for chunk in response.iter_bytes():
                # HTTPX's idle timeout alone can be extended forever by execution keepalives.
                if time.monotonic() >= deadline:
                    raise httpx.ReadTimeout(
                        "QueryPie request deadline exceeded", request=response.request
                    )
                body.extend(chunk)
            if time.monotonic() >= deadline:
                raise httpx.ReadTimeout(
                    "QueryPie request deadline exceeded", request=response.request
                )

        payloads: list[bytes] = []
        had_trailer = False
        for flag, payload in decode_frames(bytes(body)):
            if had_trailer:
                raise ProtocolError("gRPC-Web data follows the final trailer")
            if flag == 0:
                payloads.append(payload)
                continue
            had_trailer = True
            try:
                trailer = dict(
                    (key.strip().lower(), value.strip())
                    for line in payload.decode("ascii").split("\r\n")
                    if line
                    for key, value in [line.split(":", 1)]
                )
            except (UnicodeDecodeError, ValueError) as error:
                raise ProtocolError("Malformed gRPC-Web trailer") from error
            status = trailer.get("grpc-status", status)
            if status is not None and status != "0":
                raise _grpc_error(status, trailer.get("grpc-message", ""))
        if status is None:
            raise ProtocolError("gRPC-Web response is missing its completion status")
        return payloads
