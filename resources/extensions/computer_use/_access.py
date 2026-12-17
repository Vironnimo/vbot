"""Which applications an Agent may operate, and how it asks when the user wants that.

By default an Agent allowed to use Computer Use operates every app. With the
``ask_per_app`` setting the user approves apps per Session through a pending
input request; approvals and the Session's display choice expire together
after a period without Computer Use calls in that Session.
"""

from __future__ import annotations

import asyncio
import copy
import difflib
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from core.utils.ids import new_id

from ._screens import Frame
from .target import AppInfo, Display, WindowInfo

# Approvals and the display choice end this long after the Session's last call.
GRANT_IDLE_SECONDS = 30 * 60
# An access request nobody answers in time counts as declined.
REQUEST_TIMEOUT_SECONDS = 300.0
ACCESS_REQUEST_KIND = "computer_access"
RESPONSE_ACTIONS = ("accept", "decline", "cancel")

type SessionKey = tuple[str | None, str, str, str | None]


@dataclass
class SessionState:
    """A Session's access, capture choice and bounded image-coordinate references."""

    grants: list[AppInfo] = field(default_factory=list)
    display: str = "auto"
    shown: Display | None = None
    view: str = "window"
    images: dict[str, Frame] = field(default_factory=dict)
    latest_image: str | None = None
    last_used: float = 0.0
    windows: dict[str, WindowInfo] = field(default_factory=dict)
    elements: dict[str, tuple[WindowInfo, dict[str, Any]]] = field(default_factory=dict)
    # Each Computer has its own Session state. Expired references and a
    # replacement native desktop must never match an earlier screenshot.
    screenshot_scope: str = field(
        default_factory=lambda: new_id("screen"), repr=False, compare=False
    )

    def remember_frame(self, frame: Frame, *, latest: bool = True) -> None:
        """Keep bounded references without retaining image bytes in Session state."""
        self.images[frame.screenshot_id] = frame
        if latest:
            self.latest_image = frame.screenshot_id
            self.shown = frame.display
        while len(self.images) > 64:
            oldest = next(key for key in self.images if key != self.latest_image)
            del self.images[oldest]

    def remember_window(self, window: WindowInfo) -> str:
        for identifier, old in self.windows.items():
            if old.same_window(window):
                self.windows[identifier] = window
                return identifier
        identifier = new_id("win", claim=lambda candidate: candidate not in self.windows)
        self.windows[identifier] = window
        while len(self.windows) > 128:
            del self.windows[next(iter(self.windows))]
        return identifier

    def remember_element(self, window: WindowInfo, element: dict[str, Any]) -> str:
        identifier = new_id("elm", claim=lambda candidate: candidate not in self.elements)
        self.elements[identifier] = (window, element)
        while len(self.elements) > 512:
            del self.elements[next(iter(self.elements))]
        return identifier

    def granted(self, app: AppInfo) -> bool:
        return any(grant.matches(app) for grant in self.grants)

    def add(self, app: AppInfo) -> None:
        if not self.granted(app):
            self.grants.append(app)

    def describe(self) -> str:
        return ", ".join(grant.name for grant in self.grants)


@dataclass(frozen=True)
class Access:
    """What one call may operate: every app, or only approved ones when *ask* is set."""

    state: SessionState
    ask: bool = False

    def allows(self, app: AppInfo) -> bool:
        return not self.ask or self.state.granted(app)

    def window_visible(self, window: WindowInfo) -> bool:
        return self.allows(window.app)


class Sessions:
    """Per-Session state that expires *idle* seconds after the Session's last call."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        idle: float = GRANT_IDLE_SECONDS,
    ) -> None:
        self.clock = clock
        self.idle = idle
        self._states: dict[SessionKey, SessionState] = {}

    def use(self, key: SessionKey, *, refresh: bool = True) -> SessionState:
        """Return *key*'s state for a new call, after dropping every expired state."""
        now = self.clock()
        for other, state in tuple(self._states.items()):
            if now - state.last_used > self.idle:
                del self._states[other]
        if key not in self._states:
            self._states[key] = SessionState(last_used=now)
        state = self._states[key]
        if refresh:
            state.last_used = now
        return state

    def clear(self) -> None:
        self._states.clear()

    def peek(self, key: SessionKey) -> SessionState | None:
        """Read an unexpired Session without extending its grants during history replay."""
        state = self._states.get(key)
        if state is None or self.clock() - state.last_used > self.idle:
            return None
        return state

    def current(self, key: SessionKey, state: SessionState) -> bool:
        """Whether a prepared call still holds this Session's live state."""
        return self._states.get(key) is state


@dataclass(frozen=True)
class Resolution:
    apps: list[AppInfo]
    problems: list[str]


