"""The native Gemini ``generateContent`` codec."""

from __future__ import annotations

import copy
import json
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from core.providers._opencode_usage import apply_opencode_tokens, opencode_usage
from core.providers._tool_calls import claim_tool_call_id, defer_tool_calls
from core.providers.adapter import (
    TERMINAL_OUTCOME_CONTENT_FILTERED,
    TERMINAL_OUTCOME_ERROR,
    TERMINAL_OUTCOME_OUTPUT_TRUNCATED,
    TERMINAL_OUTCOME_STOP,
    TERMINAL_OUTCOME_TOOL_CALLS,
    TERMINAL_OUTCOME_UNKNOWN,
    TOOL_CALL_ARGUMENT_SEQUENCE_INDEX_FIELD,
    TerminalOutcome,
    neutralize_system_reminder_tags,
    normalize_tool_call_candidates,
    project_tool_result_content_fallbacks,
    tool_result_content_blocks,
    tool_result_function_response,
)
from core.providers.errors import (
    ProviderError,
)
from core.providers.tool_schema import render_tool_definitions
from core.usage import (
    MAX_REQUEST_TOKENS,
    discard_inconsistent_token_subsets,
    normalize_request_usage,
    request_token_count,
)

GEMINI_MAX_IMAGES_PER_REQUEST = 3_600
"""Images the Gemini wire accepts in one request."""


def gemini_input_payload(
    messages: Sequence[Mapping[str, Any]],
    *,
    media_types: Collection[str],
    tools: Sequence[Mapping[str, Any]] | None = None,
    copy_parameters: bool = True,
) -> dict[str, Any]:
    """Render the native input shared by request construction and Context estimation."""
    projected = project_tool_result_content_fallbacks(messages)
    system_parts: list[dict[str, str]] = []
    contents: list[dict[str, Any]] = []
    tool_names: dict[str, str] = {}
    replay_ids: dict[str, str] = {}
    image_count = 0
    for message in projected:
        if message.get("role") == "system":
            content = message.get("content")
            if isinstance(content, list):
                for block in content:
                    if not (
                        isinstance(block, Mapping)
                        and block.get("type") == "text"
                        and isinstance(block.get("text"), str)
                    ):
                        raise ProviderError(
                            "Gemini system instructions require text blocks", retryable=False
                        )
                    system_parts.append({"text": block["text"]})
            else:
                system_parts.append({"text": _content_text(content)})
            continue
        if message.get("role") == "assistant":
            for tool_call in message.get("tool_calls") or []:
                if not isinstance(tool_call, Mapping):
                    continue
                call_id = tool_call.get("id")
                name = tool_call.get("name")
                if isinstance(call_id, str) and isinstance(name, str):
                    tool_names[call_id] = name
        projected_message = message
        if message.get("role") == "tool":
            call_id = message.get("tool_call_id")
            if not message.get("name") and isinstance(call_id, str) and call_id in tool_names:
                projected_message = {**message, "name": tool_names[call_id]}
            if isinstance(call_id, str) and call_id in replay_ids:
                projected_message = {**projected_message, "tool_call_id": replay_ids[call_id]}
        content, added_images = _to_gemini_content(projected_message, media_types)
        image_count += added_images
        if content is not None:
            if message.get("role") == "assistant":
                replay_ids = _replay_call_ids(message, content)
            contents.append(content)
    if image_count > GEMINI_MAX_IMAGES_PER_REQUEST:
        raise ProviderError(
            f"Gemini accepts at most {GEMINI_MAX_IMAGES_PER_REQUEST} images per request",
            retryable=False,
        )
    payload: dict[str, Any] = {"contents": contents}
    if system_parts:
        payload["systemInstruction"] = {"parts": system_parts}
    if tools:
        if not isinstance(tools, Sequence) or isinstance(tools, str | bytes):
            raise ProviderError("Gemini tools must be a list", retryable=False)
        declarations = render_tool_definitions(
            tools, profile="omit_strict", copy_parameters=copy_parameters
        )
        for declaration in declarations:
            # Google's typed `parameters` accepts only an OpenAPI subset.
            # The JSON Schema field preserves canonical keywords such as uniqueItems.
            declaration["parametersJsonSchema"] = declaration.pop("parameters")
        payload["tools"] = [
            {
                "functionDeclarations": declarations,
            }
        ]
    return payload


