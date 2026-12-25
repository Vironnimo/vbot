"""The pywebview ``js_api`` facade: capabilities, system actions, microphone, Voice, servers."""

from __future__ import annotations

import base64
import inspect
import json
import logging
import re
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import httpx
import pytest

from core.utils import process_flags
from desktop import access as desktop_access
from desktop import connection as desktop_connection
from desktop import page_permissions as desktop_page_permissions
from desktop._webview_bridge import DocumentBridge
from desktop.bridge import BridgeError, DesktopBridge, configure_bridge_logging
from desktop.connection import ConnectionController
from desktop.credentials import DeviceTokenStore
from desktop.execution import Authorization, ComputerSharing
from desktop.page_events import PageEventDispatcher
from desktop.page_permissions import PagePermissions
from desktop.probe import DesktopProbeResult, DesktopTarget
from desktop.quick_chat.settings import QuickChatSettings
from desktop.restart import RestartError
from desktop.speech.microphone import MicrophoneService
from desktop.system_actions import DesktopSystemActions
from desktop.wakeword.config import VoiceConfigError
from desktop.wakeword.contracts import VoiceControlError
from desktop.wakeword.controller import VoiceController
from desktop.wakeword.engine import MAX_CUSTOM_WAKEWORD_MODEL_BYTES, WakewordModelError
from tests.desktop.access_test_support import (
    LOCAL_TOKEN,
    FakeAccessServer,
    build_access,
    write_local_token,
)

VOICE_METHODS = {
    "addWakewordModel",
    "cancelWakewordModelDownload",
    "getVoiceStatus",
    "setVoiceEnabled",
    "updateVoiceConfig",
    "listWakewordModels",
    "importWakewordModel",
    "deleteWakewordModel",
    "retryVoice",
    "stopVoiceRecording",
    "startVoiceCalibration",
    "restartVoiceCalibration",
    "stopVoiceCalibration",
}


MICROPHONE_METHODS = {
    "getMicrophone",
    "setMicrophone",
    "listMicrophones",
    "getAudioDucking",
    "setAudioDucking",
    "setPageRecording",
}
OWN_SERVER = "https://own.example.com"


class FakeVoice:
    """Records the owner's calls and returns a marker per method (or raises ``error``)."""

    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.error = error

    def model_label(self, _model_id: str) -> str:
        if self.error is not None:
            raise self.error
        return "Computer"

    def __getattr__(self, name: str) -> Any:
        def call(*args: Any) -> Any:
            self.calls.append((name, args))
            if self.error is not None:
                raise self.error
            return {"from": name}

        return call


class FakeHotkey:
    def __init__(self, *, supported: bool = True) -> None:
        self.supported = supported
        self.updates: list[Any] = []

    def status(self) -> dict[str, Any]:
        return {"supported": self.supported, "enabled": False, "hotkey": None, "error_code": None}

    def update(self, changes: Any) -> dict[str, Any]:
        self.updates.append(changes)
        return {**self.status(), "enabled": True}


def _page_permissions(
    url: Callable[[], str | None] = lambda: OWN_SERVER,
    confirm: Callable[[str, str], bool] = lambda _title, _message: False,
) -> PagePermissions:
    """Permissions for the loaded page at ``url``; the installation's own server is OWN_SERVER."""
    permissions = PagePermissions(
        page_url=url, own_server=lambda page: page == OWN_SERVER, confirm=confirm
    )
    permissions.page_loaded()
    return permissions


def _bridge(*, error: Exception | None = None, **kwargs: Any) -> tuple[DesktopBridge, FakeVoice]:
    """A bridge whose page is the installation's own server's, unless ``permissions`` say."""
    voice = FakeVoice(error)
    kwargs.setdefault("microphone", cast(MicrophoneService, FakeVoice()))
    kwargs.setdefault("permissions", _page_permissions())
    return DesktopBridge(voice=cast(VoiceController, voice), **kwargs), voice


# -- Exposure and capabilities -----------------------------------------------------


def test_pywebview_sees_only_the_bridge_methods() -> None:
    bridge, _ = _bridge()

    public_attributes = [name for name in vars(bridge) if not name.startswith("_")]
    public_methods = {
        name for name, member in inspect.getmembers(bridge, callable) if not name.startswith("_")
    }

    assert public_attributes == []
    assert public_methods == VOICE_METHODS | MICROPHONE_METHODS | {
        "getDesktopCapabilities",
        "setClipboardText",
        "getClipboardText",
        "openExternalUrl",
        "showInExplorer",
        "startClaudeCodeLogin",
        "getLiveHotkey",
        "setLiveHotkey",
        "getQuickChat",
        "setQuickChat",
        "renameQuickChatAgent",
        "getDictation",
        "setDictation",
        "setTaskbarBadge",
        "getZoom",
        "setZoom",
        "connect",
        "startPairing",
        "listServers",
        "addServer",
        "removeServer",
        "selectServer",
        "cancelPairing",
        "forgetSignIn",
        "getDesktopUpdate",
        "restartDesktop",
        "getComputerSharing",
        "setComputerSharing",
        "reloadDesktopExtensions",
    }


