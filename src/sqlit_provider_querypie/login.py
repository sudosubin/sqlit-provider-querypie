"""Private native login process. SQL operations never use this process."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from email.utils import parsedate_to_datetime
from http.cookiejar import Cookie
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from .auth import (
    AuthError,
    LoginCancelled,
    LoginTimedOut,
    _cookie_records,
    _cookies_from_records,
    _has_cookie,
    normalize_origin,
)

_RESULT = "SQLIT_QUERYPIE_AUTH_RESULT:"
_REFRESH_PATH = "/engine-grpc/api.user.AccountService/RefreshToken"
_HELPER = "from sqlit_provider_querypie.login import _run_helper; _run_helper()"


def login(origin: str, timeout: float | None = None) -> httpx.Cookies:
    request = json.dumps({"origin": normalize_origin(origin), "timeout": timeout})
    # Launchers can populate sys.path without exporting it to child interpreters.
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(
        dict.fromkeys(os.path.abspath(path) for path in sys.path if isinstance(path, str))
    )
    try:
        with subprocess.Popen(
            [sys.executable, "-c", _HELPER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=environment,
            start_new_session=os.name == "posix",
        ) as process:
            try:
                output, _ = process.communicate(
                    request, timeout=timeout + 5 if timeout is not None else None
                )
            except BaseException as error:
                _stop_process(process)
                if isinstance(error, subprocess.TimeoutExpired):
                    raise LoginTimedOut(
                        "QueryPie login timed out. Reconnect to open the login window again."
                    ) from None
                raise
    except OSError:
        raise AuthError(
            "Cannot start the QueryPie login window using this Python environment."
        ) from None
    results = [line[len(_RESULT) :] for line in output.splitlines() if line.startswith(_RESULT)]
    try:
        if len(results) != 1:
            raise ValueError("missing result")
        result = json.loads(results[0])
        status = result["status"]
        if status == "ok":
            return _cookies_from_records(result["cookies"], origin)
        if status == "cancelled":
            raise LoginCancelled("QueryPie login was cancelled. Reconnect to try again.")
        if status == "timeout":
            raise LoginTimedOut(
                "QueryPie login timed out. Reconnect to open the login window again."
            )
        messages = {
            "dependency": "QueryPie login needs pywebview and a working native WebView runtime. Install the project's login dependencies and reconnect.",
            "failed": "QueryPie login could not complete. Check the login page and native WebView runtime, then reconnect.",
        }
        raise AuthError(messages[status])
    except (ValueError, KeyError, TypeError):
        raise AuthError(
            "The QueryPie login window exited unexpectedly. Check the native WebView runtime and reconnect."
        ) from None


def _stop_process(process) -> None:
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    else:
        process.kill()
    process.communicate()


def _run_helper() -> None:
    """Called only by the fixed child-process bootstrap, never as a CLI."""
    try:
        request = json.loads(sys.stdin.read())
        origin = normalize_origin(request["origin"])
        timeout = request["timeout"]
        if timeout is not None:
            timeout = float(timeout)
        with contextlib.redirect_stdout(sys.stderr):
            cookies = _run_window(origin, timeout)
        result = {"status": "ok", "cookies": _cookie_records(cookies)}
    except LoginCancelled:
        result = {"status": "cancelled"}
    except TimeoutError:
        result = {"status": "timeout"}
    except ImportError:
        result = {"status": "dependency"}
    except Exception:
        # Native libraries can include cookie values in exceptions; never relay those.
        result = {"status": "failed"}
    print(_RESULT + json.dumps(result), flush=True)


def _from_native(cookies, origin: str) -> httpx.Cookies:
    jar = httpx.Cookies()
    for group in cookies:
        for morsel in group.values():
            domain = morsel["domain"] or urlsplit(origin).hostname
            expires = None
            if morsel["max-age"]:
                expires = int(time.time()) + int(morsel["max-age"])
            elif morsel["expires"]:
                try:
                    expiration = morsel["expires"]
                    # Cocoa exposes NSDate directly; other renderers return RFC date strings.
                    if hasattr(expiration, "timeIntervalSince1970"):
                        expires = int(expiration.timeIntervalSince1970())
                    else:
                        expires = int(parsedate_to_datetime(expiration).timestamp())
                except (ValueError, TypeError, AttributeError, OverflowError):
                    pass
            jar.jar.set_cookie(
                Cookie(
                    version=0,
                    name=morsel.key,
                    value=morsel.value,
                    port=None,
                    port_specified=False,
                    domain=domain,
                    domain_specified=(
                        domain.startswith(".") or domain != urlsplit(origin).hostname
                    ),
                    domain_initial_dot=domain.startswith("."),
                    path=morsel["path"] or "/",
                    path_specified=bool(morsel["path"]),
                    secure=bool(morsel["secure"]),
                    expires=expires,
                    discard=expires is None,
                    comment=None,
                    comment_url=None,
                    rest={"HttpOnly": morsel["httponly"], "SameSite": morsel["samesite"]},
                )
            )
    return _cookies_from_records(_cookie_records(jar), origin)


def _read_cookies(window, origin: str) -> httpx.Cookies:
    cookies = list(window.get_cookies())
    gui = window.gui
    backend = gui.__name__.rsplit(".", 1)[-1]
    # GTK and WebView2 scope the public API to the current page, omitting refresh cookies.
    if backend == "gtk":
        from http.cookies import SimpleCookie

        native = gui.BrowserView.instances[window.uid]
        done = threading.Event()
        errors = []

        def received(manager, task, _):
            try:
                for cookie in manager.get_cookies_finish(task):
                    cookies.append(SimpleCookie(cookie.to_set_cookie_header()))
            except Exception as error:
                errors.append(error)
            finally:
                done.set()

        def request():
            native.cookie_manager.get_cookies(origin + _REFRESH_PATH, None, received, None)

        gui.glib.idle_add(request)
        if not done.wait(5) or errors:
            raise AuthError("Cannot read QueryPie refresh cookies from the native WebView.")
    elif backend == "winforms":
        if not gui.is_chromium:
            raise AuthError("QueryPie login requires the Edge WebView2 runtime on Windows.")
        from System import Action

        native = gui.BrowserView.instances[window.uid]
        ready = threading.Semaphore(0)

        def request():
            browser = native.browser
            original = browser.url
            try:
                browser.url = origin + _REFRESH_PATH
                browser.get_cookies(cookies, ready)
            finally:
                browser.url = original

        native.Invoke(Action(request))
        if not ready.acquire(timeout=5):
            raise AuthError("Cannot read QueryPie refresh cookies from the native WebView.")
    elif backend not in ("cocoa", "qt"):
        raise AuthError("This native WebView does not support QueryPie login cookies.")
    return _from_native(cookies, origin)


def _isolate_cocoa_store() -> None:
    """pywebview 6.1 clears the shared WK store even in private mode; isolate it first."""
    import objc
    from webview.platforms import cocoa

    host_class = cocoa.BrowserView.WebKitHost

    def initialize_webview(view, frame, configuration):
        configuration.setWebsiteDataStore_(cocoa.WebKit.WKWebsiteDataStore.nonPersistentDataStore())
        return objc.super(host_class, view).initWithFrame_configuration_(frame, configuration)

    # Preserve WebKitHost identity: its event handlers explicitly use that class in super().
    objc.classAddMethods(
        host_class,
        [
            objc.selector(
                initialize_webview,
                selector=b"initWithFrame:configuration:",
                signature=host_class.initWithFrame_configuration_.signature,
            )
        ],
    )

    original_init = cocoa.BrowserView.__init__

    def initialize(view, window):
        private = cocoa._state["private_mode"]
        try:
            # The isolated native configuration is already private; skip default-store deletion.
            cocoa._state["private_mode"] = False
            original_init(view, window)
        finally:
            cocoa._state["private_mode"] = private
        view.datastore = view.webview.configuration().websiteDataStore()

    cocoa.BrowserView.__init__ = initialize


def _configure_native_window(window) -> None:
    """Match querypie-cli's taskbar and minimize settings before first display."""
    gui = window.gui
    backend = gui.__name__.rsplit(".", 1)[-1]
    native = window.native
    if backend == "cocoa":
        # Tauri's skip_taskbar is unsupported on macOS; its accessory policy hides Dock.
        gui.BrowserView.app.setActivationPolicy_(gui.AppKit.NSApplicationActivationPolicyAccessory)
        native.setStyleMask_(native.styleMask() & ~gui.AppKit.NSMiniaturizableWindowMask)
        native.standardWindowButton_(gui.AppKit.NSWindowZoomButton).setEnabled_(False)
        # Tauri's inner_size is content size; pywebview's Cocoa size includes the titlebar.
        native.setContentSize_(gui.AppKit.NSMakeSize(420, 640))
        native.center()
    elif backend == "winforms":
        native.ShowInTaskbar = False
        native.MinimizeBox = False
        native.MaximizeBox = False
        native.ClientSize = gui.Size(420, 640)
    elif backend == "gtk":
        native.set_skip_taskbar_hint(True)
        native.set_skip_pager_hint(True)
    elif backend == "qt":
        native.setWindowFlag(gui.QtCore.Qt.Tool, True)


