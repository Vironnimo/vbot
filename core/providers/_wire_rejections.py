"""Attribute Provider rejections to fields on the wire and correct the next payload."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from core.providers.errors import ProviderAuthError, ProviderError, ProviderImageLimitError
from core.providers.reasoning import detail_names_rejected_effort
from core.providers.reasoning_dialects import ReasoningCarriers, dialect_carriers
from core.providers.wire_profile import WireProfile
from core.providers.wire_profiles import WireBinding

_LEARNABLE_PARAMETERS: tuple[str, ...] = (
    "temperature",
    "top_p",
    "top_k",
    "tool_stream",
    "eager_input_streaming",
)
"""Optional request parameters a backend may reject for one Model and accept for another."""

_PARAMETER_CARRIERS: Mapping[str, tuple[tuple[str, ...], Mapping[str, str]]] = {
    "gemini": (
        ("generationConfig",),
        {"temperature": "temperature", "top_p": "topP", "top_k": "topK"},
    ),
}
"""Protocols that carry the sampling parameters below the top level or renamed:
``protocol -> (location path, parameter -> request field)``. Every other protocol
sends them as top-level fields under their own names."""

_PARAMETER_REJECTION_MARKERS: tuple[str, ...] = (
    "unsupported parameter",
    "unsupported_parameter",
    "not supported",
    "does not support",
    "unknown parameter",
    "unknown field",
    "extra inputs are not permitted",
    "unrecognized request argument",
    "unrecognized parameter",
    "invalid parameter",
    "is deprecated for this model",
)
"""A parameter rejection names one of these markers and the parameter."""

_EXCLUSIVE_REJECTION_MARKERS: tuple[str, ...] = (
    "cannot both be specified",
    "cannot both be set",
    "cannot be specified together",
    "cannot be used together",
    "mutually exclusive",
    "only one of",
)
"""A combination rejection names one of these markers and the parameters combined."""

_OFF_REJECTION_MARKERS: tuple[str, ...] = (
    *_PARAMETER_REJECTION_MARKERS,
    "unsupported value",
    "unsupported_value",
    "not allowed",
    "cannot be disabled",
)
"""An off-switch rejection names one of these markers, the switch and its off value."""

_EFFORT_UPDATE_REJECTION = re.compile(
    r"messages\.\d+\.output_config|per-turn effort|configuration_update"
)
"""A rejection of an effort update names its carrier: a per-message Messages
``output_config`` or a Responses ``configuration_update`` item."""

_STATED_OUTPUT_MAXIMUM: tuple[re.Pattern[str], ...] = (
    # OpenAI and backends that copy it: "max_tokens is too large: 384000. This
    # model supports at most 131072 completion tokens."
    re.compile(r"supports at most (\d+) completion tokens"),
    # Anthropic Messages: "max_tokens: 128001 > 64000, which is the maximum
    # allowed number of output tokens for claude-opus-4-5-20251101".
    re.compile(r"max_tokens: \d+ > (\d+), which is the maximum allowed number of output tokens"),
    # DeepSeek: "Invalid max_tokens value, the valid range of max_tokens is [1, 393216]".
    re.compile(r"the valid range of max_tokens is \[1, (\d+)\]"),
)
"""Rejection wordings that state the Model's output maximum (lowercased)."""

_STATED_CONTEXT_WINDOW: tuple[re.Pattern[str], ...] = (
    # OpenAI and vLLM ("This model's ..."), OpenRouter ("This endpoint's ...").
    re.compile(r"this (?:model|endpoint)'s maximum context length is (\d+) tokens"),
    # SGLang: "Requested token count exceeds the model's maximum context length of 32768 tokens."
    re.compile(r"exceeds the model's maximum context length of (\d+) tokens"),
    # Anthropic Messages: "prompt is too long: 208310 tokens > 200000 maximum" and
    # "input length and `max_tokens` exceed context limit: 197879 + 21333 > 200000".
    re.compile(r"prompt is too long: \d+ tokens > (\d+) maximum"),
    re.compile(r"exceed context limit: \d+ \+ \d+ > (\d+)"),
)
"""Rejection wordings that state the Model's Context window (lowercased)."""

