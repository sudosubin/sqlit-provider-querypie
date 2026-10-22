from __future__ import annotations

from http.cookiejar import Cookie

import httpx
import pytest

from sqlit_provider_querypie import auth

ORIGIN = "https://example.invalid:8443"
REFRESH = "/engine-grpc/api.user.AccountService/RefreshToken"


def cookies(access="valid", refresh="refresh"):
    result = httpx.Cookies()
    if access:
        result.set("qp_access_token", access, domain="example.invalid", path="/")
    if refresh:
        result.set("qp_refresh_token", refresh, domain="example.invalid", path=REFRESH)
    return result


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


def test_cookie_scope_and_httponly_roundtrip():
    jar = cookies()
    jar.jar.set_cookie(
        Cookie(
            version=0,
            name="host_only",
            value="secret",
            port=None,
            port_specified=False,
            domain="example.invalid",
            domain_specified=False,
            domain_initial_dot=False,
            path="/specific",
            path_specified=True,
            secure=True,
            expires=4102444800,
            discard=False,
            comment=None,
            comment_url=None,
            rest={"HttpOnly": True},
        )
    )
    jar.set("unrelated", "secret", domain="idp.invalid")
    restored = auth._cookies_from_records(auth._cookie_records(jar), ORIGIN)
    assert [c.path for c in restored.jar if c.name == "qp_refresh_token"] == [REFRESH]
    host_only = next(c for c in restored.jar if c.name == "host_only")
    assert not host_only.domain_specified
    assert host_only.secure and host_only.expires == 4102444800
    assert host_only.get_nonstandard_attr("HttpOnly") is True
    assert "unrelated" not in restored


def test_unavailable_sqlit_keyring_is_rejected(monkeypatch):
    monkeypatch.setattr(auth, "is_keyring_usable", lambda: False)
    with pytest.raises(auth.AuthError, match="sqlit's available keyring"):
        auth._CredentialStore(ORIGIN)


def test_sqlit_keyring_roundtrip_and_secret_error_redaction(monkeypatch):
    import keyring

    state = {}
    monkeypatch.setattr(auth, "is_keyring_usable", lambda: True)
    monkeypatch.setattr(keyring, "get_password", lambda service, key: state.get((service, key)))
    monkeypatch.setattr(
        keyring,
        "set_password",
        lambda service, key, value: state.__setitem__((service, key), value),
    )
    store = auth._CredentialStore(ORIGIN)
    store.save(cookies())
    assert ("sqlit", f"querypie:{ORIGIN}:db") in state
    assert store.load().get("qp_refresh_token") == "refresh"
    monkeypatch.setattr(
        keyring, "set_password", lambda *args: (_ for _ in ()).throw(RuntimeError("secret-token"))
    )
    with pytest.raises(auth.AuthError) as error:
        store.save(cookies())
    assert "secret-token" not in str(error.value)
