"""Live voice: provider-neutral realtime voice calls owned by the server.

The ``live_voice`` Task Model binding selects the voice Model and Connection.
Every call is recorded as one Run of the built-in Live voice Agent in a fresh
Session: what the user and the voice model said, the updates vBot gave it, and
every Tool call the voice model made, with the Agent's Tools. The binding's
``backend`` option says who answers what the voice model hands on:

* ``vbot``: the built-in Live backend Agent, Chat Runs with live steering in a
  second Session of the call (``_live_backend.py``). The voice model reaches it
  through ``vbot_request`` or its Provider's native delegation.
* ``openai``: OpenAI's hosted backend model, which calls the voice Agent's
  Tools (GPT-Live only).
* ``none``: the voice model uses only the voice Agent's Tools (xAI and Google).

The :class:`LiveCallHost` the server supplies runs the Live Tools, says what
vBot shows, and attaches the accessor's media and display. The bound Provider
decides the media kind: ``webrtc`` (OpenAI; the accessor connects audio to the
provider) or ``relay`` (xAI and Google; audio passes through the server as
PCM16 mono 24 kHz).

Accessor updates published through :meth:`LiveCallHost.publish`:

* ``{"type": "state", "phase": "connecting" | "live" | "closing" | "closed" | "failed"}``
* ``{"type": "sessions", "voice": {"agent_id", "session_id"}, "backend": {...} | None}``
  (the call's Sessions; again when the backend Session is created)
* ``{"type": "expiry", "seconds": float}`` (after ``live`` when the provider
  limits the session: seconds until it ends the call)
* ``{"type": "caption", "role": "user" | "assistant", "text": str, "final": bool}``
  with optional speaker-local ``turn`` and ``correction`` or ``late`` for a
  revision or the first text of a previously empty turn.
* ``{"type": "activity", "busy": bool, "label": str | None}``
* ``{"type": "playback_clear", "generation": <int>}`` (relay media: discard
  earlier audio and start the new generation at sample zero)
* ``{"type": "closed", "reason": str | None, "usage": dict | None}``; reasons
  include ``closed`` (an ordinary close), ``expired`` (the provider's session
  limit), ``connection_lost``, ``start_timeout``, and ``aborted``

Relay audio for the accessor goes through :meth:`LiveCallHost.publish_audio`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol

from core.agents import LIVE_BACKEND_AGENT_ID, LIVE_VOICE_AGENT_ID
from core.model_tasks._live_backend import LiveBackend
from core.model_tasks._live_brief import (
    backend_instructions,
    live_tool_guidance,
    voice_instructions,
)
from core.model_tasks._live_call import LiveCallSession
from core.model_tasks._live_google import open_google_live_wire
from core.model_tasks._live_openai import (
    ControlJoinError,
    OpenAIBackend,
    open_openai_live_wire,
)
from core.model_tasks._live_options import (
    LIVE_BACKEND_NONE,
    LIVE_BACKEND_OPENAI,
    LIVE_BACKEND_VBOT,
    live_backend_choices,
    live_thinking_level,
    live_tools_non_blocking,
)
from core.model_tasks._live_results import (
    LIVE_CORRECTION_PREFIX,
    LIVE_UPDATE_PREFIX,
    live_failure,
    live_result_text,
    live_success,
)
from core.model_tasks._live_wire import (
    MEDIA_RELAY,
    MEDIA_WEBRTC,
    LiveWire,
    PlaybackReceipt,
    live_tool_withdrawn,
)
from core.model_tasks._live_xai import open_xai_live_wire
from core.model_tasks.constants import TASK_LIVE_VOICE
from core.model_tasks.model_tasks import (
    TaskModelError,
    TaskModelTargetRef,
    parse_task_model_target_id,
    public_provider_target_id,
)
from core.model_tasks.task_execution import (
    TASK_BINDING_WORKERS,
    TaskAttempt,
    TaskBindingResolver,
    TaskCandidateMismatchError,
    TaskUsage,
)
from core.providers.errors import (
    ProviderAuthError,
    ProviderOutcomeUnknownError,
    ProviderRateLimitError,
)
from core.tools.live import TOOL_LIVE_SESSION, TOOL_VBOT_REQUEST, LiveToolHosts
from core.usage import UsageRecorder
from core.utils.errors import ConfigError, TaskError, VBotError
from core.utils.ids import new_id
from core.utils.logging import get_logger
from core.utils.timestamps import named_timezone
from core.utils.workers import settle_before_cancelling

JsonObject = dict[str, Any]

__all__ = [
    "LIVE_MEDIA_KINDS",
    "LIVE_START_REJECTION_CODES",
    "LIVE_CORRECTION_PREFIX",
    "LIVE_UPDATE_PREFIX",
    "LiveCall",
    "LiveCallHost",
    "LiveConversation",
    "LiveFocusError",
    "LiveRunNotice",
    "LiveRuntime",
    "LiveStartRejected",
    "LiveVoiceError",
    "PlaybackReceipt",
    "LiveVoiceService",
    "backend_instructions",
    "live_failure",
    "live_result_text",
    "live_success",
    "live_tool_withdrawn",
]

if TYPE_CHECKING:
    from core.chat import ExternalRun
    from core.secrets.agent_secrets import AgentSecrets, SecretMasker

_LOGGER = get_logger(__name__)

_MAX_OFFER_BYTES = 65536

LIVE_MEDIA_KINDS = frozenset({MEDIA_WEBRTC, MEDIA_RELAY})

LIVE_START_REJECTION_CODES = frozenset(
    {
        "not_configured",
        "conversation_unavailable",
        "provider_unavailable",
        "backend_unavailable",
        "invalid_offer",
        "access_denied",
        "rate_limited",
        "outcome_unknown",
        "provider_error",
        "control_failed",
        "media_mismatch",
    }
)


class LiveVoiceError(TaskError):
    """Expected Live voice configuration or execution error."""


class LiveStartRejected(LiveVoiceError):  # noqa: N818 - names the outcome
    """A Live call could not start; ``code`` is a stable accessor-facing reason."""

    def __init__(self, code: str, message: str = "") -> None:
        if code not in LIVE_START_REJECTION_CODES:
            raise ValueError(f"unknown Live start rejection code: {code}")
        super().__init__(message or code)
        self.code = code


class LiveConversation(Protocol):
    """A call with a working Chat Session. The host owns its selection and delivery."""

    @property
    def work(self) -> JsonObject: ...

    def active_run_id(self) -> str | None: ...

    async def prepare(
        self, voice_session_id: str, masker: SecretMasker, *, max_tokens: int | None = None
    ) -> str: ...

    async def handle(
        self,
        arguments: JsonObject | None,
        *,
        request: str | None,
        recent: str,
        expected_run_id: str | None,
        masker: SecretMasker,
    ) -> JsonObject | None: ...

    async def focus(self, selection: JsonObject, masker: SecretMasker) -> str | None: ...


class LiveCallHost(Protocol):
    """Server-side owner of one Live call's Live Tools and accessor.

    ``wake_phrases`` address other vBot Agents during the call (validated,
    printable). ``run_live_tool`` runs one Live Tool by name with the
    arguments as the Model wrote them and never raises for operation failures:
    they come back as a failure envelope naming the next valid call; calls can
    arrive concurrently. ``known_refs`` lists the refs earlier Tool results
    named (one ``- s1: Session at Coder`` line each, empty when none).
    ``current_state`` returns what the app and vBot show right now as text
    (the full overview); empty when unknown. ``publish`` delivers an accessor
    update and ``publish_audio`` relayed assistant audio (PCM16 mono 24 kHz),
    both without blocking.
    """

    @property
    def conversation(self) -> LiveConversation | None: ...

    @property
    def wake_phrases(self) -> tuple[str, ...]: ...

    async def run_live_tool(self, name: str, arguments: Any) -> JsonObject: ...

    def known_refs(self) -> str: ...

    async def current_state(self) -> str: ...

    def publish(self, update: JsonObject) -> None: ...

    def publish_audio(self, pcm: bytes, *, generation: int = 1, start_samples: int = 0) -> None: ...


@dataclass(frozen=True)
class LiveRunNotice:
    """A finished vBot Run the call announces at most once.

    ``kind`` names the outcome (for example ``completed``, ``failed``, or
    ``interrupted``). ``agent_id`` is the exact Agent address (``agent`` or
    ``agent@project``). ``session_ref`` is the call's short ref for the
    Session (such as ``s3``), which the spoken notice names instead of the id.
    """

    kind: str
    run_id: str
    agent_id: str
    session_id: str
    excerpt: str
    truncated: bool
    session_ref: str = ""
    approval_id: str = ""


type LiveFocusError = Literal["conversation_unavailable", "no_live_call", "focus_failed"]


class LiveCall(Protocol):
    """One running Live call.

    ``media`` tells the accessor how to connect audio:
    ``{"type": "webrtc", "sdp": <answer>}`` or ``{"type": "relay", "audio":
    {"encoding": "pcm16", "sample_rate": 24000, "channels": 1}}``.
    """

    @property
    def id(self) -> str:
        """The call id of the transport contract; the Provider may own it."""
        ...

    @property
    def log_id(self) -> str:
        """The vBot-owned id naming this call in logs, never a Provider id."""
        ...

    @property
    def media(self) -> JsonObject: ...

    async def focus(self, selection: JsonObject) -> LiveFocusError | None:
        """Switch an active conversation and return a refusal code on failure."""
        ...

    async def close(self) -> None:
        """Ask the provider to finish the call and wait briefly for final usage."""
        ...

    async def abort(self) -> None:
        """Tear the call down immediately without waiting for the provider."""
        ...

    def announce_run(self, notice: LiveRunNotice) -> None:
        """Queue a spoken notice about a finished Run; repeated run ids are ignored."""
        ...

    def push_audio(self, pcm: bytes) -> None:
        """Queue microphone PCM of a relay call without blocking.

        Ignored for WebRTC calls, before the call is live, and while it closes.
        """
        ...

    def report_playback(self, receipt: PlaybackReceipt) -> None:
        """Keep the accessor's actual rendered PCM prefix (relay only)."""
        ...

    def reset_playback(self) -> None:
        """Drop pending relay output after owner loss or overflow."""
        ...

    def sync_playback(self) -> None:
        """Publish the relay generation to a newly attached owner."""
        ...

    async def wait_closed(self) -> None:
        """Return once the call is closed or failed and its tasks have stopped."""
        ...