def test_claude_code_login_is_available_only_to_the_live_page_of_the_local_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = "http://127.0.0.1:8420"
    page = [origin]
    permissions = _page_permissions(lambda: page[0])
    server = FakeAccessServer()
    server.scripted["/api/rpc"] = [
        httpx.Response(200, json={"ok": True, "result": {"started": True}})
    ]
    data_dir = tmp_path / "data"
    write_local_token(data_dir, 8420)
    access = build_access(server, tmp_path, server_data_dir=data_dir)
    monkeypatch.setattr(desktop_access, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(process_flags, "windows_process_session_id", lambda _pid: 3)
    bridge, _ = _bridge(permissions=permissions, claude_code_access=access)

    assert bridge.getDesktopCapabilities()["claudeCodeLogin"] is True
    assert bridge.startClaudeCodeLogin() == {"started": True}
    assert server.calls("provider.claude_code_login") == [{"desktop_session_id": 3}]
    assert server.bearers() == [f"Bearer {LOCAL_TOKEN}"]

    with permissions.document(origin, lambda: False):
        assert bridge.getDesktopCapabilities()["claudeCodeLogin"] is False
        with pytest.raises(BridgeError, match="^claude_code_login_unavailable$"):
            bridge.startClaudeCodeLogin()

    page[0] = "https://remote.example.com"
    permissions.page_loaded()
    assert bridge.getDesktopCapabilities()["claudeCodeLogin"] is False
    with pytest.raises(BridgeError, match="^claude_code_login_unavailable$"):
        bridge.startClaudeCodeLogin()
    assert len(server.requests) == 1


def test_native_bridge_binds_calls_and_replies_to_the_selected_document() -> None:
    page = [OWN_SERVER]
    permissions = _page_permissions(lambda: page[0])
    ducking = FakeDucking()
    bridge, voice = _bridge(permissions=permissions, ducking=ducking)
    transport = DocumentBridge(bridge, permissions, lambda: page[0])
    replies: list[str] = []
    returned = threading.Event()

    class Window:
        def get_current_url(self) -> str:
            return page[0]

        def run_js(self, script: str) -> None:
            replies.append(script)
            returned.set()

    window = Window()
    script = transport.prepare(OWN_SERVER + "/chat")
    key = re.search(r'const key = "([0-9a-f]{64})"', script)
    assert key is not None
    args: list[Any] = [key[1], {"active_model_ids": []}]
    transport.dispatch(window, "updateVoiceConfig", args, "1", source=OWN_SERVER)
    assert returned.wait(1)
    assert voice.calls == [("update_config", ({"active_model_ids": []},))]
    assert OWN_SERVER in replies[0] and key[1] in replies[0]
    returned.clear()
    transport.dispatch(window, "setPageRecording", [key[1], True], "2", source=OWN_SERVER)
    assert returned.wait(1)
    assert ducking.calls == [("page", True)]
    returned.clear()
    transport.dispatch(window, "updateVoiceConfig", args, "2", source="https://elsewhere.test")
    transport.invalidate()
    # The navigation can stall after losing the credential and never load a new page.
    assert ducking.calls == [("page", True), ("page", False)]
    transport.dispatch(window, "updateVoiceConfig", args, "3", source=OWN_SERVER)
    assert transport.prepare("https://elsewhere.test/chat") == ""
    assert len(voice.calls) == 1
    assert len(replies) == 2


def test_a_server_switch_does_not_activate_after_its_document_leaves(tmp_path: Path) -> None:
    current = True
    permissions = _page_permissions(lambda: OWN_SERVER)
    destinations: list[str] = []

    def probe(target: DesktopTarget) -> DesktopProbeResult:
        nonlocal current
        if target.url != OWN_SERVER + "/":
            # The calling document leaves before the probe returns.
            current = False
        return DesktopProbeResult(status="webui_available", target=target)

    controller = ConnectionController(settings_file=tmp_path / "settings.json", probe=probe)
    controller.set_active_server_listener(destinations.append)
    controller.prepare_connect(OWN_SERVER, None)
    bridge, _ = _bridge(connection=controller, permissions=permissions)

    with permissions.document(OWN_SERVER, lambda: current):
        result = bridge.selectServer("pi.lan", 9000)

    assert result["status"] == "server_switch_cancelled"
    assert "url" not in result
    assert [server.address.origin for server in controller.list_servers()] == [OWN_SERVER]
    assert controller.active_server_url() == OWN_SERVER + "/"
    assert destinations == [OWN_SERVER + "/"]


def test_pywebview_reads_the_real_parameter_names() -> None:
    bridge, _ = _bridge()

    # pywebview generates the JavaScript stubs from ``getfullargspec(...).args[1:]``.
    assert inspect.getfullargspec(bridge.importWakewordModel).args[1:] == [
        "filename",
        "content_base64",
    ]
    assert inspect.getfullargspec(bridge.addServer).args[1:] == ["host", "port", "label"]
    assert inspect.getfullargspec(bridge.connect).args[1:] == ["host", "port", "screen"]
    assert inspect.getfullargspec(bridge.startPairing).args[1:] == [
        "host",
        "port",
        "name",
        "screen",
    ]


# -- Error contract --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "code", "logged"),
    [
        (
            VoiceConfigError("Sensitivity must be a number", field="model_sensitivities"),
            "voice_config_invalid",
            "field=model_sensitivities): Sensitivity must be a number",
        ),
        (
            WakewordModelError("Deactivate it first.", error_code="wakeword_model_active"),
            "wakeword_model_active",
            "Deactivate it first.",
        ),
        (
            VoiceControlError("No calibration is running.", error_code="calibration_inactive"),
            "calibration_inactive",
            "No calibration is running.",
        ),
    ],
)
def test_a_known_failure_rejects_with_exactly_its_error_code(
    error: Exception, code: str, logged: str, caplog: pytest.LogCaptureFixture
) -> None:
    bridge, _ = _bridge(error=error)

    with (
        caplog.at_level(logging.WARNING, logger="vbot.desktop.bridge"),
        pytest.raises(BridgeError) as rejected,
    ):
        bridge.updateVoiceConfig({"echo_cancellation": True})

    assert str(rejected.value) == code
    assert rejected.value.__cause__ is error
    assert f"Desktop bridge updateVoiceConfig failed (error_code={code}" in caplog.text
    assert logged in caplog.text


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (OSError("disk full"), "disk full"),
        (RuntimeError("timeout"), "The Desktop could not complete retryVoice"),
    ],
    ids=["keeps-its-message", "never-looks-like-an-error-code"],
)
def test_an_unexpected_failure_logs_its_traceback_and_rejects_without_an_error_code(
    error: Exception, message: str, caplog: pytest.LogCaptureFixture
) -> None:
    bridge, _ = _bridge(error=error)

    with (
        caplog.at_level(logging.ERROR, logger="vbot.desktop.bridge"),
        pytest.raises(type(error)) as rejected,
    ):
        bridge.retryVoice()

    assert str(rejected.value) == message
    assert caplog.records[-1].exc_info is not None


