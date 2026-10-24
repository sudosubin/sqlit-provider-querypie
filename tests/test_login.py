from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType, SimpleNamespace

import httpx
import pytest

from sqlit_provider_querypie import auth, login

ORIGIN = "https://example.invalid:8443"


def test_native_cookie_import_preserves_refresh_path_and_filters_idp():
    jar = login._from_native(
        [
            SimpleCookie(
                "qp_access_token=access; Domain=example.invalid; Path=/; HttpOnly; Secure"
            ),
            SimpleCookie(
                "qp_refresh_token=refresh; Domain=example.invalid; Path=/engine-grpc/api.user.AccountService/RefreshToken; HttpOnly; Secure"
            ),
            SimpleCookie("identity=unrelated; Domain=idp.invalid; Path=/"),
        ],
        ORIGIN,
    )
    assert jar.get("qp_refresh_token") == "refresh"
    assert "identity" not in jar
    refresh = next(c for c in jar.jar if c.name == "qp_refresh_token")
    assert refresh.path == login._REFRESH_PATH
    assert refresh.get_nonstandard_attr("HttpOnly") is True
    assert refresh.secure


def test_cocoa_cookie_expiration_is_a_native_date():
    group = SimpleCookie("qp_access_token=value; Domain=example.invalid")
    group["qp_access_token"]["expires"] = SimpleNamespace(
        timeIntervalSince1970=lambda: 4102444800.0
    )
    cookie = next(iter(login._from_native([group], ORIGIN).jar))
    assert cookie.expires == 4102444800


def test_parent_domain_cookie_without_leading_dot_is_retained():
    group = SimpleCookie("qp_access_token=value; Domain=example.invalid; Path=/")
    jar = login._from_native([group], "https://qp.example.invalid")
    cookie = next(iter(jar.jar))
    assert cookie.domain_specified
    assert cookie.domain == "example.invalid"


def test_cocoa_isolation_never_clears_shared_store(monkeypatch):
    persistent = object()
    private = object()
    state = {"private_mode": True}
    cleared = []

    class Configuration:
        store = persistent

        def setWebsiteDataStore_(self, store):
            self.store = store

        def websiteDataStore(self):
            return self.store

    class Native:
        def initWithFrame_configuration_(self, frame, config):
            self.config = config
            return self

        def configuration(self):
            return self.config

    Native.initWithFrame_configuration_.signature = b"native-signature"

    class Host(Native):
        pass

    class View:
        WebKitHost = Host

        def __init__(self, window):
            self.webview = self.WebKitHost().initWithFrame_configuration_(None, Configuration())
            self.datastore = persistent
            if state["private_mode"]:
                cleared.append(persistent)

    cocoa = SimpleNamespace(
        BrowserView=View,
        _state=state,
        WebKit=SimpleNamespace(
            WKWebsiteDataStore=SimpleNamespace(nonPersistentDataStore=lambda: private)
        ),
    )
    objc = SimpleNamespace(
        super=super,
        selector=lambda function, **kwargs: function,
        classAddMethods=lambda cls, methods: setattr(
            cls, "initWithFrame_configuration_", methods[0]
        ),
    )
    package = ModuleType("webview")
    platforms = ModuleType("webview.platforms")
    platforms.cocoa = cocoa
    package.platforms = platforms
    monkeypatch.setitem(sys.modules, "objc", objc)
    monkeypatch.setitem(sys.modules, "webview", package)
    monkeypatch.setitem(sys.modules, "webview.platforms", platforms)
    login._isolate_cocoa_store()
    view = View(None)
    assert cleared == []
    assert view.datastore is private
    assert view.webview.configuration().websiteDataStore() is private
    assert state["private_mode"] is True
    assert View.WebKitHost is Host


