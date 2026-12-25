"""The pywebview ``js_api`` facade of the Desktop window.

pywebview exposes the public methods of :class:`DesktopBridge` to JavaScript as
``window.pywebview.api.<method>()``; every call runs on its own thread and
returns plain JSON values. A raised exception rejects the JavaScript Promise
with an ``Error`` carrying the exception's message. Error contract: a known,
user-actionable failure (an exception with a stable ``error_code`` attribute)
rejects with a :class:`BridgeError` whose message is exactly that code, so the
page can explain it; any other failure keeps its own message, which never
looks like a code, and is logged with its traceback.

The same facade serves the native Connection screen and the selected server.
The transport authenticates the invoking document. PagePermissions owns
native confirmations, and the Connection screen has its own additional key.
Microphone, Voice, dictation, sharing and window operations delegate to their
respective controllers.
"""

from __future__ import annotations

import base64
import binascii
import functools
import inspect
import logging
import re
import sys
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from typing import TYPE_CHECKING, Any, Protocol, cast, override

from desktop.page_permissions import CONNECTION_SCREEN_ONLY, PageActionDeclined, PagePermissions
from desktop.restart import RestartError
from desktop.server_address import parse_server_address
from desktop.system_actions import DesktopSystemActions
from desktop.wakeword.engine import MAX_CUSTOM_WAKEWORD_MODEL_BYTES, WakewordModelError

if TYPE_CHECKING:
    from desktop.access import ServerAccess
    from desktop.connection_types import PreparedConnection
    from desktop.dictation.controller import DictationController
    from desktop.execution import ComputerSharing
    from desktop.hotkey import HotkeyController
    from desktop.quick_chat.settings import QuickChatSettings
    from desktop.restart import DesktopRestart
    from desktop.servers import ServerEntry
    from desktop.speech.ducking import AudioDucking
    from desktop.speech.microphone import MicrophoneService
    from desktop.taskbar_badge import TaskbarBadge
    from desktop.wakeword.controller import VoiceController
    from desktop.zoom import DesktopZoom

logger = logging.getLogger("vbot.desktop.bridge")

VOICE_API_VERSION = 4
"""Version of the Voice bridge methods; the WebUI enables Voice only for this version.

3: the microphone and echo cancellation moved from the Voice config to the
shared microphone methods (``getMicrophone`` / ``setMicrophone``).
"""

_MAX_MODEL_BASE64_CHARS = 4 * ((MAX_CUSTOM_WAKEWORD_MODEL_BYTES + 2) // 3)
_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]*")


class BridgeError(Exception):
    """A known, user-actionable bridge failure whose message is exactly its ``error_code``."""

    def __init__(self, error_code: str) -> None:
        super().__init__(error_code)
        self.error_code = error_code
        self._desktop_bridge_logged = False


class _BridgeLogFilter(logging.Filter):
    """pywebview reports rejected calls again; the facade already owns their logs."""

    @override
    def filter(self, record: logging.LogRecord) -> bool:
        error = sys.exception()
        return error is None or not getattr(error, "_desktop_bridge_logged", False)


def configure_bridge_logging() -> None:
    """Keep native pywebview failures, but avoid repeating facade-owned failures."""
    native_logger = logging.getLogger("pywebview")
    if not any(isinstance(item, _BridgeLogFilter) for item in native_logger.filters):
        native_logger.addFilter(_BridgeLogFilter())


def _reject_with_error_codes[BridgeClass: type](cls: BridgeClass) -> BridgeClass:
    """Apply the module's error contract to every public method of ``cls``."""
    for name, member in list(vars(cls).items()):
        if not name.startswith("_") and inspect.isfunction(member):
            setattr(cls, name, _bridge_method(member))
    return cls


