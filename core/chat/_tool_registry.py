"""Effective Tool dispatch with Extension hooks and exactly-once lifecycle emission."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, cast, override

from core.chat._tool_context import (
    ToolDispatchContext,
)
from core.chat._tool_result_projection import (
    _empty_tool_display_payload,
    _tool_display_payload,
    _validated_extension_tool_hook_result,
    _validated_tool_result,
)
from core.chat.events import _timing_payload
from core.chat.messages import JsonObject, ToolCallRejection
from core.extensions import ExtensionRegistry, HookContext
from core.performance import measure, session_track
from core.runs import TOOL_CALL_RESULT_EVENT, TOOL_CALL_STARTED_EVENT
from core.secrets.agent_secrets import EMPTY_MASKER, SecretMasker
from core.tools import (
    ToolContext,
    ToolContract,
    ToolNotFoundError,
    ToolRegistry,
    tool_failure,
    tool_failure_for_exception,
)
from core.tools._background_tasks_arguments import BACKGROUND_TASKS_TOOL_NAME
from core.tools._programmatic_results import fits_response, result_too_large
from core.tools._tool_display import small_projection_inputs
from core.tools.availability import MEMORY_TOOL_NAME
from core.tools.memory import is_memory_read_action
from core.tools.on_demand import CALL_TOOL_NAME
from core.tools.tools import ToolScheduling, project_secret_use_labels, run_tool_worker
from core.utils.logging import get_logger
from core.utils.surrogates import without_lone_surrogates
from core.utils.timestamps import format_canonical_timestamp
from core.utils.workers import settle_before_cancelling

_LOGGER = get_logger("chat")

_RESULT_HOOK_CANCEL_GRACE_SECONDS = 5.0

TOOL_REMOVED_ERROR_CODE = "tool_removed"

_TOOL_REMOVED_MESSAGE = (
    "Nothing was run: the Tool {name} was removed from your Tools in this Session. "
    "Use your other Tools, or tell the user if the task needs {name}."
)


@dataclass
class _CallEvents:
    """The lifecycle events one dispatch has emitted, and the arguments they show."""

    arguments: JsonObject
    started: bool = False
    finished: bool = False


class _EmittingToolRegistry(ToolRegistry):
    """Adapter that emits public lifecycle events around registry dispatch.

    Events share the Tool Call's argument object and the display snapshot with
    the canonical Assistant and Tool messages instead of copying them per call.
    All of them are read-only: transports project events into new containers,
    and the Tool registry repairs arguments only on its own deep copies.
    """

    def __init__(
        self,
        dispatch_context: ToolDispatchContext,
        *,
        extension_registry: ExtensionRegistry | None = None,
        note_hook: Callable[[str], None] | None = None,
        denial_resolver: Callable[[str], str | None] | None = None,
        rejections: Mapping[int, ToolCallRejection] | None = None,
        assistant_message_id: str | None = None,
        parent_tool_call_id: str | None = None,
        assistant_message_ids: Mapping[str, str] | None = None,
    ) -> None:
        self._registry = dispatch_context.registry
        self._context = dispatch_context
        self._assistant_message_id = assistant_message_id
        self._assistant_message_ids = assistant_message_ids
        self._parent_tool_call_id = parent_tool_call_id
        self._run = dispatch_context.run
        self._extension_registry = extension_registry
        self._note_hook = note_hook
        self._denial_resolver = denial_resolver
        # Read at dispatch time: a Tool round adds rejections as calls arrive.
        self._rejections: Mapping[int, ToolCallRejection] = (
            rejections if rejections is not None else {}
        )
        self._tool_timings: dict[str, JsonObject] = {}
        self._tool_displays: dict[str, JsonObject] = {}
        self._tool_media: dict[str, list[JsonObject]] = {}
        self._extension_hook_lock = asyncio.Lock()

    @override
    def secret_masker_for(self, context: ToolContext) -> SecretMasker:
        scoped = getattr(self._registry, "secret_masker_for", None)
        if callable(scoped):
            return cast(SecretMasker, scoped(context))
        masker = getattr(self._registry, "secret_masker", None)
        return masker if isinstance(masker, SecretMasker) else EMPTY_MASKER

    async def _protect_result(
        self, context: ToolContext, result: JsonObject, display: JsonObject
    ) -> tuple[JsonObject, JsonObject]:
        """Keep newly read keys usable without publishing or persisting their values."""

        async def project(
            operation: Callable[[], tuple[JsonObject, JsonObject]],
        ) -> tuple[JsonObject, JsonObject]:
            if small_projection_inputs((result, display, context.prepared_secret_literals)):
                return operation()
            return await run_tool_worker(operation)

        if context.prepared_secret_literals:

            def prepared() -> tuple[JsonObject, JsonObject]:
                return (
                    {
                        key: context.mask_prepared_secrets(item, include_keys=key == "data")
                        for key, item in result.items()
                    },
                    context.mask_prepared_secrets(display),
                )

            result, display = await project(prepared)
        try:
            capture = getattr(self._registry, "capture_output_secrets", None)
            if capture is not None:
                local_masker = await capture(context, (result, display))
                if local_masker:
                    result, display = await project(
                        lambda: (
                            local_masker.mask_value(result, include_keys=True),
                            local_masker.mask_value(display, include_keys=True),
                        )
                    )
        except Exception as error:
            _LOGGER.warning(
                "Tool output withheld after Secret capture failed (tool=%s error=%s)",
                context.tool_name,
                type(error).__name__,
            )
            context._withhold_output()
            return (
                tool_failure(
                    "secret_capture_failed",
                    "The call's output was withheld because vBot could not securely store "
                    "an API key it contains. The call may have taken effect; check its "
                    "outcome before repeating it.",
                    retryable=False,
                ),
                _empty_tool_display_payload(),
            )

        def for_session() -> tuple[JsonObject, JsonObject]:
            # Resolve the recipient's current grants after worker admission.
            masker = self.secret_masker_for(context)
            visible = display
            if labels := display.get("secrets_used"):
                visible = {**display, "secrets_used": project_secret_use_labels(labels, masker)}
            protected = _leaving_call(masker, result)
            # Hooks, masking and JSON escaping can all change the final size.
            # The event, persisted child and Python must report the same outcome.
            if context.programmatic and not fits_response(protected):
                context._withhold_output()
                return result_too_large(), _empty_tool_display_payload()
            return protected, _leaving_call(masker, visible)

        return await project(for_session)

    def _hook_context(self) -> HookContext:
        return HookContext(
            session_id=self._run.session_id,
            agent_id=self._run.agent_id,
            run_id=self._run.id,
            add_note=self._note_hook or (lambda _text: None),
        )

    @override
    def scheduling_policy(self, name: str, arguments: Any) -> ToolScheduling | None:
        """Delegate the wrapped Tool's execution policy."""
        resolver = getattr(self._registry, "scheduling_policy", None)
        return (
            cast(ToolScheduling | None, resolver(name, arguments))
            if callable(resolver)
            else "serial"
        )

    @override
    def target_name(self, name: str, arguments: Any) -> str | None:
        """Delegate which wrapped Tool handles a call."""
        resolver = getattr(self._registry, "target_name", None)
        return cast(str | None, resolver(name, arguments)) if callable(resolver) else name

    @override
    def schema_fingerprint(self, name: str) -> str:
        """Return the wrapped registry's Tool schema fingerprint."""
        resolver = getattr(self._registry, "schema_fingerprint", None)
        if not callable(resolver):
            return ""
        return str(resolver(name))

    @override
    def validate_result(
        self, name: str, result: Any, *, contract: ToolContract | None = None
    ) -> JsonObject:
        """Validate through the wrapped canonical registry."""
        if contract is not None:
            return super().validate_result(name, result, contract=contract)
        validator = getattr(self._registry, "validate_result", None)
        if not callable(validator):
            return _validated_tool_result(name, result)
        return cast(JsonObject, validator(name, result))

    def _result_contract(self, name: str) -> ToolContract | None:
        resolver = getattr(self._registry, "get", None)
        if not callable(resolver):
            return None
        try:
            contract = getattr(resolver(name), "contract", None)
        except ToolNotFoundError:
            return None
        return contract if isinstance(contract, ToolContract) else None

    @override
    async def dispatch(
        self,
        context: ToolContext,
        arguments: JsonObject,
        allowed_tools: Sequence[str] | None = None,
    ) -> JsonObject:
        self._run.raise_if_cancelled()
        dispatch = self._context
        denial = self._denial_resolver
        # Code Mode can discover and call a new action in the same program.
        # Use the same request and Run gates as the next ordinary Tool round.
        # background_tasks checks the Tool that started each call it manages.
        try:
            tool = dispatch.registry.get(context.tool_name)
        except ToolNotFoundError:
            pass  # Normal dispatch reports an unknown or removed Tool.
        else:
            if tool.deferred or tool.name == BACKGROUND_TASKS_TOOL_NAME:
                allowed_tools = dispatch.dispatch_allowed_tools()
                denial = dispatch.dispatch_denial(allowed_tools)
        # Capture only the identity. The replacement context owns these hooks.
        call_id = context.tool_call_id
        context = replace(
            context,
            assistant_message_id=self._declaring_message_id(call_id),
            tool_restriction=dispatch.tool_restriction,
            tool_denial_resolver=denial,
            catalog_allowed_tools=dispatch.catalog_allowed_tools,
            background_registration_hook=lambda callback: self._run.register_tool_background(
                call_id, lambda reason: reason == "user" and callback()
            ),
            _background_wait_hook=lambda callback: self._run.register_tool_background(
                call_id, callback
            ),
        )
        # Publish cancellation readiness before the started event reaches an
        # accessor. Tool-owned cleanup can register a moment later; Run retains
        # an early user request and fires that callback as soon as it arrives.
        self._run.begin_tool_call(context.tool_call_id)
        started_at = datetime.now(UTC)
        started_perf = time.perf_counter()
        events = _CallEvents(arguments=arguments)
        # Payloads persist only with a result this dispatch returns.
        returned = False
        try:
            if (
                context.tool_name != CALL_TOOL_NAME
                and dispatch.tool_repetition_observer is not None
                and self._note_hook is not None
            ):
                note = dispatch.tool_repetition_observer(context.tool_name, arguments)
                if note is not None:
                    self._note_hook(note)
            rejection = self._rejections.get(context.tool_call_index)
            if rejection is not None:
                return await self._answer_without_running(
                    context,
                    events,
                    tool_failure(rejection.code, rejection.message, retryable=False),
                    error_code=rejection.code,
                    display=_empty_tool_display_payload(),
                    started_at=started_at,
                    started_perf=started_perf,
                )
            if context.tool_name in dispatch.removed_tool_names:
                name = context.model_tool_name()
                removed_result = tool_failure(
                    TOOL_REMOVED_ERROR_CODE,
                    _TOOL_REMOVED_MESSAGE.format(name=name),
                    retryable=False,
                )
                return await self._answer_without_running(
                    context,
                    events,
                    removed_result,
                    error_code=TOOL_REMOVED_ERROR_CODE,
                    display=await _tool_display_payload(
                        self._registry,
                        context.tool_name,
                        arguments,
                        context=context,
                        result=removed_result,
                    ),
                    started_at=started_at,
                    started_perf=started_perf,
                )
            denial_message = context.tool_denial(context.tool_name)
            if denial_message is not None:
                denied_result = tool_failure("tool_not_allowed", denial_message)
                return await self._answer_without_running(
                    context,
                    events,
                    denied_result,
                    error_code="tool_not_allowed",
                    display=await _tool_display_payload(
                        self._registry,
                        context.tool_name,
                        arguments,
                        context=context,
                        result=denied_result,
                    ),
                    started_at=started_at,
                    started_perf=started_perf,
                )
            # A replacement skips canonical dispatch entirely. Check the same
            # authority first so neither hook can act on a forbidden call or
            # replace its authorization failure with a successful result.
            if self._extension_registry is not None:
                self._registry.authorize(context, arguments, allowed_tools)
            if dispatch.owner_tool_guard is not None:
                reason = await dispatch.owner_tool_guard(context)
                if reason is not None:
                    dispatch.request_turn_end(context.tool_call_id)
                    return await self._answer_without_running(
                        context,
                        events,
                        tool_failure("execution_paused", reason, retryable=False),
                        error_code="execution_paused",
                        display=_empty_tool_display_payload(),
                        started_at=started_at,
                        started_perf=started_perf,
                    )
            # Decision pipeline runs before the started event so the timeline
            # shows the effective (possibly modified) arguments. A deny or
            # replace short-circuits execution; a modify rewrites the input the
            # tool runs with and that tool_result hooks observe.
            effective_arguments = arguments
            result: JsonObject | None = None
            result_contract: ToolContract | None = None

            def validate_replacement(extension_name: str, candidate: Any) -> JsonObject | None:
                nonlocal result_contract
                # A hook replacement has no executing Tool. Retain the contract
                # that validated the replacement only when it is accepted.
                contract = self._result_contract(context.tool_name)
                validated = _validated_extension_tool_hook_result(
                    registry=self,
                    tool_name=context.tool_name,
                    extension_name=extension_name,
                    hook_name="tool_call",
                    result=candidate,
                    contract=contract,
                )
                if validated is not None:
                    result_contract = contract
                return validated

            if (
                self._extension_registry is not None
                and self._extension_registry.has_tool_call_handlers
            ):
                async with self._extension_hook_lock:
                    decision = await self._extension_registry.dispatch_tool_call(
                        self._hook_context(),
                        tool_name=context.tool_name,
                        tool_call_id=context.tool_call_id,
                        input=arguments,
                        validator=validate_replacement,
                    )

                effective_arguments = decision.effective_input
                if decision.deny_reason is not None:
                    _LOGGER.warning(
                        "Extension %r denied %s tool call: %s",
                        decision.deny_extension,
                        context.tool_name,
                        decision.deny_reason,
                    )
                    result = tool_failure(
                        "tool_call_denied",
                        f"Tool call denied by extension '{decision.deny_extension}': "
                        f"{decision.deny_reason}",
                    )
                elif decision.replacement is not None:
                    result = decision.replacement

            events.arguments = effective_arguments
            fingerprint = _tool_context_schema_fingerprint(self, context)
            started_display = await _tool_display_payload(
                self._registry,
                context.tool_name,
                effective_arguments,
                context=context,
            )
            await self._emit_started(
                context,
                events,
                display=started_display,
                fingerprint=fingerprint,
                started_at=started_at,
            )

            if result is None:
                result = await self._dispatch_with_failure_envelope(
                    context, effective_arguments, allowed_tools
                )
                result_contract = context.result_contract

            if (
                self._extension_registry is not None
                and self._extension_registry.has_tool_result_handlers
            ):
                was_successful = result.get("ok") is True
                result = await self._finish_result_hooks(
                    context, effective_arguments, result, result_contract
                )
                if was_successful and result.get("ok") is not True:
                    context._withhold_output()
            if result.get("ok") is True:
                context._commit_owned_effects()
            context._commit_worked_paths()

            # Media goes with failures too: a Tool attaches it for the Model to see,
            # such as a screenshot of what a failed input step left on screen.
            if context.result_media:
                self._tool_media[context.tool_call_id] = context.result_media
            # Capture before masking, including values found only in the display.
            result, completed_display = await self._protect_result(
                context,
                result,
                await _tool_display_payload(
                    self._registry,
                    context.tool_name,
                    effective_arguments,
                    context=context,
                    result=result,
                ),
            )
            timing = _timing_payload(self._run, context.tool_call_id, started_at, started_perf)
            self._tool_timings[context.tool_call_id] = timing
            self._tool_displays[context.tool_call_id] = completed_display
            error = result.get("error")
            error_code = error.get("code") if isinstance(error, dict) else None
            _LOGGER.debug(
                "Tool %s completed (run=%s call=%s schema=%s duration_ms=%s ok=%s error=%s)",
                context.tool_name,
                self._run.id,
                context.tool_call_id,
                fingerprint[:12],
                timing["duration_ms"],
                result.get("ok"),
                error_code,
            )
            # Return a completed result even when cancellation was requested so
            # a cooperatively terminating batch can still persist it. A forceful
            # Run cancellation persists only the siblings that finished; the
            # next Provider request repairs the missing Results from durable
            # Session evidence instead.
            self._emit_result(
                context,
                events,
                result,
                display=completed_display,
                timing=timing,
                fingerprint=fingerprint,
                error_code=error_code,
            )
            returned = True
            return result
        except Exception as error:
            # A hook or the bookkeeping around the handler raised. The call
            # still gets exactly one result, in its events and for the Model.
            if events.finished:
                raise
            return await self._answer_failed_dispatch(
                context, events, error, started_at, started_perf
            )
        finally:
            # Per-call cancel registry entries are scoped to a single dispatch.
            # Clearing on every exit path keeps the registry bounded and lets a
            # later call that re-uses the same id start from a clean slate.
            self._run.clear_tool_cancel(context.tool_call_id)
            dispatch.close_result_payloads(context.tool_call_id, keep=returned)

    async def _finish_result_hooks(
        self,
        context: ToolContext,
        arguments: JsonObject,
        result: JsonObject,
        result_contract: ToolContract | None,
    ) -> JsonObject:
        """Run the Extensions' tool_result hooks on a result the call produced.

        The call's work is done, so a Run cancel lets the hooks finish within a
        grace period and the result survives. A hook that outlasts it is
        cancelled and the call ends without a result.
        """
        registry = self._extension_registry
        assert registry is not None

        async def run_hooks() -> JsonObject:
            async with self._extension_hook_lock:
                return await registry.dispatch_tool_result(
                    self._hook_context(),
                    tool_name=context.tool_name,
                    tool_call_id=context.tool_call_id,
                    input=arguments,
                    result=result,
                    validator=lambda extension_name, candidate: (
                        _validated_extension_tool_hook_result(
                            registry=self,
                            tool_name=context.tool_name,
                            extension_name=extension_name,
                            hook_name="tool_result",
                            result=candidate,
                            contract=result_contract,
                        )
                    ),
                )

        hooks = asyncio.ensure_future(run_hooks())
        try:
            return await asyncio.shield(hooks)
        except asyncio.CancelledError:
            if not self._run.cancel_requested:
                hooks.cancel()
                raise
        try:
            async with asyncio.timeout(_RESULT_HOOK_CANCEL_GRACE_SECONDS):
                return await asyncio.shield(hooks)
        except TimeoutError:
            hooks.cancel()
            _LOGGER.warning(
                "Extension tool_result hooks outlasted the cancel of Run %s; "
                "Tool call %s ends without a result",
                self._run.id,
                context.tool_call_id,
            )
            raise asyncio.CancelledError from None

    async def reject(
        self,
        context: ToolContext,
        arguments: JsonObject,
        *,
        code: str,
        message: str,
        retryable: bool | None,
    ) -> JsonObject:
        """Answer a terminal refusal without dispatch, hooks or execution authority."""
        started_at = datetime.now(UTC)
        started_perf = time.perf_counter()
        # A builder can shorten or transform text. Mask before it sees the
        # arguments and keep Session context out of the rejected call's display.
        display = await _tool_display_payload(
            self._registry,
            context.tool_name,
            _leaving_call(self.secret_masker_for(context), arguments),
        )
        return await self._answer_without_running(
            context,
            _CallEvents(arguments),
            tool_failure(code, message, retryable=retryable),
            error_code=code,
            display=display,
            started_at=started_at,
            started_perf=started_perf,
        )

    async def _answer_without_running(
        self,
        context: ToolContext,
        events: _CallEvents,
        result: JsonObject,
        *,
        error_code: str,
        display: JsonObject,
        started_at: datetime,
        started_perf: float,
    ) -> JsonObject:
        """Emit the lifecycle of a call answered before any hook or handler ran."""
        timing = _timing_payload(self._run, context.tool_call_id, started_at, started_perf)
        fingerprint = _tool_context_schema_fingerprint(self, context)
        await self._emit_started(
            context, events, display=display, fingerprint=fingerprint, started_at=started_at
        )
        # Grants can change during admission. Project the stored display and
        # Result for the same recipient as the just-published started event.
        masker = self.secret_masker_for(context)
        result = _leaving_call(masker, result)
        display = _leaving_call(masker, display)
        self._tool_timings[context.tool_call_id] = timing
        self._tool_displays[context.tool_call_id] = display
        self._emit_result(
            context,
            events,
            result,
            display=display,
            timing=timing,
            fingerprint=fingerprint,
            error_code=error_code,
        )
        return result

    async def _answer_failed_dispatch(
        self,
        context: ToolContext,
        events: _CallEvents,
        error: Exception,
        started_at: datetime,
        started_perf: float,
    ) -> JsonObject:
        """Finish the lifecycle of a call whose hooks or bookkeeping raised."""
        context._withhold_output()
        result = tool_failure_for_exception(
            context.tool_name, error, model_name=context.model_tool_name()
        )
        try:
            display = await _tool_display_payload(
                self._registry,
                context.tool_name,
                events.arguments,
                context=context,
                result=result,
            )
        except Exception:
            display = _empty_tool_display_payload()
        result, display = await self._protect_result(context, result, display)
        fingerprint = _tool_context_schema_fingerprint(self, context)
        if not events.started:
            await self._emit_started(
                context, events, display=display, fingerprint=fingerprint, started_at=started_at
            )
        timing = _timing_payload(self._run, context.tool_call_id, started_at, started_perf)
        self._tool_timings[context.tool_call_id] = timing
        self._tool_displays[context.tool_call_id] = display
        self._emit_result(
            context,
            events,
            result,
            display=display,
            timing=timing,
            fingerprint=fingerprint,
            error_code=result["error"]["code"],
        )
        return result

    async def _emit_started(
        self,
        context: ToolContext,
        events: _CallEvents,
        *,
        display: JsonObject,
        fingerprint: str,
        started_at: datetime,
    ) -> None:
        async def admitted() -> None:
            await self._context.record_tool_started(
                context.tool_call_id, context.tool_name, format_canonical_timestamp(started_at)
            )
            masker = self.secret_masker_for(context)
            self._run.record_tool_call(
                context.tool_name, programmatic=self._parent_tool_call_id is not None
            )
            if context.tool_name == MEMORY_TOOL_NAME and not is_memory_read_action(
                events.arguments
            ):
                self._run.memory_write_called = True
            self._run.emit(
                TOOL_CALL_STARTED_EVENT,
                {
                    **self._call_identity(context),
                    "tool_call": {
                        "id": context.tool_call_id,
                        "index": context.tool_call_index,
                        "name": context.tool_name,
                        "arguments": _leaving_call(masker, events.arguments),
                    },
                    "display": _leaving_call(masker, display),
                    "schema_fingerprint": fingerprint,
                },
            )
            events.started = True

        # A Stop after the admission transaction cannot erase its count, but
        # still prevents entering the handler after this boundary settles.
        await settle_before_cancelling(admitted())
        self._run.raise_if_cancelled()

    def _emit_result(
        self,
        context: ToolContext,
        events: _CallEvents,
        result: JsonObject,
        *,
        display: JsonObject,
        timing: JsonObject,
        fingerprint: str,
        error_code: Any,
    ) -> None:
        self._run.emit(
            TOOL_CALL_RESULT_EVENT,
            {
                **self._call_identity(context),
                "tool_call": {
                    "id": context.tool_call_id,
                    "index": context.tool_call_index,
                    "name": context.tool_name,
                },
                "result": result,
                "display": display,
                "timing": timing,
                "schema_fingerprint": fingerprint,
                "error_code": error_code,
            },
        )
        events.finished = True

    def _declaring_message_id(self, tool_call_id: str) -> str | None:
        return (
            self._assistant_message_ids.get(tool_call_id)
            if self._assistant_message_ids is not None
            else self._assistant_message_id
        )

    def _call_identity(self, context: ToolContext) -> JsonObject:
        identity: JsonObject = {
            "assistant_message_id": self._declaring_message_id(context.tool_call_id)
        }
        if self._parent_tool_call_id is not None:
            identity.update(programmatic=True, parent_tool_call_id=self._parent_tool_call_id)
        return identity

    def take_media_for_call(self, tool_call_id: str, *, tool_message_id: str) -> list[JsonObject]:
        """Transfer in-memory media to the correlated request without retaining a cache."""
        return [
            {**media, "tool_call_id": tool_call_id, "tool_message_id": tool_message_id}
            for media in self._tool_media.pop(tool_call_id, [])
        ]

    def timing_for_call(self, tool_call_id: str) -> JsonObject | None:
        """Return measured timing for a completed tool call."""
        timing = self._tool_timings.get(tool_call_id)
        return dict(timing) if timing is not None else None

    def display_for_completed_call(self, tool_call_id: str) -> JsonObject | None:
        """Return the final presentation snapshot for a completed Tool call."""
        return self._tool_displays.get(tool_call_id)

    async def _dispatch_with_failure_envelope(
        self,
        context: ToolContext,
        arguments: JsonObject,
        allowed_tools: Sequence[str] | None,
    ) -> JsonObject:
        try:
            return await self._dispatch_with_current_registry_signature(
                context,
                arguments,
                allowed_tools,
            )
        except Exception as error:
            # The failure envelope replaces whatever the handler staged.
            context._withhold_output()
            self._context.discard_result_payloads(context.tool_call_id)
            return tool_failure_for_exception(
                context.tool_name, error, model_name=context.model_tool_name()
            )

    async def _dispatch_with_current_registry_signature(
        self,
        context: ToolContext,
        arguments: JsonObject,
        allowed_tools: Sequence[str] | None,
    ) -> JsonObject:
        run = self._run
        with measure(
            f"tool.{context.tool_name}",
            track=session_track(run.agent_id, run.session_id, run.project_id),
            name=context.tool_name,
            args={"run_id": run.id},
        ) as timer:
            try:
                result = await self._registry.dispatch(context, arguments, allowed_tools)
            except ToolNotFoundError:
                # A Model-invented Tool name must not create a metric of its own.
                timer.discard()
                raise
            return self.validate_result(context.tool_name, result, contract=context.result_contract)


def _leaving_call[T](masker: SecretMasker, value: T) -> T:
    """*value* as it leaves a call: Secret values masked, lone surrogates replaced.

    A Tool's text can hold a lone surrogate (a byte that was no UTF-8, read
    with ``surrogateescape``); UTF-8 cannot encode it for history or a Provider.
    """
    return without_lone_surrogates(masker.mask_value(value, include_keys=True))


def _safe_schema_fingerprint(registry: Any, tool_name: str) -> str:
    resolver = getattr(registry, "schema_fingerprint", None)
    if not callable(resolver):
        return ""
    try:
        return str(resolver(tool_name))
    except KeyError, ToolNotFoundError, ValueError:
        return ""


def _tool_context_schema_fingerprint(registry: Any, context: ToolContext) -> str:
    contract = context.input_contract
    if contract is not None:
        return contract.schema_fingerprint
    return _safe_schema_fingerprint(registry, context.tool_name)
