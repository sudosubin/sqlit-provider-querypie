from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from http.cookiejar import Cookie
from types import SimpleNamespace

import httpx
import pytest

from sqlit_provider_querypie import auth
from sqlit_provider_querypie.grpcweb import GrpcError

ORIGIN = "https://example.invalid:8443"
REFRESH = "/engine-grpc/api.user.AccountService/RefreshToken"


def cookies(access="valid", refresh="refresh"):
    result = httpx.Cookies()
    if access:
        result.set("qp_access_token", access, domain="example.invalid", path="/")
    if refresh:
        result.set("qp_refresh_token", refresh, domain="example.invalid", path=REFRESH)
    return result


@pytest.fixture
def boundary(monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "CONFIG_DIR", tmp_path)
    state = SimpleNamespace(cookies=httpx.Cookies(), logins=0, refreshes=0, checks=0, saved=0)

    class Store:
        def __init__(self, origin):
            assert origin == ORIGIN

        def load(self):
            return httpx.Cookies(state.cookies)

        def save(self, value):
            state.cookies = httpx.Cookies(value)
            state.saved += 1

    class Client:
        def __init__(self, origin, cookies, **kwargs):
            self.cookies = httpx.Cookies(cookies)

        def connections(self):
            state.checks += 1
            if self.cookies.get("qp_access_token") != "valid":
                raise GrpcError(code="16", message="expired")
            return []

        def refresh_access_token(self):
            state.refreshes += 1
            if self.cookies.get("qp_refresh_token") == "expired":
                raise GrpcError(code="16", message="expired")
            self.cookies = cookies(refresh="rotated")
            return self.cookies

        def close(self):
            pass

    def login(origin):
        state.logins += 1
        return cookies()

    monkeypatch.setattr(auth, "_CredentialStore", Store)
    monkeypatch.setattr(auth, "QueryPieClient", Client)
    monkeypatch.setattr(auth, "_login", login)
    return state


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


def test_first_connect_logs_in_and_next_connect_reuses_credentials(boundary):
    manager = auth.AuthManager(ORIGIN)
    assert manager.ensure_authenticated().get("qp_access_token") == "valid"
    manager.ensure_authenticated()
    assert boundary.logins == 1
    assert boundary.checks == 1


def test_expired_access_refreshes_and_persists_rotation(boundary):
    boundary.cookies = cookies(access="expired")
    result = auth.AuthManager(ORIGIN).ensure_authenticated()
    assert result.get("qp_refresh_token") == "rotated"
    assert boundary.cookies.get("qp_refresh_token") == "rotated"
    assert boundary.logins == 0
    assert boundary.refreshes == 1


def test_expired_refresh_opens_login(boundary):
    boundary.cookies = cookies(access="expired", refresh="expired")
    auth.AuthManager(ORIGIN).ensure_authenticated()
    assert boundary.logins == 1


def test_rejected_cookie_does_not_validate_same_token_again(boundary):
    boundary.cookies = cookies()
    auth.AuthManager(ORIGIN).ensure_authenticated(rejected_cookies=cookies())
    assert boundary.refreshes == 1
    assert boundary.checks == 1


def test_other_worker_updated_rejected_credentials(boundary):
    boundary.cookies = cookies()
    auth.AuthManager(ORIGIN).ensure_authenticated(rejected_cookies=cookies(access="expired"))
    assert boundary.refreshes == 0
    assert boundary.logins == 0
    assert boundary.checks == 1


def test_response_cookies_do_not_overwrite_newer_worker_credentials(boundary):
    previous = cookies(access="old")
    boundary.cookies = cookies(access="new")
    auth.AuthManager(ORIGIN).save_updated_cookies(previous, cookies(access="rotated"))
    assert boundary.cookies.get("qp_access_token") == "new"
    assert boundary.saved == 0


def test_concurrent_connects_share_one_login(boundary, monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def login(origin):
        boundary.logins += 1
        entered.set()
        assert release.wait(3)
        return cookies()

    monkeypatch.setattr(auth, "_login", login)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(auth.AuthManager(ORIGIN).ensure_authenticated)
        assert entered.wait(3)
        second = executor.submit(auth.AuthManager(ORIGIN).ensure_authenticated)
        release.set()
        assert first.result().get("qp_access_token") == "valid"
        assert second.result().get("qp_access_token") == "valid"
    assert boundary.logins == 1


def test_cancelled_login_does_not_reopen_for_sqlit_retry(boundary, monkeypatch):
    def login(origin):
        boundary.logins += 1
        raise auth.LoginCancelled("cancelled")

    monkeypatch.setattr(auth, "_login", login)
    for _ in range(2):
        with pytest.raises(auth.LoginCancelled):
            auth.AuthManager(ORIGIN).ensure_authenticated()
    assert boundary.logins == 1


def test_network_error_does_not_start_interactive_login(boundary, monkeypatch):
    boundary.cookies = cookies()

    def fail(self):
        raise httpx.ConnectError("unreachable")

    monkeypatch.setattr(auth.QueryPieClient, "connections", fail)
    with pytest.raises(httpx.ConnectError):
        auth.AuthManager(ORIGIN).ensure_authenticated()
    assert boundary.logins == 0


def test_rotation_is_saved_before_post_refresh_network_failure(boundary, monkeypatch):
    boundary.cookies = cookies(access="expired")

    def check(self):
        if self.cookies.get("qp_access_token") == "expired":
            raise GrpcError(code="16", message="expired")
        raise httpx.ConnectError("network failed after refresh")

    monkeypatch.setattr(auth.QueryPieClient, "connections", check)
    with pytest.raises(httpx.ConnectError):
        auth.AuthManager(ORIGIN).ensure_authenticated()
    assert boundary.cookies.get("qp_refresh_token") == "rotated"
    assert boundary.logins == 0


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
