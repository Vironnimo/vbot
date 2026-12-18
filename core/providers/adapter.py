"""ProviderAdapter abstract base class.

Defines the interface that all provider adapters must implement.
Adapters translate between vBot's request format and the provider's
wire protocol."""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, tzinfo
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, cast, runtime_checkable
from typing import Protocol as TypingProtocol
from urllib.parse import urlparse

from core.models.models import Model
from core.providers._tool_calls import (
    ANTHROPIC_MESSAGES_TOOL_CALL_ID_PROFILE,
    INVALID_TOOL_CALL_NAME,
    MALFORMED_TOOL_ARGUMENT_PREVIEW_CHARS,
    MISTRAL_TOOL_CALL_ID_PROFILE,
    RESPONSES_TOOL_CALL_ID_PROFILE,
    TOOL_CALL_ARGUMENT_SEQUENCE_INDEX_FIELD,
    TOOL_CALL_ARGUMENT_SEQUENCE_LENGTH_FIELD,
    TOOL_CALL_REJECTION_FIELD,
    TOOL_RESULT_CONTENT_BLOCKS_FIELD,
    JsonObject,
    ToolCallIdProfile,
    build_tool_call_rejection,
    normalize_tool_call_candidate,
    normalize_tool_call_candidates,
    normalize_tool_call_ids,
    project_tool_result_content_fallbacks,
    tool_result_content_blocks,
)
from core.providers._tool_result_text import (
    cache_tool_result_text,
    canonical_tool_result_is_error,
    neutralize_system_reminder_tags,
    tool_result_function_response,
    tool_result_text,
)
from core.providers.http import (
    ImageUploadCheck,
    ProviderHTTPTransports,
    RequestBodyCompression,
    RequestBodyEncoding,
    classify_http_status,
)
from core.providers.providers import RequestInput, curated_output_limit
from core.providers.reasoning import (
    ReasoningIntent,
    ReasoningReplayFidelity,
    ReasoningReplayPolicy,
)
from core.providers.reasoning_dialects import describe_profile_reasoning
from core.providers.wire_profile import Protocol, WireProfile
from core.providers.wire_profiles import WireBinding, standalone_wire_binding
from core.utils.errors import ProviderError
from core.utils.logging import get_logger

if TYPE_CHECKING:
    import httpx

    from core.attachments.images import ImageResolution
    from core.debug import DebugContext, ProviderDebugRecorder
    from core.providers.http import ProviderHTTPTransportScope
    from core.providers.providers import ConnectionConfig, ProviderConfig
    from core.sessions import SessionAddress

__all__ = [
    "ANTHROPIC_MESSAGES_TOOL_CALL_ID_PROFILE",
    "IMAGE_WIRE_MEDIA_TYPES",
    "INVALID_TOOL_CALL_NAME",
    "JsonObject",
    "MALFORMED_TOOL_ARGUMENT_PREVIEW_CHARS",
    "MISTRAL_TOOL_CALL_ID_PROFILE",
    "ModelLookup",
    "ProviderAdapter",
    "RESPONSES_TOOL_CALL_ID_PROFILE",
    "RequestContextText",
    "TERMINAL_OUTCOMES",
    "TERMINAL_OUTCOME_CONTENT_FILTERED",
    "TERMINAL_OUTCOME_ERROR",
    "TERMINAL_OUTCOME_OUTPUT_TRUNCATED",
    "TERMINAL_OUTCOME_STOP",
    "TERMINAL_OUTCOME_TOOL_CALLS",
    "TERMINAL_OUTCOME_UNKNOWN",
    "TOOL_CALL_ARGUMENT_SEQUENCE_INDEX_FIELD",
    "TOOL_CALL_ARGUMENT_SEQUENCE_LENGTH_FIELD",
    "TOOL_CALL_REJECTION_FIELD",
    "TOOL_RESULT_CONTENT_BLOCKS_FIELD",
    "TerminalOutcome",
    "ToolCallIdProfile",
    "build_tool_call_rejection",
    "cache_tool_result_text",
    "canonical_tool_result_is_error",
    "close_inactive_adapter",
    "estimate_wire_request_input_tokens",
    "is_request_context_message",
    "message_has_image_input",
    "message_image_sizes",
    "neutralize_system_reminder_tags",
    "normalize_tool_call_candidate",
    "normalize_tool_call_candidates",
    "normalize_tool_call_ids",
    "project_tool_result_content_fallbacks",
    "request_input_budget",
    "session_request_context",
    "resolve_request_input_budget",
    "terminal_outcome_from_response",
    "tool_result_content_blocks",
    "tool_result_function_response",
    "tool_result_text",
]

ModelLookup = Callable[[str], "Model | None"]

TerminalOutcome = Literal[
    "stop",
    "tool_calls",
    "output_truncated",
    "content_filtered",
    "error",
    "unknown",
]

TERMINAL_OUTCOME_STOP: Final[TerminalOutcome] = "stop"

TERMINAL_OUTCOME_TOOL_CALLS: Final[TerminalOutcome] = "tool_calls"

TERMINAL_OUTCOME_OUTPUT_TRUNCATED: Final[TerminalOutcome] = "output_truncated"

TERMINAL_OUTCOME_CONTENT_FILTERED: Final[TerminalOutcome] = "content_filtered"