def resolve_app(name: str, apps: Sequence[AppInfo]) -> AppInfo | str:
    """Return the app *name* means, or an English problem with suggestions.

    A case-insensitive exact name or executable match wins; otherwise the one
    app whose name contains *name*. Several or no candidates are a problem.
    """
    folded = name.strip().casefold()
    if not folded:
        return "An empty app name was given."
    unique = list({app.name.casefold(): app for app in apps}.values())
    exact = [
        app
        for app in unique
        if app.name.casefold() == folded
        or {f"exe:{folded}", f"exe:{folded}.exe"} & {key.casefold() for key in app.keys}
    ]
    if len(exact) == 1:
        return exact[0]
    candidates = exact or [app for app in unique if folded in app.name.casefold()]
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        names = ", ".join(sorted(app.name for app in candidates)[:8])
        return f'"{name}" matches several apps: {names}. Use one of these names.'
    close = difflib.get_close_matches(
        folded, [app.name.casefold() for app in unique], n=5, cutoff=0.6
    )
    by_folded = {app.name.casefold(): app.name for app in unique}
    if close:
        return f'"{name}" was not found. Did you mean: {", ".join(by_folded[c] for c in close)}?'
    return (
        f'"{name}" was not found among the installed and running apps. Search them with '
        f'computer_apps {{"action":"list","query":"..."}}.'
    )


def resolve_apps(names: Sequence[str], apps: Sequence[AppInfo]) -> Resolution:
    """Resolve each requested name; a comma list that names several apps is split."""
    resolved: list[AppInfo] = []
    problems: list[str] = []
    for name in names:
        match = resolve_app(name, apps)
        if isinstance(match, str) and "," in name:
            parts = [resolve_app(part, apps) for part in name.split(",") if part.strip()]
            if parts and all(isinstance(part, AppInfo) for part in parts):
                resolved.extend(part for part in parts if isinstance(part, AppInfo))
                continue
        if isinstance(match, str):
            problems.append(match)
        elif not any(app.matches(match) for app in resolved):
            resolved.append(match)
    return Resolution(resolved, problems)


def request_message(
    agent_name: str, apps: Sequence[AppInfo], reason: str | None, *, computer: str | None = None
) -> str:
    """The text the user reads when deciding about an access request."""
    location = f'computer "{computer}"' if computer is not None else "the vBot server's desktop"
    lines = [f'Agent "{agent_name}" asks to use these apps on {location}:']
    lines.extend(f"- {app.name}" for app in apps)
    if reason:
        lines.append(f"Reason: {reason.strip()}")
    lines.append(
        "The Agent moves the real mouse and keyboard while it works; apps you have not "
        "approved stay hidden from it. Approval ends 30 minutes after its last Computer Use "
        "action in this Session. Accept to allow, or decline."
    )
    return "\n".join(lines)


@dataclass
class _Pending:
    id: str
    session_id: str
    payload: dict[str, Any]
    answer: asyncio.Future[str]


class AccessRequests:
    """Pending access requests; ``on_change`` receives each added or removed id."""

    def __init__(self, on_change: Callable[[str], None] | None = None) -> None:
        self._pending: dict[str, _Pending] = {}
        self._on_change = on_change
        self.timeout = REQUEST_TIMEOUT_SECONDS

    async def ask(self, session_id: str, message: str) -> str:
        """Wait for the user's answer: ``accept``, ``decline``, ``cancel`` or ``timeout``.

        Cancelling the waiting task (a cancelled Run) withdraws the request.
        """
        identifier = new_id("req", claim=lambda candidate: candidate not in self._pending)
        answer: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._pending[identifier] = _Pending(identifier, session_id, {"message": message}, answer)
        expiry = asyncio.timeout(self.timeout)
        try:
            self._changed(identifier)
            async with expiry:
                return await answer
        except TimeoutError:
            if not expiry.expired():
                raise
            return "timeout"
        finally:
            self._pending.pop(identifier, None)
            self._changed(identifier)

    def _changed(self, identifier: str) -> None:
        if self._on_change is not None:
            self._on_change(identifier)

    def list(self) -> list[dict[str, Any]]:
        return [
            {
                "id": item.id,
                "kind": ACCESS_REQUEST_KIND,
                "payload": copy.deepcopy(item.payload),
                "session_id": item.session_id,
            }
            for item in tuple(self._pending.values())
        ]

    def respond(self, identifier: Any, response: Any) -> dict[str, Any]:
        pending = self._pending.get(identifier) if isinstance(identifier, str) else None
        if pending is None or pending.answer.done():
            raise ValueError("Computer Use access request no longer exists")
        action = response.get("action") if isinstance(response, dict) else None
        if action not in RESPONSE_ACTIONS:
            raise ValueError("Computer Use access response needs action accept, decline or cancel")
        pending.answer.set_result(action)
        return {"id": identifier, "answered": True}

    def cancel_all(self) -> None:
        """Answer every pending request with ``cancel`` (shutdown)."""
        for pending in tuple(self._pending.values()):
            if not pending.answer.done():
                pending.answer.set_result("cancel")


__all__ = [
    "ACCESS_REQUEST_KIND",
    "GRANT_IDLE_SECONDS",
    "REQUEST_TIMEOUT_SECONDS",
    "Access",
    "AccessRequests",
    "Resolution",
    "SessionKey",
    "SessionState",
    "Sessions",
    "request_message",
    "resolve_app",
    "resolve_apps",
]
