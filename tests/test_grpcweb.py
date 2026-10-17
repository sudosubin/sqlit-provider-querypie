import base64
import struct

import pytest

from sqlit_provider_querypie.grpcweb import (
    ProtocolError,
    decode_frames,
)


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