_STATED_REQUEST_TOTAL = re.compile(r"requested (?:about )?(\d+) tokens")
"""OpenAI, vLLM and OpenRouter state input and output allowance together:
"however, you requested about 1056535 tokens (110179 of text input, 2638 of tool
input, 943718 in the output)" (lowercased)."""

_STATED_SUM_INPUT = re.compile(r"exceed context limit: (\d+) \+ \d+ > \d+")
"""Anthropic Messages states the input as the first summand (lowercased)."""

_LLAMA_CPP_CONTEXT_ERROR = "exceed_context_size_error"
_LLAMA_CPP_CONTEXT_WINDOW = re.compile(r'"n_ctx"\s*:\s*(\d+)')
"""llama.cpp's server rejects an oversized request with this error type and
states the window of the serving slot as ``n_ctx`` in the error body."""

_OUTPUT_LIMIT_FIELDS: tuple[tuple[str, ...], ...] = (
    ("max_tokens",),
    ("max_completion_tokens",),
    ("max_output_tokens",),
    ("generationConfig", "maxOutputTokens"),
)
"""Where a request carries its output allowance, on every protocol."""


@dataclass(frozen=True)
class _Lesson:
    """One rejection attributed to what the request carried."""

    kind: Literal[
        "parameter", "exclusive", "effort", "effort_updates", "max_output", "context_window"
    ]
    rejected: tuple[str, ...]
    """The sampling parameter, the combined parameters (the one to keep first),
    the effort value (``none`` for the off switch), or nothing (effort updates
    and stated limits)."""
    description: str
    limit: int = 0
    """The stated output maximum or Context window."""
    counted_input: int = 0
    """The input tokens a Context rejection states it counted, when it does."""

    @property
    def shrinks_output(self) -> bool:
        """A Context rejection that a smaller output allowance can answer."""
        return self.kind == "context_window" and self.counted_input < self.limit

    @property
    def output_room(self) -> int:
        """The output a Context rejection leaves free; ``0`` when it does not say."""
        return self.limit - self.counted_input if self.counted_input > 0 else 0


class RequestCorrections:
    """Keep a rejected request's corrections even when a Model entry overrides a learned default."""

    def __init__(self, wire: WireBinding, model_id: str) -> None:
        self.wire = wire
        self.model_id = model_id
        self.rejected_parameters: set[str] = set()
        self.exclusive_groups: list[tuple[str, ...]] = []
        self.rejected_allowance: int | None = None
        self.output_room = 0

    def apply(self, payload: dict[str, Any], protocol: str) -> None:
        for parameter in self.rejected_parameters:
            _remove_parameter(payload, protocol, parameter)
        for group in self.exclusive_groups:
            carried = [p for p in group if _carries_parameter(payload, protocol, p)]
            for parameter in carried[1:]:
                _remove_parameter(payload, protocol, parameter)
        if self.rejected_allowance is not None:
            _lower_output_allowance(payload, self.rejected_allowance, self.output_room)

    def observe(
        self, error: ProviderError, payload: Mapping[str, Any], profile: WireProfile
    ) -> _Lesson | None:
        lesson = _learn(str(error), payload, profile, limits_only=error.retryable)
        if lesson is None:
            return None
        if lesson.kind == "max_output":
            self.wire.observe_max_output_tokens(self.model_id, lesson.limit)
        elif lesson.kind == "context_window":
            self.wire.observe_context_window(self.model_id, lesson.limit)
            if lesson.shrinks_output:
                self.rejected_allowance = _output_allowance(payload)
                self.output_room = lesson.output_room
        elif lesson.kind == "parameter":
            self.wire.observe_rejected_parameter(self.model_id, lesson.rejected[0])
            self.rejected_parameters.add(lesson.rejected[0])
        elif lesson.kind == "exclusive":
            self.wire.observe_exclusive_parameters(self.model_id, lesson.rejected)
            self.exclusive_groups.append(lesson.rejected)
        elif lesson.kind == "effort_updates":
            self.wire.observe_effort_updates_rejected(self.model_id)
        else:
            self.wire.observe_rejected_effort(self.model_id, lesson.rejected[0])
        return lesson


