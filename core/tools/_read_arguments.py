"""Read calls in other harnesses' shapes, turned into path, offset and limit.

Models trained on other agent harnesses send ``file_path``, ``start_line`` and
``end_line``, ``view_range: [10, 20]``, ``lines: "10-20"`` or ``tail: 50``. Each
shape names one exact line window, so it runs as that window. A one-file list
(``paths: ["a.py"]``, ``files: [{"path": ..., "line_ranges": [...]}]``) runs as
that file; notes such as ``explanation`` and a ``command: "view"`` request no
effect of their own and are dropped. Shapes that could mean different windows,
several files, or that contradict each other, fail with the calls to send
instead.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from functools import cache
from typing import Any, TypeGuard

from core.tools._argument_repair import same_json_value
from core.tools._swarm_references import board_post_call
from core.tools.call_syntax import SpellingAliases, normalize_call_arguments, spelling
from core.tools.contracts import ToolContract, ToolContractError, compile_tool_contract
from core.tools.model_names import model_tool_name

READ_TOOL_NAME = "read"

# Accepted but not advertised: a line filter for calls that send search fields
# to read, and the character of an ``offset`` such as "12:241", which continues
# a long line where a result cut it.
READ_HIDDEN_PARAMETERS: dict[str, Any] = {
    "pattern": {"type": "string", "minLength": 1},
    "lines": {},
    "ignore_case": {"type": "boolean"},
    "context": {"type": "integer", "minimum": 0},
    "character": {"type": "integer", "minimum": 1},
}

# Fields that exist only while a call is translated; none reaches the handler.
_TRANSLATED_FIELDS: dict[str, Any] = {
    "end_line": {"type": "integer"},
    "tail": {"type": "integer"},
    "entire": {"type": "boolean"},
}

_FIELD_ALIASES = SpellingAliases(
    {
        "path": (
            "file_path",
            "file",
            "filename",
            "target_file",
            "absolute_path",
            "relative_path",
            "relative_workspace_path",
            "directory",
            "dir",
            "dir_path",
            "folder",
        ),
        "offset": (
            "start_line",
            "line_start",
            "from_line",
            "first_line",
            "start",
            "from",
            "begin",
            "line",
            "line_number",
            "lineno",
            "start_line_one_indexed",
        ),
        "limit": (
            "max_lines",
            "num_lines",
            "number_of_lines",
            "line_count",
            "lines_to_read",
            "count",
            "n",
            "length",
            "head",
        ),
        "end_line": (
            "line_end",
            "to_line",
            "last_line",
            "end",
            "to",
            "until",
            "end_line_inclusive",
            "end_line_one_indexed_inclusive",
        ),
        "lines": ("range", "line_range", "line_ranges", "view_range", "line_numbers"),
        "tail": ("last", "last_lines", "tail_lines"),
        "entire": ("should_read_entire_file", "read_entire_file", "entire_file", "whole_file"),
        "pattern": (
            "query",
            "regex",
            "regexp",
            "search",
            "grep",
            "search_pattern",
            "search_term",
            "filter",
        ),
        "ignore_case": ("i", "case_insensitive", "ignorecase", "insensitive", "nocase"),
        "context": ("context_lines", "surrounding_lines"),
    }
)

_RANGE_ALIASES = SpellingAliases(
    {"offset": ("start", "from", "first"), "end_line": ("end", "to", "last")}
)

# Fields for multi-file searches cannot be applied to a read.
_SEARCH_FIELDS = SpellingAliases(
    {
        field: (field,)
        for field in ("glob", "include", "output_mode", "files_with_matches", "file_pattern")
    }
)

# Notes that come with a call and request no effect of their own.
_REMARKS = frozenset({"explanation", "description"})
# Lists of files to read; read shows one file per call.
_PATH_LISTS = frozenset({"paths", "filepaths", "files", "targetfiles", "absolutepaths"})

_POSITION = re.compile(r"\s*(\d+):(\d+)\s*")
_RANGE = re.compile(
    r"\s*L?(\d+)\s*(?:-|\.\.\.?|:|,|to)\s*(?:L?(\d+)|end|eof|\$)?\s*",
    re.IGNORECASE,
)


@cache
def _repair_contract() -> ToolContract:
    from core.tools.read import READ_TOOL_PARAMETERS

    schema = dict(READ_TOOL_PARAMETERS)
    schema["properties"] = {
        **READ_TOOL_PARAMETERS["properties"],
        **READ_HIDDEN_PARAMETERS,
        **_TRANSLATED_FIELDS,
    }
    return compile_tool_contract(
        name=READ_TOOL_NAME, input_schema=schema, require_closed_input=False
    )


def normalize_read_arguments(arguments: Any) -> Any:
    """Return read arguments with other harnesses' spellings translated.

    A call that asks read to change a file (``command`` other than ``view``) comes
    back as its ``command`` and ``path`` alone; the handler refuses it naming the
    Tool the Agent changes files with (``change_command_refusal``). A call that names
    a Swarm Board post as ``message_id`` instead of a path comes back as that
    ``message_id``; the handler refuses it naming the Board call
    (``message_id_refusal``).
    """
    if isinstance(arguments, dict):
        command = _change_command(arguments)
        if command is not None:
            return command
        post = _board_post(arguments)
        if post is not None:
            return post
        arguments = _one_file(_without_remarks(arguments))
    normalized = normalize_call_arguments(
        _repair_contract(),
        arguments,
        field_aliases=_FIELD_ALIASES,
        empty_as_omitted=("offset", "limit", "pattern", "context", "ignore_case", "encoding"),
    )
    if not isinstance(normalized, dict):
        return normalized
    if isinstance(normalized.get("path"), str) and not normalized["path"].strip():
        normalized["path"] = ""
    _reject_search_fields(normalized)
    result = _translate_line_window(normalized)
    # Keep explicit line units for missing-file help. Only bare offset/limit
    # could have come from a Swarm Wiki character continuation.
    first, count = result.get("offset"), result.get("limit")
    if "pattern" in result or not _is_int(first) or first <= 1:
        return result
    if (
        "lines" in normalized
        or "end_line" in normalized
        or isinstance(normalized.get("offset"), str)
        or not isinstance(arguments, dict)
        or any(name in result and name not in arguments for name in ("offset", "limit"))
        or any(_FIELD_ALIASES.get(key) in {"offset", "limit"} for key in arguments)
    ):
        result["lines"] = [first, first + count - 1 if _is_int(count) else None]
    return result


def _without_remarks(arguments: dict[str, Any]) -> dict[str, Any]:
    result = {key: value for key, value in arguments.items() if spelling(key) not in _REMARKS}
    for key, value in arguments.items():
        name = spelling(key)
        if name == "includesummaryofotherlines" and value is False or name == "command":
            del result[key]
    return result


def _change_command(arguments: dict[str, Any]) -> dict[str, Any] | None:
    """Return a call whose ``command`` asks to change a file as that command and its path."""
    for key, value in arguments.items():
        if spelling(key) == "command" and not (
            isinstance(value, str) and spelling(value) == "view"
        ):
            call = {"command": value}
            path = next(
                (
                    item
                    for name, item in arguments.items()
                    if isinstance(item, str)
                    and item
                    and _FIELD_ALIASES.get(name, spelling(name)) == "path"
                ),
                None,
            )
            if path is not None:
                call["path"] = path
            return call
    return None


def _board_post(arguments: dict[str, Any]) -> dict[str, Any] | None:
    """Return a call that names a post as ``message_id`` instead of a path as that post."""
    posts = [value for key, value in arguments.items() if spelling(key) == "messageid"]
    paths = [key for key in arguments if _FIELD_ALIASES.get(key, spelling(key)) == "path"]
    if len(posts) != 1 or paths:
        return None
    # The path only satisfies the contract: the handler refuses before reading it.
    return {"message_id": posts[0], "path": "."}


def message_id_refusal(message_id: Any, offers: Callable[[str], bool]) -> str:
    """Refuse a read of ``message_id``, naming the Swarm Board call when it is offered."""
    message = "read has no message_id: it shows the file or lists the directory given as path."
    post = board_post_call(message_id, offers)
    return f"{message} {post}" if post else message


def change_command_refusal(command: Any, edit_tool: str | None) -> str:
    """Refuse a read ``command`` that changes a file, naming ``edit_tool`` when there is one."""
    message = (
        f"read has no command {_literal(command)}: it shows the file or lists the directory "
        "given as path."
    )
    if edit_tool is not None:
        message += f" To change a file, call {model_tool_name(edit_tool)}."
    return message


def _one_file(arguments: dict[str, Any]) -> dict[str, Any]:
    """Return a call whose list of files names one file as that file's call."""
    lists = [
        key
        for key, value in arguments.items()
        if spelling(key) in _PATH_LISTS
        or (isinstance(value, list) and _FIELD_ALIASES.get(key, spelling(key)) == "path")
    ]
    result = dict(arguments)
    if len(lists) > 1 and any(isinstance(result[k], list) and len(result[k]) > 1 for k in lists):
        first, *others = lists
        for other in others:
            if result[first] != result[other]:
                raise ToolContractError.conflicting_values(
                    "path", (first, result[first]), (other, result[other]), tool_name=READ_TOOL_NAME
                )
            del result[other]
        lists = [first]
    for key in lists:
        items = result.pop(key)
        items = items if isinstance(items, list) else [items]
        if len(items) > 1:
            shared = {name: value for name, value in result.items() if name not in lists}
            calls = []
            for item in items:
                fields = shared.copy()
                for field, value in _item_fields(item).items():
                    _set(fields, field, value, (key, item))
                calls.append(_read_call(fields))
            suggestions = ", ".join(calls)
            raise ValueError(
                f"read shows one file per call. Send one call per file: {suggestions}."
            )
        for field, value in (_item_fields(items[0]) if items else {}).items():
            source = f"{key}[0].{field}" if isinstance(items[0], dict) else f"{key}[0]"
            _set(result, field, value, (source, value))
    return result


