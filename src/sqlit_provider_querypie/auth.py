"""QueryPie credentials and automatic, serialized interactive authentication."""

from __future__ import annotations

from urllib.parse import urlsplit


class AuthError(RuntimeError):
    """Authentication could not complete; its message contains no credentials."""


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
