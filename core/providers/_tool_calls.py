"""Canonical Tool Call normalization, Result projection and wire identifier profiles."""

from __future__ import annotations

import hashlib
import json
import math
import string
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from core.utils.json_text import (
    DuplicateJsonFieldError,
    checked_json_object,
    explain_json_break,
    quote_bare_values,
)

JsonObject = dict[str, Any]
type _NormalizedArguments = tuple[JsonObject, str | DuplicateJsonFieldError | None]

_ALPHANUMERIC_TOOL_CALL_ID_CHARACTERS = frozenset(string.ascii_letters + string.digits)

_DASH_UNDERSCORE_TOOL_CALL_ID_CHARACTERS = frozenset(string.ascii_letters + string.digits + "_-")

_TOOL_CALL_ID_HASH_LENGTH = 12

_RESPONSES_OUTPUT_META_KEY = "response_output"

TOOL_RESULT_CONTENT_BLOCKS_FIELD = "tool_result_content"

TOOL_CALL_REJECTION_FIELD = "rejection"

TOOL_CALL_ARGUMENT_SEQUENCE_INDEX_FIELD = "argument_sequence_index"

TOOL_CALL_ARGUMENT_SEQUENCE_LENGTH_FIELD = "argument_sequence_length"

INVALID_TOOL_CALL_NAME = "invalid_tool_call"

# Plain-text arguments are shown back up to this length; a JSON break shows its surroundings.
MALFORMED_TOOL_ARGUMENT_PREVIEW_CHARS = 200


def defer_tool_calls(deltas: Sequence[JsonObject]) -> None:
    """Prevent fragments from releasing pending Calls before their terminal outcome."""
    for delta in deltas:
        if delta["type"] in {"tool_call_delta", "content_delta", "reasoning_delta"}:
            delta["defer_tool_calls"] = True


def claim_tool_call_id(used: set[str], supplied: Any, fallback: str) -> str:
    """Claim one whole Call's identity in arrival order, before emitting any fragments.

    Even a later explicit id can match an earlier fallback. An earlier Call
    may already be running, so only the new Call can be assigned a fresh id.
    """
    candidate = supplied if isinstance(supplied, str) and supplied else fallback
    if candidate in used:
        candidate = fallback
        suffix = 0
        while candidate in used:
            suffix += 1
            candidate = f"{fallback}_{suffix}"
    used.add(candidate)
    return candidate


def normalize_tool_call_candidates(
    *,
    tool_call_id: Any,
    name: Any,
    arguments: Any,
    fallback_id: str,
    rejection: Any = None,
    argument_sequence_index: Any = None,
    argument_sequence_length: Any = None,
) -> list[JsonObject]:
    """Return one or more canonical calls from one Provider Tool attempt.

    Some Models encode sibling calls as consecutive top-level JSON values in one
    ``arguments`` string. A fully decodable sequence is unambiguous enough to
    preserve each value as an independently validated call. Calls reconstructed
    this way carry provenance metadata for persistence and Provider replay;
    scheduling remains identical to native sibling Tool Calls.
    """

    decoded_sequence = _decode_tool_argument_values(arguments)
    if decoded_sequence is None or len(decoded_sequence) == 1:
        normalized = (
            _normalize_tool_call_arguments(arguments)
            if decoded_sequence is None
            else _normalize_decoded_arguments(decoded_sequence[0])
        )
        return [
            _build_tool_call_candidate(
                tool_call_id=tool_call_id,
                name=name,
                arguments=arguments,
                fallback_id=fallback_id,
                rejection=rejection,
                normalized=normalized,
                argument_sequence_index=argument_sequence_index,
                argument_sequence_length=argument_sequence_length,
            )
        ]

    resolved_id = tool_call_id if isinstance(tool_call_id, str) and tool_call_id else fallback_id
    sequence_length = len(decoded_sequence)
    candidates: list[JsonObject] = []
    for index, decoded_arguments in enumerate(decoded_sequence):
        candidate_id = (
            resolved_id if index == 0 else _recovered_tool_call_id(resolved_id, fallback_id, index)
        )
        candidate_arguments = (
            arguments
            if isinstance(decoded_arguments, DuplicateJsonFieldError)
            else decoded_arguments
            if isinstance(decoded_arguments, Mapping)
            else json.dumps(decoded_arguments, ensure_ascii=False, separators=(",", ":"))
        )
        candidates.append(
            _build_tool_call_candidate(
                tool_call_id=candidate_id,
                name=name,
                arguments=candidate_arguments,
                fallback_id=fallback_id,
                rejection=rejection,
                normalized=_normalize_decoded_arguments(decoded_arguments),
                argument_sequence_index=index,
                argument_sequence_length=sequence_length,
            )
        )
    return candidates


