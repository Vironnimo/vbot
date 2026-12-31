"""The terminal equivalent of WebUI file-mention token and listing resolution."""

from __future__ import annotations

import asyncio
import re
import unicodedata
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any

from cli.tui.transport import ClientError

if TYPE_CHECKING:
    from cli.tui.transport import TerminalClient


_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
_LIST_PREFIX = re.compile(r" {0,3}(?:[-+*]|[0-9]{1,9}[.)])(?:[ \t]|(?=\r?$))")
_BLOCK = re.compile(r" {0,3}(?:>|\t)| {4}")
_QUOTES = {
    '"': '"',
    "'": "'",
    "„": "“",
    "‚": "‘",
    "“": "”",
    "‘": "’",
    "»": "«",
    "«": "»",
    "›": "‹",
    "‹": "›",
}
# A quoted file name is a single token, even if it contains quote marks or
# backticks. A quoted at-sign on its own is ordinary quoted text. An
# unfinished @" in code must not swallow a quote that opens the next word.
_DELIMITER = re.compile(
    r"""\\`+|\\.|"@"(?!\w)|@"(?:[^"\\\n]|\\.)*(?!(?<=[\s@])"[^\W_])"|@"|`+|["'„“”‚‘’«»‹›]"""
)
_LINE_BREAKS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
_ESCAPED_BREAKS = {f"u{ord(char):04x}": char for char in _LINE_BREAKS}


def _word(char: str) -> bool:
    return bool(char) and (char == "_" or unicodedata.category(char)[0] in "LMN")


def _inline_literals(text: str, start: int, end: int) -> Iterator[tuple[int, int]]:
    """Pair code before quotes, so a quote in a snippet cannot close prose."""
    markers: list[tuple[int, str]] = []
    close_only: set[int] = set()
    for match in _DELIMITER.finditer(text, start, end):
        mark = match.group()
        at = match.start()
        if mark.startswith("\\`") or mark == '@"':
            # A backslash inside code cannot escape the closing ticks. A
            # lone @ at the end of quoted prose can precede its closing quote.
            close_only.add(at + 1)
            markers.append((at + 1, mark[1:]))
            continue
        if mark[0] == "\\":
            continue
        if mark == '"@"':
            markers.extend(((at, '"'), (at + 2, '"')))
            continue
        if mark[0] == "@":
            if not can_start_mention(text, at):
                markers.append((at + 1, '"'))
                if len(mark) > 2:
                    markers.append((match.end() - 1, '"'))
            continue
        markers.append((at, mark))
    ranges = []
    for code in (True, False):
        # Index the nearest closer so unmatched opening markers don't
        # rescan the entire paragraph on every keystroke.
        following: dict[str, int] = {}
        pairs: dict[int, int] = {}
        for at, mark in reversed(markers):
            if mark.startswith("`") != code:
                continue
            after_word = at > start and _word(text[at - 1])
            if mark in ("'", "’") and after_word and _word(text[at + 1 : at + 2]):
                continue
            closer = mark if code else _QUOTES.get(mark)
            if (
                closer
                and closer in following
                and at not in close_only
                and not (after_word and mark in ('"', "'"))
            ):
                pairs[at] = following[closer]
            following[mark] = at + len(mark)
        outside = []
        until = start
        for at, mark in markers:
            if at < until:
                continue
            if at in pairs:
                until = pairs[at]
            elif code and mark.startswith("`") and at not in close_only:
                newline = text.find("\n", at, end)
                until = end + 1 if newline < 0 else newline + 1
            else:
                outside.append((at, mark))
                continue
            ranges.append((at, until))
        markers = outside
    yield from sorted(ranges)


def _list_blocks(text: str) -> dict[int, bool]:
    """Identify which list rows are literal examples and which are prose."""
    from markdown_it import MarkdownIt

    # Match the line coordinates of splitlines(), including Unicode separators.
    source = "\n".join(text.splitlines())
    rows: dict[int, bool] = {}
    items = quotes = 0
    for token in MarkdownIt("commonmark").disable("inline").parse(source):
        if token.tag == "li":
            items += token.nesting
        elif token.tag == "blockquote":
            quotes += token.nesting
        elif items and token.map and token.type in {"inline", "code_block", "fence"}:
            literal = token.type != "inline" or quotes > 0
            rows.update(dict.fromkeys(range(*token.map), literal))
    return rows


