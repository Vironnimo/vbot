"""Bounded, recipient-safe slices of the output written by one PTY."""

from __future__ import annotations

import re
from collections import deque
from threading import Lock
from typing import NamedTuple

from core.secrets._references import SecretMasker

from ._terminal_cells import _sgr_parameters
from ._terminal_vt_types import _ALTERNATE_SCREEN_MODES, _MAX_CSI_PARAMETERS, _PLAIN_TEXT_RUN

# Keep lookbehind on both sides of the maximum-size Agent result. Terminal
# logs and the emulated screen have their own, independent retention.
_RETAIN = 128 * 1024
_BLOCK = 4096
# A CSI/ESC is small; a legal palette OSC can set all 256 colors at once.
_CONTROL_LIMIT = 8192
# Every complete format in api_key_rules.json fits within this context.
_KEY_CONTEXT = 256
_CSI_END = re.compile(r"[@-~\x18\x1a\x1b\x80-\x9f]")
_ESC_END = re.compile(r"[^ -/]")
_OSC_END = re.compile(r"[\x07\x18\x1a\x1b\x80-\x9f]")
_STRING_END = re.compile(r"[\x18\x1a\x1b\x9c]")
_COLOR = r"(?:\#[0-9a-fA-F]{3,12}|rgb:[0-9a-fA-F]{1,4}/[0-9a-fA-F]{1,4}/[0-9a-fA-F]{1,4})"
_PALETTE = re.compile(
    rf"(?:4(?:;[0-9]{{1,3}};{_COLOR})+|1[012](?:;{_COLOR}){{1,3}}|104(?:;[0-9]{{1,3}})*|11[012]);?"
)
# A new cursor position can separate writes that appear adjacent in a transcript
# or join writes originally separated by unrelated text on another row.
_SPATIAL = re.compile(r"(?:\x1b\[|\x9b)[0-9;?]*[@ABCDEFGHJKLMPSTXZ`adef]|\x1b[78DEM]|[\x08\r]\Z")


class TerminalUpdate(NamedTuple):
    """One delivery and its half-open offsets in the original PTY stream."""

    start: int
    end: int
    text: str
    omitted: bool = False


class _Run(NamedTuple):
    start: int
    end: int
    text: str
    # Printable runs map 1:1 onto the logical text used by Secret protection.
    # An ANSI control occupies original offsets but has no logical characters.
    printable: bool


