"""Tool definitions, registry, result envelopes, and execution scheduling."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
from collections.abc import Callable, Sequence
from functools import partial
from typing import Any, Literal

from core.extensions._callback_tasks import ExtensionTaskExitError, extension_task_context
from core.secrets._references import iter_strings
from core.secrets.agent_secrets import (
    EMPTY_MASKER,
    AgentSecrets,
    SecretMasker,
    SecretUseError,
)
from core.secrets.detection import detect_api_keys
from core.secrets.store import SecretStoreUnavailableError
from core.sessions import SessionAddress
from core.tools._tool_call_diagnostics import _checked_arguments, unknown_tool_message
from core.tools._tool_catalog import BUILTIN_TOOL_FAMILY_LABELS as BUILTIN_TOOL_FAMILY_LABELS
from core.tools._tool_catalog import _needs_its_name, _ToolCatalog
from core.tools._tool_context import (
    TOOL_ALLOWLIST_WILDCARD,
    ToolAuthorityUnavailableError,
    ToolCall,
    ToolCallCancelCheck,
    ToolCallCancelRegistrar,
    ToolCallResultPersistedRegistrar,
    ToolCancelCallback,
    ToolCancelCheckHook,
    ToolCancellationHook,
    ToolCancelRegistrationHook,
    ToolContext,
    ToolDeliveryReceipt,
    ToolDeliveryReceiptHook,
    ToolEmitHook,
    ToolExecutionConfig,
    ToolHandler,
    ToolLoadHook,
    ToolNoteHook,
    ToolResultPayloadHook,
    ToolResultPersistedCallback,
    ToolResultPersistedHook,
    ToolSkillActivationHook,
    ToolTurnEndHook,
    builtin_payload_owner,
)
from core.tools._tool_context import ToolApprovalCancelledError as ToolApprovalCancelledError
from core.tools._tool_context import ToolBackgroundTasks as ToolBackgroundTasks
from core.tools._tool_context import ToolPreflight as ToolPreflight
from core.tools._tool_context import ToolSecretCommitError as ToolSecretCommitError
from core.tools._tool_definitions import (
    DuplicateToolError,
    InvalidToolResultError,
    SessionToolUnavailableError,
    Tool,
    ToolDefinitionProfile,
    ToolDefinitionProfileContext,
    ToolDefinitionProfileResolver,
    ToolError,
    ToolFamily,
    ToolNotAllowedError,
    ToolNotFoundError,
    ToolReadinessPredicate,
    definition_change_announced,
    tool_is_ready,
    tool_summary,
)
from core.tools._tool_definitions import ToolCatalogRefresh as ToolCatalogRefresh
from core.tools._tool_display import (
    DEFAULT_TOOL_DISPLAY_MAX_CHARACTERS,
    MAX_TOOL_DISPLAY_SUMMARY_LENGTH,
    MAX_TOOL_DISPLAY_VALUE_LENGTH,
    TOOL_DISPLAY_FACT_UNITS,
    TOOL_DISPLAY_LINE_CHANGES,
    TOOL_DISPLAY_TOOLTIP_MODES,
    TOOL_DISPLAY_TRUNCATION_MODES,
    TOOL_DISPLAY_VALUE_KINDS,
    ToolDisplay,
    ToolDisplayDetailBuilder,
    ToolDisplayFactBuilder,
    ToolDisplayField,
    ToolDisplayPart,
    ToolDisplayPartBuilder,
    ToolSummaryBuilder,
    display_notice,
    display_plan,
    display_results,
    display_text,
    result_count_fact_builder,
    small_projection_inputs,
)
from core.tools._tool_display_projection import chat_display, display_payload
from core.tools._tool_display_projection import (
    project_secret_use_labels as project_secret_use_labels,
)
from core.tools._tool_execution import (
    DEFAULT_TOOL_CONCURRENCY_LIMIT as DEFAULT_TOOL_CONCURRENCY_LIMIT,
)
from core.tools._tool_execution import ToolBatch as ToolBatch
from core.tools._tool_execution import ToolExecutor as ToolExecutor
from core.tools._tool_prompt_blocks import ToolPromptBlockRegistry as ToolPromptBlockRegistry
from core.tools._tool_readiness import (
    current_sync_readiness,
    current_tool_readiness,
    tool_is_ready_async,
)
from core.tools._tool_results import (
    READ_MEDIA_ARTIFACT_KIND,
    TOOL_EXECUTION_ERROR_CODE,
    _error_text,
    is_tool_result_envelope,
    read_media_artifact,
    tool_failure,
    tool_failure_for_exception,
    tool_success,
    with_call_note,
)
from core.tools._tool_secrets import substitute_secrets
from core.tools._tool_workers import DEFAULT_TOOL_WORKER_LIMIT as DEFAULT_TOOL_WORKER_LIMIT
from core.tools._tool_workers import (
    _invoke_sync_tool_handler,
    _OffloadedToolHandler,
)
from core.tools._tool_workers import offload_tool_handler as offload_tool_handler
from core.tools._tool_workers import run_tool_worker as run_tool_worker
from core.tools.contracts import (
    ToolContract,
    ToolContractError,
    ignored_fields_note,
)
from core.tools.model_names import (
    EDIT_TOOL_NAMES,
    called_tool_name,
)
from core.utils.logging import get_logger

_LOGGER = get_logger("tools")

JsonObject = dict[str, Any]
type ToolScheduling = Literal["parallel", "file_change", "serial"]


class ToolRegistry(_ToolCatalog):
    """Register, filter, describe, and dispatch agent tools."""

    def __init__(self) -> None:
        super().__init__()
        # Resolves ``{{secret:NAME}}`` references in declared sink arguments.
        self._secrets: AgentSecrets | None = None
        self._generation_scope: Callable[[str], tuple[SessionAddress, bool] | None] | None = None

    def set_secrets(
        self,
        secrets: AgentSecrets | None,
        *,
        generation_scope: Callable[[str], tuple[SessionAddress, bool] | None] | None = None,
    ) -> None:
        """Use ``secrets`` to substitute references in the sink arguments of every Tool."""
        self._secrets = secrets
        self._generation_scope = generation_scope

    @property
    def secret_masker(self) -> SecretMasker:
        """Neutral masking for shared diagnostics without a receiving Session."""
        return self._secrets.masker if self._secrets is not None else EMPTY_MASKER

    def secret_masker_for(self, context: ToolContext) -> SecretMasker:
        """Project Tool output using the receiving Session's current Secret grants."""
        if self._secrets is None:
            return self.secret_masker
        return self._secrets.masker_for(
            SessionAddress(context.project_id, context.agent_id, context.session_id),
            passed_only=context.subagent_session,
        )

    async def capture_output_secrets(self, context: ToolContext, value: Any) -> SecretMasker:
        """Capture new API keys before Chat publishes a Tool result or its display."""

        def scan() -> list[tuple[str, str]]:
            return [
                (key.name, key.value)
                for text in iter_strings(value, include_keys=True)
                for key in detect_api_keys(text)
            ]

        candidates = scan() if small_projection_inputs(value) else await run_tool_worker(scan)
        if not candidates:
            return EMPTY_MASKER
        if self._secrets is None:
            raise SecretStoreUnavailableError("Secret storage is unavailable.")
        references = await self._secrets.run_async(
            self._secrets.capture_api_keys,
            SessionAddress(context.project_id, context.agent_id, context.session_id),
            candidates,
            source="tool",
            passed_only=context.subagent_session,
            resolve_scope=partial(self._generation_scope, context.session_generation_id)
            if self._generation_scope is not None and context.session_generation_id is not None
            else None,
        )
        return SecretMasker(references)

    def display_for_call(
        self,
        name: str,
        arguments: Any,
        *,
        context: ToolContext | None = None,
        result: JsonObject | None = None,
    ) -> JsonObject:
        """Return display metadata for a concrete tool invocation."""
        return display_payload(self, self.get(name).display, arguments, context, result)

    async def display_for_chat(
        self,
        name: str,
        arguments: Any,
        *,
        context: ToolContext | None = None,
        result: JsonObject | None = None,
    ) -> JsonObject:
        """Render optional callbacks and path inspection without blocking the chat loop."""
        return await chat_display(self, self.get(name), arguments, context=context, result=result)

    def target_name(self, name: str, arguments: Any) -> str | None:
        """Return the Tool that handles a call, looking through a proxy.

        ``None`` for an unknown Tool and for a proxy without a known target.
        """
        tool = self._tools.get(name)
        if tool is None or tool.scheduling_target is None:
            return tool.name if tool is not None else None
        target = tool.scheduling_target(arguments)
        if target is None:
            return None
        tool = self._tools.get(called_tool_name(target, self._tools, registered=self._tools))
        return tool.name if tool is not None and tool.scheduling_target is None else None

    def scheduling_policy(self, name: str, arguments: Any) -> ToolScheduling | None:
        """Resolve the handler's policy, including calls through a proxy.

        An unknown direct call has no handler and never splits a group.
        A proxy without a known target keeps its serial fallback.
        """
        if name not in self._tools:
            return None
        target = self.target_name(name, arguments)
        if target is None or not self._tools[target].parallel_safe:
            return "serial"
        return "file_change" if target in EDIT_TOOL_NAMES else "parallel"

    def validate_result(
        self, name: str, result: Any, *, contract: ToolContract | None = None
    ) -> JsonObject:
        """Validate against the executing Tool's contract when a call retained it."""
        if not isinstance(result, dict):
            raise InvalidToolResultError(f"Tool handler must return a JSON object: {name}")
        if not is_tool_result_envelope(result):
            raise InvalidToolResultError(
                f"Tool handler must return a valid result envelope: {name}"
            )
        if result["ok"]:
            try:
                (contract or self.get(name).contract).validate_success_data(result["data"])
            except ValueError as error:
                raise InvalidToolResultError(
                    f"Tool result violates its contract: {name}: {error}"
                ) from None
        if small_projection_inputs(result, max_characters=None):
            return result
        try:
            json.dumps(
                result,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError, OverflowError) as error:
            raise InvalidToolResultError(
                f"Tool result is not JSON-serializable: {name}: {error}"
            ) from None
        return result

    def authorize(
        self,
        context: ToolContext,
        arguments: JsonObject,
        allowed_tools: Sequence[str] | None = None,
    ) -> Tool:
        """Resolve a call's Tool and enforce its existing dispatch authority.

        Chat checks this before Extension hooks, which can replace a call without
        running its handler. Dispatch checks again after those asynchronous hooks
        so a changed registration cannot inherit the earlier Tool's authority.
        """
        try:
            tool = self.get(context.tool_name)
        except ToolNotFoundError:
            raise ToolNotFoundError(
                unknown_tool_message(self, context, allowed_tools, arguments)
            ) from None
        if context.ssh_directory is not None and not tool.supports_ssh_working_directory:
            raise ToolNotAllowedError(
                f"{context.model_tool_name()} is unavailable in an SSH working directory."
            )
        context._retain_result_contract(tool.contract)
        context._retain_dispatch_allowlist(allowed_tools)
        if tool.session_scoped and context.tool_name not in context.session_tool_grants:
            raise SessionToolUnavailableError(f"Session tool unavailable: {context.tool_name}.")
        if _needs_its_name(tool, allowed_tools) or not self._is_allowed(
            context.tool_name, allowed_tools, internal=tool.internal
        ):
            raise ToolNotAllowedError(f"Tool not allowed: {context.model_tool_name()}.")
        denial = context.tool_denial(context.tool_name)
        if denial is not None:
            raise ToolNotAllowedError(denial)
        if tool.catalog_refresh is not None and (
            context.offered_tools is not None or context.catalog_allowed_tools is not None
        ):
            if context.programmatic:
                raise ToolNotAllowedError(
                    f"{tool.name} is an app. Find the action with tools.load_tools(query=...), "
                    "then use tools.call(name, arguments)."
                )
            raise ToolNotAllowedError(
                f"{tool.name} is an app. Search for the action with load_tools, "
                "then use call_tool with the returned Tool name."
            )
        return tool

    async def dispatch(
        self,
        context: ToolContext,
        arguments: JsonObject,
        allowed_tools: Sequence[str] | None = None,
    ) -> JsonObject:
        """Execute a registered allowed tool through an async interface."""
        tool = self.authorize(context, arguments, allowed_tools)
        # Readiness safety net: dispatch is not list-filtered, so a prompt built
        # moments before the credential vanished could still request a now
        # not-ready tool. Re-evaluate live and return a clean failure envelope
        # instead of running the handler (no exception, so the model just gets a
        # normal failed result naming the cause).
        if tool.ready is not None:
            if not await tool_is_ready_async(tool, fresh=True):
                return self._readiness_failure(tool, context)
            self._require_current(context, tool, arguments, allowed_tools)

        live_call = context._weak_call()

        def recheck_authority() -> None:
            context = live_call()
            self._require_current(context, tool, arguments, allowed_tools)
            if tool.ready is not None:
                if not current_sync_readiness(tool):
                    raise ToolAuthorityUnavailableError(self._readiness_failure(tool, context))
                self._require_current(context, tool, arguments, allowed_tools)

        async def recheck_authority_async() -> None:
            unavailable = await self._authorize_prepared(
                live_call(), tool, arguments, allowed_tools
            )
            if unavailable is not None:
                raise ToolAuthorityUnavailableError(unavailable)

        contract = context.input_contract or tool.contract
        if tool.extension is not None and (
            tool.argument_normalizer is not None or tool.contextual_argument_normalizer is not None
        ):
            from core.extensions._callbacks import (
                ExtensionCallbackBusyError,
                invoke_isolated_handler,
                on_extension_worker,
            )

            def normalize_if_current() -> tuple[Any, tuple[str, ...]]:
                self._require_current(context, tool, arguments, allowed_tools)
                return _checked_arguments(tool, contract, arguments, context)

            try:
                if on_extension_worker(tool.extension):
                    normalized_arguments, ignored = normalize_if_current()
                else:
                    normalized_arguments, ignored = await invoke_isolated_handler(
                        normalize_if_current,
                        extension_name=tool.extension,
                        description="Tool argument normalizer",
                        before_sync_handler=recheck_authority_async,
                        # A contextual normalizer may retain or update the real ToolContext.
                        settle_on_cancel=tool.contextual_argument_normalizer is not None,
                    )
                await recheck_authority_async()
            except ExtensionCallbackBusyError as error:
                return tool_failure(
                    "tool_not_ready",
                    f"{context.model_tool_name()} was not run: {error}.",
                    retryable=True,
                )
            except ToolAuthorityUnavailableError as error:
                return error.result
        else:
            normalized_arguments, ignored = _checked_arguments(tool, contract, arguments, context)
        object.__setattr__(context, "public_arguments", copy.deepcopy(normalized_arguments))
        note = ignored_fields_note(context.model_tool_name(), ignored) if ignored else None
        object.__setattr__(context, "ignored_fields_note", note)

        object.__setattr__(context, "authority_recheck", recheck_authority)
        object.__setattr__(context, "_async_authority_recheck", recheck_authority_async)
        object.__setattr__(context, "_output_secret_masker", self.secret_masker_for)
        if tool.preflight is not None:
            await tool.preflight(context, normalized_arguments)
            if unavailable := await self._authorize_prepared(
                context, tool, arguments, allowed_tools
            ):
                return unavailable
        if tool.secret_sinks and self._secrets is not None:
            try:
                normalized_arguments, unavailable = await substitute_secrets(
                    self, context, tool, normalized_arguments, allowed_tools
                )
            except SecretUseError as error:
                return tool_failure(
                    "secret_unavailable",
                    f"{context.model_tool_name(tool.name)} was not run: {error}",
                )
            # A Secret Source can wait for a password manager while live Run
            # authority or the registered Tool changes. Prepared values belong
            # only to this exact handler, and preparation grants no authority.
            if unavailable is not None:
                return unavailable

        handler = tool.handler
        offloaded = isinstance(handler, _OffloadedToolHandler)
        if isinstance(handler, _OffloadedToolHandler):
            handler = handler.__wrapped__

        loop = asyncio.get_running_loop()
        worker_owner = (
            tool.extension if offloaded or not inspect.iscoroutinefunction(handler) else None
        )
        entered = False

        def invoke() -> Any:
            nonlocal entered
            # Blocking handlers may wait for worker admission after preparation.
            # Check on that worker before entering their actual implementation.
            if offloaded or worker_owner is not None:
                if worker_owner is None:
                    # Once the built-in worker is admitted, settlement covers
                    # revalidation as well as the handler itself.
                    asyncio.run_coroutine_threadsafe(
                        context.revalidate_permissions(enforce_cancel=False), loop
                    ).result()
                self._require_current(context, tool, arguments, allowed_tools)
            entered = True
            with extension_task_context(tool.extension):
                return _invoke_sync_tool_handler(handler, context, normalized_arguments)

        # From here on the handler runs: only a ToolContractError it raises
        # still means nothing happened; any other exception leaves the call's
        # effects unknown (``tool_failure_for_exception``).
        try:
            with extension_task_context(tool.extension):
                if worker_owner is not None:
                    from core.extensions._callbacks import (
                        ExtensionCallbackBusyError,
                        invoke_isolated_handler,
                    )

                    try:
                        result = await invoke_isolated_handler(
                            invoke,
                            extension_name=worker_owner,
                            description="Tool handler",
                            settle_on_cancel=True,
                            before_sync_handler=partial(
                                context.revalidate_permissions, enforce_cancel=False
                            ),
                        )
                    except ExtensionCallbackBusyError as error:
                        if entered:
                            raise
                        return tool_failure(
                            "tool_not_ready",
                            f"{context.model_tool_name()} was not run: {error}.",
                            retryable=True,
                        )
                elif offloaded:
                    result = await run_tool_worker(invoke)
                else:
                    await context.revalidate_permissions(enforce_cancel=False)
                    result = invoke()
                if inspect.isawaitable(result):
                    result = await result
        except ToolAuthorityUnavailableError as error:
            if entered:
                raise
            return error.result
        except (SystemExit, ExtensionTaskExitError) as error:
            # A library using sys.exit() fails this call even on the serving loop.
            raise RuntimeError("SystemExit") from error
        except ToolContractError as error:
            if note is None:
                raise
            raise ToolContractError(f"{_error_text(error)}\n{note}") from error
        result = self.validate_result(context.tool_name, result, contract=tool.contract)
        if note is None:
            return result
        annotated = with_call_note(result, note)
        context._retain_result_contract(tool.contract.for_annotated_result(result, annotated))
        return annotated

    def _require_current(
        self,
        context: ToolContext,
        tool: Tool,
        arguments: JsonObject,
        allowed_tools: Sequence[str] | None,
    ) -> None:
        current = self.authorize(context, arguments, allowed_tools)
        if current._dispatch_identity is not tool._dispatch_identity:
            raise ToolNotAllowedError(f"Tool not allowed: {context.model_tool_name()}.")

    async def _authorize_prepared(
        self,
        context: ToolContext,
        tool: Tool,
        arguments: JsonObject,
        allowed_tools: Sequence[str] | None,
    ) -> JsonObject | None:
        self._require_current(context, tool, arguments, allowed_tools)
        if tool.ready is None:
            return None
        if not await tool_is_ready_async(tool, fresh=True):
            return self._readiness_failure(tool, context)
        self._require_current(context, tool, arguments, allowed_tools)
        return None

    @staticmethod
    def _readiness_failure(tool: Tool, context: ToolContext) -> JsonObject:
        return tool_failure(
            "tool_not_ready",
            tool.readiness_hint
            or f"tool '{context.model_tool_name(tool.name)}' is not available: "
            "its extension is not configured",
            retryable=tool.readiness_retryable,
        )


