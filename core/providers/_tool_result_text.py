"""Model-facing text of canonical Tool Results.

Sessions persist every Tool Result as the compact JSON envelope
``{"ok", "error", "data", "artifacts"}``. Provider wires send the Model a
plain-text rendering of it instead: JSON string escaping obscures multi-line
output such as code, logs and diffs, and the envelope's fixed keys cost tokens
without telling the Model anything. The rendering is deterministic, so replayed
history keeps its prompt-cache prefix. Content that is not an envelope, such as
legacy text or a compacted digest, passes through unchanged.

Only vBot's own System Reminders may reach the Model as real
``<system-reminder>`` tags. Tool output is external text, so the rendering
neutralizes look-alike tags; Chat applies the same rule to the other readable
request text (``core.chat.wire_shaping.model_facing_request``).
"""

from __future__ import annotations

import json
import re
import textwrap
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from typing import Any

from core.skills.skills import format_skill_resources

_ENVELOPE_KEYS = frozenset({"ok", "error", "data", "artifacts"})

# Success data renders its first non-empty string body field verbatim below the
# other fields, so file contents and command output read exactly as produced.
_BODY_FIELDS = ("content", "output")

_NUMBER_TEXT = re.compile(r"-?[0-9]+(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]+)?")

_EMPTY_SUCCESS_TEXT = "ok"

# An opening or closing System Reminder tag in any spelling a Model may still
# read as one: any case, whitespace inside the tag or around the slash, and
# attributes. Longer names such as ``system-reminders`` are other tags.
_SYSTEM_REMINDER_TAG_START = re.compile(r"<(?=[\s/]*system-reminder(?![\w-]))", re.IGNORECASE)

_NEUTRALIZED_TAG_START = "&lt;"


def neutralize_system_reminder_tags(text: str) -> str:
    """Return text whose look-alike System Reminder tags read as plain text.

    The ``<`` of every such tag becomes ``&lt;``. The rewrite is deterministic
    and idempotent, so replayed history keeps its prompt-cache prefix. Text
    without a look-alike tag is returned as the same object.
    """

    return _SYSTEM_REMINDER_TAG_START.sub(_NEUTRALIZED_TAG_START, text) if "<" in text else text


def tool_result_envelope(content: Any) -> Mapping[str, Any] | None:
    """Return the parsed envelope of canonical Tool message content, if it is one."""

    if not isinstance(content, str) or not content.lstrip().startswith("{"):
        return None
    try:
        value = json.loads(content)
    except ValueError:
        return None
    if not (
        isinstance(value, dict)
        and value.keys() == _ENVELOPE_KEYS
        and isinstance(value["ok"], bool)
        and isinstance(value["artifacts"], list)
    ):
        return None
    if value["ok"]:
        return value if value["error"] is None and isinstance(value["data"], dict) else None
    error = value["error"]
    if value["data"] is not None or not isinstance(error, dict):
        return None
    if not isinstance(error.get("code"), str) or not isinstance(error.get("message"), str):
        return None
    return value


type _RenderedResult = tuple[bool | None, str]
"""Envelope success flag and text. A None flag means legacy/non-envelope content."""

_CACHED_TEXT: ContextVar[Callable[[str], _RenderedResult] | None] = ContextVar(
    "tool_result_text", default=None
)


@contextmanager
def cache_tool_result_text() -> Iterator[None]:
    """Reuse immutable Tool Result renderings across one Run's wire requests."""
    # Large results have their own smaller allowance so a few file reads cannot
    # evict all ordinary results or retain more than 4M input characters per tier.
    small = lru_cache(maxsize=256)(_render_text)
    large = lru_cache(maxsize=16)(_render_text)

    def render(content: str) -> _RenderedResult:
        if len(content) <= 16 * 1024:
            return small(content)
        if len(content) <= 256 * 1024:
            return large(content)
        return _render_text(content)

    try:
        with _CACHED_TEXT.set(render):
            yield
    finally:
        small.cache_clear()
        large.cache_clear()


def _render_text(content: str) -> _RenderedResult:
    envelope = tool_result_envelope(content)
    if envelope is None:
        return None, neutralize_system_reminder_tags(content)
    return envelope["ok"], neutralize_system_reminder_tags(render_tool_result_envelope(envelope))


def canonical_tool_result_is_error(message: Mapping[str, Any]) -> bool:
    """Return whether a canonical Tool message carries a failure envelope."""
    content = message.get("content")
    if message.get("role") != "tool" or not isinstance(content, str):
        return False
    render = _CACHED_TEXT.get()
    if render is not None:
        return render(content)[0] is False
    envelope = tool_result_envelope(content)
    return envelope is not None and envelope["ok"] is False


def tool_result_text(content: Any, *, content_blocks: Sequence[Mapping[str, Any]] = ()) -> Any:
    """Return what the Model reads for canonical Tool message content.

    Render exactly once at the final wire boundary: a literal body may itself
    look like an envelope. Supplemental text follows the rendered body.
    Look-alike System Reminder tags in the returned text are neutralized.
    """

    if isinstance(content, str):
        render = _CACHED_TEXT.get() or _render_text
        _, text = render(content)
        if not content_blocks:
            return text
        content = text
    return _neutralized(_append_text(content, _supplemental_text(content_blocks)))


