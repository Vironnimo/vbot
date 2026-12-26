"""Subscription image requests, streamed Responses items and carrier outcomes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from core.model_tasks._image_codec import (
    _carrier_reply,
    _decode_image_entries,
    image_data_url,
    image_options,
)
from core.model_tasks.image_types import ImageGenerationResult, ImageInput, JsonObject
from core.providers._responses_output import (
    _message_output_text_parts,
    responses_incomplete_outcome,
)
from core.providers._responses_values import _non_empty_string_or_none, _response_output_items
from core.providers.adapter import (
    TERMINAL_OUTCOME_CONTENT_FILTERED,
    TERMINAL_OUTCOME_OUTPUT_TRUNCATED,
)
from core.providers.errors import ProviderContentRefusedError, ProviderError
from core.providers.http import parse_sse_json_data, split_stream_lines
from core.providers.task_client import content_refusal_in, is_omittable_option, merge_extra_options
from core.utils.logging import get_logger

_OPENAI_CODEX_IMAGE_CARRIER_MODEL = "gpt-6-luna"
# The carrier Model sits between vBot and the image tool. Left alone it retried
# refused requests with its own rewritten prompt (a named film character became
# an original look-alike) and the calling Agent never learned of it.
_OPENAI_CODEX_IMAGE_INSTRUCTIONS = (
    "Make exactly one image_generation tool call that renders the image request in the "
    "user message. Keep its subject, named characters and content as requested; do not "
    "rewrite them. If the tool call fails, do not call the tool again; reply with one "
    "sentence that states the reason the tool reported, or that it reported none."
)
_CODEX_TERMINAL_EVENTS = ("response.completed", "response.failed", "response.incomplete", "error")
_LOGGER = get_logger("image.providers")

# OpenAI subscription image generation rides through the Codex Responses wire:
# the task model is the versionless ``chatgpt-images`` in vBot, while the request
# is carried by a subscription text model that invokes the backend
# image_generation tool, and the backend picks the image Model itself.
_OPENAI_CODEX_IMAGE_TOOL_KEYS: tuple[str, ...] = (
    "output_format",
    "output_compression",
    "moderation",
    "background",
    "size",
    "quality",
)
_OPENAI_CODEX_IMAGE_FORBIDDEN_TOOL_KEYS: tuple[str, ...] = ("n", "model")
_OPENAI_CODEX_IMAGE_PROMPT_HINT_KEYS: tuple[str, ...] = ("size", "quality", "background")


def _build_openai_codex_image_payload(
    prompt: str,
    options: JsonObject,
    *,
    input_images: tuple[ImageInput, ...] = (),
) -> tuple[JsonObject, Any]:
    """Build the subscription request and retain the fallback format for decoding."""

    tool: JsonObject = {"type": "image_generation"}
    tool.update(image_options(options, _OPENAI_CODEX_IMAGE_TOOL_KEYS))
    merge_extra_options(tool, options)
    _drop_openai_codex_forbidden_tool_keys(tool, options)

    content: list[JsonObject] = [
        {
            "type": "input_text",
            "text": _openai_codex_image_user_text(
                prompt,
                tool,
                has_input_images=bool(input_images),
            ),
        }
    ]
    content.extend(
        {
            "type": "input_image",
            "image_url": image_data_url(image),
        }
        for image in input_images
    )

    payload: JsonObject = {
        "model": _OPENAI_CODEX_IMAGE_CARRIER_MODEL,
        "stream": True,
        "store": False,
        "instructions": _OPENAI_CODEX_IMAGE_INSTRUCTIONS,
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": content,
            }
        ],
        "tools": [tool],
    }
    return payload, tool.get("output_format")


def _drop_openai_codex_forbidden_tool_keys(tool: JsonObject, options: JsonObject) -> None:
    dropped_keys = {
        key
        for key in _OPENAI_CODEX_IMAGE_FORBIDDEN_TOOL_KEYS
        if key in tool or (key in options and not is_omittable_option(options[key]))
    }
    for key in sorted(dropped_keys):
        tool.pop(key, None)
        _LOGGER.debug("Dropped unsupported OpenAI Codex image option: %s", key)


def _openai_codex_image_user_text(
    prompt: str,
    tool: Mapping[str, Any],
    *,
    has_input_images: bool = False,
) -> str:
    hints = [
        f"{key} {tool[key]}"
        for key in _OPENAI_CODEX_IMAGE_PROMPT_HINT_KEYS
        if key in tool and not is_omittable_option(tool[key])
    ]
    action = "edit the provided image(s)" if has_input_images else "render"
    if not hints:
        return f"Use the image_generation tool to {action}: {prompt}"
    return f"Use the image_generation tool to {action} ({', '.join(hints)}): {prompt}"


def _codex_output_items(snapshots: list[tuple[int, Mapping[str, Any]]]) -> list[JsonObject]:
    # Other output kinds still count towards the positions in the full list.
    snapshots = [
        (index, item)
        for index, item in snapshots
        if item.get("type") in ("image_generation_call", "message")
    ]
    # Resolve known ids first. A final list can reorder streamed items, and a
    # position can stand in for a missing id only when it names a single item.
    positions: dict[tuple[str, str], int] = {}
    for index, item in snapshots:
        if item_id := _non_empty_string_or_none(item.get("id")):
            positions[item["type"], item_id] = index
    by_position: dict[tuple[str, int], str | None] = {}
    for (kind, item_id), index in positions.items():
        slot = (kind, index)
        by_position[slot] = None if slot in by_position else item_id

    output: dict[tuple[int, str, str | None], JsonObject] = {}
    for index, item in snapshots:
        kind = item["type"]
        item_id = _non_empty_string_or_none(item.get("id")) or by_position.get((kind, index))
        if item_id is not None:
            index = positions[kind, item_id]
        # A sparse terminal item can supply the authoritative status while
        # omitting the bytes, metadata or carrier reply already received.
        merged = output.setdefault((index, kind, item_id), {})
        for key, value in item.items():
            if key not in merged or not is_omittable_option(value):
                merged[key] = value
    return [output[key] for key in sorted(output, key=lambda key: key[0])]


class ImageCarrierError(ProviderError):
    """A terminal carrier failure with a fixed, safe diagnostic for the caller."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"Image response ended early ({reason})", retryable=False)


