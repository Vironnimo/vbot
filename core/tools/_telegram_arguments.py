"""Telegram's Agent-facing actions, fields and lossless call repairs."""

from __future__ import annotations

from functools import cache, partial
from typing import Any, get_args

from core.channels._telegram_actions import TelegramActionName, TelegramMediaType
from core.tools._channel_send_arguments import (
    _file_list,
    _read_media_tokens,
    stand_in_message_refusal,
)
from core.tools.call_syntax import SpellingAliases, normalize_call_arguments
from core.tools.contracts import ToolContract, ToolContractError, compile_tool_contract
from core.tools.tools import JsonObject

TELEGRAM_TOOL_NAME = "telegram"
TELEGRAM_TOOL_DESCRIPTION = (
    "Send and manage Telegram messages, polls and forum topics. "
    "Your normal reply is delivered automatically. When someone replies to a message "
    "you sent or taps its run button, the input comes back to this Session."
)
_STRING = {"type": "string", "minLength": 1}
_ID = {"type": "integer", "minimum": 1}
_BUTTON = {
    "type": "object",
    "required": ["label", "data"],
    "properties": {
        "label": _STRING,
        "data": {
            **_STRING,
            "description": "Callback payload as '<prefix>:<payload>'. Max 64 UTF-8 bytes.",
        },
    },
}
_ITEM = {
    "type": "object",
    "required": ["id", "label"],
    "properties": {
        "id": {
            **_STRING,
            "description": (
                "Id the submission reports for this item, such as its id in the app that "
                "keeps the list. Max 58 UTF-8 bytes."
            ),
        },
        "label": _STRING,
        "checked": {"type": "boolean", "description": "Omit for an open item."},
    },
}
TELEGRAM_TOOL_PARAMETERS: JsonObject = {
    "type": "object",
    "required": ["action"],
    "properties": {
        "action": {
            "type": "string",
            "enum": ["list", *get_args(TelegramActionName.__value__)],
            "description": "list shows your Telegram Channels, chats and the current message ID.",
        },
        "channel_id": {
            **_STRING,
            "description": "Defaults to the current Telegram Channel or your only one.",
        },
        "chat_id": {
            "type": "integer",
            "description": (
                "Defaults to the current chat, the Session's last chat on this Channel, or "
                "its only configured chat."
            ),
        },
        "topic_id": {
            **_ID,
            "description": (
                "Send, forward or poll in this topic. Omit chat_id and topic_id together to "
                "keep the current topic. Required to rename, close or reopen a topic."
            ),
        },
        "message_id": {
            **_ID,
            "description": (
                "Message to act on. Only react defaults to the incoming message. Edit and "
                "delete work only on messages you sent."
            ),
        },
        "text": {
            **_STRING,
            "description": (
                "Send or edit text. With files, short text becomes the first caption unless "
                "caption is set."
            ),
        },
        "caption": {
            "type": "string",
            "description": (
                "Media caption up to 1024 characters. Edit with an empty caption to remove it."
            ),
        },
        "file_paths": {
            "type": "array",
            "items": _STRING,
            "minItems": 1,
            "description": (
                "Local files to send. Pass known paths directly. Relative paths start in the "
                "working directory."
            ),
        },
        "media_type": {
            "type": "string",
            "enum": list(get_args(TelegramMediaType.__value__)),
            "description": "Override file detection. Select voice or sticker explicitly.",
        },
        "parse_mode": {
            "type": "string",
            "enum": ["HTML", "MarkdownV2"],
            "description": "Omit for plain text.",
        },
        "silent": {"type": "boolean", "description": "Send, poll, forward or pin without sound."},
        "reply_to_message_id": {
            **_ID,
            "description": "Reply to this message when sending a message or poll.",
        },
        "quote": {
            **_STRING,
            "description": (
                "Exact excerpt of the reply target. Without reply_to_message_id, quotes the "
                "incoming message."
            ),
        },
        "buttons": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "array", "minItems": 1, "items": _BUTTON},
            "description": (
                "Telegram button rows. A tap on a 'run:<payload>' button wakes you with the "
                "payload. Other prefixes work only for an Extension that handles them. With "
                "an album, supply separate text for the buttons."
            ),
        },
        "checklist": {
            "type": "array",
            "minItems": 1,
            "items": _ITEM,
            "description": (
                "Telegram checklist with a done button. Item taps toggle checkmarks without "
                "waking you. The done button wakes you with the items changed since sending, "
                "by id. Cannot be combined with file_paths."
            ),
        },
        "done_label": {
            **_STRING,
            "description": (
                "Text of the checklist's done button, in the user's language. Omit for "
                "English 'Done'."
            ),
        },
        "from_chat_id": {
            "type": "integer",
            "description": "Source chat for forward. Defaults to chat_id.",
        },
        "emoji": {
            "type": "string",
            "description": (
                "For react, one reaction emoji or custom emoji ID. An empty string removes "
                "the bot's reaction."
            ),
        },
        "question": {**_STRING, "maxLength": 300},
        "options": {
            "type": "array",
            "minItems": 2,
            "maxItems": 12,
            "items": {**_STRING, "maxLength": 100},
            "description": "Poll answers in display order.",
        },
        "anonymous": {"type": "boolean", "description": "Poll voting is anonymous by default."},
        "multiple_answers": {"type": "boolean"},
        "correct_option_ids": {
            "type": "array",
            "items": {"type": "integer", "minimum": 0},
            "minItems": 1,
            "description": "Turns a poll into a quiz. Use zero-based option indices.",
        },
        "poll_explanation": {
            **_STRING,
            "description": (
                "Explanation shown after a quiz answer. Up to 200 UTF-16 units after formatting."
            ),
        },
        "topic_name": {
            **_STRING,
            "maxLength": 128,
            "description": "Name for create_topic or rename_topic.",
        },
    },
}

