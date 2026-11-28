"""Windows integration without a GUI: DPI, single instance, WebView2 arguments and permissions."""

from __future__ import annotations

import ctypes
import json
import queue
import threading
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import override
from unittest.mock import Mock
from xml.etree import ElementTree

import pytest

from desktop import _windows, main


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_other_platforms_do_not_load_windows_dependencies(monkeypatch, platform):
    monkeypatch.setattr(_windows.sys, "platform", platform)
    importer = Mock(side_effect=AssertionError("Windows dependency loaded"))
    monkeypatch.setattr(_windows.importlib, "import_module", importer)

    _windows.configure_dpi()
    _windows.configure_winforms()
    _windows.bind_window_dpi(object(), (800, 600))
    assert _windows.bind_window_zoom(object(), lambda: 1.0) is None
    assert _windows.primary_scale() == 1.0
    assert _windows.window_placement(object()) is None
    importer.assert_not_called()


@pytest.mark.parametrize(
    ("accepted", "already_v2", "warns"),
    [(True, False, False), (False, True, False), (False, False, True)],
)
def test_windows_selects_v2_and_reports_conflicting_host_mode(
    monkeypatch, caplog, accepted, already_v2, warns
):
    monkeypatch.setattr(_windows.sys, "platform", "win32")
    user32 = SimpleNamespace(
        SetProcessDpiAwarenessContext=Mock(return_value=accepted),
        GetThreadDpiAwarenessContext=Mock(return_value=123),
        AreDpiAwarenessContextsEqual=Mock(return_value=already_v2),
    )
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=user32), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)

    _windows.configure_dpi()

    requested = user32.SetProcessDpiAwarenessContext.call_args.args[0]
    assert requested.value == ctypes.c_void_p(-4).value
    assert user32.SetProcessDpiAwarenessContext.argtypes == [ctypes.c_void_p]
    assert bool(caplog.records) is warns
    if not accepted:
        assert user32.AreDpiAwarenessContextsEqual.call_args.args[0] == 123


@pytest.mark.parametrize("runtime_major", [4, 8])
def test_framework_opt_in_is_complete_and_does_not_reconfigure_modern_dotnet(
    monkeypatch, runtime_major
):
    monkeypatch.setattr(_windows.sys, "platform", "win32")
    domain = Mock()
    system = SimpleNamespace(
        Environment=SimpleNamespace(Version=SimpleNamespace(Major=runtime_major)),
        AppDomain=SimpleNamespace(CurrentDomain=domain),
    )
    importer = Mock(side_effect=[object(), system])
    monkeypatch.setattr(_windows.importlib, "import_module", importer)

    _windows.configure_winforms()

    assert [call.args[0] for call in importer.call_args_list] == ["clr", "System"]
    if runtime_major == 4:
        values = dict(call.args for call in domain.SetData.call_args_list)
        assert values["TargetFrameworkName"] == ".NETFramework,Version=v4.8"
        config = Path(values["APP_CONFIG_FILE"])
        assert config.is_absolute()
        section = ElementTree.parse(config).find(
            "System.Windows.Forms.ApplicationConfigurationSection"
        )
        assert section is not None
        assert {item.attrib["key"]: item.attrib["value"] for item in section} == {
            "DpiAwareness": "PerMonitorV2"
        }
    else:
        domain.SetData.assert_not_called()


def test_dpi_and_framework_are_configured_before_screen_discovery(monkeypatch):
    events = []
    webview = object()
    monkeypatch.setattr(_windows, "configure_dpi", lambda: events.append("dpi"))
    monkeypatch.setattr(_windows, "configure_winforms", lambda: events.append("framework"))

    def import_webview(name):
        assert name == "webview"
        events.append("webview")
        return webview

    monkeypatch.setattr(main.importlib, "import_module", import_webview)
    assert main.load_webview() is webview
    assert events == ["dpi", "webview", "framework"]


def test_primary_scale_uses_windows_dpi_instead_of_pywebview_pixel_ratio(monkeypatch):
    monkeypatch.setattr(_windows.sys, "platform", "win32")
    user32 = SimpleNamespace(GetDpiForSystem=Mock(return_value=120))
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=user32), raising=False)
    assert _windows.primary_scale() == 1.25


