"""Terminal screens rendered off the Event Loop (see ``_interpreter_host``).

VT rendering is pure-Python CPU work proportional to program output. Each
screen is a ``TerminalEmulator`` on a renderer worker: a subinterpreter loaded
with ``terminal_emulator.py``, its pure VT units and pyte. ``inline`` hosts
render in the calling thread instead: deterministic tests, and the fallback when no
subinterpreter can start.
"""

from __future__ import annotations

from typing import Any

from core.secrets._references import SecretMasker

from ._interpreter_host import DEFAULT_WORKERS, HostedObject, InterpreterHost
from ._terminal_state import TERMINAL_MAX_ROWS
from ._terminal_vt_types import EmulatorUpdate, ScreenObservation
from ._terminal_workers import terminal_mask_workers


class TerminalScreen:
    """The rendered screen of one Terminal Session, used from the Event Loop.

    Calls are applied in the order they are made; awaiting one does not let a
    later call overtake it.
    """

    def __init__(self, emulator: HostedObject, columns: int, rows: int) -> None:
        self._emulator = emulator
        self.columns = columns
        self.rows = rows

    async def feed(self, text: str) -> EmulatorUpdate:
        update: EmulatorUpdate = await self._emulator.call("feed", text)
        return update

    async def resize(self, columns: int, rows: int) -> tuple[int, int]:
        if rows > TERMINAL_MAX_ROWS:
            raise ValueError(f"rows must not exceed {TERMINAL_MAX_ROWS}")
        contents: tuple[int, int] = await self._emulator.call("resize", columns, rows)
        self.columns = columns
        self.rows = rows
        return contents

    async def observe(
        self,
        masker: SecretMasker | None = None,
        *,
        running: bool = False,
        capture_keys: bool = False,
    ) -> ScreenObservation:
        observation: ScreenObservation = await self._emulator.call("observe")
        if masker is None:
            return observation
        return await self.guard_observation(
            observation, masker, running=running, capture_keys=capture_keys
        )

    async def guard_observation(
        self,
        observation: ScreenObservation,
        masker: SecretMasker,
        *,
        running: bool = False,
        capture_keys: bool = False,
    ) -> ScreenObservation:
        """Guard a selected screen under the same Session lock as the observation."""
        if not observation.screen:
            return observation
        display, hide_cursor = await self._guard_rows(
            observation.screen,
            observation.screen_start_line,
            masker,
            running=running,
            capture_keys=capture_keys,
            cursor_row=observation.cursor[0] if observation.cursor else None,
        )
        if hide_cursor:
            return observation._replace(screen=display, cursor=None, cursor_ansi="")
        return observation._replace(screen=display)

    async def guard_rows(
        self,
        display: str,
        start: int,
        masker: SecretMasker,
        *,
        running: bool,
        capture_keys: bool = False,
    ) -> str:
        text, _ = await self._guard_rows(
            display, start, masker, running=running, capture_keys=capture_keys
        )
        return text

    async def _guard_rows(
        self,
        display: str,
        start: int,
        masker: SecretMasker,
        *,
        running: bool,
        capture_keys: bool,
        cursor_row: int | None = None,
    ) -> tuple[str, bool]:
        """Callers hold the Session lock across the display and its unstyled source.

        An unknown key can start before the visible rows. 256 characters cover
        the longest shape in api_key_rules.json plus a delimiter.
        """
        source, spans, open_end = await self._emulator.call(
            "model_window", start, display.count("\n") + 1, max(256, masker.window_context)
        )
        return await terminal_mask_workers.run(
            masker.guard_rows,
            source,
            spans,
            display,
            growing=running and open_end,
            capture_keys=capture_keys,
            cursor_row=cursor_row,
        )

    async def screen_text(self) -> str:
        text: str = await self._emulator.call("screen_text")
        return text

    async def page(
        self,
        *,
        start_line: int | None,
        limit: int,
        masker: SecretMasker | None = None,
        running: bool = False,
        capture_keys: bool = False,
    ) -> dict[str, Any]:
        page: dict[str, Any] = await self._emulator.call(
            "page", start_line=start_line, limit=limit, ansi=masker is not None
        )
        if masker is not None and page["text"]:
            page["text"] = await self.guard_rows(
                page["text"], page["start_line"], masker, running=running, capture_keys=capture_keys
            )
            if page["text"] and page.get("ansi_prefix"):
                page["text"] = page["ansi_prefix"] + page["text"]
        return page

    async def mark_input(self) -> None:
        await self._emulator.call("mark_input")

    async def pattern_text(self, *, start_line: int | None) -> dict[str, Any]:
        found: dict[str, Any] = await self._emulator.call(
            "pattern_text", start_line=start_line, track_end=True
        )
        return found

    async def ansi_snapshot(self) -> str:
        ansi: str = await self._emulator.call("ansi_snapshot")
        return ansi

    def close(self) -> None:
        """Release the screen; later calls fail."""
        self._emulator.close()


class TerminalRenderHost:
    """Create Terminal screens on renderer workers (or inline)."""

    def __init__(self, *, workers: int = DEFAULT_WORKERS, inline: bool = False) -> None:
        self._host = InterpreterHost(
            (
                "core.tools._terminal_vt_types",
                "core.tools._terminal_cells",
                "core.tools._terminal_control",
                "core.tools._terminal_vt_screen",
                "core.tools.terminal_emulator",
            ),
            name="terminal render",
            workers=workers,
            inline=inline,
        )

    @classmethod
    def in_process(cls) -> TerminalRenderHost:
        """A host that renders in the calling thread."""
        return cls(workers=1, inline=True)

    def open_screen(self, columns: int, rows: int, *, scrollback_lines: int) -> TerminalScreen:
        """Open a screen; raises RuntimeError once the host is closed."""
        from .terminal_emulator import TerminalEmulator

        emulator = self._host.open(
            TerminalEmulator,
            columns,
            rows,
            scrollback_lines=scrollback_lines,
            max_rows=TERMINAL_MAX_ROWS,
        )
        return TerminalScreen(emulator, columns, rows)

    def prepare(self) -> None:
        """Ensure a renderer can open a screen and start more capacity as needed.

        When no subinterpreter can start, the host renders inline.
        """
        self._host.prepare()

    def close(self) -> None:
        """Stop the workers; open screens fail afterwards."""
        self._host.close()


__all__ = ["TerminalRenderHost", "TerminalScreen"]
