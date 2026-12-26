"""Render a call with the current display profile, recorded details and Secret grants."""

from __future__ import annotations

import copy
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from core.secrets._references import REDACTED
from core.secrets.agent_secrets import SecretMasker
from core.tools._tool_context import ToolContext
from core.tools._tool_definitions import Tool
from core.tools._tool_display import (
    ToolDisplay,
    builtin_display_mode,
    display_notice,
    small_projection_inputs,
)
from core.tools._tool_display_workers import observe_display
from core.tools.contracts import JsonObject

if TYPE_CHECKING:
    from core.tools.tools import ToolRegistry


def _detail_blocks(
    context: ToolContext | None,
    result: JsonObject | None,
    built: Sequence[JsonObject],
    *,
    recorded_first: bool,
) -> list[JsonObject]:
    """Combine execution-time detail blocks with those built from the final result.

    A failed call without an error notice, such as one rejected before its
    handler ran, shows the result's error message.
    """
    recorded = copy.deepcopy(context.presentation_details) if context is not None else []
    blocks = [*recorded, *built] if recorded_first else [*built, *recorded]
    error = result.get("error") if isinstance(result, dict) and result.get("ok") is False else None
    message = error.get("message") if isinstance(error, dict) else None
    if (
        isinstance(message, str)
        and message.strip()
        and not any(block["type"] == "notice" and block["level"] == "error" for block in blocks)
    ):
        blocks.append(display_notice("error", message))
    return blocks


def project_secret_use_labels(labels: Sequence[str], masker: SecretMasker) -> list[str]:
    """Project the typed `NAME.field (sink)` display labels for the recipient."""
    shown = []
    for label in labels:
        path, _, sink = label.partition(" ")
        name, _, field = path.partition(".")
        shown.append(
            label if masker.allows_reference(name, field or None) else f"{REDACTED} {sink}"
        )
    return shown


async def chat_display(
    registry: ToolRegistry,
    tool: Tool,
    arguments: Any,
    *,
    context: ToolContext | None = None,
    result: JsonObject | None = None,
) -> JsonObject:
    """Render optional callbacks and path inspection without blocking the chat loop."""
    name = tool.name
    display = tool.display
    dynamic = any(
        builder is not None
        for builder in (
            display.summary_builder,
            display.parts_builder,
            display.fact_builder,
            display.detail_builder,
        )
    )
    paths = context is not None and any(
        field.kind == "path" for field in (*display.primary_candidates, *display.secondary_fields)
    )
    if not dynamic and not paths and type(display) is ToolDisplay:
        return display_payload(registry, display, arguments, context, result)

    owner = (
        ("extension", tool.extension)
        if tool.extension is not None
        else ("session", context.project_id or "", context.agent_id, context.session_id)
        if context is not None
        else ("builtin", tool.name)
    )

    def current() -> bool:
        published = registry._tools.get(name)
        return (
            published is not None
            and published._dispatch_identity is tool._dispatch_identity
            and published.display is display
        )

    mode = builtin_display_mode(display) if tool.extension is None else None
    if mode == "argument_paths":
        # The captured file profile and both host fallbacks need only the
        # failure message. Never walk a successful file body to mask the row.
        error = (
            dict.get(result, "error")
            if isinstance(result, dict) and dict.get(result, "ok") is False
            else None
        )
        message = dict.get(error, "message") if isinstance(error, dict) else None
        result = {"ok": False, "error": {"message": message}} if isinstance(message, str) else None
    elif (
        mode == "arguments_only"
        and display.fact_builder is None
        and display.detail_builder is None
        and type(result) is dict
        and result.get("ok") is True
        and small_projection_inputs(result, max_characters=None)
    ):
        # Only the fallback notice can read a result for this kind of display.
        # A successful plain envelope has no notice to copy or mask here.
        result = None

    def build(check: Callable[[], None]) -> JsonObject:
        profile = display.guarded(check) if dynamic else display
        if mode in ("memory", "argument_paths"):
            return display_payload(registry, profile, arguments, context, result)
        # Arbitrary builders may outlive the call and mutate their inputs.
        detached_arguments, detached_result = copy.deepcopy((arguments, result))
        return display_payload(registry, profile, detached_arguments, context, detached_result)

    if mode == "memory" and small_projection_inputs(arguments, result, context):
        try:
            payload = display_payload(registry, display, arguments, context, result)
        except Exception:
            payload = None
    else:
        payload = await observe_display(owner, tool.extension, current, build)
    if not current():
        # This call has no current display declaration. Keep host-recorded
        # details without exposing raw arguments or consulting its successor.
        keys = (
            tuple(k for k in arguments if isinstance(k, str) and k)
            if isinstance(arguments, dict)
            else ()
        )
        return display_payload(
            registry, ToolDisplay(hidden_argument_keys=keys, details=True), {}, context, result
        )
    if payload is not None:
        return payload
    fallback = ToolDisplay(
        hidden_argument_keys=display.hidden_argument_keys,
        details=display.details or display.detail_builder is not None,
        recorded_details_first=display.recorded_details_first,
    )
    return display_payload(registry, fallback, {}, context, result)


def display_payload(
    registry: ToolRegistry,
    display: ToolDisplay,
    arguments: Any,
    context: ToolContext | None,
    result: JsonObject | None,
) -> JsonObject:
    facts = context.presentation_facts if context is not None else ()
    if context is not None:
        masker = registry.secret_masker_for(context)
        arguments = masker.mask_value(
            context.mask_prepared_secrets(arguments, include_keys=True), include_keys=True
        )
        result = masker.mask_value(
            context.mask_prepared_secrets(result, include_keys=True), include_keys=True
        )
    payload = display.to_payload(
        arguments,
        context=context,
        result=result,
        facts=facts,
    )
    if context is not None and context.presentation_media:
        payload["media_files"] = [dict(item) for item in context.presentation_media]
    if context is not None and context.presentation_secret_uses:
        masker = registry.secret_masker_for(context)
        payload["secrets_used"] = project_secret_use_labels(
            context.presentation_secret_uses, masker
        )
    if context is not None and context.presentation_widget:
        payload["widget_reference"] = dict(context.presentation_widget)
    if context is not None and context.presentation_portal:
        payload["portal"] = dict(context.presentation_portal)
    if "details" in payload:
        payload["details"] = _detail_blocks(
            context,
            result,
            payload["details"],
            recorded_first=display.recorded_details_first,
        )
    return payload
