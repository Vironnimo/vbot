"""Shared reasoning-effort normalization helpers for provider adapters."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from dataclasses import dataclass
from typing import Any, Literal

from core.models import REASONING_CONTROL_BUDGET, REASONING_CONTROL_ON_OFF
from core.usage import request_token_count
from core.utils.errors import ProviderError
from core.utils.logging import get_logger

_LOGGER = get_logger("providers.reasoning")

THINKING_EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
THINKING_EFFORT_RANKS = {effort: rank for rank, effort in enumerate(THINKING_EFFORT_ORDER)}

# Substrings that, in an HTTP 400 response detail, conservatively identify the
# rejected control as a reasoning/effort field. Strict providers (e.g. direct
# OpenAI) return 400 when an effort value is invalid for the model; the wording
# varies, so we keep the match conservative — a missed signal (no warning) is
# acceptable, a wrong reclassification is not. Detection only emits a warning;
# it never changes status classification or retry policy.
_BAD_EFFORT_DETAIL_SUBSTRINGS = ("reasoning_effort", "reasoning effort", "reasoning.effort")

# Where OpenAI-compatible ``usage`` reports the model's reasoning-token count.
_REASONING_TOKEN_DETAILS_KEYS = ("completion_tokens_details", "output_tokens_details")
_REASONING_TOKEN_KEYS = ("reasoning_tokens", "thinking_tokens")

# HTTP status a strict provider returns when a reasoning effort is invalid.
_BAD_EFFORT_STATUS_CODE = 400
# The one effort value that means "do not reason"; never flagged as swallowed.
_NONE_EFFORT = "none"

INLINE_THINKING_TAG_NAMES = ("think", "thinking", "reasoning")
"""Tags some Models wrap their reasoning in inside the answer content instead of
using a reasoning field (observed behind Ollama); chat templates that open the
block in the prompt leave only the closing tag."""

ReasoningReplayPolicy = Literal["none", "current_run", "tool_turns", "full_history"]
"""How persisted assistant ``reasoning``/``reasoning_meta`` replays natively.

Ordered from narrowest to broadest:

- ``none`` — assistant request entries never carry reasoning fields, not even
  the live in-run continuation turn.
- ``current_run`` — only the active run's assistant turns keep their reasoning
  fields; history from earlier runs is stripped.
- ``tool_turns`` — like ``full_history``, but only assistant turns with Tool
  Calls keep their reasoning fields; answer turns never carry them, neither
  live nor in later Runs. For Providers that bill historical answer-turn
  reasoning their Model does not need.
- ``full_history`` — assistant entries whose persisted model passes the chat
  layer's same-model gate keep their reasoning fields across runs.

Every policy except ``current_run`` decides per message alone, so what a request
sends for a message never changes in a later request and the Provider prompt
cache keeps its prefix.

Across routes this policy and the Adapter's readable replay support decide
whether completed readable work can use the target's reasoning field. Other
readable work travels as Assistant text. Opaque metadata never crosses routes.
"""

REASONING_REPLAY_NONE: ReasoningReplayPolicy = "none"
REASONING_REPLAY_CURRENT_RUN: ReasoningReplayPolicy = "current_run"
REASONING_REPLAY_TOOL_TURNS: ReasoningReplayPolicy = "tool_turns"
REASONING_REPLAY_FULL_HISTORY: ReasoningReplayPolicy = "full_history"
REASONING_REPLAY_POLICIES: tuple[ReasoningReplayPolicy, ...] = (
    REASONING_REPLAY_NONE,
    REASONING_REPLAY_CURRENT_RUN,
    REASONING_REPLAY_TOOL_TURNS,
    REASONING_REPLAY_FULL_HISTORY,
)
DEFAULT_REASONING_REPLAY_POLICY: ReasoningReplayPolicy = REASONING_REPLAY_FULL_HISTORY
"""Performance-first system default for native same-route Reasoning replay."""

ReasoningReplayFidelity = Literal["meta_preferred", "meta_only", "readable_only"]
"""Which class of persisted Reasoning state a wire carries back on Assistant turns.

- ``meta_preferred`` — opaque meta (``encrypted_content`` / ``reasoning_details``)
  when the turn captured it, otherwise the readable text. Never both: meta
  supersedes duplicated plaintext.
- ``meta_only`` — only opaque meta; strict or block-shaped wires that never take
  a top-level readable field.
- ``readable_only`` — only the readable text in the wire's carrier field; wires
  with no meta class.