def _bridge_method(method: Callable[..., Any]) -> Callable[..., Any]:
    name = method.__name__

    @functools.wraps(method)
    def call(*args: Any, **kwargs: Any) -> Any:
        try:
            return method(*args, **kwargs)
        except Exception as exc:
            error_code = getattr(exc, "error_code", None)
            if isinstance(error_code, str) and _ERROR_CODE.fullmatch(error_code):
                field = getattr(exc, "field", None)
                logger.warning(
                    "Desktop bridge %s failed (error_code=%s%s): %s",
                    name,
                    error_code,
                    f", field={field}" if field else "",
                    exc,
                )
                failure = BridgeError(error_code)
                failure._desktop_bridge_logged = True
                raise failure from exc
            logger.exception("Desktop bridge %s failed unexpectedly", name)
            if _ERROR_CODE.fullmatch(str(exc)):
                exc = RuntimeError(f"The Desktop could not complete {name}")
                object.__setattr__(exc, "_desktop_bridge_logged", True)
                raise exc
            object.__setattr__(exc, "_desktop_bridge_logged", True)
            raise

    # pywebview reads the JavaScript parameter names from the signature.
    call.__signature__ = inspect.signature(method)  # type: ignore[attr-defined]
    return call


class ConnectionDelegate(Protocol):
    """The server-selection surface the bridge delegates to (``ConnectionController``)."""

    def prepare_connect(
        self,
        host: str,
        port: Any,
        label: str | None = ...,
        *,
        on_screen: bool = ...,
        document_is_current: Callable[[], bool] | None = ...,
    ) -> PreparedConnection:
        """Probe, sign in and persist a target without replacing the calling document."""

    def add_server(self, host: str, port: Any, label: str | None = ...) -> ServerEntry:
        """Remember a server without connecting."""

    def remove_server(
        self,
        host: str,
        port: Any,
        *,
        removal_key: list[Any] | None,
        guard: Callable[[ServerEntry], AbstractContextManager[None]],
    ) -> bool:
        """Forget a remembered server and its sign-in, reporting whether one was removed."""

    def describe_servers(self) -> list[dict[str, Any]]:
        """Return the remembered servers with their ``active`` and ``signed_in`` marks."""

    def is_screen(self, key: Any) -> bool:
        """Whether a call carries the connection screen's key."""

    def start_pairing(self, host: str, port: Any, name: Any = ...) -> PreparedConnection:
        """Ask an offered server for a pairing code under the device name the user chose."""

    def cancel_pairing(self) -> bool:
        """End a pairing waiting for approval, reporting whether one was waiting."""

    def forget_sign_in(self, host: str, port: Any) -> bool:
        """Forget a server's stored sign-in, reporting whether one was stored."""