def tool_result_function_response(
    content: Any, *, content_blocks: Sequence[Mapping[str, Any]] = ()
) -> dict[str, Any]:
    """Return a function-response object for wires that require JSON objects.

    Envelopes render to ``{"output": text}`` or, for a failure, ``{"error": text}``.
    Other content keeps a JSON object as-is and wraps anything else as output.
    Look-alike System Reminder tags in every string of the object, keys
    included, are neutralized.
    """

    supplemental_text = _supplemental_text(content_blocks)
    if isinstance(content, str):
        render = _CACHED_TEXT.get() or _render_text
        ok, text = render(content)
        if ok is not None:
            key = "output" if ok else "error"
            return {
                key: _neutralized(_append_text(text, supplemental_text))
                if supplemental_text
                else text
            }
    if supplemental_text:
        return {"output": _neutralized(_append_text(content, supplemental_text))}
    if isinstance(content, str):
        try:
            parsed = json.loads(content)
        except ValueError:
            parsed = content
    else:
        parsed = content
    response = dict(parsed) if isinstance(parsed, Mapping) else {"output": parsed}
    return {_neutralized(key): _neutralized(value) for key, value in response.items()}


def _neutralized(value: Any) -> Any:
    """Neutralize look-alike System Reminder tags in every string of a JSON value."""

    if isinstance(value, str):
        return neutralize_system_reminder_tags(value)
    if isinstance(value, Mapping):
        return {_neutralized(key): _neutralized(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_neutralized(item) for item in value]
    return value


def _supplemental_text(content_blocks: Sequence[Mapping[str, Any]]) -> list[str]:
    return [
        text
        for block in content_blocks
        if block.get("type") == "text" and isinstance(text := block.get("text"), str) and text
    ]


def _append_text(content: Any, supplemental_text: Sequence[str]) -> Any:
    if not supplemental_text:
        return content
    base_text = content if isinstance(content, str) else ""
    return "\n\n".join(part for part in (base_text, *supplemental_text) if part)


def render_tool_result_envelope(envelope: Mapping[str, Any]) -> str:
    """Render one valid Tool Result envelope as Model-facing text.

    A failure reads ``Error (<code>): <message>`` followed by any further error
    fields. A success lists its data fields as ``name: value`` lines, omitting
    null values, and then its body field verbatim after a blank line.
    """

    body: str | None = None
    if envelope["ok"]:
        data: Mapping[str, Any] = envelope["data"]
        body_key = next(
            (key for key in _BODY_FIELDS if isinstance(data.get(key), str) and data[key]),
            None,
        )
        if body_key is not None:
            body = data[body_key]
        # Keep the machine-readable cursor in the envelope. A page that already
        # names its exact continuation needs it only once in the Model's text.
        cursor = data.get("next_offset")
        echoed_cursor = (
            isinstance(cursor, (int, str))
            and body is not None
            and (
                body.rsplit("\n[Not listed:", 1)[0]
                .rstrip()
                .endswith(f"Use offset={json.dumps(cursor)} to continue.]")
            )
        )
        lines = [
            _field(key, value, verbatim="terminal_id" in data and key in {"screen", "history"})
            for key, value in data.items()
            if key != body_key
            and value is not None
            and not (key == "next_offset" and echoed_cursor)
        ]
    else:
        error: Mapping[str, Any] = envelope["error"]
        lines = [f"Error ({error['code']}): {error['message']}"]
        lines.extend(
            _field(key, value)
            for key, value in error.items()
            if key not in {"code", "message"} and value is not None
        )
    if envelope["artifacts"] and not _speech_artifact_already_shown(envelope):
        artifacts = [
            item
            for item in envelope["artifacts"]
            if not (
                isinstance(item, dict)
                and item.get("kind") == "speech"
                and item.get("audience") == "user"
            )
        ]
        if artifacts:
            lines.append(_field("artifacts", artifacts))
    header = "\n".join(lines)
    if body is None:
        return header or _EMPTY_SUCCESS_TEXT
    return f"{header}\n\n{body}" if header else body


def _speech_artifact_already_shown(envelope: Mapping[str, Any]) -> bool:
    """Older speech results duplicated their player in the delivery record."""
    data = envelope["data"]
    artifact = data.get("artifact") if isinstance(data, Mapping) else None
    if not isinstance(artifact, dict) or artifact.get("kind") != "speech":
        return False
    player_record = {key: value for key, value in artifact.items() if key != "path"}
    artifacts: list[object] = envelope["artifacts"]
    return artifacts == [player_record]


def _field(key: str, value: Any, *, verbatim: bool = False) -> str:
    if key == "resource_files" and isinstance(value, dict):
        files, guidance, directory = (
            value.get("files"),
            value.get("guidance"),
            value.get("directory", ""),
        )
        if (
            value.keys() <= {"files", "guidance", "directory"}
            and isinstance(files, list)
            and all(isinstance(path, str) for path in files)
            and isinstance(guidance, str)
            and isinstance(directory, str)
        ):
            return format_skill_resources(files, guidance, directory)
    if isinstance(value, str):
        if not value:
            return f'{key}: ""'
        if verbatim:
            # A terminal's first visible column stays column one on the Model wire.
            return f"{key}:\n{value}"
        if "\n" in value or "\r" in value:
            return f"{key}:\n{textwrap.indent(value, '  ')}"
        # Require matching delimiters so Markdown links and sentences
        # starting with a quoted name stay readable. Keep '"17"' distinct.
        if not (
            value[0] + value[-1] in {'""', "[]", "{}"}
            or value in {"true", "false", "null"}
            or _NUMBER_TEXT.fullmatch(value)
        ):
            return f"{key}: {value}"
    return f"{key}: {json.dumps(value, ensure_ascii=False, separators=(',', ':'))}"