This is a wire fact owned by each adapter (like ``wire_media_support``), not a
policy choice: it declares what serialization may emit, while the replay *scope*
above stays owned by the chat layer and the Model DB.
"""

REASONING_REPLAY_FIDELITY_META_PREFERRED: ReasoningReplayFidelity = "meta_preferred"
REASONING_REPLAY_FIDELITY_META_ONLY: ReasoningReplayFidelity = "meta_only"
REASONING_REPLAY_FIDELITY_READABLE_ONLY: ReasoningReplayFidelity = "readable_only"
REASONING_REPLAY_FIDELITIES: tuple[ReasoningReplayFidelity, ...] = (
    REASONING_REPLAY_FIDELITY_META_PREFERRED,
    REASONING_REPLAY_FIDELITY_META_ONLY,
    REASONING_REPLAY_FIDELITY_READABLE_ONLY,
)
DEFAULT_REASONING_REPLAY_FIDELITY: ReasoningReplayFidelity = (
    REASONING_REPLAY_FIDELITY_META_PREFERRED
)

# Opaque reasoning metadata list keys that must accumulate across stream deltas
# instead of being replaced by a shallow dict update (which drops earlier items
# and can lose ``encrypted_content`` before the terminal response arrives).
_REASONING_META_ITEM_LIST_KEYS = frozenset({"reasoning_items", "response_output"})
_REASONING_META_SCALAR_LIST_KEYS = frozenset({"encrypted_content"})


def merge_reasoning_meta(
    existing: Mapping[str, Any] | None,
    incoming: Mapping[str, Any],
) -> dict[str, Any]:
    """Merge opaque reasoning metadata without dropping earlier stream items.

    Stream adapters often emit partial ``reasoning_items`` / ``response_output``
    snapshots before the terminal response carries ``encrypted_content``. A plain
    ``dict.update`` replaces those lists and can permanently lose continuity
    bytes the Model needs on the next turn.
    """

    if existing is None:
        return {key: _copy_reasoning_meta_value(value) for key, value in incoming.items()}
    merged = {key: _copy_reasoning_meta_value(value) for key, value in existing.items()}
    for key, value in incoming.items():
        if key in _REASONING_META_ITEM_LIST_KEYS and isinstance(value, list):
            merged[key] = _merge_reasoning_item_lists(merged.get(key), value)
            continue
        if key in _REASONING_META_SCALAR_LIST_KEYS and isinstance(value, list):
            merged[key] = _merge_unique_scalar_lists(merged.get(key), value)
            continue
        merged[key] = _copy_reasoning_meta_value(value)
    return merged


def _copy_reasoning_meta_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, list):
        return [dict(item) if isinstance(item, Mapping) else item for item in value]
    return value


def _merge_unique_scalar_lists(existing: Any, incoming: list[Any]) -> list[Any]:
    merged: list[Any] = []
    seen: set[str] = set()
    for value in (
        *(existing if isinstance(existing, list) else ()),
        *incoming,
    ):
        marker = repr(value)
        if marker in seen:
            continue
        seen.add(marker)
        merged.append(value)
    return merged


def _merge_reasoning_item_lists(existing: Any, incoming: list[Any]) -> list[Any]:
    merged_by_key: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    next_anonymous = 0

    def _add(item: Any) -> None:
        nonlocal next_anonymous
        if not isinstance(item, Mapping):
            return
        item_dict = dict(item)
        item_id = item_dict.get("id")
        if not isinstance(item_id, str) or not item_id:
            call_id = item_dict.get("call_id")
            item_id = call_id if isinstance(call_id, str) and call_id else None
        if item_id is None:
            key = f"__anonymous_{next_anonymous}"
            next_anonymous += 1
        else:
            key = item_id
        previous = merged_by_key.get(key)
        if previous is None:
            merged_by_key[key] = item_dict
            order.append(key)
            return
        merged_by_key[key] = _prefer_richer_reasoning_item(previous, item_dict)

    if isinstance(existing, list):
        for item in existing:
            _add(item)
    for item in incoming:
        _add(item)
    return [merged_by_key[key] for key in order]


def _prefer_richer_reasoning_item(
    existing: Mapping[str, Any],
    incoming: Mapping[str, Any],
) -> dict[str, Any]:
    """Keep encrypted/signature-bearing fields when a later partial omits them."""

    merged = dict(existing)
    merged.update(incoming)
    existing_encrypted = existing.get("encrypted_content")
    incoming_encrypted = incoming.get("encrypted_content")
    if existing_encrypted and not incoming_encrypted:
        merged["encrypted_content"] = existing_encrypted
    existing_summary = existing.get("summary")
    incoming_summary = incoming.get("summary")
    if existing_summary and not incoming_summary:
        merged["summary"] = existing_summary
    return merged


def assistant_commentary(reasoning_meta: Mapping[str, Any] | None) -> list[str]:
    """Recover only visible Assistant messages superseded by a completed answer."""
    if not reasoning_meta or not reasoning_meta.get("response_output"):
        return []

    from core.providers._responses_output import _assistant_projection, _message_output_text_parts
    from core.providers._responses_values import _response_output_from_meta
    from core.providers.adapter import TERMINAL_OUTCOME_STOP

    items = _response_output_from_meta(reasoning_meta)
    _, answer = _assistant_projection(items, TERMINAL_OUTCOME_STOP)
    if answer is None:
        return []
    comments = []
    for item in items:
        if (
            item.get("type") == "message"
            and item.get("role", "assistant") == "assistant"
            and item.get("phase") == "commentary"
        ):
            # This item was excluded before inline Reasoning was split from
            # the answer. Never expose its thinking blocks or replay fields.
            text = "".join(_message_output_text_parts(item.get("content")))
            visible, _ = split_inline_reasoning(text, None)
            if visible and visible.strip():
                comments.append(visible)
    return comments


def hidden_reasoning_meta_count(reasoning_meta: Mapping[str, Any] | None) -> int:
    """Count opaque or summarized reasoning entries in Provider continuity metadata."""

    if not isinstance(reasoning_meta, Mapping):
        return 0
    count = 0

    responses_count = 0
    for key in ("response_output", "reasoning_items"):
        items = reasoning_meta.get(key)
        if isinstance(items, list):
            responses_count = max(
                responses_count,
                sum(1 for item in items if _is_hidden_responses_reasoning_item(item)),
            )
    encrypted = reasoning_meta.get("encrypted_content")
    if _has_non_empty_text(encrypted):
        responses_count = max(responses_count, 1)
    elif isinstance(encrypted, list):
        responses_count = max(
            responses_count,
            sum(1 for item in encrypted if _has_non_empty_text(item)),
        )
    count += responses_count

    content_blocks = reasoning_meta.get("content_blocks")
    if isinstance(content_blocks, list):
        count += sum(1 for block in content_blocks if _is_hidden_messages_reasoning_block(block))

    reasoning_details = reasoning_meta.get("reasoning_details")
    if isinstance(reasoning_details, list):
        count += sum(1 for detail in reasoning_details if _is_hidden_reasoning_detail(detail))

    gemini_parts = reasoning_meta.get("gemini_parts")
    if isinstance(gemini_parts, list):
        count += sum(1 for part in gemini_parts if _is_hidden_gemini_reasoning_part(part))

    content_chunks = reasoning_meta.get("content_chunks")
    if isinstance(content_chunks, list):
        thinking_chunks = [
            chunk
            for chunk in content_chunks
            if isinstance(chunk, Mapping) and chunk.get("type") == "thinking"
        ]
        if thinking_chunks and not any(
            _has_structured_text(chunk.get("thinking")) for chunk in thinking_chunks
        ):
            count += len(thinking_chunks)

    return count


def has_hidden_reasoning_meta(reasoning_meta: Mapping[str, Any] | None) -> bool:
    """Whether Provider continuity metadata contains opaque or summarized reasoning."""

    return hidden_reasoning_meta_count(reasoning_meta) > 0


def _is_hidden_messages_reasoning_block(block: Any) -> bool:
    if not isinstance(block, Mapping):
        return False
    block_type = block.get("type")
    return block_type == "redacted_thinking" or (
        block_type == "thinking" and _has_non_empty_text(block.get("signature"))
    )


def _is_hidden_reasoning_detail(detail: Any) -> bool:
    if not isinstance(detail, Mapping):
        return False
    detail_type = detail.get("type")
    if detail_type in {"reasoning.encrypted", "reasoning.summary"}:
        return True
    if _has_non_empty_text(detail.get("signature")) or _has_non_empty_text(
        detail.get("encrypted_content")
    ):
        return True
    return not _has_non_empty_text(detail.get("text")) and (
        _has_non_empty_text(detail.get("data")) or _has_non_empty_text(detail.get("summary"))
    )


def _is_hidden_gemini_reasoning_part(part: Any) -> bool:
    return isinstance(part, Mapping) and (
        part.get("thought") is True
        or _has_non_empty_text(part.get("thoughtSignature"))
        or _has_non_empty_text(part.get("thought_signature"))
    )


def _is_hidden_responses_reasoning_item(item: Any) -> bool:
    if not isinstance(item, Mapping) or item.get("type") != "reasoning":
        return False
    if _has_non_empty_text(item.get("encrypted_content")):
        return True
    return not (_has_structured_text(item.get("content")) or _has_non_empty_text(item.get("text")))


def _has_non_empty_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _has_structured_text(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value)
    if isinstance(value, list):
        return any(
            (isinstance(part, str) and bool(part))
            or (
                isinstance(part, Mapping)
                and (
                    _has_non_empty_text(part.get("text"))
                    or _has_non_empty_text(part.get("thinking"))
                )
            )
            for part in value
        )
    return False


def normalize_thinking_effort(value: Any) -> str:
    """Return a canonical vBot thinking effort or an empty string."""

    if not isinstance(value, str):
        return ""
    normalized = value.strip().lower()
    return normalized if normalized in THINKING_EFFORT_RANKS else ""


def closest_supported_effort(value: Any, supported_efforts: Iterable[str]) -> str | None:
    """Map a vBot thinking effort to the nearest provider-supported effort.

    If two provider levels are equally close, the lower level wins so vBot does
    not silently increase reasoning cost beyond the selected level.
    """

    return snap_effort(value, supported_efforts, prefer="down")


def snap_effort(
    value: Any,
    supported_efforts: Iterable[str],
    *,
    prefer: Literal["down", "up"] = "down",
) -> str | None:
    """Snap a vBot thinking effort onto a ladder of supported efforts.

    An exact rung wins; otherwise the nearest active rung by effort rank, with
    ``prefer`` breaking ties between equally distant rungs. ``none`` snaps only
    to a ``none`` rung, and no active effort ever snaps to ``none``.
    """

    effort = normalize_thinking_effort(value)
    if not effort:
        return None

    supported = tuple(
        dict.fromkeys(
            supported_effort
            for raw_effort in supported_efforts
            if (supported_effort := normalize_thinking_effort(raw_effort))
        )
    )
    if effort == _NONE_EFFORT:
        return _NONE_EFFORT if _NONE_EFFORT in supported else None

    active_supported = tuple(
        supported_effort for supported_effort in supported if supported_effort != _NONE_EFFORT
    )
    if not active_supported:
        return None
    if effort in active_supported:
        return effort

    target_rank = THINKING_EFFORT_RANKS[effort]
    direction = 1 if prefer == "down" else -1
    return min(
        active_supported,
        key=lambda supported_effort: (
            abs(THINKING_EFFORT_RANKS[supported_effort] - target_rank),
            direction * THINKING_EFFORT_RANKS[supported_effort],
        ),
    )


def model_reasoning_supported(
    model_lookup: Callable[[str], Any] | None,
    model_id: str,
) -> bool | None:
    """Return catalog reasoning support for a provider-local model when known."""

    if model_lookup is None:
        return None

    catalog_model_id = model_id.split("::", 1)[0]
    model = model_lookup(catalog_model_id)
    if model is None:
        return None
    supported = model.capabilities.reasoning.supported
    return supported if isinstance(supported, bool) else None


# ---------------------------------------------------------------------------
# Reasoning intent — one policy, many renders
# ---------------------------------------------------------------------------
#
# A provider-neutral description of what the *next request* should ask of the
# model's reasoning. ``resolve_reasoning_intent`` is the single place that turns
# ``(model control, agent effort)`` into one of these; each adapter only renders
# the intent into its own wire vocabulary. Adding a future provider or control
# kind is a new render, never new policy.

REASONING_INTENT_DEFAULT = "default"
REASONING_INTENT_OFF = "off"
REASONING_INTENT_EFFORT = "effort"
REASONING_INTENT_BUDGET = "budget"
REASONING_INTENT_ON = "on"
REASONING_INTENT_KINDS = (
    REASONING_INTENT_DEFAULT,
    REASONING_INTENT_OFF,
    REASONING_INTENT_EFFORT,
    REASONING_INTENT_BUDGET,
    REASONING_INTENT_ON,
)

# The lower bound for any thinking-token budget. A budget below this is not worth
# spending a thinking turn on, so it is the floor of the clamp range and the
# threshold below which a budget cannot be formed (see ``effort_to_budget``).
BUDGET_FLOOR_TOKENS = 1024

# D1 — proportional mapping used when the model publishes a ``budget_max``: the
# vBot effort picks a fraction of that ceiling.
_EFFORT_BUDGET_FRACTIONS = {
    "minimal": 0.10,
    "low": 0.25,
    "medium": 0.50,
    "high": 0.75,
    "xhigh": 0.90,
    "max": 1.0,
}

# D1 — absolute fallback ladder used when ``budget_max`` is unknown (every
# Anthropic budget Claude today). Each rung is a concrete token budget.
_EFFORT_BUDGET_ABSOLUTE = {
    "minimal": 1024,
    "low": 4096,
    "medium": 8192,
    "high": 16384,
    "xhigh": 24576,
    "max": 32768,
}


@dataclass(frozen=True)
class ReasoningIntent:
    """Provider-neutral description of the reasoning request for one turn.

    ``kind`` is one of :data:`REASONING_INTENT_KINDS`:

    * ``default`` — no effort selected; leave the provider default untouched
      (adapters omit every reasoning field).
    * ``off`` — do not reason. ``effort_level`` is set to ``"none"`` only when
      the wire spells *off* as an effort value (``levels``/unknown control with a
      ``none`` rung), so OpenAI/OpenRouter can reproduce that exact shape; for a
      native toggle/budget wire it stays ``None`` and the adapter sends its own
      off-shape.
    * ``effort`` — reason at ``effort_level`` (already snapped to the model's
      ladder).
    * ``budget`` — reason within ``budget_tokens``; ``effort_level`` also carries
      the snapped effort so an adapter without a native budget field can degrade
      to an effort.
    * ``on`` — reason (binary toggle on); ``effort_level`` carries the snapped
      effort for adapters that degrade ``on`` to an effort.
    """

    kind: str
    effort_level: str | None = None
    budget_tokens: int | None = None

    @property
    def requests_reasoning(self) -> bool:
        """Whether the intent asks the Model to reason.

        ``effort`` with a positive level, ``budget``, and ``on`` ask for
        reasoning. ``off`` does not, and ``default`` leaves the Provider default
        untouched.
        """

        if self.kind in (REASONING_INTENT_BUDGET, REASONING_INTENT_ON):
            return True
        return self.kind == REASONING_INTENT_EFFORT and self.effort_level not in (
            None,
            _NONE_EFFORT,
        )


def effort_to_budget(
    effort: Any,
    budget_max: int | None = None,
    max_tokens: int | None = None,
) -> int | None:
    """Map a vBot effort to a thinking-token budget, or ``None`` when none fits.

    The default budget rule (see :func:`effort_budget_tokens`): a fraction of a
    positive ``budget_max``, else the absolute ladder, at least
    ``BUDGET_FLOOR_TOKENS`` and strictly under a positive ``max_tokens``.
    """

    return effort_budget_tokens(effort, budget_max=budget_max, output_allowance=max_tokens)


def effort_budget_tokens(
    effort: Any,
    *,
    budget_max: int | None = None,
    strategy: Literal["fraction_of_max", "absolute"] = "fraction_of_max",
    minimum: int = BUDGET_FLOOR_TOKENS,
    maximum: int | None = None,
    output_allowance: int | None = None,
) -> int | None:
    """Map a vBot effort to a thinking-token budget, or ``None`` when none fits.

    * ``fraction_of_max`` with a positive ``budget_max`` takes the effort's
      fraction of that ceiling; ``absolute`` (or no ceiling) reads the absolute
      ladder.
    * The result is raised to ``minimum``, capped by ``budget_max`` and
      ``maximum``, and kept strictly under a positive ``output_allowance`` (the
      budget is part of the output allowance).
    * Returns ``None`` when the effort is empty/``none`` or when even
      ``minimum`` cannot fit under ``output_allowance`` — the caller then falls
      back to a plain *on* or warns.
    """

    normalized = normalize_thinking_effort(effort)
    if not normalized or normalized == _NONE_EFFORT:
        return None

    ceiling = _positive_int(budget_max)
    if strategy == "fraction_of_max" and ceiling is not None:
        budget = round(ceiling * _EFFORT_BUDGET_FRACTIONS[normalized])
    else:
        budget = _EFFORT_BUDGET_ABSOLUTE[normalized]
    for cap in (ceiling, _positive_int(maximum)):
        if cap is not None:
            budget = min(budget, cap)
    budget = max(budget, minimum)

    allowance = _positive_int(output_allowance)
    if allowance is not None:
        if allowance <= minimum:
            return None
        budget = min(budget, allowance - 1)

    return budget


def _positive_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def resolve_reasoning_intent(
    *,
    supported: bool | None,
    control: str | None,
    levels: Iterable[str],
    effort: Any,
    budget_max: int | None = None,
    max_tokens: int | None = None,
) -> ReasoningIntent:
    """Turn ``(model control, agent effort)`` into a provider-neutral intent.

    The single decision layer (D1/D2/D3 live here, nowhere else):

    * ``supported is False`` → ``off``.
    * no effort selected → ``default``.
    * effort ``none`` → ``off`` (carrying the snapped ``"none"`` for an
      effort-spelled-off wire; bare for a native toggle/budget wire).
    * ``on_off`` control → ``on``.
    * ``budget`` control → ``budget`` with :func:`effort_to_budget`, or ``on``
      when no budget can be formed.
    * ``levels``/unknown control → ``effort`` snapped to ``levels`` (or
      ``default`` when nothing snaps).

    ``levels`` is the *effective* ladder the caller wants snapping against — the
    model's feed ladder, or the adapter's floor when it has none — so the snap
    always runs against a concrete ladder.
    """

    if supported is False:
        return ReasoningIntent(REASONING_INTENT_OFF)

    normalized = normalize_thinking_effort(effort)
    if not normalized:
        return ReasoningIntent(REASONING_INTENT_DEFAULT)

    snapped = closest_supported_effort(normalized, levels)

    if normalized == _NONE_EFFORT:
        if control in (REASONING_CONTROL_ON_OFF, REASONING_CONTROL_BUDGET):
            return ReasoningIntent(REASONING_INTENT_OFF)
        return ReasoningIntent(REASONING_INTENT_OFF, effort_level=snapped)

    if control == REASONING_CONTROL_ON_OFF:
        return ReasoningIntent(REASONING_INTENT_ON, effort_level=snapped)

    if control == REASONING_CONTROL_BUDGET:
        budget = effort_to_budget(normalized, budget_max, max_tokens)
        if budget is None:
            return ReasoningIntent(REASONING_INTENT_ON, effort_level=snapped)
        return ReasoningIntent(
            REASONING_INTENT_BUDGET,
            effort_level=snapped,
            budget_tokens=budget,
        )

    if snapped is None:
        return ReasoningIntent(REASONING_INTENT_DEFAULT)
    return ReasoningIntent(REASONING_INTENT_EFFORT, effort_level=snapped)


def remove_reasoning_kwargs(
    kwargs: MutableMapping[str, Any],
    *parameter_names: str,
) -> None:
    """Remove provider reasoning controls from a mutable request kwargs map."""

    for parameter_name in parameter_names:
        kwargs.pop(parameter_name, None)


_REQUIRES_REASONING = re.compile(
    r"\b(?:reasoning|thinking)(?: mode)? (?:is (?:mandatory|required)|cannot be disabled|"
    r"must be enabled)\b",
    re.IGNORECASE,
)


def rejected_disabled_reasoning(error: ProviderError) -> bool:
    """Allow the utility's default-effort retry on an explicit rejection of reasoning off."""
    if (
        error.retryable
        or error.status_code not in (None, 400, 422)
        or error.failure_class not in (None, "rejected")
    ):
        return False
    detail = str(error).lower()
    if _REQUIRES_REASONING.search(detail):
        return True
    # A parameter validation response can name both the effort and its rejected
    # value separately (for example an OpenAI-style JSON error with a "param").
    return (
        error.status_code in (400, 422)
        and any(field in detail for field in _BAD_EFFORT_DETAIL_SUBSTRINGS)
        and re.search(r"\bnone\b", detail) is not None
        and any(reason in detail for reason in ("unsupported", "not supported", "invalid value"))
    )


