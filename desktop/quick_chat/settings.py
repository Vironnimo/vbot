"""Quick Chat's per-server preferences and app-lifetime native triggers."""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from desktop._windows import url_origin
from desktop.hotkey import (
    HOTKEY_ERROR_INVALID,
    HotkeyApi,
    HotkeyHandlers,
    HotkeyPreference,
    HotkeyRegistration,
    parse_hotkey,
)
from desktop.settings import read_section, update_section
from desktop.window import is_session_link_part

if TYPE_CHECKING:
    from .hover import HoverButton

_SHORTCUT = HotkeyPreference(
    section="quick_chat",
    defaults={
        "enabled": False,
        "ctrl": True,
        "alt": True,
        "shift": True,
        "win": False,
        "key": "KeyQ",
    },
    label="Quick Chat hotkey",
    thread_name="vbot-quick-chat-hotkey",
)
_DEFAULTS = {**_SHORTCUT.defaults, "hover": False, "agent": "", "mode": "ephemeral", "session": ""}


@dataclass
class QuickChatTarget:
    """Valid while settings.target() is this instance. Only an Agent rename follows in place."""

    origin: Final[str]
    agent: str
    mode: Final[str]
    session: Final[str]


class QuickChatSettingsError(ValueError):
    def __init__(self, code: str = "quick_chat_config_invalid") -> None:
        super().__init__(code)
        self.error_code = code


def _normalize(profile: dict[str, Any]) -> None:
    if not isinstance(profile["enabled"], bool) or parse_hotkey(profile) is None:
        raise QuickChatSettingsError(HOTKEY_ERROR_INVALID)
    if not isinstance(profile["hover"], bool) or profile["mode"] not in (
        "ephemeral",
        "new",
        "fixed",
    ):
        raise QuickChatSettingsError
    for field in ("agent", "session"):
        if profile[field] != "" and not is_session_link_part(profile[field]):
            raise QuickChatSettingsError
    if profile["mode"] == "fixed":
        if not profile["session"] or not profile["agent"]:
            raise QuickChatSettingsError
    else:
        profile["session"] = ""
    if (profile["enabled"] or profile["hover"]) and not profile["agent"]:
        raise QuickChatSettingsError


def _read(origin: str | None, path: Path | None) -> dict[str, Any]:
    stored = read_section(_SHORTCUT.section, path).get(origin) if origin else None
    if not isinstance(stored, dict):
        return dict(_DEFAULTS)
    profile = {key: stored.get(key, value) for key, value in _DEFAULTS.items()}
    try:
        _normalize(profile)
    except QuickChatSettingsError:
        # A malformed profile must never activate a different target or shortcut.
        return dict(_DEFAULTS)
    return profile