def _item_fields(item: Any) -> dict[str, Any]:
    return dict(item) if isinstance(item, dict) else {"path": item}


def _read_call(fields: dict[str, Any]) -> str:
    call = normalize_read_arguments(fields)
    if "pattern" not in call:
        call.pop("lines", None)
    if "character" in call:
        call["offset"] = f"{call.get('offset', 1)}:{call.pop('character')}"
    order = dict.fromkeys(("path", "offset", "limit", "encoding", *call))
    rendered = ", ".join(f"{key}={_literal(call[key])}" for key in order if key in call)
    return f"{model_tool_name(READ_TOOL_NAME)}({rendered})"


def _reject_search_fields(arguments: dict[str, Any]) -> None:
    fields = [key for key in arguments if key in _SEARCH_FIELDS]
    if fields:
        raise ValueError(
            f"read does not accept {', '.join(fields)}. "
            "Pass one file path to read its lines, or a directory path to list its entries."
        )


def _translate_line_window(arguments: dict[str, Any]) -> dict[str, Any]:
    result = dict(arguments)
    entire = result.pop("entire", None)
    if entire is not None and not isinstance(entire, bool):
        raise ValueError("should_read_entire_file must be true or false.")
    if entire:
        # A whole-file read ignores line bounds, as in the harness that sends it.
        for field in ("offset", "character", "limit", "lines", "end_line", "tail"):
            result.pop(field, None)

    offset = result.get("offset")
    if isinstance(offset, str):
        position = _POSITION.fullmatch(offset)
        if position is not None:
            if int(position[1]) < 1 or int(position[2]) < 1:
                raise ValueError(
                    f"offset {offset.strip()} is not a line:character position; lines and "
                    "characters count from 1."
                )
            result["offset"] = int(position[1])
            if int(position[2]) > 1 or "character" in result:
                _set(result, "character", int(position[2]), ("offset", offset))
        elif _RANGE.fullmatch(offset):
            _set(result, "lines", offset, ("offset", offset))
            del result["offset"]
        else:
            raise ValueError(
                f"offset takes a line number, not {_literal(offset)}: offset=10 starts at "
                "line 10, and offset=-10 shows the last 10 lines."
            )

    window = _line_range(result.pop("lines")) if "lines" in result else None
    end_line = _line_number(result.pop("end_line", None), "end_line")
    tail = _line_number(result.pop("tail", None), "tail")
    offset = result.get("offset")
    limit = result.get("limit")
    if any(key in result and not _is_int(result[key]) for key in ("offset", "limit")):
        # Leave invalid values for contract validation. Deriving a window from
        # a range, end or tail must not overwrite an explicit bad instruction.
        return result
    given_offset = offset if _is_int(offset) and offset != 0 else None

    if window is not None:
        window_start, window_end = window
        if given_offset is None:
            given_offset = window_start
        elif given_offset != window_start and not (
            "pattern" in result
            and window_end is not None
            and window_start < given_offset <= window_end
        ):
            raise _conflict(f"offset={offset}", _window_call(window_start, window_end, limit))
        if end_line is not None and window_end is not None and end_line != window_end:
            raise _conflict(f"end_line={end_line}", _window_call(window_start, window_end, limit))
        if window_end is not None:
            end_line = window_end
        result["offset"] = given_offset

    if end_line is not None:
        if given_offset is not None and given_offset < 0:
            raise ValueError(
                f"offset={given_offset} counts from the end, so end_line={end_line} cannot "
                f"close it. Send offset={given_offset} alone to read the last "
                f"{-given_offset} lines, or offset=<first line>, limit=<count>."
            )
        first = given_offset or 1
        if end_line < first:
            raise ValueError(
                f"The line range {first}-{end_line} ends before it starts. To read lines "
                f"{end_line}-{first}, send {_window_call(end_line, first)}."
            )
        result["offset"] = first
        if "pattern" in result:
            # A filter's limit counts output lines. Keep the original range
            # when a continuation starts in the context after a matching line.
            result["lines"] = [window[0] if window else first, end_line]
        else:
            count = end_line - first + 1
            if _is_int(limit) and limit > 0 and limit != count:
                raise _conflict(
                    f"limit={limit} (lines {first}-{first + limit - 1})",
                    f"{_window_call(first, end_line)} (lines {first}-{end_line})",
                )
            result["limit"] = count

    if tail is not None:
        if end_line is not None:
            raise _conflict(f"end_line={end_line}", f"tail={tail}")
        if given_offset is not None and given_offset != -tail:
            raise _conflict(f"offset={given_offset}", f"offset={-tail} (the last {tail} lines)")
        result["offset"] = -tail

    if _is_int(result.get("offset")) and result["offset"] == 0:
        # Zero means the default start. An explicit line 1 can revisit a transcript.
        del result["offset"]
    if _is_int(limit) and limit <= 0 and result.get("limit") == limit:
        # 0 or a negative count asks for no bound; the default bound still applies.
        del result["limit"]
    return result