# ---------------------------------------------------------------------------
# Observability — surface reasoning feedback signals providers return
# ---------------------------------------------------------------------------


def detail_names_rejected_effort(detail: str) -> bool:
    """Return whether an HTTP 400 detail names a rejected reasoning/effort control.

    Conservative substring match against known reasoning-effort field spellings.
    A false negative (no match) is acceptable; the caller must never let a match
    change status classification or retry policy — it only gates a warning.
    """

    if not detail:
        return False
    lowered = detail.lower()
    return any(token in lowered for token in _BAD_EFFORT_DETAIL_SUBSTRINGS)


def warn_rejected_effort(
    *,
    status_code: int,
    detail: str,
    model_id: str,
    selected_effort: str,
    provider_logger: Any | None = None,
) -> None:
    """Log a structured warning when a 400 rejected the request's reasoning effort.

    Emits only when *status_code* is 400 and *detail* conservatively names a
    reasoning/effort control. Does not raise and does not change classification:
    the caller still classifies the status exactly as before, so 400 stays fatal
    and non-retryable. Secrets are never part of *detail* on this path (the body
    is a provider validation message), and no token values are logged.
    """

    if status_code != _BAD_EFFORT_STATUS_CODE:
        return
    if not detail_names_rejected_effort(detail):
        return
    logger = provider_logger if provider_logger is not None else _LOGGER
    effort = normalize_thinking_effort(selected_effort) or "(unspecified)"
    logger.warning(
        "Provider rejected reasoning effort with HTTP 400 "
        "(model=%s, selected_effort=%s); effort was not applied",
        model_id,
        effort,
    )