@pytest.mark.parametrize(
    "error", [VoiceControlError("Unavailable", error_code="unavailable"), OSError("disk full")]
)
def test_pywebview_does_not_repeat_a_bridge_failure(
    error: Exception, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    native = logging.getLogger("pywebview")
    monkeypatch.setattr(native, "filters", [])
    configure_bridge_logging()
    bridge, _ = _bridge(error=error)
    with caplog.at_level(logging.WARNING):
        try:
            bridge.retryVoice()
        except Exception:
            native.error("Native bridge traceback")
        native.error("Unrelated native failure")
    assert len([record for record in caplog.records if record.name == "vbot.desktop.bridge"]) == 1
    assert [record.getMessage() for record in caplog.records if record.name == "pywebview"] == [
        "Unrelated native failure"
    ]


@pytest.mark.parametrize(
    ("hotkey", "available"),
    [(FakeHotkey(), True), (None, False), (FakeHotkey(supported=False), False)],
    ids=["supported-shortcuts", "no-shortcuts", "unsupported-shortcuts"],
)
def test_capabilities_announce_the_voice_bridge_version_and_optional_services(
    hotkey: FakeHotkey | None, available: bool
) -> None:
    bridge, _ = _bridge(
        live_hotkey=hotkey,
        dictation=hotkey,
        quick_chat=hotkey,
        zoom=hotkey,
        taskbar_badge=hotkey,
        secure_origins=("http://a.lan:8420", "http://pi.lan:9000"),
        permissions=_page_permissions(lambda: "http://pi.lan:9000"),
    )

    assert bridge.getDesktopCapabilities() == {
        "wakeword": True,
        "voiceApi": 4,
        "serverSelection": True,
        "contextMenu": True,
        "showInExplorer": False,
        "microphone": True,
        "audioDucking": False,
        "liveHotkey": available,
        "dictation": available,
        "quickChat": available,
        "quickChatRenameGuard": True,
        "zoom": available,
        "taskbarBadge": available,
        "secureOrigins": ["http://pi.lan:9000"],
        "restart": False,
        "signIn": False,
        "computerSharing": False,
        "claudeCodeLogin": False,
    }


class FakeRestart:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.restarts = 0

    def status(self) -> dict[str, bool]:
        return {"pending": True, "restarting": False, "failed": False}

    def restart(self) -> None:
        self.restarts += 1
        if self.error is not None:
            raise self.error


def test_the_update_restart_is_offered_only_by_a_packaged_desktop() -> None:
    source, _ = _bridge()
    assert source.getDesktopUpdate() == {"pending": False, "restarting": False, "failed": False}
    with pytest.raises(BridgeError, match="^restart_unavailable$"):
        source.restartDesktop()

    restart = FakeRestart()
    packaged, _ = _bridge(restart=restart)
    assert packaged.getDesktopCapabilities()["restart"] is True
    assert packaged.getDesktopUpdate() == restart.status()
    assert packaged.restartDesktop() == {"accepted": True}
    assert restart.restarts == 1

    current, _ = _bridge(
        restart=FakeRestart(RestartError("current", error_code="no_update_pending"))
    )
    with pytest.raises(BridgeError, match="^no_update_pending$"):
        current.restartDesktop()


def test_system_actions_validate_and_delegate() -> None:
    copied: list[str] = []
    opened: list[str] = []

    def open_url(url: str) -> bool:
        opened.append(url)
        return True

    bridge, _ = _bridge(
        system_actions=DesktopSystemActions(
            clipboard_writer=copied.append,
            clipboard_reader=lambda: "paste me",
            external_url_opener=open_url,
        )
    )

    assert bridge.setClipboardText("copy me") == {"copied": True}
    assert bridge.getClipboardText() == "paste me"
    assert bridge.openExternalUrl("https://example.com/path?q=1") == {"opened": True}
    assert copied == ["copy me"]
    assert opened == ["https://example.com/path?q=1"]


def test_explorer_only_accepts_the_current_windows_installation_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = "http://127.0.0.1:8420"
    data_dir = tmp_path / "data"
    access = build_access(FakeAccessServer(), tmp_path, server_data_dir=data_dir)
    permissions = PagePermissions(
        page_url=lambda: origin, own_server=access.is_installation_server, confirm=lambda *_: True
    )
    permissions.page_loaded()
    actions = Mock(spec=DesktopSystemActions)
    bridge, _ = _bridge(permissions=permissions, system_actions=actions)
    path = r"C:\clips\Willkommen.mp4"

    def refused() -> None:
        assert bridge.getDesktopCapabilities()["showInExplorer"] is False
        with pytest.raises(BridgeError, match="^show_in_explorer_unavailable$"):
            bridge.showInExplorer(path)

    monkeypatch.setattr(desktop_page_permissions, "sys", SimpleNamespace(platform="win32"))
    refused()  # Loopback alone cannot establish which computer owns this file.
    write_local_token(data_dir, 8420)
    with permissions.document(origin, lambda: False):
        refused()
    remote = "https://other.example"
    with permissions.document(remote, lambda: True, page_url=lambda: remote):
        refused()
    actions.show_in_explorer.assert_not_called()

    assert bridge.getDesktopCapabilities()["showInExplorer"] is True
    assert bridge.showInExplorer(path) == {"opened": True}
    assert actions.show_in_explorer.call_args.args == (path,)
    actions.show_in_explorer.side_effect = OSError(path)
    with pytest.raises(BridgeError, match="^show_in_explorer_failed$"):
        bridge.showInExplorer(path)


@pytest.mark.parametrize("action", ["copy", "listen"])
@pytest.mark.parametrize("consent", ["approved", "declined", "navigated"])
def test_remote_page_needs_current_native_consent_for_clipboard_write_or_listening(
    action: str, consent: str
) -> None:
    page = ["https://other.example.com"]
    questions: list[str] = []
    copied: list[str] = []

    def confirm(_title: str, message: str) -> bool:
        questions.append(message)
        if consent == "navigated":
            page[0] = OWN_SERVER
            permissions.page_loaded()
        return consent != "declined"

    permissions = _page_permissions(lambda: page[0], confirm)
    bridge, voice = _bridge(
        permissions=permissions,
        system_actions=DesktopSystemActions(clipboard_writer=copied.append),
    )

    def invoke() -> None:
        if action == "copy":
            bridge.setClipboardText("selected text")
        else:
            bridge.setVoiceEnabled(True)

    if consent == "approved":
        invoke()
        assert copied == (["selected text"] if action == "copy" else [])
        assert voice.calls == ([("set_enabled", (True,))] if action == "listen" else [])
    else:
        with pytest.raises(BridgeError, match="^declined$"):
            invoke()
        assert not copied and not voice.calls
    assert len(questions) == 1
    assert "https://other.example.com" in questions[0]
    if action == "listen":
        bridge.setVoiceEnabled(False)
        assert voice.calls[-1] == ("set_enabled", (False,))
        assert len(questions) == 1


@pytest.mark.parametrize(
    ("method", "value"),
    [
        ("setDictation", {"enabled": True}),
        ("setQuickChat", {"hover": True}),
        ("setLiveHotkey", {"enabled": True}),
        ("setMicrophone", {"device": "default"}),
        ("setAudioDucking", {"enabled": False}),
        ("deleteWakewordModel", "custom/old"),
        ("updateVoiceConfig", {"active_model_ids": []}),
        ("listServers", None),
    ],
)
def test_a_remote_page_cannot_silently_change_native_settings(method: str, value: Any) -> None:
    remote = _page_permissions(lambda: "https://remote.example")
    owner = FakeVoice()
    bridge, voice = _bridge(
        permissions=remote,
        microphone=owner,
        ducking=owner,
        live_hotkey=owner,
        dictation=owner,
        quick_chat=owner,
        connection=owner,
    )
    with pytest.raises(BridgeError, match="^declined$"):
        getattr(bridge, method)(*(() if value is None else (value,)))
    assert not owner.calls and not voice.calls


# -- Microphone --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "args", "service_method"),
    [
        ("getMicrophone", (), "status"),
        ("setMicrophone", ({"echo_cancellation": False},), "update"),
        ("listMicrophones", (), "list_devices"),
    ],
)
def test_microphone_methods_delegate_to_the_service(
    method: str, args: tuple[Any, ...], service_method: str
) -> None:
    microphone = FakeVoice()
    bridge, _ = _bridge(microphone=cast(MicrophoneService, microphone))

    result = getattr(bridge, method)(*args)

    assert result == {"from": service_method}
    assert microphone.calls == [(service_method, args)]