def normalize_tool_call_candidate(
    *,
    tool_call_id: Any,
    name: Any,
    arguments: Any,
    fallback_id: str,
    rejection: Any = None,
    argument_sequence_index: Any = None,
    argument_sequence_length: Any = None,
) -> JsonObject:
    """Return one safe canonical Tool Call without discarding malformed attempts.

    Provider wires disagree on whether arguments arrive as an object or an encoded
    JSON string, and some omit call ids. Every recognizable call still needs a
    stable canonical identity so Chat can correlate a failure Result. Malformed
    names or arguments are therefore represented with safe placeholder fields and
    an explicit rejection; Chat will return that rejection without dispatching the
    Tool or its Extension hooks.

    Valid arguments become plain JSON values whose object keys are sorted
    recursively, the same form Session storage persists. Every later request
    (the in-Run follow-up, a reloaded or forked Session, a Compaction) then
    serializes the call identically, so Provider prompt caches see one prefix.
    """

    return _build_tool_call_candidate(
        tool_call_id=tool_call_id,
        name=name,
        arguments=arguments,
        fallback_id=fallback_id,
        rejection=rejection,
        normalized=_normalize_tool_call_arguments(arguments),
        argument_sequence_index=argument_sequence_index,
        argument_sequence_length=argument_sequence_length,
    )


def _build_tool_call_candidate(
    *,
    tool_call_id: Any,
    name: Any,
    arguments: Any,
    fallback_id: str,
    rejection: Any,
    normalized: _NormalizedArguments,
    argument_sequence_index: Any,
    argument_sequence_length: Any,
) -> JsonObject:
    resolved_id = tool_call_id if isinstance(tool_call_id, str) and tool_call_id else fallback_id
    resolved_name = name if isinstance(name, str) and name else INVALID_TOOL_CALL_NAME
    normalized_arguments, argument_error = normalized

    problems: list[str] = []
    if resolved_name == INVALID_TOOL_CALL_NAME and name != INVALID_TOOL_CALL_NAME:
        problems.append("the call arrived without a Tool name, so it was garbled on the way.")
    if argument_error is not None:
        problems.append(str(argument_error))

    normalized_rejection = _normalized_existing_tool_call_rejection(rejection)
    if rejection is not None and normalized_rejection is None:
        problems.append("the Provider sent it with unreadable rejection data.")

    candidate: JsonObject = {
        "id": resolved_id,
        "name": resolved_name,
        "arguments": normalized_arguments,
    }
    if _valid_argument_sequence_metadata(
        argument_sequence_index,
        argument_sequence_length,
    ):
        candidate[TOOL_CALL_ARGUMENT_SEQUENCE_INDEX_FIELD] = argument_sequence_index
        candidate[TOOL_CALL_ARGUMENT_SEQUENCE_LENGTH_FIELD] = argument_sequence_length
    if normalized_rejection is not None:
        candidate[TOOL_CALL_REJECTION_FIELD] = normalized_rejection
    elif problems:
        detail = " ".join(problems)
        if len(problems) == 1 and argument_error:
            code = "malformed_tool_arguments"
            message = (
                f"{resolved_name} was not run. {argument_error}"
                if isinstance(argument_error, DuplicateJsonFieldError)
                else (
                    f"{resolved_name} was not run: {argument_error}\n"
                    "Send the call again with its arguments as one JSON object."
                )
            )
        else:
            code = "malformed_tool_call"
            sentences = " ".join(problem[:1].upper() + problem[1:] for problem in problems)
            message = (
                f"Nothing was run. {sentences}\n"
                "Send the complete call again, with its Tool name and its arguments "
                "as one JSON object."
            )
        candidate[TOOL_CALL_REJECTION_FIELD] = build_tool_call_rejection(
            code=code, message=message, name=name, arguments=arguments, detail=detail
        )
    return candidate