def reasoning_token_count(usage: Mapping[str, Any] | None) -> int | None:
    """Return the reasoning-token count from a normalized-or-raw ``usage`` mapping.

    Reads the OpenAI-compatible ``completion_tokens_details.reasoning_tokens``,
    Responses-style ``output_tokens_details.reasoning_tokens``, or Anthropic
    ``output_tokens_details.thinking_tokens``. Returns ``None`` when the counter
    is absent or not an int — "unknown", not "zero" — so callers do not treat a
    sparse usage block as a swallowed effort.
    """

    if not isinstance(usage, Mapping):
        return None
    for details_key in _REASONING_TOKEN_DETAILS_KEYS:
        details = usage.get(details_key)
        if not isinstance(details, Mapping):
            continue
        for token_key in _REASONING_TOKEN_KEYS:
            if (count := request_token_count(details.get(token_key))) is not None:
                return count
    return None


def _rendered_reasoning_label(intent: ReasoningIntent) -> str:
    """Return a short log label for a rendered reasoning intent."""

    if intent.kind == REASONING_INTENT_BUDGET and intent.budget_tokens is not None:
        return f"budget:{intent.budget_tokens}"
    if intent.kind == REASONING_INTENT_EFFORT and intent.effort_level:
        return intent.effort_level
    return intent.kind