class LiveRuntime(Protocol):
    """Runtime seams a Live call needs: credentials, adapters, Models, and Chat."""

    @property
    def providers(self) -> Any: ...

    @property
    def models(self) -> Any: ...

    @property
    def chat_loop(self) -> Any: ...

    @property
    def agent_secrets(self) -> AgentSecrets: ...

    @property
    def chat_sessions(self) -> Any: ...

    @property
    def agents(self) -> Any: ...

    def get_connection_token_getter(self, connection: Any) -> Any: ...

    def get_adapter(self, connection: Any) -> Any: ...

    def timezone_name(self) -> str: ...


@dataclass(frozen=True)
class _WireSetup:
    """What opening one Provider's wire needs beyond the target.

    ``thinking_level`` and ``non_blocking_tools`` come from the Model's
    ``live_voice`` facts; wires whose Models declare none ignore them.
    """

    offer_sdp: str | None
    voice: str | None
    instructions: str
    tools: tuple[JsonObject, ...]
    openai_backend: OpenAIBackend | None
    work_context: str | None = None
    thinking_level: str | None = None
    non_blocking_tools: bool = False


async def _open_openai(runtime: Any, target_ref: TaskModelTargetRef, setup: _WireSetup) -> LiveWire:
    return await open_openai_live_wire(
        runtime,
        target_ref,
        offer_sdp=setup.offer_sdp or "",
        instructions=setup.instructions,
        voice=setup.voice,
        backend=setup.openai_backend,
        work_context=setup.work_context,
    )


