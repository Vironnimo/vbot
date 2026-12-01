"""Read ``channel_send`` calls written in vBot's schema or another messaging dialect.

Models send chat messages with the fields of messaging Tools they know: OpenClaw's
``message`` Tool (``channel`` as a platform name, ``target``, ``media``,
``attachments``), Hermes' ``send_message`` (``target`` as ``platform:chat:thread``,
``MEDIA:<path>`` inside the text, ``action: list``), and generic chat APIs
(``chat_id``, ``text``, ``files``). This owner maps them onto the canonical fields.

Which Channel a ``channel`` or ``target`` names depends on the calling Agent's
Channels, so both stay unadvertised and reach the handler, which resolves them
against the Agent's configuration and refuses what it cannot read exactly.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Any

from core.channels.config import ALLOWED_CHANNEL_PLATFORMS
from core.tools.call_syntax import (
    SpellingAliases,
    is_placeholder,
    normalize_call_arguments,
    spelling,
)
from core.tools.contracts import (
    ToolContract,
    ToolContractError,
    compile_tool_contract,
    decode_json_argument,
)

ACTION_FIELD = "action"
CHANNEL_FIELD = "channel"
TARGET_FIELD = "target"

UNADVERTISED_PARAMETERS: dict[str, Any] = {
    ACTION_FIELD: {"type": "string", "enum": ["send", "list"]},
    CHANNEL_FIELD: {"type": "string", "minLength": 1},
    TARGET_FIELD: {"type": "string", "minLength": 1},
}
REFUSAL_PREFIX = "channel_send was not run: "

_CALL_ORDER = (
    "channel_id",
    "platform_target",
    "thread_id",
    "message",
    "file_paths",
    "buttons",
    "checklist",
    "done_label",
)
_LONG_TEXT = 120
_STAND_INS = {
    "message": "<the message from this call>",
    "buttons": "<the buttons from this call>",
    "checklist": "<the checklist from this call>",
}
_TEMPLATE = re.compile(r"^\s*<[^<>]+>\s*$")
_MEDIA_LINE = re.compile(r'MEDIA:(?:"([^"\r\n]+)"|([^\s"\'`<>]+))[ \t]*')
_CODE_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_FILE_OBJECT_KEYS = frozenset(
    spelling(key)
    for key in ("path", "file_path", "filepath", "media", "file", "url", "source", "src")
)

_FIELD_ALIASES = SpellingAliases(
    {
        "message": ("text", "content", "body", "msg", "message_text", "caption"),
        "platform_target": (
            "chat_id",
            "chat",
            "to",
            "recipient",
            "recipient_id",
            "target_id",
            "conversation_id",
            "peer_id",
            "destination",
        ),
        "thread_id": ("topic_id", "message_thread_id", "thread", "topic"),
        "file_paths": (
            "files",
            "file",
            "file_path",
            "path",
            "paths",
            "attachments",
            "attachment",
            "media",
            "media_path",
            "media_paths",
            "media_url",
            "image",
            "images",
            "image_path",
            "image_paths",
            "document",
            "documents",
            "photo",
            "photos",
        ),
        CHANNEL_FIELD: ("channel_name", "platform"),
    }
)
_ACTION_WORDS = SpellingAliases(
    {
        "send": ("send_message", "message", "post", "reply", "notify", "send_file", "upload"),
        "list": ("list_targets", "targets", "list_channels", "channels", "directory"),
    }
)


def normalize_channel_send_arguments(contract: ToolContract, arguments: Any) -> Any:
    """Return the canonical ``channel_send`` arguments for one Model call."""
    normalized = normalize_call_arguments(
        contract,
        arguments,
        enum_fields=(ACTION_FIELD,),
        field_aliases=_FIELD_ALIASES,
        field_normalizers={ACTION_FIELD: _action_word, "file_paths": _file_list},
    )
    if not isinstance(normalized, dict):
        return normalized
    destinations = ("channel_id", "platform_target", "thread_id", CHANNEL_FIELD, TARGET_FIELD)
    for name in (*destinations, "message", "done_label"):
        if name not in normalized:
            continue
        item = normalized[name]
        if item is None or (isinstance(item, str) and not item.strip()):
            del normalized[name]
    for name in destinations:
        item = normalized.get(name)
        if isinstance(item, (list, dict)):
            raise ToolContractError(
                f"{REFUSAL_PREFIX}Nothing was sent. Supply {name} as one destination, "
                "or omit it only if the default destination is intended."
            )
        if isinstance(item, str) and (is_placeholder(item) or _TEMPLATE.match(item)):
            raise ToolContractError(
                f'{REFUSAL_PREFIX}{name} "{item}" is a stand-in, not a destination. '
                f"Nothing was sent. Supply the intended destination, or omit {name} only "
                "if the default destination is intended."
            )
    for name in ("file_paths", "buttons", "checklist"):
        if normalized.get(name) == []:
            del normalized[name]  # An empty list asks for nothing.
    channel_id = normalized.get("channel_id")
    if (
        isinstance(channel_id, str)
        and spelling(channel_id) in ALLOWED_CHANNEL_PLATFORMS
        and CHANNEL_FIELD not in normalized
    ):
        # A platform name where a Channel id belongs: the handler takes the Channel with
        # that id, else the Agent's only Channel on that platform, else asks.
        normalized[CHANNEL_FIELD] = normalized.pop("channel_id")
    action = normalized.get(ACTION_FIELD)
    if action == "send":
        del normalized[ACTION_FIELD]
    elif action is not None and action != "list":
        raise ToolContractError(
            f'{REFUSAL_PREFIX}action "{action}" is not something channel_send does; it sends '
            "a message or files to a chat. To send, leave action out."
        )
    _read_media_tokens(normalized)
    buttons = normalized.get("buttons")
    if isinstance(buttons, list):
        normalized["buttons"] = [
            [
                normalize_call_arguments(
                    _button_contract(),
                    button,
                    field_aliases=SpellingAliases({"label": ("text",), "data": ("callback_data",)}),
                )
                for button in row
            ]
            if isinstance(row, list)
            else row
            for row in buttons
        ]
    return normalized


@cache
def _button_contract() -> ToolContract:
    return compile_tool_contract(
        name="channel_send",
        input_schema={
            "type": "object",
            "properties": {"label": {"type": "string"}, "data": {"type": "string"}},
        },
        require_closed_input=False,
    )


def render_call(arguments: Mapping[str, Any], **overrides: Any) -> str:
    """Render a canonical ``channel_send`` call as compact JSON; None removes a field."""
    call = {**arguments, **overrides}
    ordered: dict[str, Any] = {}
    for name in _CALL_ORDER:
        if call.get(name) is not None:
            ordered[name] = call[name]
    message = ordered.get("message")
    if isinstance(message, str) and len(message) > _LONG_TEXT:
        ordered["message"] = _STAND_INS["message"]
    for name in ("buttons", "checklist"):
        if name in ordered and not isinstance(ordered[name], str):
            ordered[name] = _STAND_INS[name]
    return json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))


def refusal(text: str, arguments: Mapping[str, Any], **overrides: Any) -> str:
    """Return a refusal that ends with the corrected call."""
    return f"{REFUSAL_PREFIX}{text} Send: {render_call(arguments, **overrides)}"


def choice(text: str, calls: list[str]) -> str:
    """Return a refusal offering one complete call per reading."""
    return f"{REFUSAL_PREFIX}{text} " + " or ".join(calls)


def _action_word(value: Any) -> Any:
    if not isinstance(value, str):
        raise ToolContractError(f"{REFUSAL_PREFIX}Nothing was sent. Set action to send or list.")
    return _ACTION_WORDS.get(value, value)


def _file_list(value: Any) -> Any:
    """One path, a path object (``{"media": ...}``) or a list of either becomes a list."""
    if isinstance(value, str) and value.lstrip().startswith("["):
        try:
            decoded = decode_json_argument(value, {"type": "array"})
        except ValueError:
            pass  # A local filename can start with a bracket.
        else:
            if isinstance(decoded, list):
                value = decoded
    items = value if isinstance(value, list) else [value]
    paths: list[Any] = []
    for index, item in enumerate(items):
        if isinstance(item, dict):
            fields = [
                (key, entry) for key, entry in item.items() if spelling(key) in _FILE_OBJECT_KEYS
            ]
            if not fields:
                paths.append(item)
                continue
            first_key, path = fields[0]
            for key, other in fields[1:]:
                if other != path:
                    raise ToolContractError(
                        f"{REFUSAL_PREFIX}file_paths[{index}] gives different paths in "
                        f"{first_key} and {key}. Nothing was sent. Supply only the intended "
                        "local path."
                    )
            unsupported = [
                key
                for key, entry in item.items()
                if spelling(key) not in _FILE_OBJECT_KEYS
                and entry not in (None, "")
                and not (
                    spelling(key) == "type"
                    and entry in ("file", "attachment")
                    or spelling(key) in ("filename", "name")
                    and isinstance(path, str)
                    and entry == Path(path).name
                )
            ]
            if unsupported:
                raise ToolContractError(
                    f"{REFUSAL_PREFIX}file_paths[{index}] has unsupported field(s): "
                    f"{', '.join(unsupported)}. Nothing was sent. Use local file paths; put "
                    "accompanying text in message and rename a local copy to choose its "
                    "sent filename."
                )
            paths.append(path)
        elif not (isinstance(item, str) and not item.strip()) and item is not None:
            paths.append(item)
    return paths


def _read_media_tokens(arguments: dict[str, Any]) -> None:
    """Read standalone, unquoted ``MEDIA:<path>`` lines without rewriting other text."""
    message = arguments.get("message")
    if not isinstance(message, str) or "MEDIA:" not in message:
        return
    found: list[str] = []
    kept: list[str] = []
    fence: str | None = None
    for line in message.splitlines(keepends=True):
        text = line.rstrip("\r\n")
        marker = _CODE_FENCE.fullmatch(text)
        if marker is not None:
            delimiter, suffix = marker.groups()
            if fence is None:
                fence = delimiter
            elif delimiter[0] == fence[0] and len(delimiter) >= len(fence) and not suffix.strip():
                fence = None
            kept.append(line)
            continue
        match = _MEDIA_LINE.fullmatch(text) if fence is None else None
        if match is None:
            if fence is None and text.startswith("MEDIA:"):
                raise ToolContractError(
                    f"{REFUSAL_PREFIX}Nothing was sent. The standalone MEDIA: line is not "
                    "a readable file marker. Put its exact local path in file_paths and "
                    "remove that line from message; keep any accompanying text."
                )
            kept.append(line)
        else:
            quoted, plain = match.groups()
            found.append(quoted or plain)
    if not found:
        return
    rest = "".join(kept)
    existing = arguments.get("file_paths")
    paths = list(existing) if isinstance(existing, list) else []
    for path in found:
        if path not in paths:
            paths.append(path)
    arguments["file_paths"] = paths
    if rest.strip():
        arguments["message"] = rest
    else:
        del arguments["message"]


def stand_in_message_refusal(call: Mapping[str, Any]) -> str | None:
    """The refusal for a message that is a stand-in such as ``<text to send>``, else None.

    ``call`` is the canonical call with its Channel and chat resolved, so the
    files-only alternative reaches the same chat. A stand-in is never sent.
    """
    message = call.get("message")
    if not isinstance(message, str) or not _TEMPLATE.match(message):
        return None
    text = f'message "{message.strip()}" is a stand-in, so nothing was sent.'
    if call.get("file_paths"):
        return refusal(
            f"{text} Put the actual text in its place, or send the files alone.",
            call,
            message=None,
        )
    return f"{REFUSAL_PREFIX}{text} Send the actual text in its place."


__all__ = [
    "ACTION_FIELD",
    "CHANNEL_FIELD",
    "REFUSAL_PREFIX",
    "TARGET_FIELD",
    "UNADVERTISED_PARAMETERS",
    "choice",
    "normalize_channel_send_arguments",
    "refusal",
    "render_call",
    "stand_in_message_refusal",
]