def test_monitor_changes_preserve_logical_resize_floor_after_framework_layout(monkeypatch):
    monkeypatch.setattr(_windows.sys, "platform", "win32")
    monkeypatch.setattr(
        _windows.importlib,
        "import_module",
        lambda _: SimpleNamespace(Action=lambda callback: callback),
    )

    class Event:
        def __init__(self):
            self.handlers = []

        def __iadd__(self, callback):
            self.handlers.append(callback)
            return self

    @dataclass
    class Size:
        Width: int
        Height: int

    pending = []
    native = SimpleNamespace(
        MinimumSize=Size(1000, 750),
        DpiChanged=Event(),
        BeginInvoke=pending.append,
        IsDisposed=False,
    )
    window = SimpleNamespace(events=SimpleNamespace(before_show=Event()))
    _windows.bind_window_dpi(window, (800, 600))
    # The native window does not exist until before_show.
    window.native = native
    window.events.before_show.handlers[0]()
    assert len(native.DpiChanged.handlers) == 1
    handler = native.DpiChanged.handlers[0]

    for dpi, expected in [(96, Size(800, 600)), (120, Size(1000, 750)), (96, Size(800, 600))]:
        handler(native, SimpleNamespace(DeviceDpiNew=dpi))
        assert native.MinimumSize == expected
        native.MinimumSize = Size(1000, 700)  # Framework rewrites it after the event.
        pending.pop()()
        assert native.MinimumSize == expected

    handler(native, SimpleNamespace(DeviceDpiNew=120))
    native.IsDisposed = True
    native.MinimumSize = Size(0, 0)
    pending.pop()()
    assert native.MinimumSize == Size(0, 0)


@pytest.mark.parametrize(
    ("state", "dpi", "invoke"),
    [
        ("Normal", 96, False),
        ("Normal", 120, True),
        ("Minimized", 120, True),
        ("Maximized", 192, False),
    ],
)
def test_window_placement_reads_normal_bounds_and_dpi_on_the_gui_thread(
    monkeypatch, state, dpi, invoke
):
    from desktop.restart import WindowPlacement
    from desktop.window import WindowState

    monkeypatch.setattr(_windows.sys, "platform", "win32")
    monkeypatch.setattr(
        _windows.importlib, "import_module", lambda _: SimpleNamespace(Action=lambda read: read)
    )
    scale = dpi / 96
    normal = SimpleNamespace(X=50 * scale, Y=60 * scale, Width=1500 * scale, Height=920 * scale)
    other = SimpleNamespace(X=-32000, Y=-32000, Width=159, Height=27)
    on_gui = not invoke

    class Native:
        InvokeRequired = invoke

        @property
        def WindowState(self):  # noqa: N802 - WinForms property
            assert on_gui
            return state

        @property
        def DeviceDpi(self):  # noqa: N802 - WinForms property
            assert on_gui
            return dpi

        @property
        def Bounds(self):  # noqa: N802 - WinForms property
            assert on_gui
            return normal if state == "Normal" else other

        @property
        def RestoreBounds(self):  # noqa: N802 - WinForms property
            assert on_gui
            return normal

        def Invoke(self, read):  # noqa: N802 - WinForms method
            nonlocal on_gui
            on_gui = True
            read()
            on_gui = False

    window = SimpleNamespace(native=Native())
    # No pywebview state event has arrived. The native snapshot is authoritative.
    placement = WindowState().placement(window)
    assert placement == WindowPlacement(
        state.lower(),
        1500,
        920,
        50 if state == "Normal" else None,
        60 if state == "Normal" else None,
    )


# -- Single instance -----------------------------------------------------------


class FakeInstanceApi:
    """In-process stand-in for named kernel objects shared by two launches."""

    def __init__(self, registry: dict[str, int] | None = None, *, fail_wait: bool = False):
        self.registry = registry if registry is not None else {}
        self.fail_wait = fail_wait
        self.signaled: set[int] = set()
        self.closed: list[int] = []
        self.events: list[str] = []
        self.handles = iter(range(100, 1000))

    def create_mutex(self, name: str) -> tuple[int, bool]:
        existed = name in self.registry
        self.registry.setdefault(name, next(self.handles))
        self.events.append(f"mutex:{name}")
        return next(self.handles), existed

    def create_event(self, name: str) -> int:
        handle = self.registry.setdefault(name, next(self.handles))
        self.events.append(f"event:{name}")
        return handle

    def signal(self, handle: int) -> bool:
        self.signaled.add(handle)
        self.events.append("signal")
        return True

    def wait(self, handle: int, timeout_ms: int) -> bool | None:
        if self.fail_wait:
            return None
        if handle in self.signaled:
            self.signaled.discard(handle)
            return True
        threading.Event().wait(0.01)
        return False

    def allow_foreground(self) -> None:
        self.events.append("allow_foreground")

    def close(self, handle: int) -> None:
        self.closed.append(handle)