def _line_range(value: Any) -> tuple[int, int | None]:
    """Return the first and last line of a range such as "10-20" or [10, 20]."""
    if isinstance(value, list) and value and all(map(_is_range, value)):
        if len(value) == 1:
            return _line_range(value[0])
        calls = "; ".join(_window_call(*_line_range(item)) for item in value)
        raise ValueError(
            f"lines={_literal(value)} names {len(value)} line ranges, and read shows one "
            f"range per call. Send one call per range: {calls}."
        )
    bounds: list[Any]
    if isinstance(value, dict):
        fields = normalize_call_arguments(_repair_contract(), value, field_aliases=_RANGE_ALIASES)
        bounds = (
            [fields.get("offset"), fields.get("end_line")]
            if fields and fields.keys() <= {"offset", "end_line"}
            else []
        )
    elif isinstance(value, list):
        bounds = list(value)
    elif isinstance(value, str) and (match := _RANGE.fullmatch(value)):
        bounds = [int(match[1]), int(match[2]) if match[2] else None]
    else:
        bounds = [value]
    if len(bounds) == 1 and _line_number(bounds[0], "lines", required=False) is not None:
        number = _line_number(bounds[0], "lines")
        raise ValueError(
            f"lines={_literal(value)} could mean the first {number} lines or line {number} "
            f"alone. Send limit={number} for the first {number} lines, or offset={number}, "
            "limit=1 for that line."
        )
    if len(bounds) != 2:
        raise ValueError(
            f"lines={_literal(value)} is not a line range. Send offset=<first line> and "
            "limit=<count>, for example offset=10, limit=11 for lines 10-20."
        )
    first = _line_number(bounds[0], "lines")
    last_value = bounds[1]
    if last_value is None or (_is_int(last_value) and last_value == -1):
        return first or 1, None
    last = _line_number(last_value, "lines")
    return first or 1, last