__all__ = [
    "DEFAULT_TOOL_CONCURRENCY_LIMIT",
    "DuplicateToolError",
    "JsonObject",
    "SessionToolUnavailableError",
    "TOOL_ALLOWLIST_WILDCARD",
    "TOOL_EXECUTION_ERROR_CODE",
    "Tool",
    "ToolCall",
    "ToolCancelCallback",
    "ToolCancelCheckHook",
    "ToolCancelRegistrationHook",
    "ToolCancellationHook",
    "ToolContext",
    "ToolEmitHook",
    "ToolError",
    "ToolBatch",
    "ToolExecutionConfig",
    "ToolExecutor",
    "ToolHandler",
    "ToolLoadHook",
    "ToolNoteHook",
    "ToolNotAllowedError",
    "ToolNotFoundError",
    "ToolPromptBlockRegistry",
    "ToolReadinessPredicate",
    "ToolRegistry",
    "ToolScheduling",
    "current_tool_readiness",
    "definition_change_announced",
    "READ_MEDIA_ARTIFACT_KIND",
    "is_tool_result_envelope",
    "read_media_artifact",
    "tool_failure",
    "tool_failure_for_exception",
    "tool_is_ready",
    "tool_summary",
    "tool_success",
    "ToolCallCancelCheck",
    "ToolCallCancelRegistrar",
    "ToolCallResultPersistedRegistrar",
    "ToolDeliveryReceipt",
    "ToolDeliveryReceiptHook",
    "ToolResultPayloadHook",
    "ToolResultPersistedCallback",
    "ToolResultPersistedHook",
    "ToolSkillActivationHook",
    "ToolTurnEndHook",
    "builtin_payload_owner",
    "InvalidToolResultError",
    "ToolDefinitionProfile",
    "ToolDefinitionProfileContext",
    "ToolDefinitionProfileResolver",
    "ToolFamily",
    "DEFAULT_TOOL_DISPLAY_MAX_CHARACTERS",
    "MAX_TOOL_DISPLAY_SUMMARY_LENGTH",
    "MAX_TOOL_DISPLAY_VALUE_LENGTH",
    "TOOL_DISPLAY_FACT_UNITS",
    "TOOL_DISPLAY_LINE_CHANGES",
    "TOOL_DISPLAY_TOOLTIP_MODES",
    "TOOL_DISPLAY_TRUNCATION_MODES",
    "TOOL_DISPLAY_VALUE_KINDS",
    "ToolDisplay",
    "ToolDisplayDetailBuilder",
    "ToolDisplayFactBuilder",
    "ToolDisplayField",
    "ToolDisplayPart",
    "ToolDisplayPartBuilder",
    "ToolSummaryBuilder",
    "display_notice",
    "display_plan",
    "display_results",
    "display_text",
    "result_count_fact_builder",
]