# Google's documented stand-in for a Function Call the Model did not sign
# (https://ai.google.dev/gemini-api/docs/thought-signatures). Without any
# signature Gemini 3 and later answer HTTP 400 "Function call is missing a
# thought_signature"; with this value they accept the turn (live 2026-11-17).
UNSIGNED_CALL_THOUGHT_SIGNATURE = "skip_thought_signature_validator"


def _replay_part(part: Mapping[str, Any]) -> dict[str, Any]:
    """Copy a stored Gemini part for replay with its readable unsigned text neutralized.

    A signed part (``thoughtSignature``) replays verbatim; the text of any other
    part gets look-alike System Reminder tags neutralized, as Chat does for the
    Assistant text it replays itself. The rewrite is deterministic, so replayed
    history keeps its prompt-cache prefix.
    """

    replayed = dict(part)
    text = replayed.get("text")
    # Historical text and thought chunks contain only immutable values. Other
    # parts can carry future fields with nested data that must stay isolated.
    if not (
        type(text) is str
        and (len(replayed) == 1 or (len(replayed) == 2 and type(replayed.get("thought")) is bool))
    ):
        replayed = copy.deepcopy(replayed)
        text = replayed.get("text")
    if (
        isinstance(text, str)
        and "thoughtSignature" not in replayed
        and "thought_signature" not in replayed
    ):
        replayed["text"] = neutralize_system_reminder_tags(text)
    return replayed


def _replay_call_ids(message: Mapping[str, Any], content: Mapping[str, Any]) -> dict[str, str]:
    """Match Results to the unmodified ids of signed native Function Calls.

    A later native id can match a previously generated id. Keep the native
    id on replay and move the anonymous Result out of its way.
    """
    if not message.get("reasoning_meta") or not message.get("tool_calls"):
        return {}
    canonical = [
        call.get("id")
        for call in message["tool_calls"]
        if isinstance(call, Mapping) and call.get(TOOL_CALL_ARGUMENT_SEQUENCE_INDEX_FIELD, 0) == 0
    ]
    native = [
        call.get("id")
        for part in content["parts"]
        if isinstance(call := part.get("functionCall"), Mapping)
    ]
    if len(canonical) != len(native):
        return {}
    unclaimed = {value for value in native if isinstance(value, str) and value}
    used = unclaimed.copy()
    replacements: dict[str, str] = {}
    for index, (local, original) in enumerate(zip(canonical, native, strict=True)):
        if not isinstance(local, str):
            continue
        # Only the first Call can claim a duplicate native id. Keep the
        # remaining Results distinct without editing signed Assistant parts.
        if isinstance(original, str) and original in unclaimed:
            unclaimed.remove(original)
            if original != local:
                replacements[local] = original
        elif local in used:
            replacements[local] = claim_tool_call_id(used, None, f"tool_call_{index}")
        else:
            used.add(local)
    return replacements