def _learn(
    detail: str, payload: Mapping[str, Any], profile: WireProfile, *, limits_only: bool
) -> _Lesson | None:
    lowered = detail.lower()
    limit = _learn_limit(lowered, payload)
    if limit is not None or limits_only:
        return limit
    named = tuple(
        parameter
        for parameter in _LEARNABLE_PARAMETERS
        if _names_field(lowered, parameter)
        and _carries_parameter(payload, profile.protocol, parameter)
    )
    if len(named) >= 2 and any(marker in lowered for marker in _EXCLUSIVE_REJECTION_MARKERS):
        listed = " with ".join(repr(parameter) for parameter in named)
        return _Lesson("exclusive", named, f"parameters {listed} combined")
    if named and any(marker in lowered for marker in _PARAMETER_REJECTION_MARKERS):
        return _Lesson("parameter", named[:1], f"parameter {named[0]!r}")
    if _EFFORT_UPDATE_REJECTION.search(lowered) and _carries_effort_update(payload):
        return _Lesson("effort_updates", (), "effort updates")
    carriers = dialect_carriers(profile.reasoning.dialect)
    # Only a rejection that names the value this request sent is attributable;
    # anything vaguer must not teach every later request a narrower wire.
    effort = _value_at(payload, carriers.effort)
    if (
        isinstance(effort, str)
        and _names_effort_field(lowered, carriers.effort)
        and _names_value(lowered, effort)
    ):
        return _Lesson("effort", (effort,), f"reasoning effort {effort!r}")
    if _rejects_off_switch(lowered, payload, carriers):
        switch = ".".join(carriers.off_switch)
        return _Lesson("effort", ("none",), f"reasoning off switch {switch}={carriers.off_value!r}")
    return None


# A complete positive integer: do not learn 2 from a malformed 2.5 or 2,000.
_IMAGE_COUNT_LIMIT = r"([1-9]\d{0,5})(?!\d|[.,]\d)"
_STATED_IMAGE_MAXIMUM = tuple(
    re.compile(wording)
    for wording in (
        rf"a request may include at most {_IMAGE_COUNT_LIMIT} images\b",
        rf"too many images in request:\s*\d+\s*>\s*{_IMAGE_COUNT_LIMIT}\b",
        r"request contains \d+ images, exceeding the maximum of "
        rf"{_IMAGE_COUNT_LIMIT} allowed per request\b",
        rf"too many images:\s*max {_IMAGE_COUNT_LIMIT} images per request\b",
        # Azure and compatible gateways (including forwarded OpenRouter errors).
        rf"exceeded maximum number of images\s*\({_IMAGE_COUNT_LIMIT}\)",
        rf"too many images in request:\s*\d+,\s*maximum allowed:\s*{_IMAGE_COUNT_LIMIT}\b",
        rf"too many images in request\.\s*max is {_IMAGE_COUNT_LIMIT}\b",
        # vLLM's older request wording and its current prompt wording.
        rf"at most {_IMAGE_COUNT_LIMIT} image\(s\) may be provided in one (?:request|prompt)\b",
        # Groq: require the end of the statement, not a per-minute/message quota.
        rf"too many images provided\.\s*this model supports up to {_IMAGE_COUNT_LIMIT} images"
        r"(?=$|[.!\"'\\}\]])",
        # Bedrock's Llama path; this also works through a compatible gateway.
        rf"too many input images:\s*\d+,\s*max allowed:\s*{_IMAGE_COUNT_LIMIT}\b",
        # Reported Gemini routes; the Model name is not evidence of a fixed cap.
        r"too many images:\s*maximum allowed for model [\w./:-]+ is "
        rf"{_IMAGE_COUNT_LIMIT},\s*got \d+\b",
        # Anthropic/Bedrock combine images with documents or rendered PDF pages.
        # Only a zero document count establishes a reusable image-only ceiling.
        rf"too many images and documents:\s*\d+\s*\+\s*0\s*>\s*{_IMAGE_COUNT_LIMIT}\b",
        rf"too much media:\s*0 document pages\s*\+\s*\d+ images\s*>\s*{_IMAGE_COUNT_LIMIT}\b",
    )
)
"""Reported rejection forms; sources and scope are in providers/request-policy.md."""


