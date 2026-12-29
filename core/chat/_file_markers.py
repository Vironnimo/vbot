"""Find deliberate file references in Assistant prose before resolving any paths."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import unquote

_CONTAINER = r"^(?: {0,3}> ?)*+(?: {0,3}(?:[-+*]|\d+[.)]) )?"
_FENCE = re.compile(_CONTAINER + r"[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_INDENT = re.compile(_CONTAINER + r"(?: {4}| {0,3}\t)")
_TICKS = re.compile(r"(?P<ticks>`+)")
_NEXT = re.compile(
    r"(?P<ticks>`+)|(?P<url>(?<![\w+.-])[a-zA-Z][\w+.-]*://[^\s`]+)|"
    # An escaped opening bracket makes the whole example literal. An escaped
    # parenthesis alone often introduces an intended file destination.
    r"(?P<link>(?P<literal>\\)?!?\[(?P<label>(?:\\.|[^\[\]\\])*)\]"
    r"(?:\(|\\\((?=\s*(?:file|attach):)))|"
    r"(?P<escape>\\(?:!?\[|`+))|"
    r"(?:^|(?<=[\s({]))(?<!\]\()(?<!\]\\\()(?P<em>\*{1,3}|_{1,3})?(?P<scheme>file:|attach:)"
)
_BARE_PATH = re.compile(r"[^\s`]+")
_LINE = re.compile(r"#L([1-9][0-9]{0,8})$")
_FILE_DESTINATION = re.compile(r"\s*(?:file|attach):")
_QUOTED_PATH = re.compile(r'"([^"]+)"(#(?:[0-9A-Za-z_%-]|[^\x00-\x7f\s])+)?')
_PROSE = '.,;!?)]}"'
_AFTER_CLOSE = re.compile(r"[" + re.escape(_PROSE) + r"*_]*(?:\s|!?\[|$)")
_PAIRS = {")": "(", "]": "[", "}": "{"}
_NON_FILE = re.compile(r"^[\\/]{2}|://|\x00|(?:^|[\\/])\.{1,2}$|[\\/]$")


def is_valid_heading(value: str) -> bool:
    """Match the slug alphabet used by the Markdown text preview."""
    return bool(value) and all(
        c.isalnum() or c in "-_" or unicodedata.category(c).startswith("M") for c in value
    )


def _markdown_heading(path: str) -> tuple[str, str] | None:
    source, _, fragment = path.rpartition("#")
    if not source.lower().endswith((".md", ".markdown")):
        return None
    try:
        heading = unquote(fragment, errors="strict")
    except UnicodeDecodeError:
        return None
    return (source, heading) if is_valid_heading(heading) else None


@dataclass(frozen=True)
class FileMarker:
    row: int
    start: int
    end: int
    path: str
    attach: bool
    label: str | None = None
    exact: bool = True
    explicit_fragment: bool = False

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

    def candidates(self) -> Iterator[tuple[str, int, int | None, str | None]]:
        """Preserve literal filenames. Only a suffix outside quotes is unambiguous."""
        for path, end in dict.fromkeys(((self.path, self.end), self.without_prose())):
            line = None if self.attach else _LINE.search(path)
            if line:
                if line.start():
                    yield path[: line.start()], end, int(line[1]), None
                return
            if not self.explicit_fragment:
                yield path, end, None, None
            if not self.attach and (target := _markdown_heading(path)):
                yield target[0], end, None, target[1]
                return


def file_markers(content: str) -> Iterator[FileMarker]:
    """Keep paths for the Run's local or SSH filesystem, never web or UNC destinations."""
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
                begin = pos
                close, pos = _link_end(text, begin, literal=bool(match["literal"]))
                if close is None or match["literal"]:
                    continue
                value = text[begin:close].strip()
                if not value.startswith(("file:", "attach:")):
                    continue
                scheme, _, path = value.partition(":")
                path = re.sub(r"\\([()])", r"\1", path)
                explicit_fragment = False
                if path.startswith('"'):
                    quoted = _QUOTED_PATH.fullmatch(path)
                    if not quoted or (scheme == "attach" and quoted[2]):
                        continue
                    path = quoted[1] + (quoted[2] or "")
                    explicit_fragment = bool(quoted[2])
                if path:
                    label = re.sub(r"\\([\[\]\\])", r"\1", match["label"]).strip()
                    yield FileMarker(
                        row,
                        match.start(),
                        pos,
                        path,
                        scheme == "attach",
                        label or None,
                        explicit_fragment=explicit_fragment,
                    )
                continue
            start = match.start("scheme")
            attach = match["scheme"] == "attach:"
            if text.startswith('"', pos):
                quoted = _QUOTED_PATH.match(text, pos)
                if quoted is None:
                    break
                pos = quoted.end()
                fragment = quoted[2] or ""
                if attach and fragment:
                    continue
                wrapper = match["em"]
                if wrapper and fragment.endswith(wrapper):
                    start = match.start()
                    fragment = fragment[: -len(wrapper)]
                elif wrapper and text.startswith(wrapper, pos):
                    start = match.start()
                    pos += len(wrapper)
                if pos < len(text) and not (text[pos].isspace() or text[pos] in _PROSE):
                    continue
                yield FileMarker(
                    row, start, pos, quoted[1] + fragment, attach, explicit_fragment=bool(fragment)
                )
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


def _link_end(text: str, pos: int, *, literal: bool) -> tuple[int | None, int]:
    """Return the destination end and where scanning can resume."""
    escaped_open = text.startswith(r"\(", pos - 2)
    escaped_depth = 0
    # In a quoted path even unmatched parentheses are literal.
    scheme = _FILE_DESTINATION.match(text, pos)
    if scheme and text.startswith('"', scheme.end()):
        if not (quoted := _QUOTED_PATH.match(text, scheme.end())):
            return None, len(text)
        pos = quoted.end()
    depth = 1
    while pos < len(text):
        if text[pos] == "\\":
            # A paired escape inside the filename belongs to that name.
            # Only an outer escape at a boundary can close the destination.
            if escaped_open and text.startswith(r"\(", pos):
                escaped_depth += 1
            elif escaped_open and text.startswith(r"\)", pos):
                if escaped_depth:
                    escaped_depth -= 1
                elif depth == 1 and _AFTER_CLOSE.match(text, pos + 2):
                    return pos, pos + 2
            pos += 1
        elif text[pos] == "(":
            depth += 1
        elif text[pos] == ")":
            depth -= 1
            if not depth:
                return pos, pos + 1
        elif scheme and not literal:
            # Resume at the next independent link or code span after a broken
            # destination. Re-entering inside a code example could grant it.
            if text[pos] == "`":
                break
            if (
                text[pos] in "!["
                and text[pos - 1].isspace()
                and (following := _NEXT.match(text, pos))
                and following["link"]
            ):
                break
        pos += 1
    return None, pos
