"""Bind a Quick Chat user's image to the same Session's Computer Use references."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace

from core.utils.ids import new_id
from core.utils.screenshots import COMPUTER_USE

from ._access import Access
from ._screens import Frame, display_of_window, screenshot_target
from .target import DesktopTarget


@dataclass(frozen=True)
class QuickChatImage:
    computer_id: str
    receipt: str
    digest: str
    width: int
    height: int
    coordinates: bool

    def _key(self) -> str:
        return hashlib.sha256(f"{self.digest}:{self.receipt}".encode()).hexdigest()

    def observe(self, target: DesktopTarget) -> Frame | None:
        """Verify the receipt on its originating desktop without touching focus or input."""
        verified = target.quick_chat_window(self.receipt, self.digest)
        if verified is None:
            return None
        window, area, displays = verified
        if window.elevated or window.shell:
            return None
        # PrintWindow includes the invisible resize border outside the visible DWM frame.
        if (area[2] - area[0], area[3] - area[1]) != (self.width, self.height):
            return None
        display = display_of_window(displays, window)
        if display is None:
            return None
        return Frame(
            display,
            *COMPUTER_USE.fit((self.width, self.height)),
            area,
            displays=displays,
            window=window,
            front=window.app,
            stack=(window,),
            front_window=window,
            quick_chat_key=self._key(),
        )

    def references(self, access: Access, observed: Frame | None = None) -> dict[str, str] | None:
        """Publish a verified frame once. History reads must never change the latest image."""
        state = access.state
        key = self._key()
        frame = next((f for f in tuple(state.images.values()) if f.quick_chat_key == key), None)
        if frame is None:
            if (
                observed is None
                or observed.window is None
                or not access.allows(observed.window.app)
            ):
                return None
            frame = replace(
                observed,
                screenshot_id=new_id("shot", claim=lambda candidate: candidate not in state.images),
            )
            window_id = state.remember_window(observed.window)
            state.remember_frame(frame, latest=self.coordinates)
        else:
            window = frame.window
            if window is None or not access.allows(window.app):
                return None
            window_id = next(
                (
                    identifier
                    for identifier, old in tuple(state.windows.items())
                    if old.same_window(window)
                ),
                "",
            )
            if not window_id:
                return None
        refs = {"computer_id": self.computer_id, "window_id": window_id}
        if self.coordinates:
            refs["screenshot_id"] = frame.screenshot_id
            refs["screenshot_target"] = screenshot_target(
                state.screenshot_scope,
                frame.display,
                frame.window,
                frame.area,
                (frame.width, frame.height),
            )
        return refs