def _decode_tool_argument_values(arguments: Any) -> list[Any] | None:
    if not isinstance(arguments, str) or not arguments:
        return None

    # Keep decoding to the end of a conflicting value: its neighbors are
    # independent calls only if the entire sequence is syntactically valid.
    conflicts: list[DuplicateJsonFieldError] = []

    def checked(pairs: list[tuple[str, Any]]) -> JsonObject:
        if not conflicts:
            try:
                return checked_json_object(pairs)
            except DuplicateJsonFieldError as conflict:
                conflicts.append(conflict.with_traceback(None))
        return {}

    decoder = json.JSONDecoder(object_pairs_hook=checked)
    values: list[Any] = []
    position = 0
    while position < len(arguments):
        while position < len(arguments) and arguments[position] in " \t\r\n":
            position += 1
        if position == len(arguments):
            break
        try:
            value, position = decoder.raw_decode(arguments, position)
        except ValueError, RecursionError:
            return None
        values.append(conflicts.pop() if conflicts else value)
    return values or None


def _recovered_tool_call_id(base_id: str, fallback_id: str, index: int) -> str:
    evidence = f"{base_id}\0{fallback_id}\0{index}"
    digest = hashlib.sha256(evidence.encode("utf-8", errors="replace")).hexdigest()[:20]
    return f"tool_call_recovered_{digest}"


def _valid_argument_sequence_metadata(index: Any, length: Any) -> bool:
    return (
        isinstance(index, int)
        and not isinstance(index, bool)
        and isinstance(length, int)
        and not isinstance(length, bool)
        and length > 1
        and 0 <= index < length
    )


def _normalize_tool_call_arguments(arguments: Any) -> _NormalizedArguments:
    """Return the arguments as a canonical object, or ``{}`` and what is wrong with them.

    A text whose only flaw is bare values (``"path": .``) is read with those
    values quoted, silently: the call has one reading.
    """
    if arguments is None or (isinstance(arguments, str) and not arguments):
        return {}, None
    if isinstance(arguments, Mapping):
        normalized = dict(arguments)
    elif isinstance(arguments, str):
        decoded, problem = _decode_arguments_text(arguments)
        if problem is not None:
            return {}, problem
        return _normalize_decoded_arguments(decoded)
    else:
        return {}, f"its arguments arrived as {type(arguments).__name__}, not as a JSON object."

    if any(not isinstance(key, str) for key in normalized):
        return {}, "its arguments have a field name that is not text."
    return _roundtrip_tool_arguments(normalized)


def _normalize_decoded_arguments(decoded: Any) -> _NormalizedArguments:
    if isinstance(decoded, DuplicateJsonFieldError):
        return {}, decoded
    if not isinstance(decoded, dict):
        return {}, f"its arguments are {_json_kind(decoded)}, not a JSON object."
    try:
        return _sort_json_values(decoded), None
    except RecursionError, ValueError:
        # Preserve the JSON encoder's depth limits and exact failure text.
        return _roundtrip_tool_arguments(decoded)


