"""Apply Model-route policy at the last boundary before a Provider request."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from core.chat._effort_epoch import EffortState
from core.chat.messages import JsonObject
from core.providers._tool_calls import _normalize_tool_call_ids
from core.providers.adapter import (
    MISTRAL_TOOL_CALL_ID_PROFILE,
    TOOL_RESULT_CONTENT_BLOCKS_FIELD,
    RequestContextText,
    neutralize_system_reminder_tags,
)
from core.providers.effort_updates import (
    EFFORT_BASE_KWARG,
    is_effort_update,
    without_effort_updates,
)
from core.secrets.agent_secrets import EMPTY_MASKER, SecretMasker
from core.tools import model_tool_name
from core.utils.text_memo import TextMemo

SYSTEM_REMINDER_OPEN_TAG = "<system-reminder>"
SYSTEM_REMINDER_CLOSE_TAG = "</system-reminder>"


class _SystemReminderContent(RequestContextText):
    """Request content that Chat rendered as System Reminders.

    The type marks provenance for ``model_facing_request``: only content of
    this type keeps real System Reminder tags. Every string operation returns
    a plain ``str``, so content that anything rewrites, such as an Extension
    ``context`` hook, loses the mark and is neutralized like any other text.
    As request context, it is no user turn for an Adapter either.
    """

    secret_records: tuple[tuple[str, str], ...] = ()


def system_reminder_request_message(*bodies: str) -> JsonObject:
    """Return the request message that carries kernel System Reminders.

    Each body becomes one tagged reminder block. Look-alike tags inside a body
    are neutralized first, so the wrappers are the only real tags it holds.
    """

    content = "\n".join(
        f"{SYSTEM_REMINDER_OPEN_TAG}\n"
        f"{neutralize_system_reminder_tags(body)}\n"
        f"{SYSTEM_REMINDER_CLOSE_TAG}"
        for body in bodies
    )
    return {"role": "user", "content": _SystemReminderContent(content)}


def is_system_reminder_request_message(message: JsonObject) -> bool:
    """Return whether ``message`` was built by ``system_reminder_request_message``."""

    return message.get("role") == "user" and isinstance(
        message.get("content"), _SystemReminderContent
    )


def route_effort(
    effort: EffortState | None,
    messages: list[JsonObject],
    *,
    adapter: Any,
    model_id: str,
    fallback: str | None,
) -> tuple[list[JsonObject], JsonObject]:
    """Return one request's messages and thinking effort keyword arguments for its route.

    The request asks for the effort now in effect (*fallback*, the Agent's, for
    a request without a Session's effort state). A route that takes effort
    updates (``adapter.effort_updates``) also gets the effort the prompt epoch
    started from and keeps the history's updates, so it can keep its prompt
    cache; every other route gets no updates (``core.providers.effort_updates``).
    """

    current = fallback if effort is None else effort.current or None
    if not any(is_effort_update(message) for message in messages):
        return messages, {"thinking_effort": current}
    if effort is not None and adapter.effort_updates(model_id):
        return messages, {"thinking_effort": current, EFFORT_BASE_KWARG: effort.pin.effort}
    return without_effort_updates(messages), {"thinking_effort": current}


class ModelFacingHistory:
    """Reuse immutable text projections across a Run's outgoing requests."""

    def __init__(self) -> None:
        self._masker: SecretMasker | None = None
        self._memoized_masker = EMPTY_MASKER
        self._neutralize = TextMemo(neutralize_system_reminder_tags, byte_limit=2 * 1024**2)

    def project(
        self,
        messages: list[JsonObject],
        tools: list[JsonObject],
        masker: SecretMasker,
        *,
        shell_name: str | None,
    ) -> tuple[list[JsonObject], list[JsonObject]]:
        if masker is not self._masker:
            self._memoized_masker = masker.memoized_text(byte_limit=4 * 1024**2)
            self._masker = masker
        return model_facing_request(
            messages,
            tools,
            self._memoized_masker,
            shell_name=shell_name,
            neutralize=self._neutralize,
        )


def model_facing_request(
    messages: list[JsonObject],
    tools: list[JsonObject],
    masker: SecretMasker = EMPTY_MASKER,
    *,
    shell_name: str | None = None,
    neutralize: Callable[[str], str] = neutralize_system_reminder_tags,
) -> tuple[list[JsonObject], list[JsonObject]]:
    """Project one Provider request onto what the Model reads.

    Session history, dispatch and Run events keep registry names; only the
    request renames Tools that have a host-specific Model name, such as the
    shell Tool on Windows (``core.tools.model_names``).

    Only Chat's own System Reminders keep real ``<system-reminder>`` tags.
    Look-alike tags are neutralized in user text and text blocks, Assistant
    content and readable Reasoning, and Tool Result content blocks; Provider
    wires neutralize the Tool Result body when they render it
    (``tool_result_text``) and the readable text they replay from
    ``reasoning_meta``. System messages, ``reasoning_meta`` itself and Tool
    call arguments are never neutralized. The projection is deterministic and
    returns unchanged items as they are; persisted history is never modified.

    The receiving Session's masker projects known values and stored references
    in readable messages, Tool definitions and their arguments. Native Reasoning
    metadata that would need masking is omitted as a unit to preserve signatures.
    """

    def renamed(item: JsonObject) -> JsonObject:
        name = item.get("name")
        if (
            isinstance(name, str)
            and (shown := model_tool_name(name, shell_name=shell_name)) != name
        ):
            return {**item, "name": shown}
        return item

    projected: list[JsonObject] = []
    for message in mask_request_messages(messages, masker):
        if message.get("programmatic"):
            continue
        role = message.get("role")
        changes: JsonObject = {}
        if role == "user":
            if not is_system_reminder_request_message(message):
                _neutralize_field(message, "content", changes, neutralize)
        elif role == "assistant":
            _neutralize_field(message, "content", changes, neutralize)
            _neutralize_field(message, "reasoning", changes, neutralize)
            calls = message.get("tool_calls")
            if isinstance(calls, list):
                renamed_calls = [
                    renamed(call) if isinstance(call, dict) else call for call in calls
                ]
                if any(new is not old for new, old in zip(renamed_calls, calls, strict=True)):
                    changes["tool_calls"] = renamed_calls
        elif role == "tool":
            _neutralize_field(message, TOOL_RESULT_CONTENT_BLOCKS_FIELD, changes, neutralize)
            message = renamed(message)
        projected.append({**message, **changes} if changes else message)
    return projected, [masker.mask_value(renamed(tool), include_keys=True) for tool in tools]


def mask_request_messages(messages: list[JsonObject], masker: SecretMasker) -> list[JsonObject]:
    """Mask outgoing history while preserving paired, request-unique Tool Call IDs."""
    if not masker:
        return messages
    # Nine alphanumeric characters are valid on every supported Provider wire.
    paired = _normalize_tool_call_ids(
        messages, MISTRAL_TOOL_CALL_ID_PROFILE, protect=masker.contains
    )
    return [_mask_request_message(message, masker) for message in paired]


def _mask_request_message(message: JsonObject, masker: SecretMasker) -> JsonObject:
    """Project Secret visibility without applying Provider or reminder-tag transformations."""
    original = message
    if masker.filters_references:
        from core.chat._secret_history import project_secret_history

        message = project_secret_history(message, masker)
    reprojected = message is not original
    changes: JsonObject = {}

    for key in ("content", "reasoning", "name", "tool_call_id", TOOL_RESULT_CONTENT_BLOCKS_FIELD):
        value = message.get(key)
        if key == "content" and message.get("role") == "system" and isinstance(value, str):
            from core.chat._secret_history import mask_secret_catalog_prompt

            projected = mask_secret_catalog_prompt(value, masker)
            if projected is not None:
                changes[key] = projected
                continue
        masked = _masked_text(value, masker)
        if masked is not value:
            changes[key] = masked
            reprojected = True
    calls = message.get("tool_calls")
    if isinstance(calls, list):
        masked_calls = masker.mask_value(calls, include_keys=True)
        if masked_calls is not calls:
            changes["tool_calls"] = masked_calls
            reprojected = True
    metadata = message.get("reasoning_meta")
    if metadata is not None and (
        reprojected or masker.mask_value(metadata, include_keys=True) is not metadata
    ):
        changes["reasoning_meta"] = None
    return {**message, **changes} if changes else message


def _masked_text(value: Any, masker: SecretMasker) -> Any:
    """Mask readable block fields while preserving binary payloads and storage identifiers."""

    if isinstance(value, str):
        if not masker.contains(value):
            return value
        masked = masker.mask(value)
        # Masking only swaps Secret values for references: rendered context keeps its mark.
        if isinstance(value, _SystemReminderContent):
            protected = _SystemReminderContent(masked)
            protected.secret_records = value.secret_records
            return protected
        return type(value)(masked) if isinstance(value, RequestContextText) else masked
    if not isinstance(value, list):
        return value
    blocks = list(value)
    changed = False
    for index, block in enumerate(blocks):
        if isinstance(block, dict):
            fields = {
                key: masker.mask(text)
                for key in ("text", "filename", "path", "transcription", "media_type")
                if isinstance(text := block.get(key), str) and masker.contains(text)
            }
            if fields:
                blocks[index] = {**block, **fields}
                changed = True
    return blocks if changed else value


def _neutralize_field(
    message: JsonObject, key: str, changes: JsonObject, neutralize: Callable[[str], str]
) -> None:
    """Record ``key`` in ``changes`` when neutralizing its readable text changes it."""

    value = message.get(key)
    neutralized = _neutralized_text(value, neutralize)
    if neutralized is not value:
        changes[key] = neutralized


def _neutralized_text(value: Any, neutralize: Callable[[str], str]) -> Any:
    """Neutralize a string, or the ``text`` of each block in a content list.

    Other blocks, such as media and native documents, stay unchanged. Returns
    ``value`` itself when nothing changes.
    """

    if isinstance(value, str):
        neutralized = neutralize(value)
        if neutralized == value:
            return value
        return (
            RequestContextText(neutralized)
            if isinstance(value, RequestContextText)
            else neutralized
        )
    if not isinstance(value, list):
        return value
    blocks = list(value)
    changed = False
    for index, block in enumerate(blocks):
        if isinstance(block, dict) and isinstance(text := block.get("text"), str):
            neutralized = neutralize(text)
            if neutralized != text:
                blocks[index] = {**block, "text": neutralized}
                changed = True
    return blocks if changed else value