def _to_gemini_content(
    message: Mapping[str, Any], media_types: Collection[str]
) -> tuple[dict[str, Any] | None, int]:
    role = message.get("role")
    if role == "assistant":
        replay = message.get("reasoning_meta")
        if isinstance(replay, Mapping) and isinstance(replay.get("gemini_parts"), list):
            # On a broken stream Chat retains the prefix of Calls already
            # dispatched. Native snapshots can also contain the next, unstarted
            # Call; replaying it would require a Result that does not exist.
            # Keep retained signed parts verbatim, including their positions.
            remaining_calls = sum(
                1
                for call in message.get("tool_calls") or []
                if isinstance(call, Mapping)
                and call.get(TOOL_CALL_ARGUMENT_SEQUENCE_INDEX_FIELD, 0) == 0
            )
            replay_parts = []
            for part in replay["gemini_parts"]:
                if not isinstance(part, Mapping):
                    continue
                if isinstance(part.get("functionCall"), Mapping):
                    if remaining_calls == 0:
                        continue
                    remaining_calls -= 1
                replay_parts.append(_replay_part(part))
            if replay_parts:
                return {"role": "model", "parts": replay_parts}, 0
        parts: list[dict[str, Any]] = []
        content = message.get("content")
        if isinstance(content, str) and content:
            parts.append({"text": content})
        for tool_call in message.get("tool_calls") or []:
            if not isinstance(tool_call, Mapping):
                continue
            call_part: dict[str, Any] = {
                "functionCall": {
                    "id": tool_call.get("id"),
                    "name": tool_call.get("name"),
                    "args": tool_call.get("arguments", {}),
                }
            }
            if not any("functionCall" in part for part in parts):
                # Gemini 3+ rejects a Function Call turn whose first call has no
                # signature (HTTP 400). Calls without retained native parts (another
                # Model's history, stripped reasoning) carry Google's documented
                # placeholder instead.
                call_part["thoughtSignature"] = UNSIGNED_CALL_THOUGHT_SIGNATURE
            parts.append(call_part)
        return ({"role": "model", "parts": parts} if parts else None), 0
    if role == "tool":
        response = tool_result_function_response(
            message.get("content", ""), content_blocks=tool_result_content_blocks(message)
        )
        return (
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "id": message.get("tool_call_id"),
                            "name": message.get("name") or "tool",
                            "response": response,
                        }
                    }
                ],
            },
            0,
        )
    if role != "user":
        return None, 0
    user_parts, image_count = _to_gemini_user_parts(message.get("content", ""), media_types)
    return {"role": "user", "parts": user_parts}, image_count


def _to_gemini_user_parts(
    content: Any, media_types: Collection[str]
) -> tuple[list[dict[str, Any]], int]:
    if not isinstance(content, list):
        return [{"text": _content_text(content)}], 0
    parts: list[dict[str, Any]] = []
    image_count = 0
    for block in content:
        if not isinstance(block, Mapping):
            parts.append({"text": _content_text(block)})
            continue
        block_type = block.get("type")
        if block_type == "text":
            parts.append({"text": _content_text(block.get("text"))})
            continue
        if block_type not in {"media", "document"}:
            raise ProviderError(
                f"Unsupported Gemini content block type: {block_type}",
                retryable=False,
            )
        base64_data = block.get("base64")
        media_type = block.get("media_type")
        if not isinstance(base64_data, str) or not isinstance(media_type, str):
            raise ProviderError(
                "Gemini media blocks require string base64 and media_type fields",
                retryable=False,
            )
        if media_type not in media_types:
            raise ProviderError(f"Unsupported Gemini media type: {media_type}", retryable=False)
        parts.append({"inlineData": {"mimeType": media_type, "data": base64_data}})
        if media_type.startswith("image/"):
            image_count += 1
    return parts, image_count


def _candidate_parts(candidate: Mapping[str, Any]) -> list[Any]:
    content = candidate.get("content")
    parts = content.get("parts") if isinstance(content, Mapping) else None
    return parts if isinstance(parts, list) else [parts] if isinstance(parts, Mapping) else []


def gemini_returned_reasoning(response: Mapping[str, Any]) -> bool:
    """Whether a ``generateContent`` reply carries thought text (a reasoning summary)."""

    return any(
        isinstance(part, Mapping)
        and part.get("thought") is True
        and isinstance(part.get("text"), str)
        and bool(part.get("text"))
        for part in _candidate_parts(_primary_candidate(response))
    )