_SEND = {"topic_id", "silent", "parse_mode", "buttons", "reply_to_message_id", "quote"}
_FIELDS = {
    "list": set(),
    "send": _SEND | {"text", "file_paths", "media_type", "caption", "checklist", "done_label"},
    "poll": _SEND
    | {
        "question",
        "options",
        "anonymous",
        "multiple_answers",
        "correct_option_ids",
        "poll_explanation",
    },
    "forward": {"topic_id", "from_chat_id", "message_id", "silent"},
    "edit": {"message_id", "text", "caption", "parse_mode", "buttons"},
    "delete": {"message_id"},
    "react": {"message_id", "emoji"},
    "pin": {"message_id", "silent"},
    "unpin": {"message_id"},
    "create_topic": {"topic_name"},
    "rename_topic": {"topic_name", "topic_id"},
    "close_topic": {"topic_id"},
    "reopen_topic": {"topic_id"},
}
_REQUIRED = {
    "poll": {"question", "options"},
    "forward": {"message_id"},
    "delete": {"message_id"},
    "edit": {"message_id"},
    "pin": {"message_id"},
    "unpin": {"message_id"},
    "react": {"emoji"},
    "create_topic": {"topic_name"},
    "rename_topic": {"topic_id", "topic_name"},
    "close_topic": {"topic_id"},
    "reopen_topic": {"topic_id"},
}
_ALIASES = SpellingAliases(
    {
        "text": ("message", "content", "body", "msg", "message_text"),
        "chat_id": ("platform_target", "chat", "target", "to", "recipient_id"),
        "topic_id": ("thread_id", "message_thread_id", "thread", "topic"),
        "file_paths": (
            "file",
            "files",
            "file_path",
            "path",
            "paths",
            "media",
            "attachments",
            "attachment",
            "document",
            "photo",
            "image",
        ),
        "silent": ("disable_notification",),
        "anonymous": ("is_anonymous",),
        "multiple_answers": ("allows_multiple_answers",),
        "poll_explanation": ("explanation",),
        "channel_id": ("channel",),
    }
)
_BUTTON_ALIASES = SpellingAliases({"label": ("text",), "data": ("callback_data",)})


@cache
def _button_contract() -> ToolContract:
    return compile_tool_contract(name="telegram", input_schema=_BUTTON, require_closed_input=False)


@cache
def _contract() -> ToolContract:
    return compile_tool_contract(
        name="telegram", input_schema=TELEGRAM_TOOL_PARAMETERS, require_closed_input=False
    )


def normalize_telegram_arguments(arguments: Any) -> Any:
    call = normalize_call_arguments(
        _contract(),
        arguments,
        enum_fields=("action", "media_type", "parse_mode"),
        field_aliases=_ALIASES,
        field_normalizers={"file_paths": partial(_file_list, tool_name="telegram")},
    )
    if not isinstance(call, dict):
        return call
    if "action" not in call and ("text" in call or "file_paths" in call):
        call["action"] = "send"
    if call.get("action") == "send" and "text" in call:
        _read_media_tokens(call, tool_name="telegram")
    if isinstance(call.get("buttons"), list):
        call["buttons"] = [
            [
                normalize_call_arguments(_button_contract(), item, field_aliases=_BUTTON_ALIASES)
                for item in row
            ]
            if isinstance(row, list)
            else row
            for row in call["buttons"]
        ]
    return call


# Fields an action has no use for but whose presence cannot change its effect: list
# shows every chat, and a message id names one message across the chat's topics.
_IGNORED = {
    "list": {"chat_id", "topic_id"},
    **{action: {"topic_id"} for action in ("edit", "delete", "react", "pin", "unpin")},
}


def validate_telegram_arguments(call: JsonObject) -> None:
    """Check one normalized call; drop fields that cannot change what the action does."""
    action = call["action"]
    for key in _IGNORED.get(action, ()):
        call.pop(key, None)
    fields = set(call) - {"action", "channel_id"}
    if action != "list":
        fields.discard("chat_id")
    unexpected = fields - _FIELDS[action]
    if unexpected:
        raise ToolContractError(
            f"{action} does not use {', '.join(sorted(unexpected))}. Remove those fields "
            "or choose the intended action."
        )
    missing = _REQUIRED.get(action, set()) - fields
    if missing:
        raise ToolContractError(f"{action} requires {', '.join(sorted(missing))}.")
    if any(call.get(key) == 0 for key in ("chat_id", "from_chat_id")):
        raise ToolContractError("Use a nonzero chat ID from action=list.")
    if action == "send":
        if not call.get("text", "").strip() and not call.get("file_paths"):
            raise ToolContractError("To send a message, provide text or file_paths.")
        if "file_paths" not in fields and fields & {"caption", "media_type"}:
            raise ToolContractError(
                "Use caption or media_type with file_paths. For a text message use text."
            )
        if "file_paths" in fields and "checklist" in fields:
            raise ToolContractError("Send the checklist as a separate text message from the files.")
    if action == "edit":
        if {"text", "caption"} <= fields:
            raise ToolContractError("Edit either text or caption in one call.")
        if not fields & {"text", "caption", "buttons"}:
            raise ToolContractError("To edit a message, supply text, caption or buttons.")
        if "parse_mode" in fields and not fields & {"text", "caption"}:
            raise ToolContractError("For a buttons-only edit, omit parse_mode.")
    if action in ("send", "edit") and (
        reason := stand_in_message_refusal(call, tool_name="telegram")
    ):
        raise ToolContractError(reason)
    if action == "react" and call["emoji"] and not call["emoji"].strip():
        raise ToolContractError("Use one reaction emoji or an empty string to remove the reaction.")