class FakeDucking:
    def __init__(self, *, supported: bool = True, enabled: bool = True) -> None:
        self.supported = supported
        self.enabled = enabled
        self.calls: list[tuple[str, Any]] = []

    def status(self) -> dict[str, Any]:
        return {"supported": self.supported, "enabled": self.enabled, "level": 0.25}

    def update(self, changes: Any) -> dict[str, Any]:
        self.calls.append(("update", changes))
        return {**self.status(), "level": 0.4}

    def set_page_recording(
        self, recording: bool, *, current: Callable[[], bool] | None = None
    ) -> None:
        if (current is None or current()) and (not recording or self.enabled):
            self.calls.append(("page", recording))


@pytest.fixture
def pending_audio_consent(monkeypatch: pytest.MonkeyPatch) -> list[Callable[[], None]]:
    """Run a scheduled native confirmation explicitly so tests need no GUI or waits."""
    pending: list[Callable[[], None]] = []

    def worker(
        *, target: Callable[[str], None], args: tuple[str], **_options: Any
    ) -> SimpleNamespace:
        return SimpleNamespace(start=lambda: pending.append(lambda: target(*args)))

    monkeypatch.setattr(
        desktop_page_permissions, "threading", SimpleNamespace(Lock=threading.Lock, Thread=worker)
    )
    return pending


def test_audio_ducking_is_offered_where_the_desktop_can_lower_other_apps() -> None:
    ducking = FakeDucking()
    bridge, _ = _bridge(ducking=ducking)

    assert bridge.getDesktopCapabilities()["audioDucking"] is True
    assert bridge.getAudioDucking() == {"supported": True, "enabled": True, "level": 0.25}
    assert bridge.setAudioDucking({"level": 0.4})["level"] == 0.4
    assert bridge.setPageRecording(True) == {"recording": True}
    with pytest.raises(BridgeError, match="^page_recording_invalid$"):
        bridge.setPageRecording("yes")
    assert ducking.calls == [("update", {"level": 0.4}), ("page", True)]

    unsupported, _ = _bridge(ducking=FakeDucking(supported=False))
    assert unsupported.getDesktopCapabilities()["audioDucking"] is False
    absent, _ = _bridge()
    assert absent.setPageRecording(False) == {"recording": False}
    with pytest.raises(BridgeError, match="^audio_ducking_unavailable$"):
        absent.getAudioDucking()


@pytest.mark.parametrize("allowed", [True, False])
def test_remote_page_audio_ducking_asks_once_per_origin(
    pending_audio_consent: list[Callable[[], None]], allowed: bool
) -> None:
    page = ["https://first.example"]
    asked: list[tuple[str, str]] = []

    def confirm(title: str, message: str) -> bool:
        asked.append((title, message))
        return allowed

    permissions = _page_permissions(lambda: page[0], confirm)
    ducking = FakeDucking()
    bridge, _ = _bridge(ducking=ducking, permissions=permissions)

    assert bridge.setPageRecording(True) == {"recording": True}
    bridge.setPageRecording(True)
    assert not ducking.calls
    assert len(pending_audio_consent) == 1
    pending_audio_consent.pop()()
    assert ducking.calls == ([("page", True)] if allowed else [])
    assert len(asked) == 1
    assert page[0] in asked[0][1]

    bridge.setPageRecording(False)
    bridge.setPageRecording(True)
    assert not pending_audio_consent
    assert ducking.calls[-1] == ("page", allowed)

    page[0] = "https://second.example"
    permissions.page_loaded()
    ducking.calls.clear()
    bridge.setPageRecording(True)
    assert not ducking.calls
    pending_audio_consent.pop()()
    assert len(asked) == 2
    assert page[0] in asked[1][1]


@pytest.mark.parametrize("event", ["stop", "restart", "navigation", "disable"])
def test_consent_tracks_the_latest_recording_while_the_dialog_is_open(
    pending_audio_consent: list[Callable[[], None]], event: str
) -> None:
    origin = "https://remote.example"
    document_current = True
    ducking = FakeDucking()

    def confirm(_title: str, _message: str) -> bool:
        nonlocal document_current
        if event in {"stop", "restart"}:
            with permissions.document(origin, lambda: document_current):
                bridge.setPageRecording(False)
                if event == "restart":
                    bridge.setPageRecording(True)
        elif event == "navigation":
            # A new document at the same URL still invalidates the old credential.
            document_current = False
        else:
            ducking.enabled = False
        return True

    permissions = _page_permissions(lambda: origin, confirm)
    bridge, _ = _bridge(ducking=ducking, permissions=permissions)

    with permissions.document(origin, lambda: document_current):
        bridge.setPageRecording(True)
    pending_audio_consent.pop()()

    expected = {
        "stop": [("page", False)],
        "restart": [("page", False), ("page", True)],
        "navigation": [],
        "disable": [],
    }
    assert ducking.calls == expected[event]
    assert not pending_audio_consent


@pytest.mark.parametrize(("supported", "enabled"), [(False, True), (True, False)])
def test_unavailable_page_ducking_skips_consent_and_does_not_open_a_hold(
    pending_audio_consent: list[Callable[[], None]], supported: bool, enabled: bool
) -> None:
    permissions = _page_permissions(lambda: "https://remote.example")
    ducking = FakeDucking(supported=supported, enabled=enabled)
    bridge, _ = _bridge(ducking=ducking, permissions=permissions)

    bridge.setPageRecording(True)
    ducking.enabled = True

    assert not pending_audio_consent
    assert not ducking.calls