def _codex_terminal(
    event: Mapping[str, Any],
) -> tuple[Mapping[str, Any], ProviderError | None]:
    response = event.get("response")
    if not isinstance(response, Mapping):
        response = event
    status = response.get("status")
    if event.get("type") == "response.completed" and status not in ("failed", "incomplete"):
        return response, None
    error = response.get("error", event.get("error"))
    if refusal := content_refusal_in(error):
        return response, refusal
    outcome = responses_incomplete_outcome(response)
    if outcome == TERMINAL_OUTCOME_CONTENT_FILTERED:
        return response, ProviderContentRefusedError()
    code = error.get("code") if isinstance(error, Mapping) else event.get("code")
    # Never echo free-form Provider values into an Agent's result or the log.
    if outcome == TERMINAL_OUTCOME_OUTPUT_TRUNCATED:
        issue = "max_output_tokens"
    elif code == "server_error":
        issue = "server_error"
    elif status == "incomplete" or event.get("type") == "response.incomplete":
        issue = "incomplete"
    else:
        issue = "failed"
    return response, ImageCarrierError(issue)


def _parse_openai_codex_image_response(
    sse_body: str,
    *,
    model: str,
    requested_output_format: Any = None,
) -> ImageGenerationResult:
    terminal: Mapping[str, Any] | None = None
    failure: ProviderError | None = None
    snapshots: list[tuple[int, Mapping[str, Any]]] = []

    for data in _iter_sse_data_from_text(sse_body):
        if data.strip() == "[DONE]":
            continue
        event = parse_sse_json_data(data, context="OpenAI Codex image generation")
        if not isinstance(event, Mapping):
            continue
        event_type = event.get("type")
        if event_type == "response.output_item.done":
            item = event.get("item")
            if isinstance(item, Mapping):
                index = event.get("output_index")
                if type(index) is not int or index < 0:
                    index = len(snapshots)
                snapshots.append((index, item))
        elif event_type in _CODEX_TERMINAL_EVENTS:
            terminal, failure = _codex_terminal(event)
            snapshots.extend(enumerate(_response_output_items(terminal.get("output"))))

    if terminal is None:
        # A closed HTTP body or [DONE] alone confirms no carrier outcome.
        # Finished image calls remain usable, but progress text is not a refusal.
        failure = ImageCarrierError("incomplete")

    image_items: list[JsonObject] = []
    carrier_texts: list[str] = []
    for item in _codex_output_items(snapshots):
        if item.get("type") == "image_generation_call":
            if item.get("status") not in (None, "completed"):
                item.pop("result", None)
            image_items.append(item)
        elif item.get("type") == "message":
            carrier_texts.extend(_message_output_text_parts(item.get("content")))

    images, failures = _decode_image_entries(
        image_items, field="result", requested_output_format=requested_output_format
    )
    if not images:
        if failure is not None:
            raise failure
        # The tool reports a refused render only as an item with status
        # "failed" and no reason; the carrier's reply carries the reason. A
        # reply without any image call is the carrier declining by itself.
        reply = _carrier_reply(carrier_texts)
        refused = (image_items and all(item.get("status") == "failed" for item in image_items)) or (
            not image_items and reply
        )
        if refused:
            raise ProviderContentRefusedError(reply)
        if not image_items:
            raise ProviderError(
                "OpenAI Codex image response contains no final image",
                retryable=True,
            )
        raise ProviderError(
            "OpenAI Codex image response images could not be decoded",
            retryable=True,
        )

    raw: JsonObject = {"image_generation_calls": image_items}
    if terminal is not None:
        raw["response"] = dict(terminal)

    return ImageGenerationResult(
        images=images,
        model=model,
        usage=_openai_codex_usage(terminal),
        raw=raw,
        failures=failures,
        carrier_issue=failure.reason
        if isinstance(failure, ImageCarrierError)
        else "refused"
        if failure
        else None,
    )


