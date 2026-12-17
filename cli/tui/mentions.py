"""The terminal equivalent of WebUI file-mention token and listing resolution."""

from __future__ import annotations

import asyncio
import re
import unicodedata
from typing import TYPE_CHECKING, Any

from cli.tui.transport import ClientError

if TYPE_CHECKING:
    from cli.tui.transport import TerminalClient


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
    return '@"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unescape(text: str) -> str:
    return re.sub(r'\\(["\\])', r"\1", text)


def _closing_quote(text: str, start: int) -> int:
    index = start
    while index < len(text) and text[index] != '"':
        index += 2 if text[index] == "\\" else 1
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
    result = []
    index = 0
    while index < len(text):
        if text[index] != "@" or not can_start_mention(text, index):
            index += 1
            continue
        start = index + 1
        if start < len(text) and text[start] == '"':
            end = _closing_quote(text, start + 1)
            if end >= len(text):
                index += 1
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
    candidates = {path for token in extract_mentions(text) for path in _variants(token)}
    return [path for path in selected if path in candidates]


async def resolve_mentions(client: TerminalClient, params: dict[str, Any], text: str) -> list[str]:
    """Only tokens confirmed by the server's index/direct entries become snapshots."""
    tokens = extract_mentions(text)
    if not tokens:
        return []
    listing = await client.rpc("files.list", params)
    files = set(listing.get("files", []))
    resolved = {}
    unresolved = []
    for token in tokens:
        match = next((path for path in _variants(token) if path in files), None)
        if match:
            resolved[token] = match
        else:
            unresolved.append(token)
    directories: dict[str, set[str]] = {}
    for token in unresolved:
        for path in _variants(token):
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
        directories[directory] = {
            entry["name"] for entry in response.get("entries", []) if entry.get("kind") == "file"
        }

    await asyncio.gather(*(entries(directory) for directory in directories))
    for token in unresolved:
        for path in _variants(token):
            directory, _, name = path.rpartition("/")
            if not _outside(path) and name in directories.get(directory, set()):
                resolved[token] = path
                break
    return list(dict.fromkeys(resolved[token] for token in tokens if token in resolved))