# -- Voice -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "args", "controller_method"),
    [
        ("getVoiceStatus", (), "status"),
        ("setVoiceEnabled", (True,), "set_enabled"),
        ("updateVoiceConfig", ({"default_session_behavior": "new"},), "update_config"),
        ("listWakewordModels", (), "list_models"),
        ("deleteWakewordModel", ("custom/computer",), "delete_model"),
        ("retryVoice", (), "retry"),
        ("cancelWakewordModelDownload", (), "cancel_model_download"),
        ("stopVoiceRecording", (), "stop_recording"),
        ("startVoiceCalibration", ("builtin/okay_nabu",), "start_calibration"),
        ("restartVoiceCalibration", (), "restart_calibration"),
        ("stopVoiceCalibration", (), "stop_calibration"),
    ],
)
def test_voice_methods_delegate_to_the_controller(
    method: str, args: tuple[Any, ...], controller_method: str
) -> None:
    bridge, voice = _bridge()

    result = getattr(bridge, method)(*args)

    assert result == {"from": controller_method}
    assert voice.calls == [(controller_method, args)]


def test_model_import_decodes_the_base64_content() -> None:
    bridge, voice = _bridge()

    result = bridge.importWakewordModel(
        "computer.tflite", base64.b64encode(b"tflite-model").decode("ascii")
    )

    assert result == {"from": "import_model"}
    assert voice.calls == [("import_model", ("computer.tflite", b"tflite-model"))]


@pytest.mark.parametrize("allowed", [False, True])
def test_catalog_install_asks_before_downloading_for_another_servers_page(allowed: bool) -> None:
    questions: list[str] = []

    def confirm(_title: str, message: str) -> bool:
        questions.append(message)
        return allowed

    bridge, voice = _bridge(
        permissions=_page_permissions(lambda: "https://other.example.com", confirm)
    )
    if allowed:
        assert bridge.addWakewordModel("catalog/computer") == {"from": "add_model"}
        assert voice.calls == [("add_model", ("catalog/computer",))]
    else:
        with pytest.raises(BridgeError, match="^declined$"):
            bridge.addWakewordModel("catalog/computer")
        assert voice.calls == []
    assert len(questions) == 1
    assert "Computer" in questions[0] and "https://other.example.com" in questions[0]


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        (None, "AAAA"),
        ("model.tflite", None),
        ("model.tflite", "not base64!"),
        ("model.tflite", "A" * (4 * ((MAX_CUSTOM_WAKEWORD_MODEL_BYTES + 2) // 3) + 4)),
    ],
    ids=["filename", "content-type", "invalid-base64", "oversized"],
)
def test_model_import_rejects_invalid_content_before_the_controller(
    filename: Any, content: Any
) -> None:
    bridge, voice = _bridge()

    with pytest.raises(BridgeError, match="^wakeword_model_invalid$") as rejected:
        bridge.importWakewordModel(filename, content)
    assert isinstance(rejected.value.__cause__, WakewordModelError)
    assert voice.calls == []


def test_voice_methods_reach_a_real_controller(tmp_path: Path) -> None:
    page_events = PageEventDispatcher()
    microphone = MicrophoneService(settings_path=tmp_path / "settings.json")
    voice = VoiceController(
        settings_path=tmp_path / "settings.json",
        microphone=microphone,
        server_url="",
        sink=page_events,
        live_requests=page_events.request_live,
    )
    bridge = DesktopBridge(voice=voice, microphone=microphone)
    try:
        assert bridge.getVoiceStatus()["state"] == "off"
        assert bridge.setVoiceEnabled(False) == {"enabled": False, "error_code": None}
    finally:
        voice.close()
        page_events.close()


# -- Live voice hotkey and Desktop dictation -----------------------------------------


@pytest.mark.parametrize(
    ("owner", "get", "set"),
    [
        ("live_hotkey", "getLiveHotkey", "setLiveHotkey"),
        ("dictation", "getDictation", "setDictation"),
    ],
)
def test_shortcut_methods_delegate(owner: str, get: str, set: str) -> None:
    hotkey = FakeHotkey()
    bridge, _ = _bridge(**{owner: cast(Any, hotkey)})

    assert getattr(bridge, get)()["supported"] is True
    assert getattr(bridge, set)({"enabled": True})["enabled"] is True
    assert hotkey.updates == [{"enabled": True}]


def test_quick_chat_settings_stay_with_the_authorized_server(tmp_path: Path) -> None:
    remote = "https://remote.example"
    settings = QuickChatSettings(
        settings_path=tmp_path / "settings.json",
        supported=True,
        on_change=lambda: None,
        on_request=lambda *_: None,
    )
    settings.set_server_url(remote)
    switch = False

    def confirm(_title: str, _message: str) -> bool:
        if switch:
            settings.set_server_url(OWN_SERVER)
        return True

    permissions = _page_permissions(lambda: remote, confirm)
    bridge, _ = _bridge(permissions=permissions, quick_chat=settings)
    assert bridge.getQuickChat()["enabled"] is False
    status = bridge.setQuickChat({"agent": "alex", "enabled": True})
    assert status["enabled"] and status["agent"] == "alex"
    switch = True
    with pytest.raises(BridgeError, match="^quick_chat_server_changed$"):
        bridge.setQuickChat({"agent": "sam"})
    with pytest.raises(BridgeError, match="^quick_chat_server_changed$"):
        bridge.getQuickChat()
    assert settings.status()["agent"] == ""
    settings.set_server_url(remote)
    assert bridge.getQuickChat() == status


def test_quick_chat_rename_confirms_only_the_affected_agent_and_keeps_fixed_session(
    tmp_path: Path,
) -> None:
    remote = "https://remote.example"
    settings = QuickChatSettings(
        settings_path=tmp_path / "settings.json",
        supported=True,
        on_change=lambda: None,
        on_request=lambda *_: None,
    )
    settings.set_server_url(remote)
    baseline = settings.update(
        {"agent": "alex", "mode": "fixed", "session": "home", "hover": True},
        expected_origin=remote,
    )
    prompts = 0

    def confirm(_title: str, _message: str) -> bool:
        nonlocal prompts
        prompts += 1
        if prompts == 2:
            settings.update({"session": "other"}, expected_origin=remote)
        return prompts > 1

    bridge, _ = _bridge(permissions=_page_permissions(lambda: remote, confirm), quick_chat=settings)
    assert bridge.renameQuickChatAgent("unrelated", "new") is None
    assert bridge.renameQuickChatAgent("alex", "sam", ["home"]) is None
    assert prompts == 0
    with pytest.raises(BridgeError, match="^declined$"):
        bridge.renameQuickChatAgent("alex", "sam")
    assert bridge.getQuickChat() == baseline
    assert bridge.renameQuickChatAgent("alex", "sam", ["other"]) is None
    assert bridge.getQuickChat() == {**baseline, "session": "other"}
    settings.update({"session": "home"}, expected_origin=remote)
    assert bridge.renameQuickChatAgent("alex", "sam") == {**baseline, "agent": "sam"}
    assert bridge.renameQuickChatAgent("alex", "sam") is None
    assert prompts == 3
    settings.set_server_url(OWN_SERVER)
    settings.set_server_url(remote)
    assert bridge.getQuickChat() == {**baseline, "agent": "sam"}


# -- Server selection ------------------------------------------------------------------


def _server_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str = "webui_available",
    **kwargs: Any,
) -> tuple[DesktopBridge, list[tuple[str, int]], ConnectionController]:
    """A bridge over a real connection controller whose probe records its targets."""

    monkeypatch.setattr(desktop_connection, "uuid4", lambda: SimpleNamespace(hex="s1"))
    probed: list[tuple[str, int]] = []

    def probe(target: DesktopTarget) -> DesktopProbeResult:
        if target.configuration_error is not None:
            return DesktopProbeResult(status="invalid_target", target=target)
        probed.append((target.host, target.port))
        return DesktopProbeResult(status=status, target=target)

    controller = ConnectionController(settings_file=tmp_path / "settings.json", probe=probe)
    bridge, _ = _bridge(connection=controller, **kwargs)
    return bridge, probed, controller