@_reject_with_error_codes
class DesktopBridge:
    """Bridge API exposed to the WebUI and the connection screen via pywebview ``js_api``."""

    def __init__(
        self,
        *,
        voice: VoiceController,
        microphone: MicrophoneService,
        ducking: AudioDucking | None = None,
        connection: ConnectionDelegate | None = None,
        system_actions: DesktopSystemActions | None = None,
        live_hotkey: HotkeyController | None = None,
        dictation: DictationController | None = None,
        quick_chat: QuickChatSettings | None = None,
        secure_origins: tuple[str, ...] = (),
        restart: DesktopRestart | None = None,
        zoom: DesktopZoom | None = None,
        taskbar_badge: TaskbarBadge | None = None,
        permissions: PagePermissions | None = None,
        computer_sharing: ComputerSharing | None = None,
        confirm: Callable[[str, str], bool] | None = None,
        claude_code_access: ServerAccess | None = None,
    ) -> None:
        self._voice = voice
        # Without a way to ask, another server's page is refused what needs asking.
        self._permissions = permissions or PagePermissions(
            page_url=lambda: None, own_server=lambda _origin: False, confirm=lambda *_: False
        )
        self._microphone = microphone
        self._ducking = ducking
        self._connection = connection
        self._system_actions = system_actions or DesktopSystemActions()
        self._live_hotkey = live_hotkey
        self._dictation = dictation
        self._quick_chat = quick_chat
        self._restart = restart
        self._zoom = zoom
        self._taskbar_badge = taskbar_badge
        self._computer_sharing = computer_sharing
        self._claude_code_access = claude_code_access
        # The native dialog for choices that stop local work.
        self._confirm = confirm
        # Remote HTTP origins WebView2 treats as secure for this process. A
        # server added later needs a Desktop restart before its microphone works.
        self._secure_origins = tuple(secure_origins)
        # Server-selection calls mutate stored servers and navigate the single
        # window; serialize them across pywebview's call threads.
        self._connection_lock = threading.Lock()
        self._speech_lock = threading.Lock()
        self._page_recording_lock = threading.Lock()
        self._page_recording_revision = 0

    # -- Capabilities and system actions ---------------------------------------

    def getDesktopCapabilities(self) -> dict[str, Any]:  # noqa: N802
        """Return the Desktop feature flags for the WebUI feature gates."""
        origin = self._permissions.origin
        return {
            "wakeword": True,
            "voiceApi": VOICE_API_VERSION,
            "serverSelection": True,
            "contextMenu": True,
            "showInExplorer": self._permissions.may_show_in_explorer(),
            "microphone": True,
            "audioDucking": self._ducking is not None and self._ducking.supported,
            "liveHotkey": self._live_hotkey is not None and self._live_hotkey.supported,
            "dictation": self._dictation is not None and self._dictation.supported,
            "quickChat": self._quick_chat is not None and self._quick_chat.supported,
            "quickChatRenameGuard": True,
            "zoom": self._zoom is not None and self._zoom.supported,
            "taskbarBadge": self._taskbar_badge is not None and self._taskbar_badge.supported,
            "secureOrigins": [origin] if origin in self._secure_origins else [],
            "restart": self._restart is not None,
            # The Desktop signs its window in to servers in the access mode
            # ``authenticated``: ``selectServer`` opens a login ticket or sends
            # the window to the connection screen's pairing offer.
            "signIn": self._connection is not None,
            "computerSharing": self._computer_sharing is not None,
            "claudeCodeLogin": (
                origin is not None
                and self._claude_code_access is not None
                and self._claude_code_access.can_start_claude_code_login(origin)
            ),
        }

    def startClaudeCodeLogin(self) -> dict[str, bool]:  # noqa: N802
        """Start the installation server's interactive Claude Code sign-in."""
        origin = self._permissions.origin
        if self._claude_code_access is None or origin is None:
            raise BridgeError("claude_code_login_unavailable")
        self._claude_code_access.start_claude_code_login(
            origin, document_is_current=lambda: self._permissions.origin == origin
        )
        return {"started": True}

    def getComputerSharing(self) -> dict[str, Any]:  # noqa: N802
        """Describe this Desktop's grants to its selected server, without its keys."""
        if self._computer_sharing is None:
            raise BridgeError("computer_sharing_unavailable")
        status = self._computer_sharing.status()
        self._permissions.read_sharing_status(status["server_url"])
        return status

    def setComputerSharing(self, changes: Any) -> dict[str, Any]:  # noqa: N802
        """Apply native-approved capability grants for the unchanged selected server."""
        if self._computer_sharing is None:
            raise BridgeError("computer_sharing_unavailable")
        status = self._computer_sharing.status()
        server_url = status["server_url"]
        self._permissions.read_sharing_status(server_url)
        return self._computer_sharing.update(
            changes,
            expected_server=server_url,
            authorize=self._permissions.computer_sharing,
            confirm=self._confirm,
            expected_revision=status.get("catalog_revision"),
        )

    def reloadDesktopExtensions(self) -> dict[str, Any]:  # noqa: N802
        """Reload locally installed native packages, never code supplied by a page."""
        if self._computer_sharing is None:
            raise BridgeError("computer_sharing_unavailable")
        server_url = self._computer_sharing.status()["server_url"]
        self._permissions.read_sharing_status(server_url)
        self._permissions.reload_desktop_extensions(server_url)
        return self._computer_sharing.reload_extensions(
            expected_server=server_url, confirm=self._confirm
        )

    def setClipboardText(self, text: Any) -> dict[str, bool]:  # noqa: N802
        """Replace the host clipboard with validated plain text."""
        self._system_actions.set_clipboard_text(text, authorize=self._permissions.write_clipboard)
        return {"copied": True}

    def getClipboardText(self) -> str:  # noqa: N802
        """Return plain text from the host clipboard for an explicit paste.

        Another server's page asks the user first, once per origin while the
        Desktop runs (``declined`` otherwise).
        """
        self._permissions.read_clipboard()
        return self._system_actions.get_clipboard_text()

    def openExternalUrl(self, url: Any) -> dict[str, bool]:  # noqa: N802
        """Open one validated HTTP(S) URL in the host's default browser."""
        self._system_actions.open_external_url(url)
        return {"opened": True}

    def showInExplorer(self, path: Any) -> dict[str, bool]:  # noqa: N802
        """Select a local original in Windows Explorer without launching it."""
        if not self._permissions.may_show_in_explorer():
            raise BridgeError("show_in_explorer_unavailable")
        try:
            self._system_actions.show_in_explorer(
                path, document_is_current=self._permissions.document_guard()
            )
        except OSError, ValueError:
            raise BridgeError("show_in_explorer_failed") from None
        return {"opened": True}

    # -- Microphone ------------------------------------------------------------

    def getMicrophone(self) -> dict[str, Any]:  # noqa: N802
        """Return the shared microphone settings ``{device, echo_cancellation}``."""
        return self._microphone.status()

    def setMicrophone(self, changes: Any) -> dict[str, Any]:  # noqa: N802
        """Apply one partial microphone change; returns the settings."""
        self._permissions.configure_microphone()
        return self._microphone.update(changes)

    def listMicrophones(self) -> list[dict[str, Any]]:  # noqa: N802
        """Return the input devices and whether speech input can use them."""
        return self._microphone.list_devices()

    # -- Audio ducking ---------------------------------------------------------

    def getAudioDucking(self) -> dict[str, Any]:  # noqa: N802
        """Return whether recordings lower other apps: ``{supported, enabled, level}``."""
        return self._require_ducking().status()

    def setAudioDucking(self, changes: Any) -> dict[str, Any]:  # noqa: N802
        """Apply one partial ducking change (``enabled``, ``level``); returns the status."""
        ducking = self._require_ducking()
        self._permissions.configure_microphone()
        return ducking.update(changes)

    def setPageRecording(self, recording: Any) -> dict[str, bool]:  # noqa: N802
        """Note whether the page records from the microphone, so other apps play quieter.

        Acknowledge the report immediately, even while the page awaits native consent.
        The hold ends with ``false`` or when the document's credential is invalidated.
        """
        if not isinstance(recording, bool):
            raise BridgeError("page_recording_invalid")
        ducking = self._ducking
        if ducking is None or not ducking.supported:
            return {"recording": recording}

        document_is_current = self._permissions.document_guard()
        with self._page_recording_lock:
            if not document_is_current():
                return {"recording": recording}
            self._page_recording_revision += 1
            revision = self._page_recording_revision

        def current() -> bool:
            with self._page_recording_lock:
                return revision == self._page_recording_revision and document_is_current()

        if not recording:
            ducking.set_page_recording(False, current=current)
        else:
            self._permissions.request_audio_ducking(
                eligible=lambda: current() and bool(ducking.status()["enabled"]),
                activate=lambda: ducking.set_page_recording(True, current=current),
            )
        return {"recording": recording}

    def _end_page_recording(self) -> None:
        """Release the invalidated document's hold before its successor can report."""
        if self._ducking is not None:
            self._ducking.set_page_recording(False)

    def _require_ducking(self) -> AudioDucking:
        if self._ducking is None:
            raise BridgeError("audio_ducking_unavailable")
        return self._ducking

    # -- Voice -----------------------------------------------------------------

    def getVoiceStatus(self) -> dict[str, Any]:  # noqa: N802
        """Return the Voice status snapshot."""
        return self._voice.status()

    def setVoiceEnabled(self, enabled: Any) -> dict[str, Any]:  # noqa: N802
        """Enable or disable Voice listening; returns ``{enabled, error_code}``."""
        with self._speech_lock:
            if enabled is True:
                self._permissions.enable_voice()
            return self._voice.set_enabled(enabled)

    def updateVoiceConfig(self, changes: Any) -> dict[str, Any]:  # noqa: N802
        """Apply one partial Voice config change; returns the status snapshot."""
        with self._speech_lock:
            self._permissions.configure_voice()
            return self._voice.update_config(changes)

    def listWakewordModels(self) -> list[dict[str, Any]]:  # noqa: N802
        """Return the curated built-ins and the imported wakeword models."""
        return self._voice.list_models()

    def addWakewordModel(self, model_id: Any) -> dict[str, Any]:  # noqa: N802
        """Download a catalog model if needed and add it to the personal selection."""
        label = self._voice.model_label(model_id)
        self._permissions.import_model(label)
        return self._voice.add_model(model_id)

    def cancelWakewordModelDownload(self) -> dict[str, bool]:  # noqa: N802
        """Cancel the current catalog installation, keeping partial downloads for retry."""
        return self._voice.cancel_model_download()

    def importWakewordModel(self, filename: Any, content_base64: Any) -> dict[str, Any]:  # noqa: N802
        """Install one base64-encoded TFLite model; returns its descriptor and ``activated``.

        Another server's page asks the user first (``declined`` otherwise).
        """
        if not isinstance(filename, str):
            raise WakewordModelError("Wakeword model file name must be text")
        if not isinstance(content_base64, str):
            raise WakewordModelError("Wakeword model content must be base64 text")
        if len(content_base64) > _MAX_MODEL_BASE64_CHARS:
            raise WakewordModelError("Wakeword model exceeds the import size limit")
        try:
            content = base64.b64decode(content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise WakewordModelError("Wakeword model content is not valid base64") from exc
        self._permissions.import_model(filename)
        return self._voice.import_model(filename, content)

    def deleteWakewordModel(self, model_id: Any) -> dict[str, bool]:  # noqa: N802
        """Permanently remove one inactive imported model."""
        self._permissions.delete_model(model_id)
        return self._voice.delete_model(model_id)

    def retryVoice(self) -> dict[str, Any]:  # noqa: N802
        """Restart Voice listening; returns the status snapshot."""
        return self._voice.retry()

    def stopVoiceRecording(self) -> dict[str, Any]:  # noqa: N802
        """End the current command recording and send it; returns the status snapshot."""
        return self._voice.stop_recording()

    def startVoiceCalibration(self, model_id: Any) -> dict[str, Any]:  # noqa: N802
        """Calibrate one active phrase; returns the status snapshot."""
        return self._voice.start_calibration(model_id)

    def restartVoiceCalibration(self) -> dict[str, Any]:  # noqa: N802
        """Restart the running calibration from room noise; returns the status snapshot."""
        return self._voice.restart_calibration()

    def stopVoiceCalibration(self) -> dict[str, Any]:  # noqa: N802
        """Leave calibration; returns the status snapshot."""
        return self._voice.stop_calibration()

    # -- Live voice hotkey -----------------------------------------------------

    def getLiveHotkey(self) -> dict[str, Any]:  # noqa: N802
        """Return ``{supported, enabled, hotkey, error_code}`` for the Live voice hotkey."""
        return self._require_live_hotkey().status()

    def setLiveHotkey(self, changes: Any) -> dict[str, Any]:  # noqa: N802
        """Merge, persist, and re-register the Live voice hotkey; returns its status."""
        self._permissions.configure_hotkey()
        return self._require_live_hotkey().update(changes)

    # -- Quick Chat ------------------------------------------------------------

    def getQuickChat(self) -> dict[str, Any]:  # noqa: N802
        """Return the calling server's Quick Chat preferences."""
        settings, origin = self._quick_chat_profile()
        return settings.status(expected_origin=origin)

    def setQuickChat(self, changes: Any) -> dict[str, Any]:  # noqa: N802
        """Update only the profile that the native dialog authorized."""
        settings, origin = self._quick_chat_profile()
        self._permissions.configure_quick_chat(origin)
        return settings.update(changes, expected_origin=origin)

    def renameQuickChatAgent(  # noqa: N802
        self, previous: str, current: str, retained_sessions: list[str] | None = None
    ) -> dict[str, Any] | None:
        """Follow a rename only when the affected Agent is this server's Quick Chat target."""
        settings, origin = self._quick_chat_profile()
        if retained_sessions is not None and (
            not isinstance(retained_sessions, list)
            or not all(isinstance(item, str) and item for item in retained_sessions)
        ):
            raise BridgeError("quick_chat_config_invalid")
        return settings.rename_agent(
            previous,
            current,
            retained_sessions=frozenset(retained_sessions or ()),
            expected_origin=origin,
            authorize=self._permissions.configure_quick_chat,
        )

    def _quick_chat_profile(self) -> tuple[QuickChatSettings, str]:
        if self._quick_chat is None or not self._quick_chat.supported:
            raise BridgeError("quick_chat_unavailable")
        origin = self._permissions.origin
        if not origin:
            raise BridgeError("quick_chat_server_changed")
        return self._quick_chat, origin

    # -- Window zoom -----------------------------------------------------------

    def getZoom(self) -> dict[str, Any]:  # noqa: N802
        """Return ``{supported, percent, levels, default}`` for the window zoom."""
        return self._require_zoom().status()

    def setZoom(self, percent: Any) -> dict[str, Any]:  # noqa: N802
        """Store and apply one of the zoom levels; returns the zoom status."""
        return self._require_zoom().set(percent)

    # -- Taskbar badge ---------------------------------------------------------

    def setTaskbarBadge(self, count: Any) -> dict[str, Any]:  # noqa: N802
        """Show ``count`` unread results on the taskbar button; returns ``{count}``."""
        if self._taskbar_badge is None:
            raise RuntimeError("The taskbar badge is not available in this Desktop")
        return self._taskbar_badge.set(count)

    # -- Desktop dictation -----------------------------------------------------

    def getDictation(self) -> dict[str, Any]:  # noqa: N802
        """Return the dictation shortcut, mode, state and last failure."""
        return self._require_dictation().status()

    def setDictation(self, changes: Any) -> dict[str, Any]:  # noqa: N802
        """Apply a partial shortcut or mode change; returns the dictation status."""
        with self._speech_lock:
            self._permissions.configure_dictation()
            return self._require_dictation().update(changes)

    def _follow_speech_server(self, url: str) -> None:
        """Switch recording destinations atomically with their consent checks."""
        with self._speech_lock:
            self._voice.set_server_url(url)
            if self._dictation is not None:
                self._dictation.set_server_url(url)

    # -- Update restart --------------------------------------------------------

    def getDesktopUpdate(self) -> dict[str, bool]:  # noqa: N802
        """Return ``{pending, restarting, failed}`` for the update restart."""
        if self._restart is None:
            return {"pending": False, "restarting": False, "failed": False}
        return self._restart.status()

    def restartDesktop(self) -> dict[str, bool]:  # noqa: N802
        """Hand the Desktop over to the newer active version; the window closes soon."""
        if self._restart is None:
            raise RestartError(
                "This Desktop cannot restart into a new version", error_code="restart_unavailable"
            )
        self._restart.restart()
        return {"accepted": True}

    # -- Server selection ------------------------------------------------------

    def connect(self, host: str, port: Any, screen: Any = None) -> dict[str, Any]:
        """Probe, sign in and persist a server for the connection screen, which then navigates.

        Only the connection screen may call it (``screen`` is its key). JavaScript
        navigates only after this call resolved: replacing the page inside the
        call would destroy pywebview's result callback. A server that needs
        pairing returns the offer (``offer``) for the screen to show.
        """
        controller = self._require_screen(screen)
        with self._connection_lock:
            prepared = controller.prepare_connect(
                host,
                _coerce_port(port),
                on_screen=True,
                document_is_current=self._permissions.document_is_current,
            )
        return prepared.to_bridge_payload()

    def startPairing(  # noqa: N802
        self, host: str, port: Any, name: Any = None, screen: Any = None
    ) -> dict[str, Any]:
        """Ask an offered server for a pairing code; only the connection screen calls it.

        ``name`` is the device name the user confirmed. Returns ``pairing`` with
        the code, or the failure's error copy.
        """
        controller = self._require_screen(screen)
        with self._connection_lock:
            prepared = controller.start_pairing(host, _coerce_port(port), name)
        return prepared.to_bridge_payload()

    def listServers(self) -> list[dict[str, Any]]:  # noqa: N802
        """Return the remembered servers, marking the window's server and the signed-in ones."""
        controller = self._require_connection()
        with self._connection_lock:
            self._permissions.list_servers()
            return controller.describe_servers()

    def addServer(  # noqa: N802
        self, host: str, port: Any, label: str | None = None
    ) -> dict[str, Any]:
        """Remember a server without connecting, returning the stored entry.

        Another server's page asks the user first (``declined`` otherwise).
        """
        controller = self._require_connection()
        port = _coerce_port(port)
        display = _display(host, port)
        with self._connection_lock:
            if display is not None:
                self._permissions.add_server(display)
            entry = controller.add_server(host, port, label or None)
        return entry.to_bridge()

    def removeServer(  # noqa: N802
        self, host: str, port: Any, removal_key: list[Any] | None = None
    ) -> dict[str, bool]:
        """Forget a remembered server, its sign-in and its computer sharing grants.

        Another server's page asks the user first (``declined`` otherwise).
        """
        controller = self._require_connection()

        def guard(entry: ServerEntry) -> AbstractContextManager[None]:
            address = entry.validated_address
            if address is None:
                # Quote even printable whitespace so a legacy row stays distinguishable.
                display = (
                    entry.address.bridge_host
                    if entry.scheme == "https"
                    else f"{entry.host}:{entry.port}"
                )
                self._permissions.remove_server(repr(display))
                return nullcontext()
            self._permissions.remove_server(address.display)
            if self._computer_sharing is None:
                return nullcontext()
            return self._computer_sharing.removing_server(address.origin, self._confirm)

        with self._connection_lock:
            removed = controller.remove_server(host, port, removal_key=removal_key, guard=guard)
        return {"removed": removed}

    def selectServer(self, host: str, port: Any) -> dict[str, Any]:  # noqa: N802
        """Prepare a remembered server connection for navigation from JavaScript.

        A server that needs pairing returns :data:`SIGN_IN_PAGE` as ``url``: the
        window then shows the connection screen, where the user decides about
        pairing. A successful selection remembers the server. Remote pages ask
        the user before switching.
        """
        controller = self._require_connection()
        port = _coerce_port(port)
        display = _display(host, port)
        with self._connection_lock:
            if display is not None:
                self._permissions.select_server(display)
            prepared = controller.prepare_connect(
                host, port, document_is_current=self._permissions.document_is_current
            )
        return prepared.to_bridge_payload()

    def cancelPairing(self, screen: Any = None) -> dict[str, bool]:  # noqa: N802
        """End a pairing waiting for approval; reports whether one was waiting."""
        controller = self._require_screen(screen)
        with self._connection_lock:
            return {"cancelled": controller.cancel_pairing()}

    def forgetSignIn(self, host: str, port: Any, screen: Any = None) -> dict[str, bool]:  # noqa: N802
        """Forget a server's stored sign-in; only the connection screen calls it."""
        controller = self._require_screen(screen)
        with self._connection_lock:
            return {"forgotten": controller.forget_sign_in(host, _coerce_port(port))}

    # -- Internals -------------------------------------------------------------

    def _require_live_hotkey(self) -> HotkeyController:
        if self._live_hotkey is None:
            raise RuntimeError("The Live voice hotkey is not available in this Desktop")
        return self._live_hotkey

    def _require_dictation(self) -> DictationController:
        if self._dictation is None:
            raise RuntimeError("Desktop dictation is not available in this Desktop")
        return self._dictation

    def _require_zoom(self) -> DesktopZoom:
        if self._zoom is None:
            raise RuntimeError("The window zoom is not available in this Desktop")
        return self._zoom

    def _require_connection(self) -> ConnectionDelegate:
        if self._connection is None:
            raise RuntimeError("Server selection is not available in this Desktop")
        return self._connection

    def _require_screen(self, key: Any) -> ConnectionDelegate:
        controller = self._require_connection()
        if not controller.is_screen(key):
            raise PageActionDeclined(
                "Only the Desktop's connection screen may do this",
                error_code=CONNECTION_SCREEN_ONLY,
            )
        return controller


def _display(host: Any, port: Any) -> str | None:
    """How a dialog names the server; ``None`` for an address the controller will refuse."""
    try:
        return parse_server_address(host, port).display
    except ValueError:
        return None


def _coerce_port(value: Any) -> int | str:
    """Coerce a JavaScript port to an int where possible for the controller.

    A numeric string becomes an int; anything else passes through unchanged
    so the controller's port validation rejects it with a clear message.
    """
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return value
    return cast("int | str", value)
