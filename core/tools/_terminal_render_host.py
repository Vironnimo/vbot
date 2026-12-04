"""Terminal screens rendered off the Event Loop (see ``_interpreter_host``).

VT rendering is pure-Python CPU work proportional to program output. Each
screen is a ``TerminalEmulator`` on a renderer worker: a subinterpreter loaded
with ``terminal_emulator.py``, its pure VT units and pyte. ``inline`` hosts
render in the calling thread instead: deterministic tests, and the fallback when no
subinterpreter can start.
"""

from __future__ import annotations

from typing import Any

from core.secrets._references import EMPTY_MASKER, SecretMasker

from ._interpreter_host import DEFAULT_WORKERS, HostedObject, InterpreterHost
from ._terminal_state import TERMINAL_MAX_ROWS
from ._terminal_vt_types import EmulatorUpdate, ScreenObservation, VisualScreen
from ._terminal_workers import TERMINAL_VISUAL_WORKERS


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

    async def resize(self, columns: int, rows: int) -> None:
        if rows > TERMINAL_MAX_ROWS:
            raise ValueError(f"rows must not exceed {TERMINAL_MAX_ROWS}")
        await self._emulator.call("resize", columns, rows)
        self.columns = columns
        self.rows = rows

    async def observe(
        self,
        masker: SecretMasker | None = None,
        *,
        running: bool = False,
        capture_keys: bool = False,
    ) -> ScreenObservation:
        observation: ScreenObservation = await self._emulator.call("observe")
        if masker is not None and (masker or observation.has_styles) and observation.screen:
            display = await self.guard_rows(
                observation.screen,
                observation.screen_start_line,
                masker,
                running=running,
                capture_keys=capture_keys,
            )
            return observation._replace(screen=display)
        return observation

    async def guard_rows(
        self,
        display: str,
        start: int,
        masker: SecretMasker,
        *,
        running: bool,
        capture_keys: bool = False,
    ) -> str:
        """Callers hold the Session lock across the rendered view and its source window."""
        source, spans, open_end = await self._emulator.call(
            "model_window", start, display.count("\n") + 1, max(256, masker.window_context)
        )
        return await TERMINAL_VISUAL_WORKERS.run(
            masker.guard_rows,
            source,
            spans,
            display,
            growing=running and open_end,
            capture_keys=capture_keys,
        )

    async def visual(
        self, masker: SecretMasker | None = None, *, running: bool = False
    ) -> VisualScreen:
        """Callers hold the Session lock until masking and cell capture both finish."""
        masker = masker or EMPTY_MASKER
        # A newly recognized API key can start above a wrapped viewport. 256
        # characters cover the longest shape in api_key_rules.json plus a delimiter.
        padding = max(256, masker.window_context)
        source, spans, open_end = await self._emulator.call("visual_window", padding)
        hidden = await TERMINAL_VISUAL_WORKERS.run(
            masker.protected_rows, source, spans, growing=running and open_end
        )
        view: VisualScreen = await self._emulator.call("visual", hidden)
        return view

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
        page: dict[str, Any] = await self._emulator.call("page", start_line=start_line, limit=limit)
        if masker and page["text"]:
            page["text"] = await self.guard_rows(
                page["text"], page["start_line"], masker, running=running, capture_keys=capture_keys
            )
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
        """Start a renderer worker for the next screen, or wait for the one
        starting; blocks briefly.

        When no subinterpreter can start, the host renders inline.
        """
        self._host.prepare()

    def close(self) -> None:
        """Stop the workers; open screens fail afterwards."""
        self._host.close()


__all__ = ["TerminalRenderHost", "TerminalScreen"]
