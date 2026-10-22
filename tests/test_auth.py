from __future__ import annotations

import pytest

from sqlit_provider_querypie import auth

ORIGIN = "https://example.invalid:8443"
REFRESH = "/engine-grpc/api.user.AccountService/RefreshToken"


@pytest.mark.parametrize(
    "value",
    [
        "https://u:p@example.invalid",
        "http://example.invalid",
        "example.invalid:0",
        "example.invalid:",
        "example.invalid/path",
        "example.invalid?x=1",
        "bad host",
    ],
)
def test_origin_rejects_unsafe_inputs(value):
    with pytest.raises(ValueError):
        auth.normalize_origin(value)


def test_origin_canonicalizes_port_and_case():
    assert auth.normalize_origin("HTTPS://EXAMPLE.INVALID:443/") == "https://example.invalid"
    assert auth.normalize_origin("[::1]:8443") == "https://[::1]:8443"
