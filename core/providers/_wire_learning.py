"""Learn wire facts from a Provider's request rejections and streamed replies.

A Model that vBot has not verified can reject an optional request parameter
(``temperature`` on a reasoning Model), a combination of them (``temperature``
together with ``top_p``), a reasoning effort value (``minimal``
where only ``low`` exists) or the explicit off switch of its reasoning dialect
(``thinking: {type: disabled}`` on an always-thinking Model) or a mid-conversation
effort update (``core.providers.effort_updates``). A rejection can also state
the Model's output maximum or Context window. Instead of failing
every later request the same way, the codec records the rejection as a learned
wire fact, rebuilds the request from the updated wire profile and retries.
Learned facts feed the profile below every explicit Model entry, so later
requests start from the corrected shape and a configured Model entry is never
silently overridden; a stated output maximum bounds every layer, and a stated
Context window replaces the catalog window the Adapter budgets against.

A Context rejection of a request whose input fits the window is the output
allowance's fault, whatever vBot's own count said: a gateway can check
``input + output`` with a rough count of its own (``providers/request-policy.md``
-> Request limits and context). That request goes out again with the room the
rejection states. The count belongs to this payload, so nothing about it is
learned for later requests.

An explicit image-count rejection instead records the limit and raises
``ProviderImageLimitError``: Chat alone knows which delivered images can retire.
It can arrive after heartbeats or Usage, but never teaches after Model output.
Native Ollama borrows this image learner without enabling parameter learning.

A request (:func:`execute_learning_from_rejections`) is established when its
reply arrives. A stream (:func:`stream_learning_from_rejections`) is established
at the first delta other than a heartbeat or Usage. Until then, an in-band
rejection (the Codex WebSocket) is learned like an HTTP rejection. A stream also records
that the Model returned reasoning, and that it ignores reasoning off when it
reasons although the request turned reasoning off.

Both take the request's :class:`RequestPlan` and render it off the Event Loop:
the first build and every rebuild after a lesson run in one request-body worker
hop each, together with encoding, the size check and the comparison that
decides whether a rebuild changed anything.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import aclosing
from dataclasses import replace
from functools import partial
from operator import ne
from typing import Any

from core.providers._local_load import learned_window, load_oom
from core.providers._wire_attempt_usage import (
    _USAGE_TOTAL_FIELDS,
    FailureUsageDelta,
    RepairedResponse,
    _failed_attempt_usage,
    _include_failed_attempt_usage,
    buffered_usage,
    reports_generation,
)
from core.providers._wire_compatibility import (
    THINKING_PREFIX_MISMATCH,
    apply_shape,
    cached_shapes,
    rejected_shape,
    repaired_shape,
)
from core.providers._wire_rejections import (
    RequestCorrections,
    _request_image_count,
    _requests_off,
    learn_image_limit,
)
from core.providers.adapter import current_image_upload, recoverable_body_limit
from core.providers.errors import (
    NetworkError,
    ProviderAuthError,
    ProviderContextOverflowError,
    ProviderError,
    ProviderPartialResponseError,
    ProviderRequestTooLargeError,
)
from core.providers.http import (
    PreparedRequest,
    RequestPlan,
    estimate_local_request_floor,
    prepare_request,
    revise_request,
)
from core.providers.reasoning import split_inline_reasoning
from core.providers.wire_profiles import WireBinding
from core.utils.logging import get_logger
from core.utils.retry import request_attempt_restarted

__all__ = [
    "execute_learning_from_rejections",
    "learn_image_limit",
    "stream_learning_from_rejections",
]

_LOGGER = get_logger("providers.wire_learning")


_MAX_LESSONS = 2
"""At most two lessons (rejected parameter, parameter combination, effort, off
switch, effort update or stated limit) per request."""

_REASONING_META_PROOF_KEYS: tuple[str, ...] = (
    "reasoning_details",
    "encrypted_content",
    "reasoning_items",
    "content_blocks",
)
"""Reasoning-meta entries only a Model that reasoned returns: Chat Completions
``reasoning_details``/``encrypted_content``, Responses reasoning items and
Messages thinking blocks. Response ids, the raw Responses output and Gemini
parts are returned with or without reasoning."""

_INLINE_REASONING_WATCH_CHARACTERS = 64 * 1024
"""How much answer content an off request is watched for inline reasoning;
Models put it at the start, so a longer answer is no longer checked."""


async def execute_learning_from_rejections(
    execute_attempt: Callable[[PreparedRequest], Awaitable[dict[str, Any]]],
    plan: RequestPlan,
    *,
    wire: WireBinding,
    model_id: str,
    provider_label: str,
) -> dict[str, Any]:
    """Run one request, learning from a rejected parameter, effort or off switch.

    The request is rendered from ``plan`` off the Event Loop, and
    ``execute_attempt`` performs one full (``retry_async``-wrapped) request with
    it. On a fatal, non-auth ``ProviderError`` whose detail attributes the
    rejection to what the sent payload carries, the fact is recorded, the plan
    is rebuilt and the request runs again:

    - an optional parameter the payload carries, named next to a rejection
      marker, is dropped;
    - two or more sampling parameters the payload carries, named next to a
      marker that they cannot be combined, become a group of which only the
      first (``temperature``, ``top_p``, ``top_k`` order) is sent;
    - the effort value the payload carries, named next to its field, leaves the
      ladder (an explicit ``none`` outside the ladder becomes an omitted off);
    - the dialect's explicit off switch (``thinking: {type: disabled}``), named
      with its value next to a rejection marker, is recorded as a rejected
      ``none`` effort, which turns the off render into omission;
    - an effort update the payload carries, named by its carrier, turns effort
      updates off for the Model, so the request sends the effort now in effect;
    - an output maximum the detail states in a known wording, below the output
      allowance the payload carries, becomes the Model's output cap;
    - a Context window the detail states in a known wording becomes the window
      the Adapter clamps the output allowance against, and the input it states
      the ratio the Adapter leaves free above its own budget;
    - a stated Context window whose rejection does not count the input beyond
      it lowers the output allowance the payload carries: to what the rebuild
      resolves when learning changed it, else to half.

    Parameters rejected or combined during this request stay removed even when
    an explicit Model entry keeps sending them. A stated limit is learned from a
    retryable error too (a router such as OpenRouter reports it as one), because
    its number holds whatever the classification. Every other error (auth,
    retryable, a rejection of something the payload does not carry, a detail
    without a rejection marker), and a rebuild that changes nothing, propagates
    unchanged.
    """

    async with aclosing(
        _wire_attempts(plan, wire=wire, model_id=model_id, provider_label=provider_label)
    ) as attempts:
        request = await anext(attempts)
        failed: list[dict[str, Any]] = []
        while True:
            try:
                result = await execute_attempt(request)
            except NetworkError as network:
                # The transport can fail after a billed rejection was repaired.
                network.failure_usage = buffered_usage(failed, network.failure_usage)
                raise
            except ProviderError as error:
                try:
                    if isinstance(error, ProviderPartialResponseError):
                        raise
                    request = await attempts.athrow(error)
                except ProviderError as terminal:
                    # The learner can translate the rejection, e.g. into an image limit.
                    terminal.failure_usage = buffered_usage(failed, error.failure_usage)
                    raise
                if error.failure_usage:
                    failed.append(error.failure_usage)
            else:
                await anext(attempts, None)
                request.confirm_encoding_rejection()
                if failed:
                    repaired = RepairedResponse(result)
                    repaired.failed_usage = failed
                    return repaired
                return result


async def _wire_attempts(
    plan: RequestPlan, *, wire: WireBinding, model_id: str, provider_label: str
) -> AsyncGenerator[PreparedRequest]:
    """Yield wire attempts. Throw a rejection back, advance to accept, close to abandon."""
    upload = current_image_upload()
    compact_reads = upload is not None
    profile = wire.profile(model_id)
    changes = cached_shapes(wire, model_id, profile.protocol)
    pending: dict[str, int] = {}
    reduced_window: int | None = None
    configured: int | None = None
    floor: int | None = None
    repacked_png = False
    substituted_webp = False
    corrections = RequestCorrections(wire, model_id)

    def build() -> dict[str, Any]:
        nonlocal configured, floor, repacked_png, substituted_webp
        original = plan.build()
        payload, substituted_webp = apply_shape(
            original,
            profile.protocol,
            changes,
            profile.media,
            repack_png=plan.repack_png,
            compact_reads=compact_reads,
        )
        repacked_png = plan.repack_png and payload is not original
        corrections.apply(payload, profile.protocol)
        options = payload.get("options")
        if (
            plan.local_load_floor
            and isinstance(options, dict)
            and type(options.get("num_ctx")) is int
        ):
            configured = options["num_ctx"]
            window = reduced_window or learned_window(wire, model_id, configured)
            if window and configured and window < configured:
                if floor is None:
                    floor = plan.local_load_floor(payload)
                if floor is not None and window >= floor:
                    options["num_ctx"] = window
        return payload

    soft_limit = (
        None if plan.lazy_body or plan.compression is not None else recoverable_body_limit(model_id)
    )
    body_limit = (
        min(soft_limit, plan.body_limit)
        if soft_limit and plan.body_limit
        else soft_limit or plan.body_limit
    )
    # Keep build's original plan separate. Capturing its own replacement would
    # keep the upload callback and request payload alive until cyclic GC.
    attempt_plan = replace(plan, build=build, body_limit=body_limit, image_upload=upload)

    request = await prepare_request(attempt_plan)
    for attempt in range(_MAX_LESSONS + 1):
        if attempt:
            request_attempt_restarted()
        try:
            yield request
        except ProviderError as error:
            if (
                isinstance(error, ProviderRequestTooLargeError)
                and error.status_code == 413
                and not plan.lazy_body
                and plan.compression is None
                and _request_image_count(request.payload, profile.protocol)
            ):
                error.size_bytes = len(request.body)
            if attempt == _MAX_LESSONS:
                raise
            if isinstance(error, ProviderAuthError):
                rejected_shape(
                    error, request.payload, profile, plain_available=plan.plain_available
                )
                raise
            if plan.local_load_floor and configured and load_oom(error, load_endpoint=False):
                if floor is None:
                    floor = await estimate_local_request_floor(
                        partial(plan.local_load_floor, request.payload)
                    )
                if floor is None:
                    raise
                current = request.payload["options"]["num_ctx"]
                candidate = max(current // 2, floor)
                if candidate >= current:
                    raise
                reduced_window = candidate
                request = await prepare_request(attempt_plan)
                continue
            shape = rejected_shape(
                error,
                request.payload,
                profile,
                plain_available=plan.plain_available,
                repacked_png=repacked_png,
                substituted_webp=substituted_webp,
            )
            if shape is not None:
                name, value = shape
                if name in pending or changes.get(name) == value:
                    raise
                changes[name] = value
                # Only this request's history caused the binding rejection.
                if name != THINKING_PREFIX_MISMATCH:
                    pending[name] = value
                revised = await revise_request(
                    attempt_plan, partial(repaired_shape, name, profile.protocol, request.payload)
                )
                if revised is None:
                    raise
                request = revised
                continue
            profile = wire.profile(model_id)
            image_error = learn_image_limit(
                error,
                _request_image_count(request.payload, profile.protocol),
                wire=wire,
                model_id=model_id,
            )
            if image_error is not None:
                raise image_error from error
            lesson = corrections.observe(error, request.payload, profile)
            if lesson is None:
                raise
            try:
                revised = await revise_request(attempt_plan, partial(ne, request.payload))
            except ProviderError as rebuild_error:
                # A learned smaller window may refuse this unchanged input
                # locally. Preserve the remote rejection that proved it too
                # large, so Compaction can reduce the input itself.
                if lesson.kind == "context_window" and isinstance(
                    error, ProviderContextOverflowError
                ):
                    raise error from rebuild_error
                raise
            if revised is None:
                raise
            _LOGGER.warning(
                "%s rejected %s for %s; retrying with the learned wire shape",
                provider_label,
                lesson.description,
                model_id,
            )
            request = revised
        else:
            if reduced_window and configured:
                wire.remember_route(model_id, "load_window", reduced_window, setting=configured)
            for name, value in pending.items():
                wire.remember_route(model_id, name, value)
            return


async def stream_learning_from_rejections(
    open_stream: Callable[[PreparedRequest], AsyncGenerator[dict[str, Any]]],
    plan: RequestPlan,
    *,
    wire: WireBinding,
    model_id: str,
    provider_label: str,
) -> AsyncGenerator[dict[str, Any]]:
    """Forward transport liveness while negotiating a request until Model output.

    Heartbeats and input Usage leave negotiation open. An attributable
    rejection before Model output can rebuild the request. A successful rebuild
    commits its route facts on semantic output or a valid finish. Any later
    failure propagates without replay. Failed attempts retain separate billing.
    """

    failure_usage: list[dict[str, Any]] = []
    async with aclosing(
        _wire_attempts(plan, wire=wire, model_id=model_id, provider_label=provider_label)
    ) as retries:
        request = await anext(retries)
        repaired = False
        while True:
            last_usage: dict[str, Any] = {}
            generated = False
            answer_text = False
            accepted = False
            successful_finish = False
            returned_reasoning = False
            combined = _failed_attempt_usage(failure_usage)
            profile = wire.profile(model_id)
            off_watch = _OffWatch() if _requests_off(request.payload, profile) else None
            if failure_usage:
                # Reset the new attempt's measurement before reading any of
                # its frames, including Usage that arrives before Model output.
                yield {**(combined or {"type": "usage"}), "last_request_usage": {}}
            try:
                async with aclosing(open_stream(request)) as stream:
                    async for delta in stream:
                        kind = delta.get("type")
                        if kind == "finish":
                            successful_finish = delta.get("reason") in (
                                "stop",
                                "tool_calls",
                                "output_truncated",
                                "length",
                            )
                        if kind == "content_delta" and not answer_text:
                            answer_text = bool((delta.get("text") or "").strip())
                        if kind == "usage":
                            generated |= reports_generation(delta)
                        if kind == "usage" and not accepted:
                            last_usage.update(
                                {
                                    key: delta[key]
                                    for key in (
                                        *_USAGE_TOTAL_FIELDS,
                                        "cost",
                                        "reported_output_tokens_per_second",
                                        "reported_output_duration_ms",
                                    )
                                    if key in delta
                                }
                            )
                            if isinstance(delta, FailureUsageDelta) and not generated:
                                continue
                        # Reasoning that only begins leaves the request open to a rejection.
                        if not accepted and kind not in {"heartbeat", "usage", "model_progress"}:
                            # A Tool fragment is already irreversible, even before it is complete.
                            accepted = True
                            if (
                                (kind in {"content_delta", "reasoning_delta"} and delta.get("text"))
                                or kind
                                in {
                                    "tool_call",
                                    "tool_call_start",
                                    "tool_call_delta",
                                    "reasoning_meta",
                                }
                                or successful_finish
                            ):
                                await anext(retries, None)
                            else:
                                await retries.aclose()
                            request.release()
                        if not returned_reasoning and _delta_returns_reasoning(delta):
                            returned_reasoning = True
                            wire.observe_reasoning_returned(model_id)
                        if off_watch is not None and off_watch.reasons(delta, returned_reasoning):
                            off_watch = None
                            wire.observe_off_ignored(model_id)
                        yield _include_failed_attempt_usage(delta, failure_usage, repaired=repaired)
                if successful_finish:
                    request.confirm_encoding_rejection()
                return
            except (ProviderError, NetworkError) as error:
                # Reasoning and unfinished Tool Calls alone don't prevent Chat
                # from replaying the stream. A measured generation does.
                if generated and not answer_text and not successful_finish:
                    failure = ProviderPartialResponseError(str(error))
                    if isinstance(error, ProviderError):
                        failure.status_code = error.status_code
                        failure.retry_after = error.retry_after
                    raise failure from error
                if accepted or isinstance(error, NetworkError):
                    raise
                if last_usage:
                    failure_usage.append(last_usage)
                try:
                    request = await retries.athrow(error)
                except ProviderError:
                    if usage := _failed_attempt_usage(failure_usage):
                        if repaired:
                            usage["last_request_usage"] = last_usage
                        yield usage
                    raise
                repaired = True


class _OffWatch:
    """Watch a stream whose request turned reasoning off for reasoning anyway."""

    def __init__(self) -> None:
        self._content = ""

    def reasons(self, delta: Mapping[str, Any], returned_reasoning: bool) -> bool:
        if returned_reasoning:
            return True
        text = delta.get("text") if delta.get("type") == "content_delta" else None
        if not isinstance(text, str) or len(self._content) >= _INLINE_REASONING_WATCH_CHARACTERS:
            return False
        self._content += text
        # Every reasoning tag ends with ``>``; only such a delta can complete one.
        return ">" in text and split_inline_reasoning(self._content, None)[1] is not None


def _delta_returns_reasoning(delta: Mapping[str, Any]) -> bool:
    kind = delta.get("type")
    if kind == "reasoning_delta":
        text = delta.get("text")
        return isinstance(text, str) and bool(text)
    if kind == "reasoning_meta":
        meta = delta.get("reasoning_meta")
        return isinstance(meta, Mapping) and any(
            meta.get(key) for key in _REASONING_META_PROOF_KEYS
        )
    return False