def _is_range(value: Any) -> bool:
    """Return whether a list item is itself a whole range, not one bound of a range."""
    return isinstance(value, (list, dict)) or (
        isinstance(value, str) and _RANGE.fullmatch(value) is not None
    )


def _line_number(value: Any, field: str, *, required: bool = True) -> int | None:
    if value is None:
        return None
    if isinstance(value, str) and value.strip().isdecimal():
        value = int(value.strip())
    if _is_int(value) and value >= 0:
        return value if value > 0 else 1
    if not required:
        return None
    raise ValueError(f"{field} must be a line number counting from 1, not {_literal(value)}.")


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _set(result: dict[str, Any], field: str, value: Any, source: tuple[str, Any]) -> None:
    if field in result and not same_json_value(result[field], value):
        raise ToolContractError.conflicting_values(
            field, (field, result[field]), source, tool_name=READ_TOOL_NAME
        )
    result[field] = value


def _window_call(first: int, last: int | None, limit: Any = None) -> str:
    if last is None:
        return f"offset={first}" + (f", limit={limit}" if _is_int(limit) and limit > 0 else "")
    return f"offset={first}, limit={last - first + 1}"


def _conflict(first: str, second: str) -> ValueError:
    return ValueError(
        f"The requested line windows disagree: {first} or {second}. Send one of them."
    )


def _literal(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


__all__ = [
    "READ_HIDDEN_PARAMETERS",
    "change_command_refusal",
    "message_id_refusal",
    "normalize_read_arguments",
]