def warn_effort_swallowed(
    *,
    rendered: ReasoningIntent,
    usage: Mapping[str, Any] | None,
    returned_reasoning: bool,
    model_id: str,
    provider_logger: Any | None = None,
) -> None:
    """Log a structured warning when requested reasoning yielded 0 reasoning tokens.

    *rendered* is the intent the request actually carried — after catalog
    support, ladder snapping and the Adapter's own mapping, as described by
    ``ProviderAdapter.describe_reasoning_render`` — not the Agent's raw
    selection: a catalog non-reasoning Model has its reasoning controls
    stripped, so zero reasoning tokens is expected there.

    Warns only when that intent asks for reasoning, the response's reasoning
    token counter is exactly ``0``, and the response returned no Reasoning
    (*returned_reasoning*: visible text or opaque reasoning details). Some
    Providers report zero reasoning tokens while returning Reasoning, so the
    counter alone cannot deny it. An unknown (sparse) or non-zero counter stays
    silent. No token values beyond the count are logged.
    """

    if not rendered.requests_reasoning or returned_reasoning:
        return
    if reasoning_token_count(usage) != 0:
        return
    logger = provider_logger if provider_logger is not None else _LOGGER
    logger.warning(
        "Reasoning effort was swallowed: response reported 0 reasoning tokens "
        "and no Reasoning (model=%s, rendered_reasoning=%s)",
        model_id,
        _rendered_reasoning_label(rendered),
    )