async def _open_xai(runtime: Any, target_ref: TaskModelTargetRef, setup: _WireSetup) -> LiveWire:
    return await open_xai_live_wire(
        runtime,
        target_ref,
        instructions=setup.instructions,
        voice=setup.voice,
        tools=list(setup.tools),
    )


async def _open_google(runtime: Any, target_ref: TaskModelTargetRef, setup: _WireSetup) -> LiveWire:
    return await open_google_live_wire(
        runtime,
        target_ref,
        instructions=setup.instructions,
        voice=setup.voice,
        tools=list(setup.tools),
        thinking_level=setup.thinking_level,
        non_blocking_tools=setup.non_blocking_tools,
    )


@dataclass(frozen=True)
class _ProviderWire:
    """How a Provider's Live calls connect.

    ``tools`` means the voice model calls function Tools itself; otherwise
    it hands every request on through native delegation. ``backends`` are
    the ``backend`` values the wire can serve, the fallback first.
    """

    media: str
    tools: bool
    backends: tuple[str, ...]
    open: Callable[[Any, TaskModelTargetRef, _WireSetup], Awaitable[LiveWire]]
    history_tokens: int | None = None


_PROVIDER_WIRES: dict[str, _ProviderWire] = {
    "openai": _ProviderWire(
        media=MEDIA_WEBRTC,
        tools=False,
        backends=(LIVE_BACKEND_VBOT, LIVE_BACKEND_OPENAI),
        open=_open_openai,
        # Leave room in the 8,192-token history for framing and estimation error.
        history_tokens=8000,
    ),
    "xai": _ProviderWire(
        media=MEDIA_RELAY,
        tools=True,
        backends=(LIVE_BACKEND_NONE, LIVE_BACKEND_VBOT),
        open=_open_xai,
    ),
    "google": _ProviderWire(
        media=MEDIA_RELAY,
        tools=True,
        backends=(LIVE_BACKEND_NONE, LIVE_BACKEND_VBOT),
        open=_open_google,
    ),
}