@pytest.mark.parametrize("method", ["connect", "selectServer"])
def test_connecting_returns_the_prepared_result_for_javascript_navigation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    bridge, probed, controller = _server_bridge(tmp_path, monkeypatch)
    failing, failing_probed, failing_controller = _server_bridge(
        tmp_path / "failing", monkeypatch, "server_unreachable"
    )

    def call(target: DesktopBridge, owner: ConnectionController) -> dict[str, Any]:
        # The connection screen sends its key with connect.
        screen = (owner.screen_key,) if method == "connect" else ()
        result: dict[str, Any] = getattr(target, method)("pi.lan", 9000, *screen)
        return result

    assert call(bridge, controller) == {
        "status": "webui_available",
        "url": "http://pi.lan:9000/?accessor=desktop&desktop_session=s1",
    }
    assert probed == [("pi.lan", 9000)]
    failure = call(failing, failing_controller)
    assert set(failure) == {"status", "error_title", "error_body"}
    assert failure["status"] == "server_unreachable"
    # A connect the user starts fails at once; only the launch connect waits.
    assert failing_probed == [("pi.lan", 9000)]


@pytest.mark.parametrize(
    ("port", "probed_port"),
    [
        ("9000", 9000),
        (" 9000 ", 9000),
        (9000, 9000),
        (True, None),
        ("443.9", None),
        ("not-a-port", None),
    ],
)
def test_only_integers_and_integer_text_reach_the_server_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, port: Any, probed_port: int | None
) -> None:
    bridge, probed, _ = _server_bridge(tmp_path, monkeypatch)

    result = bridge.selectServer("pi.lan", port)

    if probed_port is None:
        assert probed == []
        assert result["status"] == "invalid_target"
    else:
        assert probed == [("pi.lan", probed_port)]


class FakeSignInConnection:
    """The sign-in part of the connection delegate, recording what the bridge asks."""

    SCREEN = "screen-key"

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def is_screen(self, key: Any) -> bool:
        return isinstance(key, str) and key == self.SCREEN

    def prepare_connect(
        self,
        host: str,
        port: Any,
        label: str | None = None,
        *,
        on_screen: bool = False,
        document_is_current: Callable[[], bool] | None = None,
    ) -> SimpleNamespace:
        self.calls.append(("prepare_connect", host, port, on_screen))
        return SimpleNamespace(
            to_bridge_payload=lambda: {"status": "pairing_required", "offer": {"name": "PC"}}
        )

    def start_pairing(self, host: str, port: Any, name: Any = None) -> SimpleNamespace:
        self.calls.append(("start_pairing", host, port, name))
        return SimpleNamespace(
            to_bridge_payload=lambda: {"status": "pairing_required", "pairing": {"code": "K7M2"}}
        )

    def cancel_pairing(self) -> bool:
        self.calls.append(("cancel_pairing",))
        return True

    def forget_sign_in(self, host: str, port: Any) -> bool:
        self.calls.append(("forget_sign_in", host, port))
        return False


def test_only_the_connection_screen_connects_pairs_and_forgets_a_sign_in() -> None:
    connection = FakeSignInConnection()
    bridge, _ = _bridge(connection=connection)
    server, screen = "https://vbot.example.com", FakeSignInConnection.SCREEN

    # The screen offers pairing and asks for the code; a WebUI page knows only the offer's start.
    assert bridge.connect(server, None, screen)["offer"] == {"name": "PC"}
    assert bridge.startPairing(server, "443", "Work laptop", screen)["pairing"] == {"code": "K7M2"}
    assert bridge.selectServer(server, None)["status"] == "pairing_required"
    assert bridge.cancelPairing(screen) == {"cancelled": True}
    assert bridge.forgetSignIn(server, None, screen) == {"forgotten": False}
    # A page without the screen's key is refused before anything happens.
    for refused in (
        lambda: bridge.connect(server, None),
        lambda: bridge.startPairing(server, 443, "Work laptop", "guessed"),
        lambda: bridge.forgetSignIn(server, None, None),
        lambda: bridge.cancelPairing(),
    ):
        with pytest.raises(BridgeError, match="^connection_screen_only$"):
            refused()
    assert connection.calls == [
        ("prepare_connect", server, None, True),
        ("start_pairing", server, "443", "Work laptop"),
        ("prepare_connect", server, None, False),
        ("cancel_pairing",),
        ("forget_sign_in", server, None),
    ]


class ScriptedConfirm:
    """The native yes/no dialog: records each question and answers from a script."""

    def __init__(self, *answers: bool) -> None:
        self.answers = list(answers)
        self.questions: list[tuple[str, str]] = []

    def __call__(self, title: str, message: str) -> bool:
        self.questions.append((title, message))
        return self.answers.pop(0)