def learn_image_limit(
    error: ProviderError,
    image_count: int,
    *,
    wire: WireBinding,
    model_id: str,
) -> ProviderImageLimitError | None:
    """Learn an explicit image-count rejection before output; leave retirement to Chat."""

    if isinstance(error, ProviderAuthError) or error.status_code not in {None, 400, 422}:
        return None
    if error.retryable and error.status_code is None:
        return None
    limit = _stated(str(error).lower(), _STATED_IMAGE_MAXIMUM)
    if limit is None or image_count <= limit:
        return None
    wire.observe_request_max_images(model_id, limit)
    normalized = ProviderImageLimitError(limit, str(error))
    normalized.status_code = error.status_code
    return normalized


def _request_image_count(payload: Mapping[str, Any], protocol: str) -> int:
    """Count only wire image parts, never text, Tool arguments or image output settings."""

    field = (
        "contents" if protocol == "gemini" else "input" if protocol == "responses" else "messages"
    )
    messages = payload.get(field)
    if not isinstance(messages, list):
        return 0
    count = 0
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        if protocol == "ollama_chat" and isinstance(message.get("images"), list):
            count += len(message["images"])
        blocks = message.get("parts" if protocol == "gemini" else "content")
        if protocol == "responses" and message.get("type") == "function_call_output":
            blocks = message.get("output")
        pending = list(blocks) if isinstance(blocks, list) else []
        while pending:
            block = pending.pop()
            if not isinstance(block, Mapping):
                continue
            if block.get("type") in {"image", "image_url", "input_image"}:
                count += 1
            elif block.get("type") == "tool_result" and isinstance(block.get("content"), list):
                pending.extend(block["content"])
            elif protocol == "gemini":
                media = block.get("inlineData", block.get("fileData"))
                if isinstance(media, Mapping) and str(media.get("mimeType", "")).startswith(
                    "image/"
                ):
                    count += 1
    return count


def _learn_limit(lowered: str, payload: Mapping[str, Any]) -> _Lesson | None:
    """A limit the detail states in a known wording; never a number guessed from prose.

    A stated output maximum teaches only when the payload asked for more, so a
    rejection of something else that happens to quote a maximum is not learned.
    """

    maximum = _stated(lowered, _STATED_OUTPUT_MAXIMUM)
    if maximum is not None:
        sent = [
            value
            for path in _OUTPUT_LIMIT_FIELDS
            if isinstance(value := _value_at(payload, path), int) and not isinstance(value, bool)
        ]
        if sent and max(sent) > maximum:
            return _Lesson(
                "max_output",
                (),
                f"an output allowance above its stated maximum of {maximum} tokens",
                maximum,
            )
        return None
    window = _stated(lowered, _STATED_CONTEXT_WINDOW)
    if window is None and _LLAMA_CPP_CONTEXT_ERROR in lowered:
        window = _stated(lowered, (_LLAMA_CPP_CONTEXT_WINDOW,))
    if window is None:
        return None
    return _Lesson(
        "context_window",
        (),
        f"a request beyond its stated Context window of {window} tokens",
        window,
        _stated_input(lowered, payload),
    )


def _stated_input(lowered: str, payload: Mapping[str, Any]) -> int:
    """The input tokens a Context rejection counted; ``0`` when it does not say."""

    match = _STATED_SUM_INPUT.search(lowered)
    if match is not None:
        return int(match.group(1))
    match = _STATED_REQUEST_TOTAL.search(lowered)
    allowance = _output_allowance(payload)
    if match is None or allowance is None:
        return 0
    return max(int(match.group(1)) - allowance, 0)