@dataclass(frozen=True)
class _CallPlan:
    target_ref: TaskModelTargetRef
    wire: _ProviderWire
    voice: str | None
    backend: str
    openai_backend_model: str | None
    thinking_level: str | None = None
    non_blocking_tools: bool = False


@dataclass(frozen=True)
class _VoiceSetup:
    """What the voice model is told and offered, and who answers its requests."""

    instructions: str
    tools: tuple[JsonObject, ...]
    openai_backend: OpenAIBackend | None


class LiveVoiceService:
    """Start Live calls for the configured ``live_voice`` Task Model binding.

    *hosts* routes the Live Tool calls of a call's Sessions to the call.
    """

    def __init__(
        self,
        model_tasks: Any,
        runtime: LiveRuntime,
        *,
        hosts: LiveToolHosts,
        usage_recorder: UsageRecorder | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._model_tasks = model_tasks
        self._runtime = runtime
        self._hosts = hosts
        self._usage_recorder = usage_recorder
        self._clock = clock
        self._resolver = TaskBindingResolver(
            model_tasks,
            configuration_error=LiveVoiceError,
            throttled_error=lambda message: LiveStartRejected("rate_limited", message),
        )

    def status(self, *, bound: bool = False) -> JsonObject:
        """Return ``{"configured", "usable", "target", "media"}``.

        ``usable`` checks credentials and the same local call-plan requirements
        as startup. ``media`` belongs to that selected candidate, including its
        recovery cooldown, so an accessor prepares the matching transport.
        """
        try:
            primary = self._resolver.binding_for(TASK_LIVE_VOICE)
        except LiveVoiceError:
            return {"configured": False, "usable": False, "target": None, "media": None}
        try:
            binding, _options, _target = self._resolver.resolve(
                TASK_LIVE_VOICE, validate=lambda candidate: self._resolve_target(candidate, bound)
            )
        except LiveVoiceError:
            return {"configured": True, "usable": False, "target": primary.target, "media": None}
        return {
            "configured": True,
            "usable": True,
            "target": binding.target,
            "media": _target_media(binding.target),
        }

    async def start_call(
        self,
        *,
        media: str,
        offer_sdp: str | None = None,
        host: LiveCallHost,
    ) -> LiveCall:
        """Create a provider call and return it once control is joined.

        *media* is the kind the accessor prepared; WebRTC needs *offer_sdp*.
        Raises :class:`LiveStartRejected` for expected failures, including
        ``media_mismatch`` when the bound target needs the other media kind.
        """

        if media == MEDIA_WEBRTC and not _valid_offer(offer_sdp):
            raise LiveStartRejected("invalid_offer")

        async def execute(attempt: TaskAttempt) -> LiveCall:
            try:
                plan = await TASK_BINDING_WORKERS.run(
                    self._resolve_target, attempt, host.conversation is not None
                )
            except LiveStartRejected as exc:
                raise TaskCandidateMismatchError(exc) from exc
            target_ref = plan.target_ref
            if media != plan.wire.media:
                raise LiveStartRejected(
                    "media_mismatch",
                    f"Live voice for {target_ref.provider_id} needs {plan.wire.media}",
                )
            # Log label without a Provider Account id.
            label = public_provider_target_id(
                target_ref.provider_id, target_ref.model_id, target_ref.local_connection_id
            )
            chat = self._runtime.chat_loop
            zone = await TASK_BINDING_WORKERS.run(
                lambda: named_timezone(self._runtime.timezone_name())
            )
            started_at = self._clock().astimezone(zone)
            title = f"Live call · {started_at:%Y-%m-%d %H:%M}"
            call: LiveCallSession | None = None
            starting_task = asyncio.current_task()

            def end_call() -> None:
                # The user stopped the voice Run in the app.
                if call is not None:
                    call.abort_soon()
                elif starting_task is not None:
                    # The voice Run exists while its Provider wire is opening.
                    # Stop must cancel that work before a call can become live.
                    starting_task.cancel()

            try:
                voice = await chat.start_external_run(
                    LIVE_VOICE_AGENT_ID,
                    model=label,
                    title=title,
                    extra_tools=(
                        [TOOL_LIVE_SESSION if plan.wire.tools else TOOL_VBOT_REQUEST]
                        if host.conversation is not None
                        else [TOOL_VBOT_REQUEST]
                        if plan.backend == LIVE_BACKEND_VBOT
                        else []
                    ),
                    extra_tools_only=host.conversation is not None,
                    on_cancel=end_call,
                )
            except VBotError as exc:
                _LOGGER.warning(
                    "Live call Session could not start (target=%s error_type=%s)",
                    label,
                    type(exc).__name__,
                )
                raise LiveStartRejected("not_configured", str(exc)) from exc
            try:
                wire = await self._open_wire(plan, label, offer_sdp, voice, host)
                attempt.seal()
            except BaseException:
                await settle_before_cancelling(voice.discard())
                raise
            log_id = new_id("live")
            call = LiveCallSession(
                wire=wire.wire,
                voice=voice,
                backend_factory=(
                    (
                        lambda session_host, on_session: LiveBackend(
                            chat=chat,
                            sessions=self._runtime.chat_sessions,
                            secrets=self._runtime.agent_secrets,
                            voice_masker=lambda: voice.secret_masker,
                            hosts=self._hosts,
                            host=session_host,
                            title=title,
                            voice_session_id=voice.session_id,
                            on_session=on_session,
                        )
                    )
                    if plan.backend == LIVE_BACKEND_VBOT and host.conversation is None
                    else None
                ),
                host=host,
                hosts=self._hosts,
                target=label,
                log_id=log_id,
                usage_accounting=wire.accounting,
                usage_call_id=wire.usage_call_id,
            )
            call.start()
            _LOGGER.info(
                "Live call started (call=%s target=%s media=%s backend=%s)",
                call.log_id,
                label,
                plan.wire.media,
                plan.backend,
            )
            return call

        try:
            return await self._resolver.execute(TASK_LIVE_VOICE, execute)
        except LiveStartRejected:
            raise
        except LiveVoiceError as exc:
            raise LiveStartRejected("not_configured", str(exc)) from exc

    def _voice_setup(
        self,
        plan: _CallPlan,
        voice: ExternalRun,
        wake_phrases: Sequence[str],
        context: str | None = None,
    ) -> _VoiceSetup:
        tools = voice.tool_definitions
        app_catalog = voice.app_catalog
        openai_backend: OpenAIBackend | None = None
        if plan.backend == LIVE_BACKEND_OPENAI:
            offered = tuple(tool for tool in tools if tool.get("name") != TOOL_VBOT_REQUEST)
            offered_names = {str(tool.get("name")) for tool in offered}
            openai_backend = OpenAIBackend(
                model=plan.openai_backend_model or "",
                instructions=live_tool_guidance(
                    offered_names.__contains__, app_catalog=app_catalog
                ),
                tools=offered,
            )
        wire_tools = tools if plan.wire.tools else ()
        instructions = voice_instructions(
            tools=[str(tool.get("name")) for tool in wire_tools],
            delegates=not plan.wire.tools,
            wake_phrases=wake_phrases,
            app_catalog=app_catalog,
            work_context=context,
        )
        return _VoiceSetup(
            instructions=instructions, tools=wire_tools, openai_backend=openai_backend
        )

    async def _open_wire(
        self,
        plan: _CallPlan,
        label: str,
        offer_sdp: str | None,
        voice: ExternalRun,
        host: LiveCallHost,
    ) -> _OpenedWire:
        target_ref = plan.target_ref
        accounting = TaskUsage(self._usage_recorder, TASK_LIVE_VOICE, target_ref)
        usage_call_id = await accounting.start()
        wire: LiveWire | None = None
        status: Literal["failed", "cancelled"] = "failed"
        failure: BaseException | None = None
        try:
            masker = voice.secret_masker
            context = (
                await host.conversation.prepare(
                    voice.session_id, masker, max_tokens=plan.wire.history_tokens
                )
                if host.conversation is not None
                else None
            )
            setup = self._voice_setup(
                plan, voice, [masker.mask(phrase) for phrase in host.wake_phrases], context
            )
            wire = await plan.wire.open(
                self._runtime,
                target_ref,
                _WireSetup(
                    offer_sdp=offer_sdp,
                    voice=plan.voice,
                    instructions=setup.instructions,
                    work_context=context,
                    tools=setup.tools,
                    openai_backend=setup.openai_backend,
                    thinking_level=plan.thinking_level,
                    non_blocking_tools=plan.non_blocking_tools,
                ),
            )
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except LiveStartRejected:
            raise
        except ControlJoinError as exc:
            failure = exc
            # The created call has a Provider call id; it never enters the log.
            _LOGGER.warning(
                "Live call control join failed (target=%s error_type=%s)",
                label,
                exc.error_type,
            )
            raise LiveStartRejected("control_failed", str(exc)) from exc
        except VBotError as exc:
            failure = exc
            code = _start_failure_code(exc)
            _LOGGER.warning(
                "Live call creation failed (target=%s code=%s error_type=%s)",
                label,
                code,
                type(exc).__name__,
            )
            raise LiveStartRejected(code, str(exc)) from exc
        except KeyError as exc:
            failure = exc
            raise LiveStartRejected(
                "provider_unavailable", "Live voice Provider is unavailable"
            ) from exc
        except BaseException as exc:
            failure = exc
            raise
        finally:
            if wire is None:
                await accounting.finish(usage_call_id, status=status, failure=failure)
        return _OpenedWire(wire=wire, accounting=accounting, usage_call_id=usage_call_id)

    def _resolve_target(self, attempt: TaskAttempt, bound: bool = False) -> _CallPlan:
        options, target_ref = attempt.options, attempt.target
        provider_wire = _PROVIDER_WIRES.get(target_ref.provider_id)
        if provider_wire is None:
            raise LiveStartRejected(
                "not_configured", f"Live voice does not support Provider {target_ref.provider_id}"
            )
        voice = options.get("voice")
        model = self._model_tasks.model_for_target(target_ref)
        backend = LIVE_BACKEND_VBOT if bound else self._backend(model, options, provider_wire)
        backend_model = options.get("openai_backend_model")
        if backend == LIVE_BACKEND_OPENAI and not (
            isinstance(backend_model, str) and backend_model
        ):
            raise LiveStartRejected(
                "backend_unavailable", "The OpenAI backend model of Live voice is not set"
            )
        if (
            not bound
            and backend == LIVE_BACKEND_VBOT
            and not self._runtime.agents.get(LIVE_BACKEND_AGENT_ID).model
        ):
            # Every request would fail; the user picks the Model in Settings.
            raise LiveStartRejected(
                "backend_unavailable", "The Live backend Agent has no Model set"
            )
        return _CallPlan(
            target_ref=target_ref,
            wire=provider_wire,
            voice=voice if isinstance(voice, str) and voice else None,
            backend=backend,
            openai_backend_model=backend_model if isinstance(backend_model, str) else None,
            thinking_level=live_thinking_level(model, options),
            non_blocking_tools=live_tools_non_blocking(model),
        )

    def _backend(self, model: Any, options: JsonObject, provider_wire: _ProviderWire) -> str:
        """Return who answers the voice model's requests; the wire must serve it."""
        offered = live_backend_choices(model)
        backend = options.get("backend")
        if backend in (None, ""):
            backend = offered[0] if offered else provider_wire.backends[0]
        if backend not in provider_wire.backends or (offered and backend not in offered):
            raise LiveStartRejected(
                "backend_unavailable", f"Live voice cannot use the backend {backend}"
            )
        return str(backend)


@dataclass(frozen=True)
class _OpenedWire:
    wire: LiveWire
    accounting: TaskUsage
    usage_call_id: str


def _target_media(target: str) -> str | None:
    try:
        provider_id = parse_task_model_target_id(target).provider_id
    except TaskModelError:
        return None
    provider_wire = _PROVIDER_WIRES.get(provider_id)
    return provider_wire.media if provider_wire is not None else None


def _valid_offer(offer_sdp: object) -> bool:
    if (
        not isinstance(offer_sdp, str)
        or len(offer_sdp) > _MAX_OFFER_BYTES
        or not offer_sdp.startswith("v=0")
        or "m=audio" not in offer_sdp
    ):
        return False
    try:
        return len(offer_sdp.encode("utf-8")) <= _MAX_OFFER_BYTES
    except UnicodeEncodeError:
        return False


def _start_failure_code(error: VBotError) -> str:
    if isinstance(error, ProviderAuthError):
        return "access_denied"
    if isinstance(error, ProviderRateLimitError):
        return "rate_limited"
    if isinstance(error, ProviderOutcomeUnknownError):
        return "outcome_unknown"
    if isinstance(error, ConfigError):
        return "provider_unavailable"
    return "provider_error"