def test_other_platforms_have_no_instance_guard_or_permission_hook(monkeypatch, tmp_path):
    monkeypatch.setattr(_windows.sys, "platform", "linux")
    api = FakeInstanceApi()
    window = SimpleNamespace(events=SimpleNamespace(before_show=[]))

    instance = _windows.claim_desktop_instance(tmp_path, api=api)
    _windows.allow_server_microphone(window, lambda: None)

    assert instance is not None
    instance.listen(lambda _request: None)
    instance.close()
    assert api.events == []
    assert window.events.before_show == []


def test_instance_scope_is_stable_per_config_directory(tmp_path):
    first = _windows.instance_scope(tmp_path / "a")
    assert first == _windows.instance_scope(tmp_path / "a" / ".." / "a")
    assert first != _windows.instance_scope(tmp_path / "b")
    assert first.startswith("Local\\vBot.Desktop.")


def _handoff_file(config_directory: Path) -> Path:
    return config_directory / _windows.ACTIVATION_REQUEST_FILE_NAME


def _signal(api: FakeInstanceApi) -> None:
    api.signaled.add(
        next(handle for name, handle in api.registry.items() if name.endswith(".activate"))
    )


def test_second_launch_hands_its_request_to_the_first_and_releases_its_handles(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(_windows.sys, "platform", "win32")
    registry: dict[str, int] = {}
    first_api = FakeInstanceApi(registry)
    second_api = FakeInstanceApi(registry)
    third_api = FakeInstanceApi(registry)
    received: queue.Queue[object] = queue.Queue()

    first = _windows.claim_desktop_instance(tmp_path, api=first_api, clock=lambda: 1060.0)
    assert first is not None
    first.listen(received.put)
    second = _windows.claim_desktop_instance(
        tmp_path, request={"session": "session-1"}, api=second_api, clock=lambda: 1000.0
    )

    assert second is None
    assert second_api.events[-2:] == ["allow_foreground", "signal"]
    assert len(second_api.closed) == 2
    # The request is on disk before the running instance can wake.
    assert json.loads(_handoff_file(tmp_path).read_text(encoding="utf-8")) == {
        "created_at": 1000.0,
        "request": {"session": "session-1"},
    }
    # The shared event is one kernel object in both processes.
    first_api.signaled |= second_api.signaled
    assert received.get(timeout=2) == {"session": "session-1"}  # 60 s old: still fresh
    assert not _handoff_file(tmp_path).exists()

    # A launch without a request only brings the window to the front.
    assert _windows.claim_desktop_instance(tmp_path, api=third_api) is None
    first_api.signaled |= third_api.signaled
    assert received.get(timeout=2) is None
    first.close()
    assert len(first_api.closed) == 2
    first.close()
    assert len(first_api.closed) == 2


@pytest.mark.parametrize("released_after", [3, None], ids=["handed-over", "never-released"])
def test_a_restart_successor_hands_over_and_waits_for_the_guard(
    monkeypatch, tmp_path, released_after
):
    monkeypatch.setattr(_windows.sys, "platform", "win32")
    registry: dict[str, int] = {}
    first_api = FakeInstanceApi(registry)
    successor_api = FakeInstanceApi(registry)
    first = _windows.claim_desktop_instance(tmp_path, api=first_api)
    assert first is not None
    now = [0.0]
    pauses: list[float] = []

    def pause(seconds: float) -> None:
        pauses.append(seconds)
        now[0] += 1.0
        if released_after is not None and len(pauses) == released_after:
            # The predecessor exited; the last handle to its guard is gone.
            registry.pop(next(name for name in registry if name.endswith(".instance")))

    successor = _windows.claim_desktop_instance(
        tmp_path,
        handoff="n" * 32,
        api=successor_api,
        clock=lambda: 1000.0,
        monotonic=lambda: now[0],
        pause=pause,
    )

    assert json.loads(_handoff_file(tmp_path).read_text(encoding="utf-8")) == {
        "created_at": 1000.0,
        "request": {"handoff": "n" * 32},
    }
    assert "signal" in successor_api.events
    if released_after is None:
        assert successor is None
        assert now[0] >= _windows.HANDOFF_CLAIM_TIMEOUT_SECONDS
    else:
        assert successor is not None
        assert len(pauses) == released_after
        successor.close()
    first.close()


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        '["session-1"]',
        '{"created_at": 1000.0}',
        '{"created_at": true, "request": {"session": "session-1"}}',
        '{"created_at": 939.0, "request": {"session": "session-1"}}',
        '{"created_at": 1061.0, "request": {"session": "session-1"}}',
        json.dumps({"created_at": 10**400, "request": {"session": "session-1"}}),
    ],
    ids=[
        "not-json",
        "not-an-object",
        "no-request",
        "bad-timestamp",
        "stale",
        "from-the-future",
        "huge-timestamp",
    ],
)
def test_a_malformed_or_stale_request_only_brings_the_window_to_the_front(
    monkeypatch, tmp_path, content
):
    monkeypatch.setattr(_windows.sys, "platform", "win32")
    api = FakeInstanceApi()
    instance = _windows.claim_desktop_instance(tmp_path, api=api, clock=lambda: 1000.0)
    assert instance is not None
    received: queue.Queue[object] = queue.Queue()
    instance.listen(received.put)

    _handoff_file(tmp_path).write_text(content, encoding="utf-8")
    _signal(api)

    assert received.get(timeout=2) is None
    assert not _handoff_file(tmp_path).exists()
    instance.close()