def _sort_json_values(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _sort_json_values(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [_sort_json_values(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Non-finite JSON number")
    return value


def _roundtrip_tool_arguments(normalized: JsonObject) -> tuple[JsonObject, str | None]:
    try:
        canonical_text = json.dumps(
            normalized,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        canonical: JsonObject = json.loads(canonical_text)
    except (TypeError, ValueError, OverflowError, RecursionError) as error:
        return {}, f"its arguments hold a value that is not JSON ({error})."
    return canonical, None


def _decode_arguments_text(arguments: str) -> tuple[Any, str | None]:
    try:
        try:
            return json.loads(arguments, object_pairs_hook=checked_json_object), None
        except json.JSONDecodeError as error:
            repaired = quote_bare_values(arguments)
            if repaired is not None:
                decoded = json.loads(repaired, object_pairs_hook=checked_json_object)
                if isinstance(decoded, Mapping):
                    return decoded, None
            return None, _malformed_arguments_problem(arguments, error)
    except DuplicateJsonFieldError as conflict:
        return conflict.with_traceback(None), None
    except ValueError, RecursionError:
        return None, "its arguments are too large or too deeply nested to read as JSON."


def _malformed_arguments_problem(arguments: str, error: json.JSONDecodeError) -> str:
    found, explanation = explain_json_break(arguments, error)
    if found.kind == "plain_text":
        shown = arguments.strip()
        if len(shown) > MALFORMED_TOOL_ARGUMENT_PREVIEW_CHARS:
            shown = shown[:MALFORMED_TOOL_ARGUMENT_PREVIEW_CHARS] + "…"
        return f"its arguments are plain text, not a JSON object:\n{shown}"
    return f"its arguments are not valid JSON. {explanation}"


def _json_kind(value: Any) -> str:
    if isinstance(value, list):
        return "a JSON array"
    if isinstance(value, str):
        return "a JSON string"
    if isinstance(value, bool):
        return "a JSON boolean"
    if isinstance(value, int | float):
        return "a JSON number"
    return "JSON null"


def _normalized_existing_tool_call_rejection(value: Any) -> JsonObject | None:
    if not isinstance(value, Mapping):
        return None
    code = value.get("code")
    message = value.get("message")
    fingerprint = value.get("fingerprint")
    if not all(isinstance(field, str) and field for field in (code, message, fingerprint)):
        return None
    return {"code": code, "message": message, "fingerprint": fingerprint}


def build_tool_call_rejection(
    *, code: str, message: str, name: Any, arguments: Any, detail: str | None = None
) -> JsonObject:
    """Describe a rejected attempt and fingerprint it independently of its generated call id."""
    if isinstance(arguments, str):
        argument_evidence = arguments
    else:
        try:
            argument_evidence = json.dumps(
                arguments,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=lambda value: f"<{type(value).__name__}>",
            )
        except TypeError, ValueError, OverflowError, RecursionError:
            argument_evidence = f"<{type(arguments).__name__}>"
    evidence = f"{name!r}\0{argument_evidence}\0{detail if detail is not None else code}"
    return {
        "code": code,
        "message": message,
        "fingerprint": hashlib.sha256(evidence.encode("utf-8", errors="replace")).hexdigest(),
    }


def tool_result_content_blocks(message: Mapping[str, Any]) -> list[JsonObject]:
    """Return the Run-local rich content attached to one Tool Result.

    Persisted Tool messages keep their stable JSON-string envelope. Chat adds
    this request-only field after resolving attachment references, so Provider
    adapters can render native multimodal Tool Results without putting base64
    data into Session history.
    """

    value = message.get(TOOL_RESULT_CONTENT_BLOCKS_FIELD)
    if not isinstance(value, list):
        return []
    return [dict(block) for block in value if isinstance(block, Mapping)]


def project_tool_result_content_fallbacks(
    messages: Sequence[Mapping[str, Any]],
) -> list[JsonObject]:
    """Project rich Tool Results onto text-only Tool wires.

    Canonical envelopes and supplemental text remain part of their correlated
    Tool Result for the wire to render exactly once. Media blocks
    are emitted in one request-only user message after the complete consecutive
    Tool Result batch, preserving Provider tool-cycle ordering without writing
    a synthetic user message to the canonical Session.
    """

    projected: list[JsonObject] = []
    pending_media: list[JsonObject] = []

    def flush_media() -> None:
        if pending_media:
            projected.append({"role": "user", "content": list(pending_media)})
            pending_media.clear()

    for message in messages:
        if message.get("role") != "tool":
            flush_media()
            projected.append(dict(message))
            continue

        projected_message = dict(message)
        projected_message.pop(TOOL_RESULT_CONTENT_BLOCKS_FIELD, None)
        supplemental_blocks: list[JsonObject] = []
        for block in tool_result_content_blocks(message):
            block_type = block.get("type")
            if block_type == "text":
                text = block.get("text")
                if isinstance(text, str) and text:
                    supplemental_blocks.append(block)
            elif block_type in {"media", "document"}:
                pending_media.append(block)
        if supplemental_blocks:
            projected_message[TOOL_RESULT_CONTENT_BLOCKS_FIELD] = supplemental_blocks
        projected.append(projected_message)

    flush_media()
    return projected


@dataclass(frozen=True)
class ToolCallIdProfile:
    """Verified target-wire constraints for request Tool-call identifiers."""

    name: str
    allowed_characters: frozenset[str]
    max_length: int
    exact_length: int | None = None
    trim_trailing_underscores: bool = False
    rewrite_responses_output_items: bool = False


ANTHROPIC_MESSAGES_TOOL_CALL_ID_PROFILE = ToolCallIdProfile(
    name="anthropic_messages",
    allowed_characters=_DASH_UNDERSCORE_TOOL_CALL_ID_CHARACTERS,
    max_length=64,
)

MISTRAL_TOOL_CALL_ID_PROFILE = ToolCallIdProfile(
    name="mistral",
    allowed_characters=_ALPHANUMERIC_TOOL_CALL_ID_CHARACTERS,
    max_length=9,
    exact_length=9,
)

RESPONSES_TOOL_CALL_ID_PROFILE = ToolCallIdProfile(
    name="responses",
    allowed_characters=_DASH_UNDERSCORE_TOOL_CALL_ID_CHARACTERS,
    max_length=64,
    trim_trailing_underscores=True,
    rewrite_responses_output_items=True,
)

WIRE_TOOL_CALL_ID_PROFILES: Mapping[str, ToolCallIdProfile] = MappingProxyType(
    {
        "anthropic": ANTHROPIC_MESSAGES_TOOL_CALL_ID_PROFILE,
        "mistral": MISTRAL_TOOL_CALL_ID_PROFILE,
        "responses": RESPONSES_TOOL_CALL_ID_PROFILE,
    }
)
"""Tool-call id constraints by wire profile ``request.tool_call_ids`` (``none`` has none)."""


def normalize_tool_call_ids(
    messages: list[JsonObject], profile: ToolCallIdProfile
) -> list[JsonObject]:
    """Return the Provider's request view with correlated call and result IDs."""
    return _normalize_tool_call_ids(messages, profile, protect=None)


def _normalize_tool_call_ids(
    messages: list[JsonObject],
    profile: ToolCallIdProfile,
    *,
    protect: Callable[[str], bool] | None,
) -> list[JsonObject]:
    """Return a target-wire request view with paired Tool call/result IDs normalized.

    Canonical Session messages are Provider-origin evidence and must stay
    immutable. This transform therefore copies on write: it returns a new list,
    replaces each message whose IDs change with a copy (copying only the changed
    Tool calls and Responses output items inside it), and shares every unchanged
    message with the caller, so callers treat the result as read-only like the
    input. It allocates collision-free IDs across the outgoing request and
    scopes result correlation to the immediately preceding Assistant Tool
    batch. Reusing one original ID in a later batch creates a fresh wire ID
    rather than aliasing two logical calls. Allocation only considers earlier
    calls, so appending a colliding ID never rewrites the existing prefix.
    """

    used_wire_ids: set[str] = set()
    protected_ids: set[str] = set()
    if protect is not None:
        # Reserve unchanged IDs from the whole request, including calls following
        # a protected one. Protected aliases must preserve ordinary IDs verbatim.
        for message in messages:
            ids = [message.get("tool_call_id")]
            if isinstance(calls := message.get("tool_calls"), list):
                ids.extend(call.get("id") for call in calls if isinstance(call, dict))
            for original_id in ids:
                if isinstance(original_id, str):
                    (protected_ids if protect(original_id) else used_wire_ids).add(original_id)
        if not protected_ids:
            return messages

    def allocate(original_id: str, occurrence: str) -> str:
        if protect is None:
            return _allocate_tool_call_id(
                original_id, profile, used_wire_ids=used_wire_ids, occurrence=occurrence
            )
        if original_id not in protected_ids:
            return original_id
        # Generate from position alone. The allocator reserves each candidate, including
        # ones that happen to contain a protected value and must be skipped.
        while True:
            candidate = _allocate_tool_call_id(
                occurrence, profile, used_wire_ids=used_wire_ids, occurrence=occurrence
            )
            if not protect(candidate):
                return candidate

    request_messages = list(messages)
    active_result_ids: dict[str, list[str]] = {}

    for message_index, message in enumerate(messages):
        role = message.get("role")
        if role == "assistant":
            request_messages[message_index], active_result_ids = _normalize_assistant_tool_call_ids(
                message,
                profile,
                allocate=allocate,
                message_index=message_index,
            )
            if protect is not None and request_messages[message_index] is not message:
                # Native replay can carry the original function-call identity.
                request_messages[message_index].pop("reasoning_meta", None)
            continue
        if role == "tool":
            original_id = message.get("tool_call_id")
            if isinstance(original_id, str):
                mapped_ids = active_result_ids.get(original_id)
                if mapped_ids or original_id in protected_ids:
                    wire_id = (
                        mapped_ids.pop(0)
                        if mapped_ids
                        else allocate(original_id, f"{message_index}:result")
                    )
                    if wire_id != original_id:
                        request_messages[message_index] = {**message, "tool_call_id": wire_id}
            continue
        active_result_ids = {}

    return request_messages


def _normalize_assistant_tool_call_ids(
    message: JsonObject,
    profile: ToolCallIdProfile,
    *,
    allocate: Callable[[str, str], str],
    message_index: int,
) -> tuple[JsonObject, dict[str, list[str]]]:
    tool_calls = message.get("tool_calls")
    if not isinstance(tool_calls, list):
        return message, {}

    result_ids: dict[str, list[str]] = {}
    wire_tool_calls: list[Any] | None = None
    for tool_call_index, tool_call in enumerate(tool_calls):
        if not isinstance(tool_call, dict):
            continue
        original_id = tool_call.get("id")
        if not isinstance(original_id, str) or not original_id:
            continue
        wire_id = allocate(original_id, f"{message_index}:{tool_call_index}")
        result_ids.setdefault(original_id, []).append(wire_id)
        if wire_id != original_id:
            if wire_tool_calls is None:
                wire_tool_calls = list(tool_calls)
            wire_tool_calls[tool_call_index] = {**tool_call, "id": wire_id}

    wire_message = message
    if wire_tool_calls is not None:
        wire_message = {**message, "tool_calls": wire_tool_calls}
    if profile.rewrite_responses_output_items:
        wire_message = _rewrite_responses_output_tool_call_ids(wire_message, result_ids)
    return wire_message, result_ids


def _allocate_tool_call_id(
    original_id: str,
    profile: ToolCallIdProfile,
    *,
    used_wire_ids: set[str],
    occurrence: str,
) -> str:
    if _tool_call_id_is_valid(original_id, profile) and original_id not in used_wire_ids:
        used_wire_ids.add(original_id)
        return original_id

    attempt = 0
    while True:
        seed = original_id if attempt == 0 else f"{original_id}\0{occurrence}\0{attempt}"
        candidate = _derive_tool_call_id(original_id, seed, profile)
        if candidate not in used_wire_ids:
            used_wire_ids.add(candidate)
            return candidate
        attempt += 1


def _tool_call_id_is_valid(tool_call_id: str, profile: ToolCallIdProfile) -> bool:
    if not tool_call_id or any(
        character not in profile.allowed_characters for character in tool_call_id
    ):
        return False
    if len(tool_call_id) > profile.max_length:
        return False
    if profile.exact_length is not None and len(tool_call_id) != profile.exact_length:
        return False
    return not (profile.trim_trailing_underscores and tool_call_id.endswith("_"))


def _derive_tool_call_id(
    original_id: str,
    seed: str,
    profile: ToolCallIdProfile,
) -> str:
    digest = hashlib.sha256(f"{profile.name}\0{seed}".encode()).hexdigest()
    if profile.exact_length is not None:
        return digest[: profile.exact_length]

    sanitized = "".join(
        character for character in original_id if character in profile.allowed_characters
    )
    if profile.trim_trailing_underscores:
        sanitized = sanitized.rstrip("_")
    digest_part = digest[: min(_TOOL_CALL_ID_HASH_LENGTH, profile.max_length)]
    if len(digest_part) == profile.max_length:
        return digest_part
    separator = "_" if "_" in profile.allowed_characters else ""
    prefix_length = profile.max_length - len(separator) - len(digest_part)
    prefix = sanitized[:prefix_length]
    if profile.trim_trailing_underscores:
        prefix = prefix.rstrip("_")
    if not prefix:
        return digest_part
    return f"{prefix}{separator}{digest_part}"


def _rewrite_responses_output_tool_call_ids(
    message: JsonObject,
    mapped_ids: dict[str, list[str]],
) -> JsonObject:
    reasoning_meta = message.get("reasoning_meta")
    if not isinstance(reasoning_meta, dict):
        return message
    response_output = reasoning_meta.get(_RESPONSES_OUTPUT_META_KEY)
    if not isinstance(response_output, list):
        return message

    remaining_ids = {original_id: list(wire_ids) for original_id, wire_ids in mapped_ids.items()}
    wire_output: list[Any] | None = None
    for item_index, item in enumerate(response_output):
        if not isinstance(item, dict) or item.get("type") != "function_call":
            continue
        original_id = item.get("call_id")
        if not isinstance(original_id, str) or not original_id:
            original_id = item.get("id")
        if not isinstance(original_id, str) or not original_id:
            original_id = "tool_call_0"
        wire_ids = remaining_ids.get(original_id)
        if not wire_ids:
            continue
        wire_id = wire_ids.pop(0)
        if wire_id == original_id:
            continue
        # A Responses output item id is Provider-owned pairing state, separate
        # from ``call_id``. Replaying it after changing the call identity can
        # falsely pair a foreign function item with opaque reasoning.
        wire_item = {key: value for key, value in item.items() if key != "id"}
        wire_item["call_id"] = wire_id
        if wire_output is None:
            wire_output = list(response_output)
        wire_output[item_index] = wire_item

    if wire_output is None:
        return message
    return {
        **message,
        "reasoning_meta": {**reasoning_meta, _RESPONSES_OUTPUT_META_KEY: wire_output},
    }