def _run_window(origin: str, timeout: float | None, validate=None) -> httpx.Cookies:
    """Own the native main thread; optional validator supports synthetic native smoke tests."""
    import webview

    from .client import QueryPieClient
    from .grpcweb import GrpcError

    if sys.platform == "darwin":
        _isolate_cocoa_store()

    if validate is None:

        def validate(cookies):
            client = QueryPieClient(
                origin, cookies=cookies, window_id=uuid4().hex, timeout=min(timeout or 10, 10)
            )
            try:
                client.connections()
                return client.cookies
            finally:
                client.close()

    stopped = threading.Event()
    result = []
    failure = []
    window = webview.create_window(
        "QueryPie Login",
        origin,
        width=420,
        height=640,
        resizable=False,
        shadow=True,
        on_top=True,
    )
    window.events.before_show += lambda: _configure_native_window(window)
    window.events.closed += stopped.set

    def poll():
        deadline = time.monotonic() + timeout if timeout is not None else None
        while not stopped.is_set():
            if deadline is not None and time.monotonic() >= deadline:
                failure.append(TimeoutError())
                window.destroy()
                return
            if not window.events.loaded.is_set():
                stopped.wait(0.1)
                continue
            try:
                try:
                    current = urlsplit(window.get_current_url() or "")
                    target = urlsplit(origin)
                    if (current.scheme, current.hostname, current.port or 443) != (
                        target.scheme,
                        target.hostname,
                        target.port or 443,
                    ):
                        stopped.wait(0.3)
                        continue
                    cookies = _read_cookies(window, origin)
                except AuthError:
                    raise
                except Exception:
                    stopped.wait(0.3)
                    continue
                if _has_cookie(cookies, "qp_access_token"):
                    try:
                        validated = validate(cookies)
                    except (GrpcError, httpx.HTTPError) as error:
                        if isinstance(error, GrpcError) and not (
                            error.is_auth_expired or error.code in {"4", "13", "14"}
                        ):
                            raise
                    else:
                        result.append(validated if validated is not None else cookies)
                        window.destroy()
                        return
            except Exception as error:
                failure.append(error)
                window.destroy()
                return
            stopped.wait(0.3)

    webview.start(poll, private_mode=True)
    stopped.set()
    if result:
        return result[0]
    if failure:
        raise failure[0]
    raise LoginCancelled("QueryPie login was cancelled.")