def test_activation_failures_do_not_stop_the_listener(monkeypatch, tmp_path):
    monkeypatch.setattr(_windows.sys, "platform", "win32")
    api = FakeInstanceApi()
    instance = _windows.claim_desktop_instance(tmp_path, api=api)
    assert instance is not None
    first_call = threading.Event()
    second_call = threading.Event()

    def on_activate(_request: object) -> None:
        if not first_call.is_set():
            first_call.set()
            raise RuntimeError("window gone")
        second_call.set()

    instance.listen(on_activate)
    _signal(api)
    assert first_call.wait(timeout=2)
    _signal(api)

    assert second_call.wait(timeout=2)
    instance.close()


def test_failed_wait_ends_the_listener(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(_windows.sys, "platform", "win32")
    api = FakeInstanceApi(fail_wait=True)
    instance = _windows.claim_desktop_instance(tmp_path, api=api)
    assert instance is not None

    instance.listen(lambda _request: None)
    instance.close()

    assert any("waiting failed" in record.getMessage() for record in caplog.records)


def test_guard_creation_failure_keeps_the_launch_unguarded(monkeypatch, tmp_path):
    monkeypatch.setattr(_windows.sys, "platform", "win32")
    api = Mock()
    api.create_mutex.side_effect = OSError("denied")

    instance = _windows.claim_desktop_instance(tmp_path, api=api)

    assert isinstance(instance, _windows.DesktopInstance)
    instance.listen(lambda _request: None)
    instance.close()


# -- WebView2 browser arguments ------------------------------------------------


def test_trusted_origins_skip_loopback_and_are_sorted_and_unique():
    origins = _windows.trusted_http_origins(
        [
            ("192.168.1.20", 8420),
            ("localhost", 8420),
            ("127.0.0.1", 9000),
            ("127.5.0.1", 9000),
            ("vbot.localhost", 8420),
            ("::1", 8420),
            ("NAS.lan", 8420),
            ("nas.lan", 8420),
            ("fe80::1", 8420),
            ("web.lan", 80),
            ("bad host", 8420),
            ("evil<script>", 8420),
        ]
    )

    assert origins == (
        "http://192.168.1.20:8420",
        "http://[fe80::1]:8420",
        "http://nas.lan:8420",
        "http://web.lan",
    )


@pytest.mark.parametrize(
    ("existing", "origins", "expected"),
    [
        pytest.param(
            None,
            ["http://b.lan:8420", "http://a.lan:8420"],
            [
                "--autoplay-policy=no-user-gesture-required",
                "--unsafely-treat-insecure-origin-as-secure=http://a.lan:8420,http://b.lan:8420",
                "--disable-features=ElasticOverscroll",
            ],
            id="fixed-switches-and-sorted-origins",
        ),
        pytest.param(
            "",
            [],
            ["--autoplay-policy=no-user-gesture-required", "--disable-features=ElasticOverscroll"],
            id="no-origin-switch-without-origins",
        ),
        pytest.param(
            "--remote-debugging-port=9222 "
            "--unsafely-treat-insecure-origin-as-secure=http://c.lan:1,http://a.lan:8420 "
            "--disable-features=Translate --autoplay-policy=user-gesture-required",
            ["http://a.lan:8420", "http://b.lan:2"],
            [
                "--remote-debugging-port=9222",
                "--autoplay-policy=user-gesture-required",
                "--unsafely-treat-insecure-origin-as-secure=http://a.lan:8420,http://b.lan:2,http://c.lan:1",
                "--disable-features=Translate,ElasticOverscroll",
            ],
            id="merges-a-pre-existing-value",
        ),
    ],
)
def test_browser_arguments_combine_fixed_switches_origins_and_existing_values(
    existing, origins, expected
):
    assert _windows.build_browser_arguments(existing, origins).split() == expected


def test_apply_browser_arguments_exports_only_on_windows(monkeypatch):
    monkeypatch.setenv(_windows.WEBVIEW2_BROWSER_ARGUMENTS_ENV, "--lang=de")
    monkeypatch.setattr(_windows.sys, "platform", "linux")
    _windows.apply_browser_arguments(["http://a.lan:8420"])
    assert _windows.os.environ[_windows.WEBVIEW2_BROWSER_ARGUMENTS_ENV] == "--lang=de"
    assert _windows.webview_secure_origins([("a.lan", 8420)]) == ()

    monkeypatch.setattr(_windows.sys, "platform", "win32")
    _windows.apply_browser_arguments(["http://a.lan:8420"])
    value = _windows.os.environ[_windows.WEBVIEW2_BROWSER_ARGUMENTS_ENV]
    assert value.startswith("--lang=de --autoplay-policy=no-user-gesture-required")
    assert "--unsafely-treat-insecure-origin-as-secure=http://a.lan:8420" in value
    assert _windows.webview_secure_origins([("a.lan", 8420)]) == ("http://a.lan:8420",)


@pytest.mark.parametrize(
    ("url", "origin"),
    [
        ("http://192.168.1.20:8420/?accessor=desktop", "http://192.168.1.20:8420"),
        ("http://NAS.lan:80/app", "http://nas.lan"),
        ("https://vbot.example:443/", "https://vbot.example"),
        ("http://[fe80::1]:8420/", "http://[fe80::1]:8420"),
        ("about:blank", None),
        ("data:text/html,hi", None),
        ("http://bad:port/", None),
        ("", None),
        (None, None),
    ],
)
def test_url_origin_serializes_like_browsers(url, origin):
    assert _windows.url_origin(url) == origin


# -- WebView2 microphone permission --------------------------------------------


class _DotnetEvent:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, callback):
        self.handlers.append(callback)
        return self


