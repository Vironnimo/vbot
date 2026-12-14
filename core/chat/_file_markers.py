"""Find deliberate file references in Assistant prose before resolving any paths."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

_CONTAINER = r"^(?: {0,3}> ?)*+(?: {0,3}(?:[-+*]|\d+[.)]) )?"
_FENCE = re.compile(_CONTAINER + r"[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_INDENT = re.compile(_CONTAINER + r"(?: {4}| {0,3}\t)")
_TICKS = re.compile(r"(?P<ticks>`+)")
_NEXT = re.compile(
    r"(?P<ticks>`+)|(?P<url>(?<![\w+.-])[a-zA-Z][\w+.-]*://[^\s`]+)|"
    r"(?P<escape>\\(?:!?\[|`+))|"
    r"(?P<link>!?\[(?P<label>(?:\\.|[^\[\]\\])*)\]\()|"
    r"(?:^|(?<=[\s({]))(?<!\]\()(?P<em>\*{1,3}|_{1,3})?(?P<scheme>file:|attach:)"
)
_BARE_PATH = re.compile(r"[^\s`]+")
_LINE = re.compile(r"#L([1-9][0-9]{0,8})$")
_QUOTED_LINK = re.compile(r'\s*(?:file|attach):(?=")')
_QUOTED_PATH = re.compile(r'"([^"]+)"(#L[1-9][0-9]{0,8}\b)?')
_PROSE = '.,;!?)]}"'
_PAIRS = {")": "(", "]": "[", "}": "{"}
_NON_FILE = re.compile(r"^[\\/]{2}|://|\x00")


@dataclass(frozen=True)
class FileMarker:
    row: int
    start: int
    end: int
    path: str
    attach: bool
    label: str | None = None
    exact: bool = True

    def without_prose(self) -> tuple[str, int]:
        """Remove surrounding punctuation but preserve balanced pairs in filenames."""
        path = self.path
        if self.exact or path[-1] not in _PROSE:
            return path, self.end
        excess = {c: path.count(c) - path.count(left) for c, left in _PAIRS.items()}
        end = len(path)
        while end and (char := path[end - 1]) in _PROSE:
            if char in excess:
                if excess[char] <= 0:
                    break
                excess[char] -= 1
            end -= 1
        if end == 0:
            return path, self.end
        return path[:end], self.end - (len(path) - end)

    def candidates(self) -> Iterator[tuple[str, int, int | None]]:
        """Try the exact name first, with at most one extra lookup over SSH."""
        for path, end in dict.fromkeys(((self.path, self.end), self.without_prose())):
            line = None if self.attach else _LINE.search(path)
            if line:
                if line.start():
                    yield path[: line.start()], end, int(line[1])
                return
            yield path, end, None


def file_markers(content: str) -> Iterator[FileMarker]:
    """Keep local paths only. Web and UNC destinations must not start a connection."""
    for marker in _scan_markers(content):
        if not _NON_FILE.search(marker.path):
            yield marker


def _scan_markers(content: str) -> Iterator[FileMarker]:
    fence = ""
    ticks = ""
    for row, text in enumerate(content.splitlines()):
        if match := _FENCE.match(text):
            marker = match[1]
            if not fence:
                fence = marker
            elif marker.startswith(fence) and not match[2].strip():
                fence = ""
            ticks = ""
            continue
        if fence or _INDENT.match(text):
            continue
        if not text.strip():
            ticks = ""
            continue
        pos = 0
        while match := (_TICKS if ticks else _NEXT).search(text, pos):
            pos = match.end()
            if run := match["ticks"]:
                if ticks:
                    if run == ticks:
                        ticks = ""
                else:
                    # Preserve the old single-backtick file: shorthand. Other inline
                    # code, including any attach: examples, cannot deliver a file.
                    if len(run) == 1 and text.startswith("file:", pos):
                        end = text.find(run, pos)
                        if end > pos and not text.startswith(run, end + 1):
                            path = text[pos + 5 : end]
                            if path and not any(c.isspace() for c in path):
                                yield FileMarker(row, match.start(), end + 1, path, False)
                                pos = end + 1
                                continue
                    ticks = run
                continue
            if match["url"] or match["escape"]:
                continue
            if match["link"]:
                # Consume the entire destination, even for ordinary web links.
                close = _link_end(text, pos)
                if close is None:
                    break
                value = text[pos:close].strip()
                pos = close + 1
                if not value.startswith(("file:", "attach:")):
                    continue
                scheme, _, path = value.partition(":")
                path = re.sub(r"\\([()])", r"\1", path)
                if path.startswith('"'):
                    quoted = _QUOTED_PATH.fullmatch(path)
                    if not quoted or (scheme == "attach" and quoted[2]):
                        continue
                    path = quoted[1] + (quoted[2] or "")
                if path:
                    label = re.sub(r"\\([\[\]\\])", r"\1", match["label"]).strip()
                    yield FileMarker(
                        row, match.start(), pos, path, scheme == "attach", label or None
                    )
                continue
            start = match.start("scheme")
            attach = match["scheme"] == "attach:"
            if text.startswith('"', pos):
                quoted = _QUOTED_PATH.match(text, pos)
                if quoted is None:
                    break
                pos = quoted.end()
                if attach and quoted[2]:
                    continue
                if (wrapper := match["em"]) and text.startswith(wrapper, pos):
                    start = match.start()
                    pos += len(wrapper)
                if pos < len(text) and not (text[pos].isspace() or text[pos] in _PROSE):
                    continue
                yield FileMarker(row, start, pos, quoted[1] + (quoted[2] or ""), attach)
                continue
            token = _BARE_PATH.match(text, pos)
            if token is None:
                continue
            path = token[0]
            pos = token.end()
            if (wrapper := match["em"]) and (wrapped := path.rstrip(_PROSE)).endswith(wrapper):
                if len(wrapped) > len(wrapper):
                    yield FileMarker(
                        row,
                        match.start(),
                        token.start() + len(wrapped),
                        wrapped[: -len(wrapper)],
                        attach,
                    )
                continue
            yield FileMarker(row, start, pos, path, attach, exact=False)


def _link_end(text: str, pos: int) -> int | None:
    """Find a Markdown destination's closing parenthesis, including nested pairs."""
    # In a quoted local path even unmatched parentheses are literal.
    if scheme := _QUOTED_LINK.match(text, pos):
        if not (quoted := _QUOTED_PATH.match(text, scheme.end())):
            return None
        pos = quoted.end()
    depth = 1
    while pos < len(text):
        if text[pos] == "\\":
            pos += 1
        elif text[pos] == "(":
            depth += 1
        elif text[pos] == ")":
            depth -= 1
            if not depth:
                return pos
        pos += 1
    return None