def _output_allowance(payload: Mapping[str, Any]) -> int | None:
    """The output allowance ``payload`` carries, on any protocol."""

    for path in _OUTPUT_LIMIT_FIELDS:
        value = _value_at(payload, path)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _lower_output_allowance(rebuilt: dict[str, Any], rejected: int, room: int) -> None:
    """Fit a rejected allowance into the stated room, else halve one the rebuild kept."""

    kept = _output_allowance(rebuilt)
    if kept is None or (not room and kept < rejected):
        return
    lowered = min(kept, room) if room else max(rejected // 2, 1)
    for path in _OUTPUT_LIMIT_FIELDS:
        if _value_at(rebuilt, path) == kept:
            carrier: dict[str, Any] = rebuilt
            for key in path[:-1]:
                carrier = carrier[key]
            carrier[path[-1]] = lowered


def _stated(lowered: str, wordings: tuple[re.Pattern[str], ...]) -> int | None:
    for wording in wordings:
        match = wording.search(lowered)
        if match is not None and (value := int(match.group(1))) > 0:
            return value
    return None


def _carries_effort_update(payload: Mapping[str, Any]) -> bool:
    """Whether ``payload`` switches the effort mid-conversation."""

    messages = payload.get("messages")
    if isinstance(messages, list) and any(
        isinstance(message, Mapping) and "output_config" in message for message in messages
    ):
        return True
    items = payload.get("input")
    return isinstance(items, list) and any(
        isinstance(item, Mapping) and item.get("type") == "configuration_update" for item in items
    )


def _requests_off(payload: Mapping[str, Any], profile: WireProfile) -> bool:
    """Whether ``payload`` turns reasoning off: a ``none`` effort or the off switch."""

    carriers = dialect_carriers(profile.reasoning.dialect)
    if carriers.effort and _value_at(payload, carriers.effort) == "none":
        return True
    return (
        bool(carriers.off_switch)
        and carriers.off_value is not None
        and _value_at(payload, carriers.off_switch) == carriers.off_value
    )


def _rejects_off_switch(
    lowered: str, payload: Mapping[str, Any], carriers: ReasoningCarriers
) -> bool:
    switch = carriers.off_switch
    value = carriers.off_value
    return (
        bool(switch)
        and value is not None
        and _value_at(payload, switch) == value
        and any(marker in lowered for marker in _OFF_REJECTION_MARKERS)
        and _names_field(lowered, switch[0])
        and _names_value(lowered, value)
    )


def _names_effort_field(lowered: str, path: tuple[str, ...]) -> bool:
    if not path:
        return False
    if detail_names_rejected_effort(lowered):
        return True
    dotted = (".".join(_snake(segment) for segment in path), ".".join(path).lower())
    if any(spelling in lowered for spelling in dotted):
        return True
    # A compound leaf (``thinkingLevel``) is distinctive alone; ``effort`` is not.
    leaf = path[-1]
    return "_" in _snake(leaf) and _names_field(lowered, leaf)


def _names_field(lowered: str, name: str) -> bool:
    words = _snake(name).split("_")
    spellings = dict.fromkeys(("_".join(words), "".join(words), " ".join(words)))
    return any(
        re.search(rf"(?<![a-z0-9]){re.escape(spelling)}(?![a-z0-9])", lowered) is not None
        for spelling in spellings
    )


def _names_value(lowered: str, value: str) -> bool:
    return re.search(rf"(?<![a-z_]){re.escape(value.lower())}(?![a-z_])", lowered) is not None


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


def _value_at(payload: Mapping[str, Any], path: tuple[str, ...]) -> Any:
    value: Any = payload if path else None
    for segment in path:
        if not isinstance(value, Mapping):
            return None
        value = value.get(segment)
    return value


def _parameter_carriers(
    payload: Mapping[str, Any], protocol: str, parameter: str
) -> Iterator[tuple[Mapping[str, Any], str]]:
    if protocol == "messages" and parameter == "eager_input_streaming":
        for tool in payload.get("tools") or []:
            if isinstance(tool, Mapping):
                yield tool, parameter
        return
    location, fields = _PARAMETER_CARRIERS.get(protocol, ((), {}))
    container = _value_at(payload, location) if location else payload
    if isinstance(container, Mapping):
        yield container, fields.get(parameter, parameter)


def _carries_parameter(payload: Mapping[str, Any], protocol: str, parameter: str) -> bool:
    return any(
        field in container for container, field in _parameter_carriers(payload, protocol, parameter)
    )


def _remove_parameter(payload: dict[str, Any], protocol: str, parameter: str) -> None:
    for container, field in _parameter_carriers(payload, protocol, parameter):
        if isinstance(container, dict):
            container.pop(field, None)