def _permission_window(monkeypatch):
    monkeypatch.setattr(_windows.sys, "platform", "win32")
    core = SimpleNamespace(
        CoreWebView2PermissionKind=SimpleNamespace(Microphone="mic", Camera="camera"),
        CoreWebView2PermissionState=SimpleNamespace(Default="default", Allow="allow"),
    )
    monkeypatch.setattr(_windows.importlib, "import_module", lambda name: core)
    control = SimpleNamespace(CoreWebView2InitializationCompleted=_DotnetEvent())
    window = SimpleNamespace(events=SimpleNamespace(before_show=_DotnetEvent()))
    return window, control


def _attach_permission_hook(window, control, allowed):
    _windows.allow_server_microphone(window, allowed)
    window.native = SimpleNamespace(browser=SimpleNamespace(webview=control))
    window.events.before_show.handlers[0]()
    sender = SimpleNamespace(CoreWebView2=SimpleNamespace(PermissionRequested=_DotnetEvent()))
    control.CoreWebView2InitializationCompleted.handlers[0](sender, SimpleNamespace(IsSuccess=True))
    return sender.CoreWebView2.PermissionRequested.handlers[0]


def _permission_args(kind="mic", uri="http://192.168.1.20:8420/?accessor=desktop"):
    return SimpleNamespace(PermissionKind=kind, Uri=uri, State="default", SavesInProfile=True)