def test_native_window_removes_taskbar_and_minimize_controls():
    class CocoaWindow:
        mask = 5
        zoom_enabled = True
        content_size = None
        centered = False

        def styleMask(self):
            return self.mask

        def setStyleMask_(self, mask):
            self.mask = mask

        def setContentSize_(self, size):
            self.content_size = size

        def center(self):
            self.centered = True

        def standardWindowButton_(self, button):
            assert button == 2
            return SimpleNamespace(
                setEnabled_=lambda enabled: setattr(self, "zoom_enabled", enabled)
            )

    app = SimpleNamespace(policy=None)
    app.setActivationPolicy_ = lambda policy: setattr(app, "policy", policy)
    cocoa = SimpleNamespace(
        __name__="webview.platforms.cocoa",
        BrowserView=SimpleNamespace(app=app),
        AppKit=SimpleNamespace(
            NSApplicationActivationPolicyAccessory=1,
            NSMiniaturizableWindowMask=4,
            NSWindowZoomButton=2,
            NSMakeSize=lambda width, height: (width, height),
        ),
    )
    mac_window = CocoaWindow()
    login._configure_native_window(SimpleNamespace(gui=cocoa, native=mac_window))
    assert app.policy == 1 and mac_window.mask == 1 and not mac_window.zoom_enabled
    assert mac_window.content_size == (420, 640) and mac_window.centered

    windows = SimpleNamespace(ShowInTaskbar=True, MinimizeBox=True, MaximizeBox=True)
    login._configure_native_window(
        SimpleNamespace(
            gui=SimpleNamespace(__name__="webview.platforms.winforms", Size=lambda *size: size),
            native=windows,
        )
    )
    assert not windows.ShowInTaskbar and not windows.MinimizeBox and not windows.MaximizeBox
    assert windows.ClientSize == (420, 640)

    hints = []
    gtk_window = SimpleNamespace(
        set_skip_taskbar_hint=lambda enabled: hints.append(("taskbar", enabled)),
        set_skip_pager_hint=lambda enabled: hints.append(("pager", enabled)),
    )
    login._configure_native_window(
        SimpleNamespace(gui=SimpleNamespace(__name__="webview.platforms.gtk"), native=gtk_window)
    )
    assert hints == [("taskbar", True), ("pager", True)]

    flags = []
    qt = SimpleNamespace(
        __name__="webview.platforms.qt", QtCore=SimpleNamespace(Qt=SimpleNamespace(Tool=7))
    )
    login._configure_native_window(
        SimpleNamespace(
            gui=qt, native=SimpleNamespace(setWindowFlag=lambda *args: flags.append(args))
        )
    )
    assert flags == [(7, True)]


def test_login_window_uses_querypie_cli_window_options(monkeypatch):
    class Event:
        def __init__(self):
            self.listeners = []

        def __iadd__(self, listener):
            self.listeners.append(listener)
            return self

        def set(self):
            for listener in self.listeners:
                listener()

    window = SimpleNamespace(
        gui=SimpleNamespace(__name__="webview.platforms.winforms", Size=lambda *size: size),
        native=SimpleNamespace(ShowInTaskbar=True, MinimizeBox=True, MaximizeBox=True),
        events=SimpleNamespace(before_show=Event(), closed=Event()),
    )

    def create_window(title, url, **options):
        assert (title, url) == ("QueryPie Login", ORIGIN)
        assert options == {
            "width": 420,
            "height": 640,
            "resizable": False,
            "shadow": True,
            "on_top": True,
        }
        return window

    def start(callback, **options):
        assert options == {"private_mode": True}
        window.events.before_show.set()
        assert not window.native.ShowInTaskbar
        window.events.closed.set()

    monkeypatch.setitem(
        sys.modules, "webview", SimpleNamespace(create_window=create_window, start=start)
    )
    monkeypatch.setattr(login, "_isolate_cocoa_store", lambda: None)
    with pytest.raises(auth.LoginCancelled):
        login._run_window(ORIGIN, 1, validate=lambda cookies: cookies)