TERMINAL_OUTCOME_ERROR: Final[TerminalOutcome] = "error"

TERMINAL_OUTCOME_UNKNOWN: Final[TerminalOutcome] = "unknown"

TERMINAL_OUTCOMES: Final[frozenset[TerminalOutcome]] = frozenset(
    {
        TERMINAL_OUTCOME_STOP,
        TERMINAL_OUTCOME_TOOL_CALLS,
        TERMINAL_OUTCOME_OUTPUT_TRUNCATED,
        TERMINAL_OUTCOME_CONTENT_FILTERED,
        TERMINAL_OUTCOME_ERROR,
        TERMINAL_OUTCOME_UNKNOWN,
    }
)

IMAGE_WIRE_MEDIA_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})


_ADAPTER_CLOSE_SECONDS = 10.0
_LATE_CLOSES: set[asyncio.Task[None]] = set()


async def close_inactive_adapter(adapter: Any) -> None:
    """Release a finished task's Adapter without holding admission for a stalled close."""
    close = getattr(adapter, "aclose", None)
    if not callable(close):
        return

    async def release() -> None:
        try:
            result = close()
            if inspect.isawaitable(result):
                await result
        except SystemExit as error:
            raise RuntimeError("Provider adapter exited during cleanup") from error

    task = asyncio.create_task(release(), name="provider-adapter-close")
    try:
        done, _ = await asyncio.wait((task,), timeout=_ADAPTER_CLOSE_SECONDS)
    except asyncio.CancelledError:
        _cancel_late_close(task)
        raise
    if not done:
        _cancel_late_close(task)
        raise TimeoutError("Provider adapter cleanup timed out")
    if task.cancelled():
        raise RuntimeError("Provider adapter cancelled its own cleanup")
    task.result()


def _cancel_late_close(task: asyncio.Task[None]) -> None:
    # A transport may suppress cancellation during release. Keep that task
    # owned and observe its eventual failure after the caller has moved on.
    def finished(completed: asyncio.Task[None]) -> None:
        _LATE_CLOSES.discard(completed)
        if not completed.cancelled() and (error := completed.exception()) is not None:
            get_logger("providers").warning(
                "Late adapter cleanup failed (error_type=%s)", type(error).__name__
            )

    _LATE_CLOSES.add(task)
    task.add_done_callback(finished)
    task.cancel()


class RequestContextText(str):
    """Content of a user-role request message that Chat renders as context, not a user turn.

    Chat marks the System Reminders and quoted Channel observations it renders
    from Session notes with this type, so an Adapter can tell them from the
    user's own messages (GitHub Copilot's ``x-initiator``). Every string
    operation returns a plain ``str``, so content rewritten after rendering
    loses the mark and counts as a user turn again.
    """

    __slots__ = ()


def is_request_context_message(message: Mapping[str, Any]) -> bool:
    """Return whether ``message`` is Chat-rendered context rather than a user turn."""

    return message.get("role") == "user" and isinstance(message.get("content"), RequestContextText)


@dataclass
class _BodyRecovery:
    model: str
    limit: int | None
    task: asyncio.Task[Any] | None
    upload: ImageUploadCheck | None


_BODY_RECOVERY: ContextVar[_BodyRecovery | None] = ContextVar(
    "provider_body_recovery", default=None
)


@contextmanager
def request_body_recovery(
    model_id: str, limit: int | None, *, upload: ImageUploadCheck | None = None
) -> Iterator[None]:
    scoped = _BodyRecovery(model_id, limit, asyncio.current_task() if upload else None, upload)
    with _BODY_RECOVERY.set(scoped):
        try:
            yield
        finally:
            # Socket timers and background Tools can outlive the dispatch.
            # Their inherited context must not keep the Run or its images alive.
            scoped.upload = None
            scoped.task = None


def recoverable_body_limit(model_id: str) -> int | None:
    scoped = _BODY_RECOVERY.get()
    return scoped.limit if scoped and scoped.model == model_id else None


def current_image_upload() -> ImageUploadCheck | None:
    scoped = _BODY_RECOVERY.get()
    if scoped and scoped.upload and scoped.task is asyncio.current_task():
        return scoped.upload
    return None


_REQUEST_INPUT_BUDGET: ContextVar[tuple[str, RequestInput] | None] = ContextVar(
    "provider_request_input_budget", default=None
)


@contextmanager
def request_input_budget(model_id: str, request_input: RequestInput) -> Iterator[None]:
    """Scope Chat's complete Context projection to one send, including inner wire routing.

    The projection keeps its measured and estimated parts apart, so the
    Adapter's output clamp applies the estimation margin to the estimated part
    only. This local budget never enters request kwargs or a Provider payload.
    """
    with _REQUEST_INPUT_BUDGET.set((model_id, request_input)):
        yield


def resolve_request_input_budget(
    model_id: str, local_estimate: int | Callable[[], int]
) -> RequestInput:
    """Use the scoped projection, else a local estimate evaluated only when needed."""
    budget = _REQUEST_INPUT_BUDGET.get()
    if budget is not None and budget[0] == model_id:
        return budget[1]
    return RequestInput.estimate(local_estimate() if callable(local_estimate) else local_estimate)


def message_has_image_input(message: Mapping[str, Any]) -> bool:
    """Whether the request includes an image block in User input or Tool results."""
    return next(message_image_sizes(message), None) is not None


