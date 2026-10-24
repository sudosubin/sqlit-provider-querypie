"""QueryPie credentials and automatic, serialized interactive authentication."""

from __future__ import annotations

import json
from http.cookiejar import Cookie
from urllib.parse import urlsplit

import httpx
from sqlit.domains.connections.app.credentials import (
    KeyringCredentialsService,
    is_keyring_usable,
)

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


class LoginTimedOut(AuthError):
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