def _literal_ranges(text: str) -> Iterator[tuple[int, int]]:
    """Ranges where neither typing a token nor choosing a file can mention it."""
    offset = prose = 0
    fence = ""
    indent = 0
    saw_list = False
    list_blocks: dict[int, bool] | None = None
    for row, line in enumerate(text.splitlines(keepends=True)):
        literal = True
        if fence:
            # A fence inside a list can close at the item's indentation.
            body = line[:indent].lstrip(" ") + line[indent:]
            mark = _FENCE.match(body)
            if mark and mark[1].startswith(fence) and not body[mark.end() :].strip():
                fence = ""
        else:
            indent = 0
            while prefix := _LIST_PREFIX.match(line, indent):
                saw_list = True
                indent = prefix.end()
            body = line[indent:]
            literal = bool(_BLOCK.match(body))
            # Four columns can belong to the list marker itself. Resolve
            # ambiguous blocks once, including less indented continuations.
            if literal and saw_list and list_blocks is None:
                list_blocks = _list_blocks(text)
            if list_blocks is not None and line.startswith((" ", "\t")):
                literal = list_blocks.get(row, literal)
            if not literal:
                mark = _FENCE.match(body)
                if mark and not (mark[1][0] == "`" and "`" in body[mark.end() :]):
                    fence = mark[1]
                    literal = True
                elif body.strip():
                    offset += len(line)
                    continue
        yield from _inline_literals(text, prose, offset)
        # Include the last caret position on a literal line without a newline.
        if literal:
            yield offset, offset + len(line) + int(not line.endswith("\n"))
        offset += len(line)
        prose = offset
    if fence and text.endswith("\n"):
        yield offset, offset + 1
    yield from _inline_literals(text, prose, len(text))


def file_context(text: str, row: int, column: int) -> tuple[str, int] | None:
    """The ordinary text around this caret and its starting column on the line."""
    line_start = sum(len(line) + 1 for line in text.split("\n", row)[:row])
    position = line_start + column
    if re.search(r"\\@[^\s@]*$", text[:position]):
        return None
    left = line_start
    newline = text.find("\n", position)
    right = len(text) if newline == -1 else newline
    for start, end in _literal_ranges(text):
        if start <= position < end:
            return None
        if start > position:
            right = min(right, start)
            break
        left = max(left, end)
    return text[left:right], left - line_start


def _bare(character: str) -> bool:
    return character in "_./\\-" or unicodedata.category(character)[0] in "LMN"


def _bare_mention_end(text: str, start: int) -> int:
    end = start
    while end < len(text) and _bare(text[end]):
        end += 1
    return end


def format_mention(path: str) -> str:
    if path and all(_bare(character) for character in path):
        return "@" + path
    escaped = path.replace("\\", "\\\\").replace('"', '\\"')
    for code, char in _ESCAPED_BREAKS.items():
        escaped = escaped.replace(char, "\\" + code)
    return '@"' + escaped + '"'


def _unescape(text: str) -> str:
    def decode(match: re.Match[str]) -> str:
        code = match[1]
        if len(code) == 1:
            return code
        return _ESCAPED_BREAKS.get(code.lower(), match[0])

    return re.sub(r'\\(["\\]|u[0-9a-fA-F]{4})', decode, text)


def _closing_quote(text: str, start: int) -> int:
    index = start
    while index < len(text) and text[index] not in '"\n':
        index += 2 if text[index] == "\\" and text[index + 1 : index + 2] != "\n" else 1
    return min(index, len(text))


def can_start_mention(text: str, index: int) -> bool:
    """Whether an @ at this position starts a token, including when inserting one."""
    return index == 0 or not (_bare(text[index - 1]) or text[index - 1] == "@")


def mention_at_cursor(line: str, column: int) -> tuple[int, int, str] | None:
    """The full mention span and its query up to the cursor, including inside quotes."""
    index = 0
    while (start := line.find("@", index, column)) >= 0:
        index = start + 1
        if not can_start_mention(line, start):
            continue
        if line.startswith('"', index):
            closing = _closing_quote(line, index + 1)
            index = min(closing + 1, len(line))
            if column <= closing:
                # The rest of the line can be prose, including the opening
                # quote of the next word or another @"file name".
                opens_word = (
                    closing > column
                    and (line[closing - 1].isspace() or line[closing - 1] == "@")
                    and line[closing + 1 : closing + 2].isalnum()
                )
                end = column if closing == len(line) or opens_word else index
                return start, end, _unescape(line[start + 2 : column])
        else:
            index = _bare_mention_end(line, index)
            if column <= index:
                end = column + len(line[column:index].rstrip("."))
                return start, end, line[start + 1 : column]
    return None


def extract_mentions(text: str) -> list[str]:
    if "@" not in text:
        return []
    literals = _literal_ranges(text)
    left, right = next(literals, (len(text), len(text)))
    result = []
    index = 0
    while index < len(text):
        if index >= left:
            index = max(index, right)
            left, right = next(literals, (len(text), len(text)))
            continue
        if text[index] != "@" or not can_start_mention(text, index):
            index += 1
            continue
        start = index + 1
        if start < len(text) and text[start] == '"':
            end = _closing_quote(text, start + 1)
            if end >= left or text[end] == "\n":
                index = end
                continue
            token = _unescape(text[start + 1 : end])
            index = end + 1
        else:
            end = _bare_mention_end(text, start)
            token = text[start:end]
            index = max(end, start)
        if token and token not in result:
            result.append(token)
    return result