def _complete_function_call(part: Mapping[str, Any]) -> Mapping[str, Any] | None:
    call = part.get("functionCall")
    if not isinstance(call, Mapping):
        return None
    # This wire requests complete calls. Never replay or dispatch an unexpected
    # JSONPath fragment as a parameterless or already complete call.
    if call.get("willContinue") is True or "partialArgs" in call:
        raise ProviderError("Gemini returned partial function call arguments", retryable=False)
    return call


def _primary_candidate(response: Mapping[str, Any]) -> Mapping[str, Any]:
    """Only candidate zero contributes to the answer, regardless of frame boundaries."""
    candidates = response.get("candidates")
    if not isinstance(candidates, list):
        return {}
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            continue
        index = candidate.get("index")
        if not isinstance(index, bool) and index in (0, "0"):
            return candidate
    # Gemini can omit the default index, including on single-candidate responses.
    for candidate in candidates:
        if isinstance(candidate, Mapping) and candidate.get("index") is None:
            return candidate
    return {}


def _normalize_gemini_response(response: Mapping[str, Any]) -> dict[str, Any]:
    candidate = _primary_candidate(response)
    parts = _candidate_parts(candidate)
    replay_parts = [copy.deepcopy(dict(part)) for part in parts if isinstance(part, Mapping)]
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for index, part in enumerate(replay_parts):
        text = part.get("text")
        if isinstance(text, str):
            (reasoning_parts if part.get("thought") is True else text_parts).append(text)
        function_call = _complete_function_call(part)
        if function_call is not None:
            tool_calls.extend(
                normalize_tool_call_candidates(
                    tool_call_id=_gemini_tool_call_id(function_call, response, index, used_ids),
                    name=function_call.get("name"),
                    arguments=function_call.get("args"),
                    fallback_id=f"tool_call_{index}",
                )
            )
    result: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(text_parts),
        "reasoning": "".join(reasoning_parts) or None,
        "reasoning_meta": {"gemini_parts": replay_parts} if replay_parts else None,
        "tool_calls": tool_calls,
        "terminal_outcome": _gemini_finish_reason(
            candidate.get("finishReason"),
            has_tool_calls=bool(tool_calls),
            prompt_feedback=response.get("promptFeedback"),
        ),
    }
    usage = _normalize_gemini_usage(response.get("usageMetadata"))
    if usage is not None:
        result["usage"] = usage
    return result


_PLAIN_TEXT_PART_KEYS = frozenset({"text", "thought"})
"""Keys of a part whose replay state its text deltas already carry."""