def test_another_servers_page_asks_the_user_before_it_acts_on_the_desktop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = ["https://other.example.com/chat"]
    confirm = ScriptedConfirm(False, True, True, True, False, True)
    permissions = _page_permissions(lambda: page[0], confirm)
    bridge, probed, controller = _server_bridge(
        tmp_path,
        monkeypatch,
        permissions=permissions,
        system_actions=DesktopSystemActions(
            clipboard_writer=lambda _text: None, clipboard_reader=lambda: "secret"
        ),
    )
    model = base64.b64encode(b"tflite-model").decode("ascii")

    # Selecting a server that is not remembered adds it: declined, nothing happens.
    with pytest.raises(BridgeError, match="^declined$"):
        bridge.selectServer("pi.lan", 9000)
    assert (probed, controller.list_servers()) == ([], [])
    # Both first use and selection of a remembered server ask for confirmation.
    assert bridge.selectServer("pi.lan", 9000)["status"] == "webui_available"
    bridge.selectServer("pi.lan", 9000)
    # The clipboard is asked for once per origin while the Desktop runs.
    assert bridge.getClipboardText() == "secret"
    assert bridge.getClipboardText() == "secret"
    # Removing a server and installing a wake word model are asked each time.
    with pytest.raises(BridgeError, match="^declined$"):
        bridge.removeServer("pi.lan", 9000)
    assert [entry.host for entry in controller.list_servers()] == ["pi.lan"]
    assert bridge.importWakewordModel("evil\u202e\nname.tflite", model) == {"from": "import_model"}
    # Connecting belongs to the connection screen alone; no question is asked.
    with pytest.raises(BridgeError, match="^connection_screen_only$"):
        bridge.connect("pi.lan", 9000)

    titles = [title for title, _ in confirm.questions]
    assert titles == [
        "Connect to a server",
        "Connect to a server",
        "Connect to a server",
        "Paste from the clipboard",
        "Remove a server",
        "Install a wake word model",
    ]
    # Each question names the asking page and what it asks for, in plain text.
    assert confirm.questions[0][1].startswith(
        "The page of https://other.example.com asks to switch vBot Desktop to pi.lan:9000"
    )
    assert "model “evil name.tflite”" in confirm.questions[5][1]

    # A page between navigations cannot use a native action at all.
    page[0] = f"{OWN_SERVER}/"
    with pytest.raises(BridgeError, match="^declined$"):
        bridge.removeServer("pi.lan", 9000)
    assert len(confirm.questions) == 6
    # The installation's own server's page, once loaded, is trusted like the Desktop.
    permissions.page_loaded()
    assert bridge.removeServer("pi.lan", 9000) == {"removed": True}
    assert len(confirm.questions) == 6
    assert probed == [("pi.lan", 9000), ("pi.lan", 9000)]


def test_without_a_way_to_ask_another_servers_page_is_refused() -> None:
    def failing_dialog(_title: str, _message: str) -> bool:
        raise RuntimeError("no window")

    asking, _ = _bridge(
        permissions=_page_permissions(lambda: "https://other.example.com", failing_dialog),
        system_actions=DesktopSystemActions(clipboard_reader=lambda: "secret"),
    )
    unasked = DesktopBridge(
        voice=cast(VoiceController, FakeVoice()),
        microphone=cast(MicrophoneService, FakeVoice()),
        system_actions=DesktopSystemActions(clipboard_reader=lambda: "secret"),
    )

    for bridge in (asking, unasked):
        with pytest.raises(BridgeError, match="^declined$"):
            bridge.getClipboardText()


def test_sharing_status_and_pushes_need_one_read_grant_for_their_origin() -> None:
    one = "https://one.example/"
    two = "https://two.example/"
    page = [one]
    confirm = ScriptedConfirm(False, True)
    permissions = _page_permissions(lambda: page[0], confirm)
    status = {"server_url": one, "extensions": ["printer"]}
    bridge, _ = _bridge(
        permissions=permissions, computer_sharing=SimpleNamespace(status=lambda: status)
    )
    assert not permissions.may_publish_sharing(one)
    with pytest.raises(BridgeError, match="^declined$"):
        bridge.getComputerSharing()
    assert not permissions.may_publish_sharing(one)
    assert bridge.getComputerSharing() == bridge.getComputerSharing() == status
    assert permissions.may_publish_sharing(one)
    assert not permissions.may_publish_sharing(two)
    assert len(confirm.questions) == 2