def _variants(token: str) -> list[str]:
    normalized = token.replace("\\", "/")
    return list(dict.fromkeys(filter(None, (token, normalized, normalized.rstrip(".,;:!?)")))))


def _outside(path: str) -> bool:
    return path.startswith("/") or bool(re.match(r"^[A-Za-z]:", path)) or ".." in path.split("/")


def retained_mentions(text: str, selected: list[str]) -> list[str]:
    if not selected:
        return []
    candidates = {path for token in extract_mentions(text) for path in _variants(token)}
    return [path for path in selected if path in candidates]


async def resolve_mentions(
    client: TerminalClient,
    params: dict[str, Any],
    text: str,
    *,
    selected: Mapping[str, str | None] | None = None,
) -> tuple[list[str], str | None]:
    """Return confirmed paths and the server directory of the selection."""
    return await _confirm_paths(client, params, extract_mentions(text), selected or {})


async def recheck_selection(client: TerminalClient, submitted: dict[str, Any]) -> None:
    """Check only the selected files, against the saved request's original scope."""
    request = submitted["request"]
    roots = submitted.get("mention_roots", {})
    selected = {
        path: roots.get(path) or request.get("expected_file_root")
        for path in submitted.get("mentions", [])
        if path in request.get("file_mentions", [])
    }
    if not selected:
        return
    params = {"agent_id": request["agent_id"]}
    if "new_session" in request:
        # A proposed Session id cannot be used to list files before admission.
        draft = request["new_session"]
        for key in ("working_project_id", "ssh_directory"):
            if key in draft:
                params[key] = draft[key]
    else:
        params["session_id"] = request["session_id"]
    await _confirm_paths(client, params, list(selected), selected)


async def _confirm_paths(
    client: TerminalClient,
    params: dict[str, Any],
    tokens: list[str],
    choices: Mapping[str, str | None],
) -> tuple[list[str], str | None]:
    if not tokens:
        return [], None
    listing = await client.rpc("files.list", params)
    root = listing.get("root")
    files = set(listing.get("files", []))
    # A confirmed selection must still be that file. Do not silently fall
    # back to a punctuation or separator variant, or another working tree.
    required: set[str] = set()
    candidates: dict[str, list[str]] = {}
    for token in tokens:
        paths = _variants(token)
        picked = [path for path in paths if path in choices]
        required.update(picked)
        candidates[token] = picked or paths
    for path in required:
        if choices[path] is not None and choices[path] != root:
            raise ClientError(
                f"The working directory changed. Reselect {format_mention(path)}, "
                "remove it or put it in backticks."
            )
    resolved = {}
    unresolved = []
    for token in tokens:
        match = next((path for path in candidates[token] if path in files), None)
        if match:
            resolved[token] = match
        else:
            unresolved.append(token)
    directories: dict[str, set[str]] = {}
    # Selected files take priority over unconfirmed handles in the listing budget.
    for token in sorted(unresolved, key=lambda token: required.isdisjoint(candidates[token])):
        for path in candidates[token]:
            directory = path.rpartition("/")[0]
            if not _outside(path) and directory not in directories and len(directories) < 20:
                directories[directory] = set()

    async def entries(directory: str) -> None:
        try:
            response = await client.rpc("files.list", {**params, "directory": directory})
        except ClientError as error:
            # A missing folder can just be a handle in the text. An incomplete
            # lookup must leave the message unsent and available for retry.
            if error.code == "invalid_request" or error.data.get("reason") in (
                "not_found",
                "not_a_directory",
            ):
                return
            raise
        if response.get("root") != root:
            raise ClientError("The working directory changed while checking files. Try again.")
        directories[directory] = {
            entry["name"] for entry in response.get("entries", []) if entry.get("kind") == "file"
        }

    await asyncio.gather(*(entries(directory) for directory in directories))
    for token in unresolved:
        for path in candidates[token]:
            directory, _, name = path.rpartition("/")
            if not _outside(path) and name in directories.get(directory, set()):
                resolved[token] = path
                break
    mentions = list(dict.fromkeys(resolved[token] for token in tokens if token in resolved))
    for path in choices:
        if path in required and path not in mentions:
            raise ClientError(
                f"Could not confirm the selected file {format_mention(path)}. "
                "Choose the file again, remove the reference or put it in backticks."
            )
    return mentions, root if required else None
