"""Provider Context windows, input estimates and output allowances."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from core.providers._provider_config import ProviderConfig
from core.utils.errors import ProviderError

# Last-resort context-window floor, used when neither the model nor the
# provider config supplies a window (e.g. custom models and thin providers
# whose endpoint reports no window). Conservative: better to under-promise the
# budget (compaction triggers a little early, the token badge reads a little
# low) than to over-promise and let a real request blow past the model's true
# window. It must still hold a normal Session, though: vBot's own System Prompt
# and Tool definitions alone can exceed 8k tokens, so 32768, which every
# current chat model clears, keeps an unknown Model usable. This is a read-side
# FLOOR, never written into the catalog as a discovered fact (see
# ``resolve_context_window``).
GLOBAL_CONTEXT_WINDOW_FLOOR = 32768

# Default cap for the EFFECTIVE context window of flagged-local models (e.g.
# Ollama). A local endpoint reports the model's *theoretical* max (262k for an
# 8B model), which says nothing about the user's hardware — and Ollama silently
# truncates the prompt when the real window is smaller. Capping the effective
# window keeps assumption == reality: vBot budgets against this window AND
# requests exactly it from the local server (``options.num_ctx``). Per-model
# user overrides live in settings ``local_models.context_windows`` (see
# ``resolve_effective_context_window``).
LOCAL_CONTEXT_DEFAULT_CAP = 32768

# Tokenizers and Provider-side Tool framing differ from vBot's shared request
# estimator. The estimated part of a request's input carries this margin: a
# share of the estimate with a small absolute floor. Measured input carries none.
REQUEST_ESTIMATE_MARGIN_RATIO = 0.25
REQUEST_ESTIMATE_MIN_MARGIN_TOKENS = 256
REQUEST_OUTPUT_ALLOWANCE_CAP = 131_072
"""The largest output allowance vBot asks for on its own account.

