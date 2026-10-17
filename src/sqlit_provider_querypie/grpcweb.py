"""QueryPie's gRPC-Web text transport (independent of the gRPC runtime)."""

from __future__ import annotations

import base64
import binascii
import struct


class ProtocolError(RuntimeError):
    """The server returned an incomplete or unsupported wire response."""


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