def message_image_sizes(message: Mapping[str, Any]) -> Iterator[int]:
    """Base64 length of each Chat image, zero for blocks without inline data."""
    role = message.get("role")
    if role == "user":
        blocks = message.get("content")
    elif role == "tool":
        blocks = message.get(TOOL_RESULT_CONTENT_BLOCKS_FIELD)
    else:
        return
    if not isinstance(blocks, list):
        return
    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        kind = block.get("type")
        if kind in ("image", "image_url", "input_image") or (
            kind == "media" and str(block.get("media_type", "")).startswith("image/")
        ):
            data = block.get("base64")
            yield len(data) if isinstance(data, str) else 0


def estimate_wire_request_input_tokens(
    adapter: Any,
    messages: Sequence[Mapping[str, Any]],
    *,
    model_id: str,
    tools: Sequence[Mapping[str, Any]] | None = None,
) -> int:
    """Estimate one wire request, retaining the generic fallback for test doubles.

    Production Adapters inherit :meth:`ProviderAdapter.estimate_request_input_tokens`.
    The fallback keeps lightweight duck-typed Adapters used by integration
    seams on the established Chat Completions estimate until they implement the
    richer Adapter contract.
    """

    from core.utils.tokens import estimate_request_input_tokens, split_reported_reasoning

    # Replayed reasoning with a reported count costs that count on every wire.
    messages, reported = split_reported_reasoning(messages)
    estimator = getattr(adapter, "estimate_request_input_tokens", None)
    if callable(estimator):
        estimated = estimator(messages, model_id=model_id, tools=tools)
        if isinstance(estimated, int) and not isinstance(estimated, bool) and estimated >= 0:
            return estimated + reported

    estimated, _ = estimate_request_input_tokens(messages, tools, model_id=model_id)
    return estimated + reported


def is_local_provider_base_url(base_url: str | None) -> bool:
    """Whether a provider base URL points at a loopback or private-network host.

    Local inference servers (Ollama, llama.cpp, vLLM) answer from such hosts.
    Matches ``localhost`` and ``*.localhost`` / ``*.local`` names plus loopback,
    RFC1918 private, and link-local IP literals.
    """
    if not base_url:
        return False
    host = urlparse(base_url).hostname
    if not host:
        return False
    host = host.lower()
    if host == "localhost" or host.endswith((".localhost", ".local")):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private or address.is_link_local


def session_request_context(
    adapter: ProviderAdapter,
    address: SessionAddress,
    *,
    working_project_id: str | None,
    lineage_id: str,
    generation_id: str | None,
    kind: Literal["chat", "compaction"],
) -> JsonObject:
    """Build Chat or Compaction request options on the selected Adapter's cache route."""
    return adapter.request_context_kwargs(
        agent_id=address.agent_id,
        session_id=address.session_id,
        project_id=address.project_id,
        prompt_cache_affinity_id=adapter.request_cache_affinity(
            lineage_id, address, working_project_id=working_project_id
        ),
        session_generation_id=generation_id,
        request_kind=kind,
    )


@runtime_checkable
class ChatTransportPreparer(TypingProtocol):
    """An Adapter that can start the admitted Run's transport before its request is built."""

    def start_chat_transport(
        self, model_id: str, *, address: SessionAddress, affinity_id: str, fast_mode: bool
    ) -> None: ...


