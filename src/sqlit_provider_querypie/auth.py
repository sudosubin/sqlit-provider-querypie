"""QueryPie credentials and automatic, serialized interactive authentication."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from contextlib import contextmanager
from http.cookiejar import Cookie
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from filelock import FileLock
from sqlit.domains.connections.app.credentials import (
    KeyringCredentialsService,
    is_keyring_usable,
)
from sqlit.shared.core.store import CONFIG_DIR

from .client import QueryPieClient
from .grpcweb import GrpcError

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_COOKIE_FIELDS = (
    "version",
    "name",
    "value",
    "port",
    "port_specified",
    "domain",
    "domain_specified",
    "domain_initial_dot",
    "path",
    "path_specified",
    "secure",
    "expires",
    "discard",
    "comment",
    "comment_url",
    "rfc2109",
)


class AuthError(RuntimeError):
    """Authentication could not complete; its message contains no credentials."""


class LoginCancelled(AuthError):
    pass


def normalize_origin(value: str) -> str:
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        raise ValueError("QueryPie requires an HTTPS hostname with an optional port.")
    url = urlsplit(value if "://" in value else "https://" + value)
    try:
        port = url.port
        host = url.hostname
    except ValueError:
        raise ValueError("Invalid QueryPie HTTPS host or port.") from None
    if (
        url.scheme != "https"
        or not host
        or url.username is not None
        or url.password is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
        or "\\" in value
        or url.netloc.endswith(":")
        or port is not None
        and not 1 <= port <= 65535
    ):
        raise ValueError("QueryPie requires an HTTPS hostname with an optional port.")
    host = host.encode("idna").decode("ascii").lower()
    if ":" in host:
        host = f"[{host}]"
    return f"https://{host}" + (f":{port}" if port not in (None, 443) else "")


def _cookie_records(cookies: httpx.Cookies) -> list[dict]:
    return [
        {**{field: getattr(cookie, field) for field in _COOKIE_FIELDS}, "rest": dict(cookie._rest)}
        for cookie in cookies.jar
    ]


def _cookies_from_records(records: list[dict], origin: str) -> httpx.Cookies:
    """Keep native cookie scope, and reject cookies unrelated to this QueryPie host."""
    if not isinstance(records, list):
        raise AuthError("QueryPie credentials have an invalid format; reconnect to log in again.")
    host = urlsplit(origin).hostname or ""
    cookies = httpx.Cookies()
    try:
        for record in records:
            cookie = Cookie(**record)
            domain = cookie.domain.lstrip(".").lower()
            if not domain or not (
                host == domain or cookie.domain_specified and host.endswith("." + domain)
            ):
                continue
            if (
                not isinstance(cookie.name, str)
                or not cookie.name
                or not isinstance(cookie.value, str)
                or any(c in cookie.name + cookie.value for c in "\r\n\x00;")
                or not isinstance(cookie.path, str)
                or not cookie.path.startswith("/")
            ):
                raise ValueError("invalid cookie")
            cookies.jar.set_cookie(cookie)
    except (TypeError, ValueError, AttributeError):
        raise AuthError(
            "QueryPie credentials have an invalid format; reconnect to log in again."
        ) from None
    return cookies


def _has_cookie(cookies: httpx.Cookies, name: str) -> bool:
    return any(c.name == name and c.value and not c.is_expired() for c in cookies.jar)


class _CredentialStore:
    def __init__(self, origin: str):
        self.origin = origin
        if not is_keyring_usable():
            raise AuthError(
                "QueryPie requires sqlit's available keyring. Enable or unlock it, then reconnect."
            )
        self.backend = KeyringCredentialsService()
        self.key = f"querypie:{origin}"

    def load(self) -> httpx.Cookies:
        try:
            value = self.backend.get_password_for_migration(self.key)
        except Exception:
            raise AuthError(
                "Cannot read QueryPie credentials; unlock the system credential store and reconnect."
            ) from None
        if not value:
            return httpx.Cookies()
        try:
            data = json.loads(value)
            if data["version"] != 1:
                raise ValueError("unknown version")
            return _cookies_from_records(data["cookies"], self.origin)
        except (KeyError, TypeError, ValueError, AuthError):
            # A damaged/old credential must permit a fresh login, not strand the connection.
            return httpx.Cookies()

    def save(self, cookies: httpx.Cookies) -> None:
        value = json.dumps({"version": 1, "cookies": _cookie_records(cookies)})
        try:
            self.backend.set_password(self.key, value)
        except Exception:
            raise AuthError(
                "Cannot save QueryPie credentials; unlock the system credential store and reconnect."
            ) from None


def _login(origin: str) -> httpx.Cookies:
    from .login import login

    return login(origin)


def _lock_path(origin: str) -> Path:
    directory = CONFIG_DIR / "querypie" / "auth"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory / (hashlib.sha256(origin.encode()).hexdigest() + ".lock")


class AuthManager:
    def __init__(self, origin: str, timeout: float = 120):
        self.origin = normalize_origin(origin)
        self.timeout = timeout

    def ensure_authenticated(self, rejected_cookies: httpx.Cookies | None = None) -> httpx.Cookies:
        if rejected_cookies is None:
            cookies = _CredentialStore(self.origin).load()
            if _has_cookie(cookies, "qp_access_token"):
                return cookies
            rejected_cookies = cookies
        with self._locked() as path:
            return self._ensure_locked(path.with_suffix(".failed"), rejected_cookies)

    @contextmanager
    def _locked(self):
        with _LOCKS_GUARD:
            thread_lock = _LOCKS.setdefault(self.origin, threading.RLock())
        path = _lock_path(self.origin)
        with thread_lock, FileLock(str(path), timeout=-1, mode=0o600):
            yield path

    def save_updated_cookies(self, previous: httpx.Cookies, updated: httpx.Cookies) -> None:
        """Persist response cookies without overwriting another worker's newer credentials."""
        before = _cookie_records(previous)
        if before == _cookie_records(updated):
            return
        with self._locked():
            store = _CredentialStore(self.origin)
            if _cookie_records(store.load()) == before:
                store.save(updated)

    def _ensure_locked(self, failed: Path, rejected: httpx.Cookies | None) -> httpx.Cookies:
        # Briefly share cancellation with sqlit's concurrent connect/catalog workers.
        try:
            if time.time() - failed.stat().st_mtime < 5:
                kind = failed.read_text()
                if kind == "cancelled":
                    raise LoginCancelled(
                        "QueryPie login was cancelled. Reconnect in a few seconds to try again."
                    )
                raise AuthError(
                    "The previous QueryPie login did not complete. Reconnect in a few seconds to try again."
                )
        except FileNotFoundError:
            pass
        store = _CredentialStore(self.origin)
        cookies = store.load()
        if _has_cookie(cookies, "qp_access_token") or _has_cookie(cookies, "qp_refresh_token"):
            client = QueryPieClient(
                self.origin, cookies=cookies, window_id=uuid4().hex, timeout=self.timeout
            )
            try:
                if rejected is None or _cookie_records(cookies) != _cookie_records(rejected):
                    try:
                        client.connections()
                    except GrpcError as error:
                        if not error.is_auth_expired:
                            raise
                    else:
                        store.save(client.cookies)
                        return client.cookies
                if _has_cookie(client.cookies, "qp_refresh_token"):
                    try:
                        client.refresh_access_token()
                        # Rotation invalidates the previous refresh token even if validation fails.
                        store.save(client.cookies)
                        client.connections()
                    except GrpcError as error:
                        if not error.is_auth_expired:
                            raise
                    else:
                        store.save(client.cookies)
                        return client.cookies
            finally:
                client.close()
        try:
            cookies = _login(self.origin)
        except AuthError as error:
            failed.write_text("cancelled" if isinstance(error, LoginCancelled) else "failed")
            raise
        if not _has_cookie(cookies, "qp_access_token"):
            raise AuthError(
                "QueryPie login did not return an access token. Reconnect to try again."
            )
        store.save(cookies)
        failed.unlink(missing_ok=True)
        return cookies