# Request-only replay markup adapters inject into historical Assistant content.
# Models may echo it; strip on ingest and never promote it to ``reasoning``.
_DISCARD_LEADING_TAG_NAMES = ("reasoning_history",)


def split_inline_reasoning(
    content: str | None, reasoning: str | None
) -> tuple[str | None, str | None]:
    """Separate inline thinking only when the Provider supplied no reasoning.

    Model-response finalization owns this fallback; Message construction must
    not parse its result again. Native reasoning is authoritative. Without it,
    consume leading thinking blocks (including truncated ones), or a template's
    omitted opener up to its first unpaired closing tag. Never scan the answer
    after consuming a leading thinking block for another orphan closing tag.

    Code examples, escaped tags and individually quoted tags are literal. An
    unfinished code span/fence protects its remaining text too. Leading replay
    ``reasoning_history`` wrappers are discarded, also with native reasoning.
    """

    if not content or "<" not in content:
        return (content, reasoning)
    if reasoning and not content.lstrip().startswith("<reasoning_history>"):
        return (content, reasoning)
    tags = _inline_reasoning_tags(content)
    cursor = 0
    index = 0
    thinking_parts: list[str] = []
    discarded_history = False
    consumed_thinking = False
    while index < len(tags):
        opening = tags[index]
        name = opening["name"]
        is_history = name in _DISCARD_LEADING_TAG_NAMES
        if (
            content[cursor : opening.start()].strip()
            or opening["closing"]
            or (reasoning and not is_history)
        ):
            break
        index += 1
        while index < len(tags) and not (tags[index]["closing"] and tags[index]["name"] == name):
            index += 1
        closing = tags[index] if index < len(tags) else None
        end = closing.start() if closing is not None else len(content)
        if is_history:
            discarded_history = True
        else:
            consumed_thinking = True
            thinking_parts.append(content[opening.end() : end])
        cursor = closing.end() if closing is not None else len(content)
        index += 1

    orphan = False
    if not reasoning and not consumed_thinking:
        opened: set[str] = set()
        for tag in tags[index:]:
            name = tag["name"]
            if name not in INLINE_THINKING_TAG_NAMES:
                continue
            if not tag["closing"]:
                opened.add(name)
            elif name not in opened:
                thinking_parts.append(content[cursor : tag.start()])
                cursor = tag.end()
                orphan = True
                break

    thinking = "\n".join(part for part in thinking_parts if part.strip())
    if not thinking.strip():
        if not discarded_history and not orphan:
            return (content, reasoning)
        return (content[cursor:].strip() or None, reasoning)
    return (content[cursor:].strip() or None, thinking)