class TerminalUpdates:
    def __init__(self) -> None:
        self._lock = Lock()
        self._runs: deque[_Run] = deque()
        self.end = 0
        self._floor = 0
        self._pending = ""
        self._discard: re.Pattern[str] | None = None
        self._conceal = False
        self._saved = False
        self._alternate_modes: set[int] = set()
        self._primary: tuple[bool, bool] | None = None

    def append(self, text: str) -> None:
        """Frame controls once, keeping private control-string payloads out of Agent data."""
        if not text:
            return
        with self._lock:
            for i in range(0, len(text), _BLOCK):
                self._append_chunk(text[i : i + _BLOCK])

    def _append_chunk(self, text: str) -> None:
        base = self.end - len(self._pending)
        self.end += len(text)
        text = self._pending + text
        self._pending = ""
        i = 0
        while i < len(text):
            if self._discard is not None:
                end = self._discard.search(text, i)
                if end is None:
                    break
                i = end.start() if end[0] == "\x1b" else end.end()
                self._discard = None
                continue
            run = _PLAIN_TEXT_RUN.match(text, i)
            if run:
                for j in range(i, run.end(), _BLOCK):
                    part = text[j : min(j + _BLOCK, run.end())]
                    shown = part
                    if self._conceal:
                        from wcwidth import wcswidth

                        shown = " " * max(0, wcswidth(part))
                    self._runs.append(
                        _Run(base + j, base + j + len(part), shown, not self._conceal)
                    )
                i = run.end()
                continue
            i = self._control(text, i, base)
        while self._runs and self._runs[0].start < self.end - _RETAIN:
            self._floor = self._runs.popleft().end
        self._floor = max(self._floor, self.end - _RETAIN)

    def _control(self, text: str, start: int, base: int) -> int:
        esc = text[start] == "\x1b"
        i = start + 1
        if esc and i == len(text):
            self._pending = "\x1b"
            return i
        lead = text[i] if esc else text[start]
        if esc:
            if lead == "\x1b" or "\x80" <= lead <= "\x9f":
                return i
            if lead < " ":
                # C0 inside ESC can leave an unfinished command in the emulator.
                # Treat following printable data as concealed until explicit SGR.
                self._conceal = True
            i += 1
        string = lead in "]P^_X" if esc else lead in "\x9d\x90\x9e\x9f\x98"
        csi = lead == ("[" if esc else "\x9b")
        is_osc = lead == ("]" if esc else "\x9d")
        if string or csi:
            terminator = _OSC_END if is_osc else _STRING_END if string else _CSI_END
            match = terminator.search(text, i)
        elif esc and " " <= lead <= "/":
            terminator = _ESC_END
            match = terminator.search(text, i)
        else:
            self._rendition(lead, "", esc=esc, csi=False)
            self._runs.append(_Run(base + start, base + i, text[start:i], not esc and lead == "\n"))
            return i
        if match is None:
            if len(text) - start <= _CONTROL_LIMIT:
                self._pending = text[start:]
            else:
                self._discard = terminator
                if csi:
                    self._conceal = True
            return len(text)
        stop = match.end()
        final = match[0]
        if final == "\x1b":
            # ESC aborts a control and starts the next one. Keep ST together.
            if string and text.startswith("\x1b\\", match.start()):
                stop += 1
            elif string and stop == len(text):
                if len(text) - start < _CONTROL_LIMIT:
                    self._pending = text[start:]
                else:
                    self._pending = "\x1b"
                return stop
            else:
                return match.start()
        elif "\x80" <= final <= "\x9f" and final != "\x9c":
            return match.start()
        payload = text[i : match.start()]
        shown = ""
        if csi and "@" <= final <= "~":
            self._rendition(final, re.sub(r"[\x00-\x1f\x7f]", "", payload), esc=False, csi=True)
            if len(payload) <= _CONTROL_LIMIT and re.fullmatch(r"[ -?]*", payload):
                shown = text[start:stop]
        elif string:
            # A palette is visible. Titles, shell integration, clipboard and
            # device strings are private metadata, not screen characters.
            if is_osc and len(payload) <= _CONTROL_LIMIT and _PALETTE.fullmatch(payload):
                shown = text[start:stop]
        elif "0" <= final <= "~":
            shown = text[start:stop]
        self._runs.append(_Run(base + start, base + stop, shown, False))
        return stop

    def _rendition(self, final: str, params: str, *, esc: bool, csi: bool) -> None:
        if esc and final == "c":
            self._conceal = self._saved = False
            self._primary = None
            self._alternate_modes.clear()
        elif esc and final == "7" or csi and final == "s" and re.fullmatch(r"[0-9;]*", params):
            self._saved = self._conceal
        elif esc and final == "8" or csi and final == "u" and re.fullmatch(r"[0-9;]*", params):
            self._conceal = self._saved
        elif csi and final == "p" and params == "!":
            self._conceal = self._saved = False
        elif csi and final in "hl" and params.startswith("?"):
            modes = {
                int(mode.lstrip("0")[:5] or 0)
                for mode in params[1:].split(";")
                if mode.isascii() and mode.isdecimal()
            }
            alternate = _ALTERNATE_SCREEN_MODES.intersection(modes)
            if final == "h" and alternate:
                self._alternate_modes.update(alternate)
                if self._primary is None:
                    if 1049 in modes:
                        self._saved = self._conceal
                    self._primary = (self._conceal, self._saved)
                    self._conceal = self._saved = False
            elif alternate:
                self._alternate_modes.difference_update(alternate)
                if not self._alternate_modes and self._primary is not None:
                    self._conceal, self._saved = self._primary
                    self._primary = None
        elif csi and final == "m" and re.fullmatch(r"[0-9:;]*", params):
            if params.count(";") + params.count(":") < _MAX_CSI_PARAMETERS:
                groups = [
                    [int(d.lstrip("0")[:5] or 0) for d in g.split(":")] for g in params.split(";")
                ]
                for code, _ in _sgr_parameters(groups):
                    if code in (0, 8, 28):
                        self._conceal = code == 8

    def baseline(self, *, masker: SecretMasker, running: bool, end: int | None = None) -> int:
        """Offset represented by a full screen, before any unfinished control or Secret."""
        return self.read(0, masker=masker, running=running, limit=1, end=end).end

    def read(
        self,
        start: int,
        *,
        masker: SecretMasker,
        running: bool,
        limit: int | None,
        capture_keys: bool = False,
        end: int | None = None,
    ) -> TerminalUpdate:
        """Return new output. A withheld live tail remains available to the next read."""
        context = max(masker.window_context, _KEY_CONTEXT) + 1
        with self._lock:
            complete = self.end - len(self._pending)
            stop = min(self.end if not running else complete, end if end is not None else self.end)
            if start >= stop:
                return TerminalUpdate(start, start, "")
            left = max(start, self._floor)
            if limit is not None:
                left = max(left, stop - limit)
            floor = self._floor
            needed = context
            runs = []
            for run in reversed(self._runs):
                runs.append(run)
                if run.start < left and run.printable:
                    prefix = run.text[: min(left - run.start, len(run.text))]
                    needed -= sum(not char.isspace() for char in prefix)
                    if needed <= 0:
                        break
        runs.reverse()
        if floor and needed > 0:
            # The evicted prefix could start a protected value of the current recipient.
            for run in runs:
                if run.printable and run.end > left:
                    for i in range(max(0, left - run.start), len(run.text)):
                        if not run.text[i].isspace():
                            needed -= 1
                        left = run.start + i + 1
                        if needed <= 0:
                            break
                if needed <= 0:
                    break
        source = "".join(run.text for run in runs if run.printable)
        first, last = _logical_offset(runs, left), _logical_offset(runs, stop)
        if (
            left > start
            and first < len(source)
            and not source[max(0, first - 1) : first + 1].isascii()
        ):
            # A UTF-8 decoder already keeps code points together. At a budget
            # cut, keep combining accents and multi-codepoint emoji together too.
            import regex

            for grapheme in regex.finditer(r"\X", source):
                if grapheme.end() > first:
                    if grapheme.start() < first:
                        first = grapheme.end()
                        left = _original_offset(runs, first, stop)
                    break
        position = 0
        field_start = 0
        for idx, run in enumerate(runs):
            if run.start >= stop:
                break
            if run.printable:
                position += len(run.text)
                continue
            if not run.text or not _SPATIAL.fullmatch(run.text):
                continue
            if run.text == "\r" and idx + 1 < len(runs) and runs[idx + 1].text == "\n":
                continue
            if position > field_start:
                # The preceding field can be an unfinished credential whose
                # remaining characters are written at another time/position.
                # Its bytes cannot be projected safely from a linear stream.
                field = source[max(field_start, position - context) : position]
                if masker.terminal_open_boundary(field) < len(field):
                    return TerminalUpdate(start, stop, "", True)
            field_start = position
        if running:
            safe = min(
                masker.terminal_open_boundary(source[:last]),
                field_start + masker.terminal_open_boundary(source[field_start:last]),
            )
            if safe < last:
                last = safe
                stop = max(start, _original_offset(runs, last, stop))
        parts = []
        for run in runs:
            if run.end <= left or run.start >= stop:
                continue
            if run.printable:
                parts.append(run.text[max(0, left - run.start) : stop - run.start])
            elif run.start >= left and run.end <= stop:
                parts.append(run.text)
            elif run.start < stop < run.end:
                stop = max(start, run.start)
        body = "".join(parts)
        if body:
            spans = []
            offset = first
            for row in source[first:last].split("\n"):
                end_row = offset + len(row)
                spans.append((offset, end_row))
                offset = end_row + 1
            body, _ = masker.guard_rows(
                source, spans, body, growing=False, capture_keys=capture_keys, terminal_stream=True
            )
        omitted = start < floor or (
            left > start and any(r.text and r.start < left and r.end > start for r in runs)
        )
        if limit is not None and len(body) > limit:
            # Removing sensitive spans can expand a short slice into a marker,
            # and concealed wide glyphs occupy two cells. Never cut this result.
            return TerminalUpdate(start, stop, "", True)
        return TerminalUpdate(start, stop, body, omitted)


def _logical_offset(runs: list[_Run], original: int) -> int:
    """Plain-text offset of one absolute stream boundary."""
    pos = 0
    for run in runs:
        if run.start >= original:
            break
        if run.printable:
            pos += min(original - run.start, len(run.text))
    return pos


def _original_offset(runs: list[_Run], logical: int, end: int) -> int:
    """Original offset of the first withheld printable character, after preceding controls."""
    for run in runs:
        if run.printable:
            if logical < len(run.text):
                return run.start + logical
            logical -= len(run.text)
    return end