class QuickChatSettings:
    """Activate the selected server's shortcuts while Desktop is running.

    Launch callbacks run on the trigger thread. They must enqueue their work
    promptly and check the same target again before delivering an image.
    """

    def __init__(
        self,
        *,
        settings_path: Path | None,
        on_request: Callable[[int, QuickChatTarget], None],
        on_change: Callable[[], None],
        supported: bool | None = None,
        hotkey_api_factory: Callable[[], HotkeyApi] | None = None,
    ) -> None:
        self.supported = sys.platform == "win32" if supported is None else supported
        self._settings_path = settings_path
        self._on_request = on_request
        self._on_change = on_change
        self._api_factory = hotkey_api_factory
        self._lock = threading.Lock()
        self._started = self._stopped = False
        self._origin: str | None = None
        self._profile = dict(_DEFAULTS)
        self._target: QuickChatTarget | None = None
        self._registration: HotkeyRegistration | None = None
        self._hover: HoverButton | None = None
        self._revision = 0

    def target(self) -> QuickChatTarget | None:
        """Current destination snapshot. A round trip to the same server replaces it."""
        # A server switch invalidates it even while loading the next profile.
        target = self._target
        return target if target and target.origin == self._origin else None

    def set_server_url(self, url: str) -> None:
        origin = url_origin(url)
        with self._lock:
            if self._stopped or self._origin == origin:
                return
            self._origin = origin
            self._profile = _read(origin, self._settings_path)
            self._apply()

    def start(self) -> None:
        with self._lock:
            if self._started or self._stopped:
                return
            self._started = True
            self._apply()

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._apply()

    def status(self, *, expected_origin: str | None = None) -> dict[str, Any]:
        with self._lock:
            if expected_origin is not None:
                self._require_origin(expected_origin)
            return self._status()

    def _require_origin(self, expected_origin: str) -> None:
        if self._stopped or not self._origin or self._origin != expected_origin:
            raise QuickChatSettingsError("quick_chat_server_changed")

    def _status(self) -> dict[str, Any]:
        return {
            **self._profile,
            "supported": self.supported,
            "error_code": self._registration.error_code if self._registration else None,
        }

    def update(self, changes: Any, *, expected_origin: str) -> dict[str, Any]:
        """Save the whole launch profile together, then replace live triggers."""
        with self._lock:
            self._require_origin(expected_origin)
            if not isinstance(changes, dict) or changes.keys() - _DEFAULTS.keys():
                raise QuickChatSettingsError
            updated = {**self._profile, **changes}
            if (
                updated["mode"] == "fixed"
                and updated["agent"] != self._profile["agent"]
                and "session" not in changes
            ):
                raise QuickChatSettingsError
            try:
                _normalize(updated)
            except QuickChatSettingsError as exc:
                if exc.error_code != HOTKEY_ERROR_INVALID:
                    raise
                return {**self._status(), "error_code": exc.error_code}

            def save(section: dict[str, Any]) -> dict[str, Any]:
                stored = section.get(expected_origin)
                section[expected_origin] = {
                    **(stored if isinstance(stored, dict) else {}),
                    **updated,
                }
                return section

            update_section(_SHORTCUT.section, save, self._settings_path)
            self._profile = updated
            self._apply()
            return self._status()

    def rename_agent(
        self,
        previous: str,
        current: str,
        *,
        expected_origin: str,
        authorize: Callable[[str], None],
        retained_sessions: frozenset[str] = frozenset(),
    ) -> dict[str, Any] | None:
        """Follow an Identity Agent rename without changing the open conversation."""
        if any(not is_session_link_part(value) or "@" in value for value in (previous, current)):
            raise QuickChatSettingsError

        def follows(profile: dict[str, Any]) -> bool:
            return (
                profile.get("agent") == previous and profile.get("session") not in retained_sessions
            )

        if previous == current or not follows(self.status(expected_origin=expected_origin)):
            return None
        # A native prompt can outlive a settings edit or a server switch.
        authorize(expected_origin)
        with self._lock:
            self._require_origin(expected_origin)
            if not follows(self._profile):
                return None

            def save(section: dict[str, Any]) -> dict[str, Any]:
                profile = section.get(expected_origin)
                if not isinstance(profile, dict) or not follows(profile):
                    raise QuickChatSettingsError
                profile["agent"] = current
                return section

            update_section(_SHORTCUT.section, save, self._settings_path)
            self._profile["agent"] = current
            if self._target is not None:
                self._target.agent = current
            return self._status()

    def _apply(self) -> None:
        # Joining a trigger must never wait on the settings lock. Each callback
        # captures its own revision and target, never a later server.
        self._revision += 1
        revision = self._revision
        profile = self._profile
        destination = None
        if (
            self._started
            and not self._stopped
            and self.supported
            and self._origin
            and (profile["enabled"] or profile["hover"])
        ):
            destination = QuickChatTarget(
                self._origin, profile["agent"], profile["mode"], profile["session"]
            )
        previous = self._target
        if previous != destination:
            self._target = destination
        if self._registration:
            self._registration.stop()
            self._registration = None
        if self._hover:
            self._hover.close()
            self._hover = None
        target = self._target
        if previous is not None and previous is not target:
            self._on_change()
        if target is None:
            return

        def request(hwnd: int) -> None:
            if revision == self._revision and self.target() is target:
                self._on_request(hwnd, target)

        if profile["enabled"]:
            from .capture import foreground_window

            self._registration = HotkeyRegistration(
                _SHORTCUT,
                profile,
                HotkeyHandlers(on_press=lambda: request(foreground_window())),
                api_factory=self._api_factory,
            )
        if profile["hover"]:
            from .hover import HoverButton

            self._hover = HoverButton(request)
            self._hover.set_enabled(True)