_CODE_FENCE = re.compile(
    r"^(?P<quote>(?: {0,3}>[ \t]?)*)(?P<indent> *)"
    r"(?P<list>(?:[-+*]|[0-9]{1,9}[.)])[ \t]+)?"
    r"(?P<marker>`{3,}|~{3,})(?P<info>[^\r\n]*)"
)
_INDENTED_CODE = re.compile(r"^(?: {0,3}>[ \t]?)*(?: {4}|\t)")
_INLINE_REASONING_TOKEN = re.compile(
    r"(?P<ticks>`+)|<(?P<closing>/)?"
    r"(?P<name>think|thinking|reasoning|reasoning_history)>"
)
_TAG_QUOTES = {'"': '"', "'": "'", "“": "”", "‘": "’", "«": "»"}


def _inline_reasoning_tags(content: str) -> list[re.Match[str]]:
    """Find delimiter candidates outside code, retaining original offsets."""
    tags: list[re.Match[str]] = []
    # Marker, blockquote depth and closing indentation relative to a list item.
    fence: tuple[str, int, int] | None = None
    ticks: str | None = None
    offset = 0
    for line in content.splitlines(keepends=True):
        start, offset = offset, offset + len(line)
        marker = _CODE_FENCE.match(line)
        if ticks is None and marker is not None:
            run, info = marker["marker"], marker["info"]
            depth = marker["quote"].count(">")
            indent = len(marker["indent"])
            if fence is not None:
                opening, quote_depth, max_indent = fence
                if (
                    depth == quote_depth
                    and indent <= max_indent
                    and not marker["list"]
                    and run[0] == opening[0]
                    and len(run) >= len(opening)
                    and not info.strip()
                ):
                    fence = None
                continue
            if indent <= 3 and (run[0] != "`" or "`" not in info):
                fence = (run, depth, 3 + len(marker["list"] or ""))
                continue
        if fence is not None or (ticks is None and _INDENTED_CODE.match(line)):
            continue
        for token in _INLINE_REASONING_TOKEN.finditer(content, start, offset):
            run = token["ticks"]
            if ticks is not None:
                if run == ticks:
                    ticks = None
                continue
            # An odd backslash run escapes a delimiter or a code-span opener.
            before = token.start()
            while before > 0 and content[before - 1] == "\\":
                before -= 1
            if (token.start() - before) % 2:
                continue
            if run is not None:
                ticks = run
                continue
            if token.start() > 0 and token.end() < len(content):
                quote = _TAG_QUOTES.get(content[token.start() - 1])
                if quote is not None and content[token.end()] == quote:
                    continue
            tags.append(token)
    return tags