def _iter_sse_data_from_text(body: str):
    data_parts: list[str] = []
    for line in split_stream_lines(body.removeprefix("\ufeff")):
        if line == "":
            if data_parts:
                yield "\n".join(data_parts)
                data_parts = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            data_parts.append(line[len("data:") :].lstrip(" "))
    if data_parts:
        yield "\n".join(data_parts)


def _openai_codex_usage(completed_response: Mapping[str, Any] | None) -> JsonObject | None:
    if completed_response is None:
        return None

    usage: JsonObject = {}
    tool_usage = completed_response.get("tool_usage")
    if isinstance(tool_usage, Mapping):
        image_usage = tool_usage.get("image_gen")
        if isinstance(image_usage, Mapping):
            usage["image_gen"] = dict(image_usage)

    response_usage = completed_response.get("usage")
    if isinstance(response_usage, Mapping):
        usage["response"] = dict(response_usage)

    return usage or None


def codex_response_usage(body: str) -> tuple[JsonObject, ProviderError | None]:
    """Read Usage before image decoding, keeping telemetry from malformed responses."""
    terminal: Mapping[str, Any] | None = None
    failure: ProviderError | None = None
    for data in _iter_sse_data_from_text(body):
        if data.strip() == "[DONE]":
            continue
        try:
            event = parse_sse_json_data(data, context="OpenAI Codex image accounting")
        except ProviderError:
            # The ordinary parser owns malformed-content errors. Earlier
            # reported Usage is still valid even when later data is broken.
            continue
        if isinstance(event, Mapping) and event.get("type") in _CODEX_TERMINAL_EVENTS:
            terminal, failure = _codex_terminal(event)
    usage = _openai_codex_usage(terminal) or {}
    return usage, failure