An allowance reserves room in the Context window whether or not a reply uses
it, and a gateway checks ``input + allowance`` before the Model runs, so a
catalog ceiling near the window turns ordinary inputs into rejections. An
explicit caller limit and a wire profile's ``output_limit_default`` are not
bound by this.
"""


@dataclass(frozen=True)
class RequestInput:
    """One request's input tokens and the part of them that rests on a local estimate.

    ``tokens`` is the input the request is budgeted with. When the Provider
    measured an earlier request, ``tokens`` is that measurement plus the
    estimated change since, and only the change is estimated; otherwise the
    whole value is a local estimate. Only the estimated part carries the
    estimation margin: a measured value is used as reported.
    """

    tokens: int
    estimated: bool
    estimated_tokens: int

    @classmethod
    def estimate(cls, tokens: int) -> RequestInput:
        """A request whose whole input is a local estimate."""
        tokens = max(0, int(tokens))
        return cls(tokens, True, tokens)

    @classmethod
    def measured(cls, tokens: int, *, estimated_change: int | None = None) -> RequestInput:
        """Provider-measured input, plus an estimated change since the measurement if any."""
        if estimated_change is None:
            return cls(max(0, int(tokens)), False, 0)
        return cls(max(0, int(tokens)), True, abs(int(estimated_change)))

    @property
    def margin(self) -> int:
        """Tokens the estimated part may be off by; zero for an unchanged measurement."""
        if not self.estimated:
            return 0
        return max(
            math.ceil(self.estimated_tokens * REQUEST_ESTIMATE_MARGIN_RATIO),
            REQUEST_ESTIMATE_MIN_MARGIN_TOKENS,
        )

    @property
    def upper_bound(self) -> int:
        """The largest input this request may really have."""
        return self.tokens + self.margin


def resolve_request_output_limit(
    *,
    explicit_limit: Any,
    output_limit_default: Any = None,
    model_output_limit: Any,
    provider_default: Any,
    effective_context_window: int,
    request_input: RequestInput,
    input_limit: int | None = None,
    minimum_output_tokens: int = 0,
) -> int | None:
    """Resolve and context-clamp one request's output-token allowance.

    Precedence is explicit positive caller limit, the wire profile's
    ``output_limit_default`` up to the Model ceiling, positive Model ceiling,
    then positive Provider default; the last two stay within
    :data:`REQUEST_OUTPUT_ALLOWANCE_CAP`. The input must fit the Provider's input
    limit (``input_limit``, when it reports one) and leave room in the effective
    context window; otherwise the request fails before I/O with a
    non-retryable error asking for Compaction. That check runs whether or not
    an allowance exists: Models without a known ceiling get no ``max_tokens``
    on the wire but still fail locally instead of overflowing remotely.

    An allowance is capped to the room the input leaves, minus the estimation
    margin of its estimated part (:attr:`RequestInput.margin`). The margin takes
    at most half of the remaining room, so the allowance shrinks steadily as
    the input grows and never jumps back up near the window's end. A positive
    ``minimum_output_tokens`` protects a stable thinking budget: clamping can
    consume the margin but cannot cross that floor, and insufficient room for
    it fails before I/O rather than changing thinking.
    """

    requested = positive_token_count(explicit_limit) or curated_output_limit(
        output_limit_default, model_output_limit
    )
    if requested is None:
        ceiling = positive_token_count(model_output_limit) or positive_token_count(provider_default)
        if ceiling is not None:
            requested = min(ceiling, max(REQUEST_OUTPUT_ALLOWANCE_CAP, minimum_output_tokens))

    input_tokens = request_input.tokens
    if input_limit is not None and input_tokens > input_limit:
        raise ProviderError(
            "Request input exceeds the Model's input limit; compact the Context before "
            f"retrying (input_tokens={input_tokens}, input_limit={input_limit})",
            retryable=False,
        )
    remaining = effective_context_window - input_tokens
    if minimum_output_tokens > 0 and remaining < minimum_output_tokens:
        raise ProviderError(
            "Request input leaves insufficient capacity for the unchanged thinking budget; "
            "compact the Context before retrying "
            f"(input_tokens={input_tokens}, "
            f"minimum_output_tokens={minimum_output_tokens}, "
            f"context_window={effective_context_window})",
            retryable=False,
        )
    if remaining <= 0:
        raise ProviderError(
            "Request input leaves no output capacity in the Model context window; "
            "compact the Context before retrying "
            f"(input_tokens={input_tokens}, context_window={effective_context_window})",
            retryable=False,
        )
    if requested is None:
        # No output allowance to resolve — the capacity checks above were the job.
        return None
    available_output = max(remaining - request_input.margin, (remaining + 1) // 2)
    return min(requested, max(available_output, minimum_output_tokens))


def curated_output_limit(output_limit_default: Any, model_output_limit: Any) -> int | None:
    """Return the allowance a wire profile chose, within the Model ceiling."""

    chosen = positive_token_count(output_limit_default)
    ceiling = positive_token_count(model_output_limit)
    return min(chosen, ceiling) if chosen is not None and ceiling is not None else chosen


def positive_token_count(value: Any) -> int | None:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return None
    return value


def resolve_context_window(
    model_context_window: int | None,
    provider_config: ProviderConfig | None,
) -> int:
    """Resolve a usable context window through the read-side default chain.

    The single source of truth for "what window do we actually use" so no
    read-side caller (compaction, token budget, ``/status``, the agent payload)
    re-implements the chain. A missing fact stays missing in the data
    (``Model.context_window is None``); this fills the gap at use time only:

    1. The model's own window when it is a positive int (the discovered fact).
    2. Else the provider config's ``context_window`` default when positive
       (a per-provider read-side default for thin/window-less endpoints).
    3. Else :data:`GLOBAL_CONTEXT_WINDOW_FLOOR` — the conservative last resort
       that keeps custom and window-less models alive.

    Non-positive values at any layer (a stray ``0`` from an old catalog, a
    misconfigured provider default) are treated as "unknown" and skipped, so a
    fake ``0`` can never reach a caller as a real budget. The return is always a
    positive int, so callers never divide by zero or render a NaN.

    Args:
        model_context_window: The model's ``context_window`` (``None`` / a
            non-positive stray means "unknown").
        provider_config: The provider config of the model's provider, or
            ``None`` when it cannot be resolved (custom/unknown provider).

    Returns:
        A positive context window to use downstream.
    """

    if model_context_window is not None and model_context_window > 0:
        return model_context_window
    if provider_config is not None:
        provider_default = provider_config.context_window
        if provider_default is not None and provider_default > 0:
            return provider_default
    return GLOBAL_CONTEXT_WINDOW_FLOOR


def context_capacity(context_window: int, input_limit: int | None) -> int:
    """The input tokens one request may hold: the context window or a smaller input limit.

    ``input_limit`` is the Provider-reported maximum input of one request
    (``ProviderAdapter.input_token_limit``); ``None`` means none is reported.
    """

    if input_limit is None or input_limit <= 0:
        return context_window
    return min(context_window, input_limit)


def model_is_local(model_metadata: Mapping[str, Any] | None) -> bool:
    """Return whether a model is flagged as running on local hardware.

    Locality is a model fact stamped at refresh into the provider-scoped
    metadata blob (``metadata.<provider>.local: true`` — Ollama today, any
    future local provider the same way). The check is provider-agnostic: any
    provider blob carrying ``local: true`` flags the model.
    """

    if not model_metadata:
        return False
    for provider_blob in model_metadata.values():
        if isinstance(provider_blob, Mapping) and provider_blob.get("local") is True:
            return True
    return False


def resolve_effective_context_window(
    model_context_window: int | None,
    provider_config: ProviderConfig | None,
    *,
    model_metadata: Mapping[str, Any] | None = None,
    model_key: str = "",
    local_context_windows: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
) -> int:
    """Resolve the context window vBot actually budgets against.

    For models NOT flagged local this is exactly :func:`resolve_context_window`
    (trust the reported window — applies to remote providers, proxied ``:cloud``
    models, and the direct cloud connection alike).

    For flagged-local models (see :func:`model_is_local`) the *theoretical* max
    the endpoint reports is not trusted as a budget. The effective window is:

    1. The user-configured value from settings ``local_models.context_windows``
       (keyed ``"<provider>/<model_id>"``), when positive.
    2. Else ``min(LOCAL_CONTEXT_DEFAULT_CAP, resolved chain value)`` — the
       conservative default that fits commodity hardware.

    The same value is enforced on the wire (Ollama ``options.num_ctx``), used
    for compaction budgeting, ``/status``, and the picker suitability filter,
    so assumption and reality never drift apart.

    Args:
        model_context_window: The model's raw ``context_window`` fact.
        provider_config: The model's provider config (for the default chain).
        model_metadata: The model's ``metadata`` blob (locality flag source).
        model_key: The settings key ``"<provider>/<model_id>"``.
        local_context_windows: Live local Context windows, or a reader called for local Models only.
    """

    if not model_is_local(model_metadata):
        return resolve_context_window(model_context_window, provider_config)

    windows = local_context_windows() if callable(local_context_windows) else local_context_windows
    configured = positive_token_count((windows or {}).get(model_key))
    if configured is not None:
        return configured
    return min(
        LOCAL_CONTEXT_DEFAULT_CAP,
        resolve_context_window(model_context_window, provider_config),
    )