def test_connected_server_microphone_is_allowed_for_this_request_only(monkeypatch):
    window, control = _permission_window(monkeypatch)
    origin = ["http://192.168.1.20:8420"]
    handler = _attach_permission_hook(window, control, lambda: origin[0])
    sender = SimpleNamespace(Source=origin[0])

    allowed = _permission_args()
    handler(sender, allowed)
    assert (allowed.State, allowed.SavesInProfile) == ("allow", False)

    for args in (
        _permission_args(kind="camera"),
        _permission_args(uri="http://192.168.1.21:8420/"),
        _permission_args(uri="about:blank"),
    ):
        handler(sender, args)
        assert (args.State, args.SavesInProfile) == ("default", True)

    framed = _permission_args()
    handler(SimpleNamespace(Source="https://other.example"), framed)
    assert (framed.State, framed.SavesInProfile) == ("default", True)

    origin[0] = None
    other = _permission_args()
    handler(None, other)
    assert other.State == "default"


def test_permission_hook_tolerates_older_sdks_and_logs_failures_once(monkeypatch, caplog):
    window, control = _permission_window(monkeypatch)
    handler = _attach_permission_hook(window, control, lambda: "http://192.168.1.20:8420")

    class OldArgs:
        PermissionKind = "mic"
        Uri = "http://192.168.1.20:8420/"
        State = "default"

        @override
        def __setattr__(self, name, value):
            if name == "SavesInProfile":
                raise AttributeError(name)
            object.__setattr__(self, name, value)

    old = OldArgs()
    handler(SimpleNamespace(Source=old.Uri), old)
    assert old.State == "allow"

    broken = SimpleNamespace(PermissionKind="mic")  # no Uri
    handler(None, broken)
    handler(None, broken)
    assert sum("permission hook failed" in record.getMessage() for record in caplog.records) == 1


def test_permission_hook_attach_failure_never_breaks_startup(monkeypatch, caplog):
    window, _control = _permission_window(monkeypatch)
    _windows.allow_server_microphone(window, lambda: None)
    window.native = SimpleNamespace()  # no browser control

    window.events.before_show.handlers[0]()

    assert any("permission hook failed (attach)" in r.getMessage() for r in caplog.records)


# -- WebView2 zoom ---------------------------------------------------------------------


def test_the_desktop_owns_the_webview2_zoom(monkeypatch):
    monkeypatch.setattr(_windows.sys, "platform", "win32")
    gui_thread = []
    system = SimpleNamespace(Action=lambda callback: callback)
    monkeypatch.setattr(_windows.importlib, "import_module", lambda name: system)
    control = SimpleNamespace(
        CoreWebView2InitializationCompleted=_DotnetEvent(),
        CoreWebView2=SimpleNamespace(Settings=SimpleNamespace(IsZoomControlEnabled=True)),
        ZoomFactor=1.0,
        IsDisposed=False,
        BeginInvoke=gui_thread.append,
    )
    window = SimpleNamespace(
        events=SimpleNamespace(before_show=_DotnetEvent()),
        native=SimpleNamespace(browser=SimpleNamespace(webview=control)),
    )
    factor = [1.25]

    apply = _windows.bind_window_zoom(window, lambda: factor[0])
    assert apply is not None
    apply(1.5)  # before WebView2 exists: initialization applies the stored factor
    window.events.before_show.handlers[0]()
    control.CoreWebView2InitializationCompleted.handlers[0](
        control, SimpleNamespace(IsSuccess=True)
    )
    assert control.CoreWebView2.Settings.IsZoomControlEnabled is False
    assert control.ZoomFactor == 1.25
    assert gui_thread == []

    apply(0.9)
    assert control.ZoomFactor == 1.25  # only on the GUI thread
    gui_thread.pop()()
    assert control.ZoomFactor == 0.9