def test_login_retries_transient_validation_without_default_deadline(monkeypatch):
    class Event:
        def __iadd__(self, listener):
            return self

    loaded = threading.Event()
    loaded.set()
    stopped = threading.Event()
    window = SimpleNamespace(
        events=SimpleNamespace(before_show=Event(), closed=Event(), loaded=loaded),
        get_current_url=lambda: ORIGIN,
        destroy=stopped.set,
    )
    attempts = []

    def validate(cookies):
        attempts.append(1)
        if len(attempts) == 1:
            raise httpx.ConnectError("temporary network failure")
        return cookies

    monkeypatch.setattr(login, "_isolate_cocoa_store", lambda: None)
    monkeypatch.setattr(
        login,
        "_read_cookies",
        lambda *args: login._from_native(
            [SimpleCookie("qp_access_token=valid; Domain=example.invalid; Path=/")], ORIGIN
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "webview",
        SimpleNamespace(
            create_window=lambda *args, **kwargs: window, start=lambda poll, **kwargs: poll()
        ),
    )
    assert login._run_window(ORIGIN, None, validate=validate).get("qp_access_token") == "valid"
    assert len(attempts) == 2


def test_gtk_queries_refresh_url_without_navigating():
    calls = []

    class Manager:
        def get_cookies(self, url, cancellable, callback, data):
            calls.append(url)
            callback(self, None, None)

        def get_cookies_finish(self, task):
            return [
                SimpleNamespace(
                    to_set_cookie_header=lambda: (
                        "qp_refresh_token=refresh; Domain=example.invalid; Path="
                        + login._REFRESH_PATH
                    )
                )
            ]

    gui = SimpleNamespace(
        __name__="webview.platforms.gtk",
        BrowserView=SimpleNamespace(instances={"test": SimpleNamespace(cookie_manager=Manager())}),
        glib=SimpleNamespace(idle_add=lambda function: function()),
    )
    window = SimpleNamespace(gui=gui, uid="test", get_cookies=lambda: [])
    assert login._read_cookies(window, ORIGIN).get("qp_refresh_token") == "refresh"
    assert calls == [ORIGIN + login._REFRESH_PATH]


def _process(monkeypatch, *, result=None, timeout=False):
    calls = SimpleNamespace(args=None, request=None, killed=False)

    class Process:
        pid = 123

        def __init__(self, args, **kwargs):
            calls.args = args
            assert kwargs["stdout"] is subprocess.PIPE
            assert kwargs["stderr"] is subprocess.PIPE

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def communicate(self, request=None, timeout=None):
            if request is not None:
                calls.request = json.loads(request)
                if calls.timeout:
                    raise subprocess.TimeoutExpired(calls.args, timeout)
            return "native log\n" + login._RESULT + json.dumps(result) + "\n", "private diagnostics"

        def kill(self):
            calls.killed = True

    calls.timeout = timeout
    monkeypatch.setattr(login.subprocess, "Popen", Process)
    monkeypatch.setattr(
        login.os, "killpg", lambda *args: setattr(calls, "killed", True), raising=False
    )
    return calls


def test_private_helper_has_fixed_code_and_pipe_only_result(monkeypatch):
    jar = login._from_native(
        [SimpleCookie("qp_access_token=secret; Domain=example.invalid")], ORIGIN
    )
    calls = _process(monkeypatch, result={"status": "ok", "cookies": auth._cookie_records(jar)})
    assert login.login(ORIGIN, 30).get("qp_access_token") == "secret"
    assert calls.args == [login.sys.executable, "-c", login._HELPER]
    assert ORIGIN not in " ".join(calls.args)
    assert calls.request == {"origin": ORIGIN, "timeout": 30}


def test_private_helper_inherits_programmatically_added_import_paths(tmp_path):
    parent = """
import json
import os
import sys

sys.path[:] = json.loads(sys.stdin.read())
from sqlit_provider_querypie import login

assert 'PYTHONPATH' not in os.environ
login._HELPER = '''
import sys
import httpx
import keyring
import filelock
import webview
import google.protobuf
from sqlit_provider_querypie import login

if sys.platform == 'darwin':
    import objc
    import WebKit
    import AppKit

def synthetic_window(origin, timeout):
    cookies = httpx.Cookies()
    cookies.set('qp_access_token', 'synthetic', domain='example.invalid')
    return cookies

login._run_window = synthetic_window
login._run_helper()
'''
cookies = login.login('https://example.invalid', 10)
assert cookies.get('qp_access_token') == 'synthetic'
assert 'PYTHONPATH' not in os.environ
print('helper-import-path-ok')
"""
    environment = dict(os.environ, PYTHONNOUSERSITE="1")
    environment.pop("PYTHONPATH", None)
    effective_paths = [os.path.abspath(path) for path in sys.path]
    process = subprocess.run(
        [str(Path(sys.executable).resolve()), "-c", parent],
        input=json.dumps(effective_paths),
        env=environment,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert process.returncode == 0, process.stderr
    assert "helper-import-path-ok" in process.stdout


def test_private_helper_cancellation_is_typed(monkeypatch):
    _process(monkeypatch, result={"status": "cancelled"})
    with pytest.raises(auth.LoginCancelled):
        login.login(ORIGIN, 30)


def test_private_helper_timeout_kills_child(monkeypatch):
    calls = _process(monkeypatch, result={}, timeout=True)
    with pytest.raises(auth.AuthError, match="timed out"):
        login.login(ORIGIN, 0.1)
    assert calls.killed


def test_private_helper_keyboard_interrupt_kills_child(monkeypatch):
    calls = _process(monkeypatch, result={})
    process_class = login.subprocess.Popen
    original = process_class.communicate

    def interrupted(self, request=None, timeout=None):
        if request is not None:
            raise KeyboardInterrupt()
        return original(self)

    monkeypatch.setattr(process_class, "communicate", interrupted)
    with pytest.raises(KeyboardInterrupt):
        login.login(ORIGIN, 30)
    assert calls.killed


@pytest.mark.skipif(
    os.environ.get("SQLIT_NATIVE_WEBVIEW_TEST") != "1",
    reason="Opt in to a visible, synthetic localhost WebView smoke test",
)
def test_native_webview_extracts_httponly_path_cookie():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header(
                "Set-Cookie", "qp_access_token=synthetic-access; Path=/; HttpOnly; Max-Age=60"
            )
            self.send_header(
                "Set-Cookie",
                "qp_refresh_token=synthetic-refresh; Path="
                + login._REFRESH_PATH
                + "; HttpOnly; Max-Age=60",
            )
            self.end_headers()
            self.wfile.write(
                b"<html><title>Synthetic login test</title><p>Local test; this window closes automatically.</p></html>"
            )

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    script = """
import sys
from sqlit_provider_querypie.login import _run_window, _REFRESH_PATH

def validate(cookies):
    if sys.platform == 'darwin':
        from webview.platforms import cocoa
        native = next(iter(cocoa.BrowserView.instances.values()))
        assert not native.webview.configuration().websiteDataStore().isPersistent()
        assert not native.datastore.isPersistent()
        appkit = cocoa.AppKit
        window = native.window
        assert cocoa.BrowserView.app.activationPolicy() == appkit.NSApplicationActivationPolicyAccessory
        assert not window.styleMask() & appkit.NSMiniaturizableWindowMask
        assert not window.styleMask() & appkit.NSResizableWindowMask
        assert not window.standardWindowButton_(appkit.NSWindowZoomButton).isEnabled()
        assert window.hasShadow()
        assert window.level() == appkit.NSStatusWindowLevel
        content = window.contentRectForFrameRect_(window.frame())
        assert (content.size.width, content.size.height) == (420, 640)
        frame, screen = window.frame(), window.screen().visibleFrame()
        assert abs(frame.origin.x - (screen.origin.x + (screen.size.width - frame.size.width) / 2)) < 2
        assert screen.origin.y <= frame.origin.y
        assert frame.origin.y + frame.size.height <= screen.origin.y + screen.size.height
    assert cookies.get('qp_access_token') == 'synthetic-access'
    assert cookies.get('qp_refresh_token') == 'synthetic-refresh'
    refresh = next(c for c in cookies.jar if c.name == 'qp_refresh_token')
    assert refresh.path == _REFRESH_PATH
    assert refresh.get_nonstandard_attr('HttpOnly')

_run_window(sys.argv[1], 12, validate=validate)
print('native-cookie-smoke-ok')
"""
    try:
        try:
            process = subprocess.run(
                [sys.executable, "-c", script, f"http://127.0.0.1:{server.server_port}"],
                capture_output=True,
                text=True,
                timeout=20,
            )
        except subprocess.TimeoutExpired as error:
            pytest.fail((error.stderr or b"Native WebView timed out").decode())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    assert process.returncode == 0, process.stderr
    assert "native-cookie-smoke-ok" in process.stdout