class ProviderAdapter(ABC):
    """Abstract base class for provider adapters.

    Every adapter must implement ``send()`` for non-streaming requests
    and ``stream()`` for streaming (SSE) requests.  The exact request
    and response types are intentionally kept as plain dicts so that
    the adapter layer can stabilise independently of the chat-layer
    data types introduced in Phase 2.

    ``stream()`` yields normalized, provider-agnostic delta dicts rather
    than raw provider SSE chunks.  Supported delta shapes are:

    - ``{"type": "content_delta", "text": " token"}``
    - ``{"type": "reasoning_delta", "text": " thinking"}``
    - ``{"type": "tool_call_delta", "id": "...", "name_delta": "...", "arguments_delta": "..."}``
      or ``{"type": "tool_call_delta", "slot": 0, "id": "...", ...}``, where
      ``id`` may be omitted until a later fragment for index-based wires.
      A Provider can reject the entire attempt with ``rejection`` from
      ``build_tool_call_rejection()``. Emit it before advancing to another
      call, text, reasoning, per-call completion or finish, since Chat may dispatch the call then.
    - ``{"type": "model_progress"}`` for incremental generation that carries
      no usable output yet, such as hidden thinking or buffered Tool input.
      This resets both stall windows without declaring a Call or updating Usage.
    - ``{"type": "tool_call_done", "id": "..."}`` or the same ``slot`` as the
      fragments. Emit after the final fragments when the wire confirms that
      this call completed successfully, independently of the response outcome.
    - ``{"type": "heartbeat"}`` (transport liveness only; not Model progress)
    - ``{"type": "reasoning_meta", "reasoning_meta": {...}}``
    - ``{"type": "usage", "input_tokens": 1, "output_tokens": 1}``
      (optional ``cache_read_tokens`` / ``cache_write_tokens`` ints when the
      provider reports prompt-cache usage, plus optional ``reasoning_tokens``
      as a subset of output; ``input_tokens`` is always the total prompt
      including cached tokens; either primary token counter may be omitted when
      the upstream Provider reports only the other one. A known
      ``reported_cost_usd``, a Provider billing breakdown in ``cost``, or a
      Provider-measured ``reported_output_tokens_per_second`` can also arrive
      without token counts. Chat
      estimates the missing counters. Optional ``reported_output_tokens_per_second`` when
      the Provider measured its own decode speed, as local servers do, plus
      ``reported_output_duration_ms`` for its actual measurement window)
    - ``{"type": "finish", "reason": "stop" | "tool_calls" |
      "output_truncated" | "content_filtered" | "error" | "unknown"}``

    Set ``defer_tool_calls: True`` on content, reasoning and Tool fragments
    supplied by a terminal snapshot. Chat holds pending Calls until the
    finish outcome, even when that snapshot expands into multiple deltas.

    ``reasoning_meta`` is internal to the adapter/chat boundary and must
    remain opaque to callers outside the chat core.

    **Debug hooks:**

    When debug mode is enabled, the runtime passes a
    ``ProviderDebugRecorder`` into the adapter constructor; the adapter
    builds its HTTP client through ``http.build_async_client``,
    which wires HTTP capture into a single transport. A stateful non-HTTP
    transport may feed one canonical exchange directly to the same recorder;
    OpenAI and OpenCode Go use this for Responses WebSocket streaming.
    The chat loop calls
    ``set_debug_context()`` before each ``send()`` / ``stream()`` call;
    the base implementation forwards the context to the recorder, which
    the capture transport reads per request.
    """

    # Class-level default so the optional debug hook resolves even on
    # subclasses (and test doubles) that do not call ``super().__init__()``.
    _debug_recorder: ProviderDebugRecorder | None = None

    WIRE_PROTOCOLS: ClassVar[tuple[Protocol, ...]] = ("chat_completions",)
    """Wire protocols this Adapter implements; the first is its default."""

    _wire_binding: WireBinding | None = None
    _http_compression_scope: ProviderHTTPTransportScope | None = None

    _networked_endpoint: bool = False

    local_endpoint: bool = False
    """Whether this Adapter's Connection reaches a local inference server.

    Set by the Provider runtime from the Connection's effective base URL
    (:func:`is_local_provider_base_url`); streaming callers turn their stall
    guards off for such endpoints, whose prefill can be silent for minutes.
    """

    display_timezone: tzinfo = UTC
    """The zone in which this Adapter's errors name wall-clock times.

    Set by the Provider runtime from the Settings timezone; an error naming a
    Provider-reported reset (such as a reached usage limit) states it there.
    """

    def __init__(
        self,
        model_lookup: ModelLookup | None = None,
        debug_recorder: ProviderDebugRecorder | None = None,
    ) -> None:
        """Store the Model lookup and debug recorder."""
        self._model_lookup = model_lookup
        self._debug_recorder = debug_recorder

    _availability_check: Callable[[], None] | None = None

    def bind_availability(self, check: Callable[[], None]) -> None:
        """Bind this Adapter to its live Provider registration."""
        self._availability_check = check

    def ensure_available(self) -> None:
        """Refuse a new request after the owning registration was retired."""
        if self._availability_check is not None:
            self._availability_check()

    # ------------------------------------------------------------------
    # Debug hooks
    # ------------------------------------------------------------------

    def set_debug_context(self, ctx: DebugContext) -> None:
        """Forward the per-request debug context to the recorder.

        Called by the chat loop before each ``send()`` or ``stream()``
        call. The context is **never** part of ``**kwargs`` and must not
        leak into provider payloads. No-op when debug mode is off.

        Args:
            ctx: Immutable debug context with run / agent / session /
                provider / model identifiers and iteration number.
        """
        if self._debug_recorder is not None:
            self._debug_recorder.set_context(ctx)

    # ------------------------------------------------------------------
    # Wire profile
    # ------------------------------------------------------------------

    def bind_wire_profiles(self, binding: WireBinding) -> None:
        """Bind the Runtime's wire profiles and learned facts for this Adapter's Connection."""

        self._wire_binding = binding

    @property
    def wire(self) -> WireBinding:
        """Profiles and learned facts of this Adapter's Connection.

        The Runtime binds its shared view (bundled and Custom Provider data,
        learned facts). An Adapter constructed directly resolves against the
        bundled files and its own Model lookup on its first configured
        Connection (the first one with the Adapter's connection mode, when it
        was given one) and keeps learned facts in memory only.
        """

        binding = self._wire_binding
        if binding is None:
            binding = type(self)._standalone_wire_binding(
                getattr(self, "_config", None),
                getattr(self, "_model_lookup", None),
                connection_mode=getattr(self, "_connection_mode", None),
            )
            self._wire_binding = binding
        return binding

    def wire_profile(self, model_id: str) -> WireProfile:
        """Return the resolved wire profile for ``model_id`` on this Adapter's Connection."""

        return self.wire.profile(model_id)

    def _request_body_compression(
        self,
        model_id: str,
        *,
        default_encoding: RequestBodyEncoding | None = None,
        max_ratio: int | None = None,
        max_input_bytes: int | None = None,
        retry_uncompressed_header: str | None = None,
    ) -> RequestBodyCompression | None:
        profile = self.wire_profile(model_id)
        configured = profile.request.options.get("body_encoding")
        encoding = (
            cast(RequestBodyEncoding, configured)
            if configured in ("gzip", "zstd")
            else default_encoding
        )
        if encoding is None:
            return None
        scope = self._http_compression_scope
        if scope is None:
            scope = self._http_compression_scope = ProviderHTTPTransports().scope(
                profile.provider_id, profile.connection_id
            )
        if not scope.allows_request_encoding(encoding):
            return None
        return RequestBodyCompression(
            encoding,
            scope,
            max_ratio=max_ratio,
            max_input_bytes=max_input_bytes,
            retry_uncompressed_header=retry_uncompressed_header,
        )

    @classmethod
    def _standalone_wire_binding(
        cls,
        config: ProviderConfig | None,
        model_lookup: ModelLookup | None,
        *,
        connection_mode: str | None = None,
    ) -> WireBinding:
        connections = getattr(config, "connections", ()) or ()
        connection = next(
            (
                candidate
                for candidate in connections
                if connection_mode is not None
                and getattr(candidate, "mode", None) == connection_mode
            ),
            connections[0] if connections else None,
        )
        return standalone_wire_binding(
            provider_id=str(getattr(config, "id", "") or ""),
            connection_id=str(getattr(connection, "id", "")) if connection is not None else "",
            protocols=cls.WIRE_PROTOCOLS,
            model_lookup=model_lookup,
        )

    def _refuse_unadmitted_model(self, model_id: str) -> None:
        """Refuse a request the wire profile does not admit, before any network I/O.

        Raises:
            ProviderError: (not retryable) when the Model is restricted or
                retired on this Adapter's Connection; the profile's admission
                message explains why.
        """

        profile = self.wire_profile(model_id)
        admission = profile.admission
        if admission.state == "available":
            return
        refusal = f"Model '{profile.model_id}' is {admission.state} on this Connection"
        raise ProviderError(
            f"{refusal}: {admission.message}" if admission.message else refusal,
            retryable=False,
        )

    # ------------------------------------------------------------------
    # History shaping policy
    # ------------------------------------------------------------------

    def reasoning_replay_policy(self, model_id: str) -> ReasoningReplayPolicy:
        """Return how persisted assistant reasoning replays for ``model_id``.

        The chat layer queries this once per request build and shapes the
        request history accordingly; adapters must not re-implement
        history-wide reasoning strips on top of it. ``model_id`` is part of the
        contract because one Provider can narrow an individual Model without
        reducing every other Model on the same Adapter. The wire profile's
        ``replay.scope`` decides.
        """
        return self.wire_profile(model_id).replay.scope

    def reasoning_replay_fidelity(self, model_id: str) -> ReasoningReplayFidelity:
        """Return which class of reasoning state this wire carries back.

        The base serializers consult this once per Assistant message build and
        emit exactly one class: opaque meta when the declaration allows or
        prefers it and the turn captured meta, otherwise the readable text —
        never both. Adapters must not re-implement class filtering on top of
        the declaration. ``model_id`` is part of the contract for parity with
        ``reasoning_replay_policy`` because one adapter can route models to
        different wires. The wire profile's ``replay.fidelity`` decides.
        """
        return self.wire_profile(model_id).replay.fidelity

    def supports_readable_reasoning_replay(
        self, model_id: str, *, thinking_effort: str | None = None
    ) -> bool:
        """Can this route send plain Assistant ``reasoning`` without native metadata?

        Chat decides which turns qualify for replay. Only a codec that carries
        their text at the requested effort can opt in. This makes no claim
        about how the remote Model uses the field.
        """
        del model_id, thinking_effort
        return False

    def effort_updates(self, model_id: str) -> bool:
        """Return whether a thinking effort change can reach ``model_id`` as an effort update.

        True for a route that switches the effort mid-conversation, so a change
        keeps its prompt cache (``core.providers.effort_updates``): Chat then
        sends the history's effort updates with the effort it started from. An
        Adapter whose codec renders effort updates returns the wire profile's
        ``reasoning.effort_updates``; every other Adapter returns false.
        """
        del model_id
        return False

    # ------------------------------------------------------------------
    # Reasoning render description
    # ------------------------------------------------------------------

    def _model_max_output_tokens(self, model_id: str) -> int | None:
        """The model's catalog output ceiling, or ``None`` when it is unknown.

        Strips a ``::variant`` connection suffix and tolerates a missing lookup
        or model. A gateway whose ids need richer resolution (flat vendor-prefixed
        namespaces) overrides this.
        """

        lookup = getattr(self, "_model_lookup", None)
        if lookup is None:
            return None
        model = lookup(model_id.split("::", 1)[0])
        if model is None:
            return None
        ceiling = model.max_output_tokens
        if isinstance(ceiling, int) and not isinstance(ceiling, bool) and ceiling > 0:
            return ceiling
        return None

    def _model_context_window(self, model_id: str) -> int | None:
        """The Model's catalog context window, or ``None`` when unknown."""

        lookup = getattr(self, "_model_lookup", None)
        if lookup is None:
            return None
        model = lookup(model_id.split("::", 1)[0])
        if model is None:
            return None
        context_window = model.context_window
        if (
            isinstance(context_window, int)
            and not isinstance(context_window, bool)
            and context_window > 0
        ):
            return context_window
        return None

    def reported_context_window(self, model_id: str) -> int | None:
        """The Context window the Provider reported for ``model_id`` on this Connection.

        The window a Provider rejection stated (a learned wire fact); an
        Adapter whose server reports the window it serves (a loaded local
        instance) overrides this. Local Adapters can also report a previously
        successful load size. Admission and output clamping use
        :meth:`admission_context_window` to exclude negotiable load sizes.
        """
        return self.wire.learned_context_window(model_id)

    async def refresh_admission_context(self, model_id: str) -> None:
        """Refresh a mutable served window before Chat uses it to admit a request."""
        return None

    def admission_context_window(self, model_id: str) -> int | None:
        """The hard window that may refuse or compact an input before sending it."""
        return self.reported_context_window(model_id)

    def _request_context_window(self, model_id: str) -> int:
        """The Context window a request for ``model_id`` must fit on this Adapter's wire.

        Output clamping and the local overflow check budget against it: the
        hard window (``admission_context_window``), else the catalog window
        through the read-side chain (``resolve_context_window``).
        """
        from core.providers.providers import resolve_context_window

        reported = self.admission_context_window(model_id)
        if reported is not None:
            return reported
        return resolve_context_window(
            self._model_context_window(model_id), getattr(self, "_config", None)
        )

    def input_token_limit(self, model_id: str) -> int | None:
        """Provider-reported maximum input tokens of one request below the context window.

        Some Providers accept less input than the Model's context window holds.
        Chat sizes the Context against the smaller value (``context_capacity``)
        and Compaction triggers against it; request builders refuse a larger
        input before I/O. Unknown limits stay absent.
        """
        return self.wire_profile(model_id).request.input_token_limit

    def minimum_output_tokens(
        self, model_id: str, thinking_effort: str | None, *, explicit_limit: Any = None
    ) -> int:
        """Output capacity needed to keep this route's native thinking unchanged.

        Chat uses this reservation to compact before shrinking Context would
        change the thinking configuration. Request builders apply the same
        floor while clamping output. Only Messages thinking budgets need one;
        adaptive thinking and effort-only wires return zero.
        """
        from core.providers.reasoning_dialects import render_reasoning

        profile = self.wire_profile(model_id)
        if profile.protocol != "messages" or profile.reasoning.supported is False:
            return 0
        if profile.reasoning.dialect != "anthropic_thinking":
            return 0
        config = getattr(self, "_config", None)
        defaults = getattr(config, "defaults", None) or {}
        ceiling = self._model_max_output_tokens(model_id)
        allowance = next(
            (
                value
                for value in (
                    explicit_limit,
                    curated_output_limit(profile.request.output_limit_default, ceiling),
                    ceiling,
                    defaults.get("max_tokens"),
                )
                if isinstance(value, int) and not isinstance(value, bool) and value > 0
            ),
            None,
        )
        cap = profile.request.output_limit_cap
        if cap is not None:
            allowance = cap if allowance is None else min(allowance, cap)
        payload: dict[str, Any] = {}
        wire = profile.reasoning
        render_reasoning(
            wire,
            wire.plan(thinking_effort, output_allowance=allowance),
            payload,
            output_allowance=allowance,
        )
        thinking = payload.get("thinking", {})
        budget = thinking.get("budget_tokens")
        return budget + 1 if isinstance(budget, int) and budget > 0 else 0

    def describe_reasoning_render(self, model_id: str, effort: str | None) -> ReasoningIntent:
        """Return the provider-neutral reasoning decision a request with ``effort`` carries.

        Describes this Adapter's resolved wire profile for ``model_id``: a
        known Model that does not reason reports ``off``; otherwise the
        profile plans ``effort`` exactly like the request render and its
        reasoning dialect reports what the rendered request carries.
        """

        return describe_profile_reasoning(self.wire_profile(model_id), effort)

    # ------------------------------------------------------------------
    # Wire media capability
    # ------------------------------------------------------------------

    def wire_media_support(self, model_id: str) -> frozenset[str]:
        """Return the concrete media types this adapter's wire carries natively.

        The chat layer intersects this with the model's advertised input
        modalities to decide whether an attachment goes native or is degraded;
        the adapter owns the *format* granularity (e.g. ``"image/png"``,
        ``"audio/wav"``, ``"application/pdf"``) because that is the wire fact.
        ``model_id`` is part of the contract for parity with
        ``reasoning_replay_policy`` and because one adapter can route models to
        different wires; concrete adapters may also branch on their connection
        mode. The wire profile's ``media.types`` decides.
        """
        return self.wire_profile(model_id).media.types

    # ------------------------------------------------------------------
    # Request-context estimation
    # ------------------------------------------------------------------

    def image_size_limit(self, model_id: str) -> int | None:
        """Known per-image encoded-file byte ceiling, excluding base64 overhead.

        Callers can prepare compatible copies before serialization. Unknown
        limits stay absent; request-body and image-count limits remain separate.
        """
        return self.wire_profile(model_id).media.image_max_bytes

    def image_resolution(self, model_id: str) -> ImageResolution | None:
        """Native image processing budget on this route, before request-level limits."""
        return self.wire_profile(model_id).media.image_resolution

    def network_image_upload(self, model_id: str) -> bool:
        """Whether full requests upload inline images beyond the local computer."""
        return self._networked_endpoint

    def image_upload_check(
        self, model_id: str, limit: int, on_excess: Callable[[int, tuple[int, ...]], None]
    ) -> ImageUploadCheck | None:
        """Watch full image uploads, including fallback from a stateful transport."""
        if not self.network_image_upload(model_id):
            return None
        ceiling = self.request_body_limit(model_id)
        return ImageUploadCheck(
            self.wire_profile(model_id).protocol,
            min(limit, ceiling) if ceiling else limit,
            on_excess,
        )

    def request_body_limit(self, model_id: str) -> int | None:
        """Verified maximum serialized request bytes for this Model's wire, if known.

        Concrete wires enforce this before network I/O and raise
        ProviderRequestTooLargeError with the actual byte count; an HTTP 413
        raises the same error without sizes. Chat then retires already
        delivered images and submits a smaller request. Unknown limits stay
        absent; this is independent of tokens. The default reads the wire
        profile's ``media.request_max_bytes``.
        """
        return self.wire_profile(model_id).media.request_max_bytes

    def request_image_limit(self, model_id: str) -> int | None:
        """Configured or learned maximum image count for one request, if known.

        Counts every image in the request, earlier turns and Tool Results
        included. Chat keeps requests within it by retiring the oldest
        delivered images; unknown limits stay absent. The default reads the
        wire profile's ``media.request_max_images``.
        """
        return self.wire_profile(model_id).media.request_max_images

    def prompt_cache_retention_seconds(self, model_id: str) -> int | None:
        """Documented or verified inactivity after which the prompt cache is gone.

        Reads the wire profile's ``request.prompt_cache_retention_seconds``;
        ``None`` when the Provider states no such bound.
        """
        return self.wire_profile(model_id).request.prompt_cache_retention_seconds

    def request_estimate_step_overlap(self) -> int | None:
        """Excess tokens when adding two independently estimated, nonempty whole steps.

        Only the default per-message sum opts in here. An overriding estimator
        can depend on the complete request or route, so it needs its own proof.
        """
        method = getattr(self.estimate_request_input_tokens, "__func__", None)
        return 0 if method is ProviderAdapter.estimate_request_input_tokens else None

    def estimate_request_input_tokens(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model_id: str,
        tools: Sequence[Mapping[str, Any]] | None = None,
    ) -> int:
        """Estimate the context consumed by this Adapter's rendered request.

        Chat uses this same wire-owned estimate for pre-send Context protection
        and automatic Compaction. The default fits Chat Completions-shaped
        requests; Adapters that render a different wire representation override
        it so all local Context decisions budget the request that is actually
        sent rather than the persisted canonical history.
        """

        from core.utils.tokens import estimate_request_input_tokens

        estimated, _ = estimate_request_input_tokens(messages, tools, model_id=model_id)
        return estimated

    # ------------------------------------------------------------------
    # Task endpoints
    # ------------------------------------------------------------------

    @classmethod
    def openai_compatible_base_url(cls, base_url: str) -> str:
        """Return the base of this Provider's OpenAI-compatible HTTP API.

        Task wire clients (embeddings, images, speech, video, music) append
        OpenAI-compatible endpoint paths such as ``/embeddings`` to this base.
        Most Providers configure that base directly and return it unchanged;
        Adapters whose configured base addresses a native API map it to their
        OpenAI-compatible prefix.
        """

        return base_url

    @classmethod
    def classify_task_http_status(
        cls,
        status_code: int,
        *,
        idempotent: bool,
        extra_retryable: set[int] | None,
        detail: str,
        response_headers: httpx.Headers,
    ) -> None:
        """Raise the Provider error a task endpoint's HTTP status reports.

        Task wire clients (``ProviderTaskClient``) classify their responses
        through this hook, so a Provider whose error semantics differ from the
        shared status policy (for example an invalid key reported as HTTP 400,
        or an exhausted daily quota as HTTP 429) applies them to task requests
        too. The default is the shared policy.
        """

        classify_http_status(
            status_code,
            idempotent=idempotent,
            extra_retryable=extra_retryable,
            detail=detail,
            response_headers=response_headers,
        )

    # ------------------------------------------------------------------
    # Catalog normalization policy
    # ------------------------------------------------------------------

    @classmethod
    def finalize_discovered_model(
        cls,
        model: Model,
        connection: ConnectionConfig | None,
    ) -> Model:
        """Apply Connection-specific facts after catalog entry normalization.

        Most Providers expose identical Model facts on every Connection and
        therefore return the normalized Model unchanged. Adapters override
        this only when the listing payload is ambiguous without Connection
        context, such as Ollama's direct Cloud catalog omitting the
        ``remote_host`` marker used by a local Ollama proxy.
        """

        del connection
        return model

    # ------------------------------------------------------------------
    # Per-request conversation context
    # ------------------------------------------------------------------

    def fast_mode_kwargs(self, model_id: str, *, enabled: bool) -> JsonObject:
        """Translate the Chat's speed preference for a route that offers Fast.

        Fast is opt-in, independent of Reasoning. Only Responses profiles that
        declare it may request priority processing; other routes stay unchanged.
        """
        if not enabled:
            return {}
        profile = self.wire_profile(model_id)
        if (
            profile.protocol == "responses"
            and profile.request.fast_mode
            and self.wire.route_fact(model_id, "service_tier", protocol=profile.protocol) != 1
        ):
            return {"service_tier": "priority"}
        return {}

    def request_cache_affinity(
        self, lineage_id: str, address: SessionAddress, *, working_project_id: str | None
    ) -> str:
        """Select the Provider's cache route for Chat and Compaction in this Session."""
        return lineage_id

    def request_context_kwargs(
        self,
        *,
        agent_id: str,
        session_id: str,
        project_id: str | None = None,
        prompt_cache_affinity_id: str | None = None,
        session_generation_id: str | None = None,
        request_kind: Literal["chat", "compaction", "utility"] = "chat",
    ) -> JsonObject:
        """Return extra per-request kwargs derived from the conversation identity.

        The chat layer calls this once per provider request and merges the
        result into the ``send()``/``stream()`` kwargs. Session identity stays
        available for stateful transport continuation. Chat and Compaction pass
        the separate cache route selected by ``request_cache_affinity``.
        Each Adapter translates this context into its own wire options.

        ``session_generation_id`` distinguishes a recreated Session at the same
        public address. ``request_kind`` separates its primary chat from
        Compaction and disposable utility requests, which may run concurrently
        without advancing its native Provider conversation. These are local
        lifecycle inputs; an Adapter emits only its own private context kwargs.
        """
        del agent_id, session_id, project_id, prompt_cache_affinity_id
        del session_generation_id, request_kind
        return {}

    def _request_headers_from_kwargs(
        self,
        request_kwargs: JsonObject,
    ) -> dict[str, str]:
        """Extract concrete-Adapter header context before payload serialization.

        The default leaves caller kwargs untouched. A concrete Adapter may pop
        only its own private context keys and return the corresponding wire
        headers. Compatible base Adapters call this once per request, then
        rebuild auth headers and merge these stable values on every retry.
        """

        del request_kwargs
        return {}

    def _stable_request_headers(
        self,
        model_id: str,
        request_kwargs: JsonObject,
    ) -> dict[str, str]:
        """Return the headers every attempt of one request to ``model_id`` adds.

        These are the Adapter's own context headers
        (:meth:`_request_headers_from_kwargs`, which may pop its private kwargs)
        plus the wire profile's ``request.extra_headers``, which win. Every
        request path merges them over each attempt's rebuilt auth and Provider
        headers, so a profile header also replaces one of those.
        """

        headers = self._request_headers_from_kwargs(request_kwargs)
        headers.update(self.wire_profile(model_id).request.extra_headers)
        return headers

    @abstractmethod
    async def aclose(self) -> None:
        """Close the HTTP client and release resources.

        Subclasses that hold an ``httpx.AsyncClient`` should await
        its ``aclose()`` method.  Callers should use the async context
        manager interface (``async with``) or call this explicitly
        when the adapter is no longer needed.
        """

    @abstractmethod
    async def send(self, messages: list[JsonObject], *, model_id: str, **kwargs: Any) -> JsonObject:
        """Send a non-streaming chat request.

        Args:
            messages: Conversation messages in provider wire format.
            model_id: Exact model identifier sent to the provider API.
            **kwargs: Additional parameters (temperature, max_tokens, …).

        Returns:
            Parsed response dict from the provider.
        """

    @abstractmethod
    def stream(
        self, messages: list[JsonObject], *, model_id: str, **kwargs: Any
    ) -> AsyncIterator[JsonObject]:
        """Send a streaming chat request.

        Args:
            messages: Conversation messages in provider wire format.
            model_id: Exact model identifier sent to the provider API.
            **kwargs: Additional parameters (temperature, max_tokens, …).

        Yields:
            Normalized provider-agnostic streaming delta dicts.  Adapters
            must hide raw SSE event formats and provider-specific chunk
            structure from callers.
        """

    def normalize_response(
        self, response: JsonObject, *, model_id: str | None = None
    ) -> JsonObject:
        """Normalize a provider response into canonical assistant-message fields.

        Concrete adapters own provider-specific response parsing.  The default
        raises so subclasses can add this capability without making the legacy
        ABC constructor contract stricter during Phase 2.

        ``model_id`` is optional and keyword-only: the chat layer passes it so an
        adapter can read per-model wire facts (e.g. the data-driven reasoning
        response field) from its ``model_lookup``; callers without it (and the
        compaction summary path) omit it and the adapter falls back to its
        hardcoded default behavior.
        """
        raise NotImplementedError("normalize_response must be implemented by provider adapters")


def terminal_outcome_from_response(response: JsonObject) -> TerminalOutcome:
    """Return one canonical terminal outcome from normalized assistant fields.

    Production adapters must provide ``terminal_outcome``. The missing-field
    inference keeps older third-party/test adapters source-compatible while
    preserving the historical safe distinction between an ordinary answer and
    a Tool turn. An explicit unrecognized value is never inferred from content:
    it fails closed as ``unknown``.
    """

    raw_outcome = response.get("terminal_outcome")
    if raw_outcome is None:
        return TERMINAL_OUTCOME_TOOL_CALLS if response.get("tool_calls") else TERMINAL_OUTCOME_STOP
    if isinstance(raw_outcome, str) and raw_outcome in TERMINAL_OUTCOMES:
        return cast(TerminalOutcome, raw_outcome)
    return TERMINAL_OUTCOME_UNKNOWN