class GeminiStreamDecoder:
    """Decode one ``streamGenerateContent`` SSE stream into canonical Provider deltas.

    Replay as ``reasoning_meta.gemini_parts`` joins adjacent unsigned text fragments
    of the same kind and retains the other native parts in order.
    Chat keeps only the newest snapshot, so the decoder sends one where it is needed:
    after a part that carries more than text (a thought signature, a function call),
    once the stream finished, and through :meth:`pending_replay` before a stream error.
    A snapshot per text chunk would copy the growing list on both sides of the
    Adapter boundary, quadratic in the length of the answer.
    """

    def __init__(self) -> None:
        self.replay_parts: list[dict[str, Any]] = []
        self.has_tool_calls = False
        self.finished = False
        self._received_parts = 0
        self._used_ids: set[str] = set()
        self._sent_parts = 0
        self._last_plain_thought: bool | None = None
        self._text_suffix: list[str] = []
        self._input_counts: dict[str, int] = {}
        self._output_counts: dict[str, int] = {}

    def normalize(self, chunk: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Return the deltas of one parsed stream chunk."""

        error = chunk.get("error")
        if error is not None:
            detail = error.get("message") or error if isinstance(error, Mapping) else error
            raise ProviderError(
                f"OpenCode Zen Gemini stream error: {detail}",
                retryable=False,
            )
        deltas: list[dict[str, Any]] = []
        replay_state = False
        candidate = _primary_candidate(chunk)
        for raw_part in _candidate_parts(candidate):
            if not isinstance(raw_part, Mapping):
                continue
            function_call = _complete_function_call(raw_part)
            # Generated Call IDs use the native part position, independently of
            # how many of the preceding text parts were joined for replay.
            part_index = self._received_parts
            self._received_parts += 1
            text = raw_part.get("text")
            thought = raw_part.get("thought", False)
            replay_state |= self._remember_part(raw_part, text, thought)
            if isinstance(text, str) and text:
                deltas.append(
                    {
                        "type": "reasoning_delta" if thought is True else "content_delta",
                        "text": text,
                    }
                )
            if function_call is not None:
                self.has_tool_calls = True
                name = function_call.get("name")
                arguments = function_call.get("args")
                deltas.append(
                    {
                        "type": "tool_call_delta",
                        "id": _gemini_tool_call_id(
                            function_call, chunk, part_index, self._used_ids
                        ),
                        "name_delta": name if isinstance(name, str) else "",
                        "arguments_delta": arguments
                        if isinstance(arguments, str)
                        else json.dumps(
                            arguments if arguments is not None else {},
                            separators=(",", ":"),
                        ),
                    }
                )
        finish_reason = candidate.get("finishReason")
        prompt_feedback = chunk.get("promptFeedback")
        prompt_blocked = isinstance(prompt_feedback, Mapping) and bool(
            prompt_feedback.get("blockReason")
        )
        chunk_finished = finish_reason is not None or prompt_blocked
        self.finished = self.finished or chunk_finished
        if replay_state or self.finished:
            snapshot = self.pending_replay()
            if snapshot is not None:
                if replay_state:
                    # Emit before this chunk's answer/Tool deltas so an interleaved
                    # thoughtSignature closes the earlier answer segment first.
                    deltas.insert(0, snapshot)
                else:
                    deltas.append(snapshot)
        if chunk_finished:
            if self.has_tool_calls:
                defer_tool_calls(deltas)
            deltas.append(
                {
                    "type": "finish",
                    "reason": _gemini_finish_reason(
                        finish_reason,
                        has_tool_calls=self.has_tool_calls,
                        prompt_feedback=prompt_feedback,
                    ),
                }
            )
        usage = self._stream_usage(chunk.get("usageMetadata"))
        if usage is not None:
            deltas.append({"type": "usage", **usage})
        return deltas

    def _remember_part(self, part: Mapping[str, Any], text: Any, thought: Any) -> bool:
        plain = part.keys() <= _PLAIN_TEXT_PART_KEYS
        if plain and isinstance(text, str) and isinstance(thought, bool):
            if thought is self._last_plain_thought:
                self._text_suffix.append(text)
            else:
                self._finish_text()
                self.replay_parts.append(dict(part))
                self._last_plain_thought = thought
        else:
            self._finish_text()
            self.replay_parts.append(copy.deepcopy(dict(part)))
            self._last_plain_thought = None
        return not plain

    def _finish_text(self) -> None:
        if self._text_suffix:
            self.replay_parts[-1]["text"] += "".join(self._text_suffix)
            self._text_suffix.clear()

    def _stream_usage(self, raw: Any) -> dict[str, Any] | None:
        # Candidate and thought counts are cumulative but can arrive in separate
        # chunks. Recompute their sum from the latest measurement of each.
        if isinstance(raw, Mapping):
            for field in ("promptTokenCount", "cachedContentTokenCount"):
                if (count := request_token_count(raw.get(field))) is not None:
                    self._input_counts[field] = count
            measured_output = False
            for field in ("candidatesTokenCount", "thoughtsTokenCount"):
                value = raw.get(field)
                if (count := request_token_count(value)) is not None:
                    self._output_counts[field] = count
                    measured_output = True
                elif _oversized_component(value):
                    # Remember an invalid component until a valid one arrives.
                    # Never replace an earlier valid cumulative measurement.
                    self._output_counts.setdefault(field, MAX_REQUEST_TOKENS + 1)
            if "opencode" in raw:
                # Console may send its billing breakdown in a final chunk
                # without repeating Gemini's native measurements.
                raw = {**raw, **self._input_counts, **self._output_counts}
            elif measured_output:
                raw = {**raw, **self._output_counts}
        return _normalize_gemini_usage(
            raw, prior_cache_read=self._input_counts.get("cachedContentTokenCount", 0)
        )

    def pending_replay(self) -> dict[str, Any] | None:
        """Return the replay snapshot delta when parts arrived since the last one, else ``None``."""

        if self._received_parts == self._sent_parts:
            return None
        self._finish_text()
        self._sent_parts = self._received_parts
        return {
            "type": "reasoning_meta",
            "reasoning_meta": {"gemini_parts": copy.deepcopy(self.replay_parts)},
        }


def _gemini_inline_media_type(inline: Mapping[str, Any]) -> str:
    """Normalize the MIME type and subtype without changing parameter values."""
    value = inline.get("mimeType")
    if not isinstance(value, str):
        return ""
    media_type, separator, parameters = value.partition(";")
    return media_type.strip().lower() + separator + parameters


def _oversized_component(value: Any) -> bool:
    return isinstance(value, int | float) and value > MAX_REQUEST_TOKENS


def _normalize_gemini_usage(raw: Any, *, prior_cache_read: int | None = 0) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    input_tokens = request_token_count(raw.get("promptTokenCount"))
    visible_output = request_token_count(raw.get("candidatesTokenCount"))
    reasoning_tokens = request_token_count(raw.get("thoughtsTokenCount"))
    cache_read = request_token_count(raw.get("cachedContentTokenCount"))
    usage = opencode_usage(raw)
    if input_tokens is not None:
        usage["input_tokens"] = input_tokens
    if cache_read is not None:
        usage["cache_read_tokens"] = cache_read
    apply_opencode_tokens(usage, raw)
    if visible_output is not None or reasoning_tokens is not None:
        # Gemini counts candidates and thoughts separately, while Console
        # includes reasoning in output. Trust a missing component only when
        # the other one agrees exactly with the complete billed breakdown.
        billed_output = usage.get("output_tokens")
        billed_reasoning = usage.pop("reasoning_tokens", None)
        if billed_output is not None and billed_reasoning is not None:
            billed_visible = billed_output - billed_reasoning
            # A corrupt aggregate must not hide a valid billed total or
            # override a separately measured native reasoning count.
            if reasoning_tokens == billed_reasoning and (
                visible_output is None
                or request_token_count(visible_output + billed_reasoning) is None
            ):
                visible_output = billed_visible
            elif reasoning_tokens is None and visible_output == billed_visible:
                reasoning_tokens = billed_reasoning
        # Gemini omits zeros. An oversized component is evidence of a corrupt
        # total, unless a consistent billing breakdown recovered that component.
        if (visible_output is None and _oversized_component(raw.get("candidatesTokenCount"))) or (
            reasoning_tokens is None and _oversized_component(raw.get("thoughtsTokenCount"))
        ):
            usage.pop("output_tokens", None)
        else:
            usage["output_tokens"] = (visible_output or 0) + (reasoning_tokens or 0)
        if reasoning_tokens is not None:
            usage["reasoning_tokens"] = reasoning_tokens
    if (
        prior_cache_read is not None
        and "cachedContentTokenCount" not in raw
        and input_tokens is not None
    ):
        # A prompt with no cache count implies a miss unless this same
        # physical request already reported the cached share in an earlier chunk.
        # None leaves the share unset for callers merging separate measurements.
        usage.setdefault("cache_read_tokens", prior_cache_read)
    discard_inconsistent_token_subsets(usage)
    return normalize_request_usage(usage) or None


def _gemini_finish_reason(
    value: Any,
    *,
    has_tool_calls: bool,
    prompt_feedback: Any = None,
) -> TerminalOutcome:
    if isinstance(prompt_feedback, Mapping) and prompt_feedback.get("blockReason"):
        return TERMINAL_OUTCOME_CONTENT_FILTERED
    if not isinstance(value, str):
        return TERMINAL_OUTCOME_UNKNOWN
    if value == "STOP":
        return TERMINAL_OUTCOME_TOOL_CALLS if has_tool_calls else TERMINAL_OUTCOME_STOP
    if value == "MAX_TOKENS":
        return TERMINAL_OUTCOME_OUTPUT_TRUNCATED
    if value in {
        "SAFETY",
        "RECITATION",
        "LANGUAGE",
        "BLOCKLIST",
        "PROHIBITED_CONTENT",
        "SPII",
        "IMAGE_SAFETY",
        "IMAGE_PROHIBITED_CONTENT",
        "IMAGE_RECITATION",
    }:
        return TERMINAL_OUTCOME_CONTENT_FILTERED
    if value in {
        "MALFORMED_FUNCTION_CALL",
        "UNEXPECTED_TOOL_CALL",
        "TOO_MANY_TOOL_CALLS",
        "MISSING_THOUGHT_SIGNATURE",
        "MALFORMED_RESPONSE",
        "ESCALATION",
    }:
        return TERMINAL_OUTCOME_ERROR
    return TERMINAL_OUTCOME_UNKNOWN


def _gemini_tool_call_id(
    call: Mapping[str, Any], response: Mapping[str, Any], index: int, used_ids: set[str]
) -> str:
    response_id = response.get("responseId")
    suffix = response_id if isinstance(response_id, str) and response_id else "response"
    return claim_tool_call_id(used_ids, call.get("id"), f"gemini_{suffix}_{index}")


def _gemini_tool_choice(value: Any) -> dict[str, Any]:
    if value == "auto":
        return {"mode": "AUTO"}
    if value == "required":
        return {"mode": "ANY"}
    if value == "none":
        return {"mode": "NONE"}
    if isinstance(value, Mapping):
        function = value.get("function")
        if isinstance(function, Mapping) and isinstance(function.get("name"), str):
            return {"mode": "ANY", "allowedFunctionNames": [function["name"]]}
    raise ProviderError("Unsupported Gemini tool_choice", retryable=False)


def _apply_gemini_response_format(generation: dict[str, Any], value: Any) -> None:
    if not isinstance(value, Mapping):
        raise ProviderError("Gemini response_format must be an object", retryable=False)
    format_type = value.get("type")
    if format_type == "json_object":
        generation["responseMimeType"] = "application/json"
        return
    if format_type == "json_schema":
        json_schema = value.get("json_schema", value)
        schema = json_schema.get("schema") if isinstance(json_schema, Mapping) else None
        if not isinstance(schema, Mapping):
            raise ProviderError("Gemini json_schema requires an object schema", retryable=False)
        generation["responseMimeType"] = "application/json"
        generation["responseJsonSchema"] = copy.deepcopy(dict(schema))
        return
    raise ProviderError(f"Unsupported Gemini response_format type: {format_type}", retryable=False)


def _move_number(
    source: dict[str, Any],
    target: dict[str, Any],
    source_key: str,
    target_key: str,
    *,
    minimum: float,
    maximum: float,
) -> None:
    value = source.pop(source_key, None)
    if value is None:
        return
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not minimum <= value <= maximum
    ):
        raise ProviderError(
            f"Gemini {source_key} must be between {minimum} and {maximum}",
            retryable=False,
        )
    target[target_key] = value


def _move_integer(
    source: dict[str, Any],
    target: dict[str, Any],
    source_key: str,
    target_key: str,
    *,
    minimum: int | None = None,
) -> None:
    value = source.pop(source_key, None)
    if value is None:
        return
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or (minimum is not None and value < minimum)
    ):
        raise ProviderError(f"Gemini {source_key} must be an integer", retryable=False)
    target[target_key] = value


def _content_text(value: Any) -> str:
    return value if isinstance(value, str) else "" if value is None else str(value)