@pytest.mark.parametrize("outcome", ["allow", "decline", "navigate"])
@pytest.mark.parametrize("action", ["grant", "reload"])
def test_computer_grants_need_native_consent_for_the_unchanged_selected_server(
    outcome: str,
    action: str,
) -> None:
    page = ["https://remote.example/"]
    applied: list[Any] = []
    questions: list[str] = []

    def confirm(_title: str, message: str) -> bool:
        if _title == "Show computer sharing settings":
            return True
        questions.append(message)
        if outcome == "navigate":
            page[0] = OWN_SERVER
        return outcome != "decline"

    status = {
        "server_url": "https://remote.example/",
        "capabilities": {"terminal": False, "computer_use": False, "printer": False},
        "capability_catalog": [
            {"id": "printer", "label": "Printer", "description": "Print documents"}
        ],
    }

    def update(
        changes: Any,
        *,
        expected_server: str,
        confirm: Any = None,
        authorize: Any = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        if authorize is not None:
            authorize(expected_server, ["Printer: Print documents"], None)
        applied.append((changes, expected_server))
        return status

    sharing = SimpleNamespace(
        status=lambda: status,
        update=update,
        reload_extensions=lambda **kwargs: update({}, **kwargs),
    )
    bridge, _ = _bridge(
        computer_sharing=sharing,
        permissions=_page_permissions(lambda: page[0], confirm),
    )
    assert bridge.getDesktopCapabilities()["computerSharing"] is True
    assert bridge.getComputerSharing() == status
    invoke = (
        (lambda: bridge.setComputerSharing({"printer": True}))
        if action == "grant"
        else bridge.reloadDesktopExtensions
    )
    if outcome == "allow":
        invoke()
        assert applied == [
            ({"printer": True} if action == "grant" else {}, "https://remote.example/")
        ]
    else:
        with pytest.raises(BridgeError) as raised:
            invoke()
        assert str(raised.value) == (
            "declined" if outcome == "decline" else "computer_server_changed"
        )
        assert applied == []
    assert len(questions) == 1
    if action == "grant":
        assert "Printer" in questions[0]


def test_servers_are_remembered_listed_with_the_active_one_and_forgotten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sharing = ComputerSharing(
        settings_path=tmp_path / "settings.json",
        identities=DeviceTokenStore(tmp_path / "device-tokens.json"),
        authorization=Mock(spec=Authorization),
        factories={"terminal": lambda _emit: pytest.fail("no connection expected")},
    )
    bridge, probed, controller = _server_bridge(tmp_path, monkeypatch, computer_sharing=sharing)
    assert bridge.getDesktopCapabilities()["signIn"] is True
    assert bridge.addServer("10.0.0.5", 8500, "") == {
        "host": "10.0.0.5",
        "port": 8500,
        "scheme": "http",
    }
    assert bridge.listServers() == [
        {
            "host": "10.0.0.5",
            "port": 8500,
            "scheme": "http",
            "active": False,
            "signed_in": False,
            "removal_key": ["http", "10.0.0.5", 8500],
        }
    ]

    bridge.connect("pi.lan", 9000, controller.screen_key)
    assert bridge.addServer("pi.lan", "9000", "Pi") == {
        "host": "pi.lan",
        "port": 9000,
        "scheme": "http",
        "label": "Pi",
    }
    # An HTTPS server is passed by its address; its port follows the address.
    assert bridge.addServer("https://vbot.example.com", None, "Cloud") == {
        "host": "https://vbot.example.com",
        "port": 443,
        "scheme": "https",
        "label": "Cloud",
    }

    assert bridge.listServers() == [
        {
            "host": "10.0.0.5",
            "port": 8500,
            "scheme": "http",
            "active": False,
            "signed_in": False,
            "removal_key": ["http", "10.0.0.5", 8500],
        },
        {
            "host": "pi.lan",
            "port": 9000,
            "scheme": "http",
            "label": "Pi",
            "removal_key": ["http", "pi.lan", 9000],
            "active": True,
            "signed_in": False,
        },
        {
            "host": "https://vbot.example.com",
            "port": 443,
            "scheme": "https",
            "label": "Cloud",
            "removal_key": ["https", "vbot.example.com", 443],
            "active": False,
            "signed_in": False,
        },
    ]
    cloud = "https://vbot.example.com/"
    pi = "http://pi.lan:9000/"
    for url in (cloud, pi):
        sharing.set_server_url(url)
        sharing.update({"terminal": True}, expected_server=url)
    assert bridge.removeServer("10.0.0.5", "8500") == {"removed": True}
    assert bridge.removeServer("10.0.0.5", 8500) == {"removed": False}
    assert bridge.removeServer("https://vbot.example.com", None) == {"removed": True}
    assert [server["host"] for server in bridge.listServers()] == ["pi.lan"]
    assert sharing.status()["capabilities"]["terminal"] is True
    bridge.addServer("https://vbot.example.com", None, "Cloud")
    sharing.set_server_url(cloud)
    assert sharing.status()["capabilities"]["terminal"] is False
    sharing.set_server_url(pi)
    assert bridge.removeServer("pi.lan", 9000) == {"removed": True}
    assert sharing.status()["capabilities"]["terminal"] is False
    assert probed == [("pi.lan", 9000)]


@pytest.mark.parametrize(
    ("legacy", "display"),
    [
        (
            {"host": "bad host\n" + "x" * 80 + ".lan", "port": 9000},
            "bad host\n" + "x" * 80 + ".lan:9000",
        ),
        ({"scheme": "https", "host": "bad host", "port": 9000}, "https://bad host:9000"),
        ({"host": " pi.lan", "port": 9000}, " pi.lan:9000"),
    ],
    ids=["controls", "https", "leading-space"],
)
def test_removing_a_legacy_server_requires_consent_for_the_exact_listed_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: dict[str, Any], display: str
) -> None:
    other = {"host": "pi.lan", "port": 9000}
    sharing = {"servers": {"http://pi.lan:9000": {"terminal": True}}}
    path = tmp_path / "settings.json"
    saved = {"servers": [legacy, other], "last_used": legacy, "computer_sharing": sharing}
    path.write_text(json.dumps(saved))
    confirm = ScriptedConfirm(True, False, True)
    bridge, _, _ = _server_bridge(
        tmp_path,
        monkeypatch,
        permissions=_page_permissions(lambda: "https://other.example", confirm),
    )
    row = bridge.listServers()[0]
    host, port = row["host"], row["port"]
    assert bridge.removeServer(host, 9001) == {"removed": False}
    with pytest.raises(BridgeError, match="^declined$"):
        bridge.removeServer(host, port)
    assert repr(display) in confirm.questions[1][1]
    assert json.loads(path.read_text()) == saved
    assert bridge.removeServer(host, port, row["removal_key"]) == {"removed": True}
    assert json.loads(path.read_text()) == {"servers": [other], "computer_sharing": sharing}
    # A stale click must not fall back to a different row through normalization.
    assert bridge.removeServer(host, port) == {"removed": False}


def test_removal_refuses_ambiguous_or_replaced_rows_even_after_consent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "settings.json"
    https = {"scheme": "https", "host": "bad host", "port": 9000}
    host = "https://bad host:9000"
    http = {"host": host, "port": 9000}
    ambiguous = {"servers": [https, http], "last_used": http}
    path.write_text(json.dumps(ambiguous))
    prompts = []

    def replace_during_consent(title: str, _message: str) -> bool:
        prompts.append(title)
        path.write_text(json.dumps({"servers": [http]}))
        return True

    bridge, _, _ = _server_bridge(
        tmp_path,
        monkeypatch,
        permissions=_page_permissions(lambda: "https://other.example", replace_during_consent),
    )
    assert bridge.removeServer(host, 9000) == {"removed": False}
    assert prompts == []
    assert json.loads(path.read_text()) == ambiguous
    path.write_text(json.dumps({"servers": [https]}))
    assert bridge.removeServer(host, 9000) == {"removed": False}
    assert len(prompts) == 1
    assert json.loads(path.read_text()) == {"servers": [http]}

    # Same visible address, different stored key between listing and clicking.
    stale_key = ["http", "https://pi.lan", 443]
    saved = {
        "servers": [{"scheme": "https", "host": "pi.lan", "port": 443}],
        "computer_sharing": {"servers": {"https://pi.lan": {"terminal": True}}},
    }
    path.write_text(json.dumps(saved))
    assert bridge.removeServer("https://pi.lan", 443, stale_key) == {"removed": False}
    assert len(prompts) == 1
    assert json.loads(path.read_text()) == saved


def test_optional_services_raise_without_their_owner() -> None:
    bridge, voice = _bridge()
    bridge._follow_speech_server(OWN_SERVER)
    assert voice.calls == [("set_server_url", (OWN_SERVER,))]

    hotkey_calls: tuple[Callable[[], object], ...] = (
        bridge.getLiveHotkey,
        lambda: bridge.setLiveHotkey({"enabled": True}),
        bridge.getDictation,
        lambda: bridge.setDictation({"enabled": True}),
        bridge.getZoom,
        lambda: bridge.setZoom(125),
    )
    for call in hotkey_calls:
        with pytest.raises(RuntimeError, match="is not available in this Desktop"):
            call()
    server_calls: tuple[Callable[[], object], ...] = (
        lambda: bridge.connect("pi.lan", 9000),
        bridge.listServers,
        lambda: bridge.addServer("pi.lan", 9000),
        lambda: bridge.removeServer("pi.lan", 9000),
        lambda: bridge.selectServer("pi.lan", 9000),
        bridge.cancelPairing,
        lambda: bridge.forgetSignIn("pi.lan", 9000),
    )
    for call in server_calls:
        with pytest.raises(RuntimeError, match="Server selection is not available"):
            call()
