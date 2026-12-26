"""Tool definitions, registry, result envelopes, and execution scheduling."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import re
from collections.abc import Callable, Mapping, Sequence
from difflib import SequenceMatcher
from functools import partial
from typing import Any, Literal, cast

from core.extensions._callback_tasks import ExtensionTaskExitError, extension_task_context
from core.secrets._references import REDACTED, iter_strings
from core.secrets.agent_secrets import (
    EMPTY_MASKER,
    AgentSecrets,
    SecretMasker,
    SecretUse,
    SecretUseError,
    SinkClass,
    describe_uses,
    has_reference_or_escape,
)
from core.secrets.detection import detect_api_keys
from core.secrets.store import SecretStoreUnavailableError
from core.sessions import SessionAddress
from core.tools._tool_context import (
    TOOL_ALLOWLIST_WILDCARD,
    ToolApprovalCancelledError,
    ToolAuthorityUnavailableError,
    ToolBackgroundTasks,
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
    ToolPreflight,
    ToolResultPayloadHook,
    ToolResultPersistedCallback,
    ToolResultPersistedHook,
    ToolSecretCommitError,
    ToolSkillActivationHook,
    ToolTurnEndHook,
    builtin_payload_owner,
)
from core.tools._tool_definitions import (
    DuplicateToolError,
    InvalidToolResultError,
    SessionToolUnavailableError,
    Tool,
    ToolCatalogRefresh,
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
    builtin_display_mode,
    display_notice,
    display_plan,
    display_results,
    display_text,
    result_count_fact_builder,
    small_projection_inputs,
)
from core.tools._tool_display_workers import observe_display
from core.tools._tool_execution import (
    DEFAULT_TOOL_CONCURRENCY_LIMIT as DEFAULT_TOOL_CONCURRENCY_LIMIT,
)
from core.tools._tool_execution import ToolBatch as ToolBatch
from core.tools._tool_execution import ToolExecutor as ToolExecutor
from core.tools._tool_prompt_blocks import ToolPromptBlockRegistry as ToolPromptBlockRegistry
from core.tools._tool_readiness import (
    current_ready_tools,
    current_sync_readiness,
    current_tool_readiness,
    ready_tools,
    retire_tool_readiness,
    tool_is_ready_async,
)
from core.tools._tool_results import (
    READ_MEDIA_ARTIFACT_KIND,
    TOOL_EXECUTION_ERROR_CODE,
    _cause_text,
    _error_text,
    is_tool_result_envelope,
    read_media_artifact,
    tool_failure,
    tool_failure_for_exception,
    tool_success,
    with_call_note,
)
from core.tools._tool_workers import DEFAULT_TOOL_WORKER_LIMIT as DEFAULT_TOOL_WORKER_LIMIT
from core.tools._tool_workers import (
    _invoke_sync_tool_handler,
    _OffloadedToolHandler,
)
from core.tools._tool_workers import offload_tool_handler as offload_tool_handler
from core.tools._tool_workers import run_tool_worker as run_tool_worker
from core.tools.availability import (
    TOOL_ACTIVATION_CONFIGURABLE,
    TOOL_CONSTRAINT_LIVE_CALL,
)
from core.tools.contracts import (
    ToolContract,
    ToolContractError,
    compile_tool_contract,
    declared_parameters,
    ignored_fields_note,
)
from core.tools.model_names import (
    EDIT_TOOL_NAMES,
    called_tool_name,
    model_tool_name,
    reserved_model_name,
)
from core.utils.logging import get_logger
from core.utils.workers import OwnerWorkerPools

_LOGGER = get_logger("tools")
_PROFILE_WORKERS = OwnerWorkerPools[int](name="tool-definition-profile", max_workers=1)
BUILTIN_TOOL_FAMILY_LABELS = {
    "files": "Files",
    "execution": "Execution",
    "web": "Web",
    "sessions": "Sessions & Agents",
    "planning": "Planning",
    "phone": "Android",
    "skills": "Skills",
    "media": "Media",
    "vbot": "vBot",
    "live": "Live voice",
}

JsonObject = dict[str, Any]
type ToolScheduling = Literal["parallel", "file_change", "serial"]


def _arguments_fit(contract: ToolContract, arguments: Any) -> bool:
    """Return whether ``arguments`` read as a call of the Tool with ``contract``.

    Every field is one of its parameters, every required one is present, and a
    value of a parameter with fixed values, such as ``action``, is one of them.
    """
    if not isinstance(arguments, dict) or not arguments:
        return False
    properties = contract.input_schema.get("properties")
    if not isinstance(properties, dict) or not arguments.keys() <= properties.keys():
        return False
    required = contract.input_schema.get("required", ())
    if not set(required) <= arguments.keys():
        return False
    return all(
        not isinstance(properties[field], dict)
        or "enum" not in properties[field]
        or value in properties[field]["enum"]
        for field, value in arguments.items()
    )


# Characters of tool-call markup (``<function=x>``, ``parameter="y"``) that no
# Tool or parameter name contains; a Provider's parser leaves them in a call it
# split wrongly.
_CALL_MARKUP = re.compile(r'[<>="]')
_DAMAGED_NAME = re.compile(r'[<>="\s]')
_NAME_SEPARATORS = re.compile(r"[\W_]+")


def _call_damage(name: str, arguments: Any) -> str:
    """Say what a call to an unknown Tool shows of damage in transit, or return "".

    A Provider's parser that splits the Model's tool-call markup wrongly leaves a
    garbled name, often with no arguments at all, or markup in the names. A call
    without arguments can also be meant that way, so only the Agent can tell.
    """
    if not isinstance(arguments, dict) or not arguments:
        return (
            "the call arrived with no arguments at all. If you sent some, the call was "
            "garbled on the way: send the complete call again."
        )
    if _DAMAGED_NAME.search(name):
        where = "its Tool name"
    else:
        key = next((key for key in arguments if _CALL_MARKUP.search(key)), None)
        if key is None:
            return ""
        where = f'the argument name "{key}"'
    return (
        f"the call arrived with tool-call markup in {where}, so it was garbled on the way. "
        "Send the complete call again."
    )


def _spelling(name: str) -> str:
    return _NAME_SEPARATORS.sub("", name).casefold()


def _closest_tool_name(name: str, candidates: Sequence[str]) -> str | None:
    """Return the candidate that ``name`` clearly resembles most, else None.

    Clearly: at least half alike and well ahead of the next candidate, so a
    garbled ``powerhellsparameter`` names ``powershell`` while ``swarm`` names
    none of the ``swarm_*`` Tools.
    """
    damaged = _DAMAGED_NAME.search(name)
    key = _spelling(name[: damaged.start()] if damaged else name)
    if not key:
        return None
    scores = sorted(
        (
            (SequenceMatcher(None, key, _spelling(candidate)).ratio(), candidate)
            for candidate in candidates
        ),
        reverse=True,
    )
    if not scores or scores[0][0] < 0.5:
        return None
    if len(scores) > 1 and scores[0][0] - scores[1][0] < 0.1:
        return None
    return scores[0][1]


def _checked_arguments(
    tool: Tool, contract: ToolContract, arguments: Any, context: ToolContext | None = None
) -> tuple[Any, tuple[str, ...]]:
    """Return the arguments the handler receives, or refuse the call before it runs.

    Also returns the unknown fields the call runs without, which its result
    names as without effect (``ToolContract.drop_inert_fields``); a refused call
    names them as unknown, since it ran without anything. Whatever argument
    repair and validation raise refuses the call as a ``ToolContractError``,
    because nothing has run yet. A call refused that arrived as ``{}`` lost its
    arguments on the way and is told so. A repair that crashes for another
    reason than a ``ValueError`` is a defect and is logged.
    """
    received = arguments
    display_name = context.model_tool_name(tool.name) if context else model_tool_name(tool.name)
    ignored: tuple[str, ...] = ()
    try:
        if tool.coerce_arguments:
            # A call sent as one name/value pair reaches the owner as that field.
            arguments = contract.read_name_value_pair(
                arguments, unadvertised=tool.unadvertised_parameters or {}
            )
        if context is not None and tool.contextual_argument_normalizer is not None:
            arguments = tool.contextual_argument_normalizer(context, copy.deepcopy(arguments))
        elif tool.argument_normalizer is not None:
            arguments = tool.argument_normalizer(copy.deepcopy(arguments))
        if (
            tool.coerce_arguments
            and not tool.handler_validates_arguments
            and not tool.unadvertised_parameters
            and contract.accepts_without_repair(arguments)
        ):
            return copy.deepcopy(arguments), ()
        normalized = contract.normalize_arguments(arguments) if tool.coerce_arguments else arguments
        if not tool.handler_validates_arguments:
            unadvertised = tool.unadvertised_parameters
            # Parameters a Model request's definition left out are never ignored.
            withheld = (
                ()
                if contract is tool.contract
                else declared_parameters(tool.contract.input_schema)[0]
            )
            normalized, ignored = contract.validate_with_inert_fields(
                normalized, unadvertised=unadvertised, withheld=withheld, display_name=display_name
            )
    except ValueError as error:  # ToolContractError included
        if isinstance(received, dict) and not received:
            raise ToolContractError(
                contract.no_arguments_message(display_name=display_name)
            ) from error
        if isinstance(error, ToolContractError):
            raise
        raise ToolContractError(_error_text(error)) from error
    except (Exception, SystemExit, asyncio.CancelledError) as error:
        if isinstance(error, asyncio.CancelledError) and tool.extension is None:
            raise
        _LOGGER.error("Tool %s argument repair crashed unexpectedly", tool.name, exc_info=error)
        cause = _cause_text(error)
        raise ToolContractError(f"{display_name} was not run: {cause}") from error
    return normalized, ignored


def _detail_blocks(
    context: ToolContext | None,
    result: JsonObject | None,
    built: Sequence[JsonObject],
    *,
    recorded_first: bool,
) -> list[JsonObject]:
    """Combine execution-time detail blocks with those built from the final result.

    A failed call without an error notice, such as one rejected before its
    handler ran, shows the result's error message.
    """
    recorded = copy.deepcopy(context.presentation_details) if context is not None else []
    blocks = [*recorded, *built] if recorded_first else [*built, *recorded]
    error = result.get("error") if isinstance(result, dict) and result.get("ok") is False else None
    message = error.get("message") if isinstance(error, dict) else None
    if (
        isinstance(message, str)
        and message.strip()
        and not any(block["type"] == "notice" and block["level"] == "error" for block in blocks)
    ):
        blocks.append(display_notice("error", message))
    return blocks


def project_secret_use_labels(labels: Sequence[str], masker: SecretMasker) -> list[str]:
    """Project the typed `NAME.field (sink)` display labels for the recipient."""
    shown = []
    for label in labels:
        path, _, sink = label.partition(" ")
        name, _, field = path.partition(".")
        shown.append(
            label if masker.allows_reference(name, field or None) else f"{REDACTED} {sink}"
        )
    return shown


def _needs_its_name(tool: Tool, allowed_tools: Sequence[str] | None) -> bool:
    """Return whether an allowlist misses a Live Tool, which only its exact name allows.

    The unfiltered definition and dispatch paths never reach a Live Tool; the
    resolver lists it only for the Agents of a Live call (``live_call``).
    """
    return TOOL_CONSTRAINT_LIVE_CALL in tool.constraints and tool.name not in (allowed_tools or ())


class ToolRegistry:
    """Register, filter, describe, and dispatch agent tools."""

    def __init__(self) -> None:
        # Prompt assembly reads the registry from worker threads while the loop
        # registers Extension and MCP Tools. Mutations therefore publish a new
        # dict instead of changing the current one, so a reader iterating a
        # snapshot never sees it change size.
        self._tools: dict[str, Tool] = {}
        self.revision = 0
        self._change_listeners: tuple[Callable[[], None], ...] = ()
        self._families: dict[str, ToolFamily] = {
            family_id: ToolFamily(id=family_id, label=label)
            for family_id, label in BUILTIN_TOOL_FAMILY_LABELS.items()
        }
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

    def register(
        self,
        name: str,
        description: str,
        parameters: JsonObject,
        handler: ToolHandler,
        *,
        summary: str | None = None,
        internal: bool = False,
        deferred: bool = False,
        catalog_refresh: ToolCatalogRefresh | None = None,
        background_tasks: ToolBackgroundTasks | None = None,
        search_kind: str = "tool",
        search_terms: str = "",
        session_scoped: bool = False,
        catalog_visible: bool = True,
        family: str | None = None,
        activation: str = TOOL_ACTIVATION_CONFIGURABLE,
        activation_source: str | Sequence[str] | None = None,
        legacy_opt_in: bool = False,
        constraints: Sequence[str] = (),
        display: ToolDisplay | None = None,
        ready: ToolReadinessPredicate | None = None,
        readiness_hint: str | None = None,
        readiness_retryable: bool = False,
        extension: str | None = None,
        result_schema: JsonObject | None = None,
        parallel_safe: bool = True,
        scheduling_target: Callable[[Any], str | None] | None = None,
        open_input_schema: bool = False,
        unadvertised_parameters: JsonObject | None = None,
        handler_validates_arguments: bool = False,
        coerce_arguments: bool = True,
        argument_normalizer: Callable[[Any], Any] | None = None,
        contextual_argument_normalizer: Callable[[ToolContext, Any], Any] | None = None,
        definition_profile_resolver: ToolDefinitionProfileResolver | None = None,
        announce_changes: Sequence[str] = (),
        secret_sinks: Mapping[str, str] | None = None,
        preflight: ToolPreflight | None = None,
        defer_secret_consumption: bool = False,
    ) -> Tool:
        """Register a tool and return its immutable definition.

        ``ready`` is an optional zero-arg readiness predicate (see :class:`Tool`):
        a not-ready tool stays registered but is filtered out of the model-facing
        surfaces and returns a failure envelope on a direct dispatch.
        ``readiness_hint`` is optional English text explaining the readiness
        precondition (surfaced by ``tool.list``) and ``readiness_retryable``
        whether the not-ready failure is transient; ``extension`` names the owning
        extension (``None`` for a built-in), set at extension-tool apply time.
        ``announce_changes`` names the parts of the definition whose change
        reaches a Session that already knows the Tool (see :class:`Tool`).
        ``summary`` is the optional one-sentence, Model-facing text that lists
        the Tool where its full definition is not shown (:func:`tool_summary`).
        """
        family_definition = None
        if family is not None:
            family_definition = self._families.get(family)
            if family_definition is None:
                raise ValueError(f"Tool family is not registered: {family}")
        self._validate_tool(
            name,
            description,
            parameters,
            handler,
            display,
            ready,
            definition_profile_resolver,
        )
        if name in self._tools or reserved_model_name(name):
            # A reserved name is how the Model already sees another Tool.
            raise DuplicateToolError(f"Tool already registered: {name}")
        tool = Tool(
            name=name,
            description=description,
            parameters=parameters,
            handler=handler,
            preflight=preflight,
            defer_secret_consumption=defer_secret_consumption,
            result_schema=result_schema,
            summary=summary,
            internal=internal,
            deferred=deferred,
            catalog_refresh=catalog_refresh,
            background_tasks=background_tasks,
            search_kind=search_kind,
            search_terms=search_terms,
            session_scoped=session_scoped,
            catalog_visible=catalog_visible,
            family=family,
            family_label=family_definition.label if family_definition is not None else None,
            activation=activation,
            activation_source=(
                activation_source
                if activation_source is None or isinstance(activation_source, str)
                else tuple(activation_source)
            ),
            legacy_opt_in=legacy_opt_in,
            constraints=tuple(dict.fromkeys(constraints)),
            display=display or ToolDisplay(),
            ready=ready,
            readiness_hint=readiness_hint,
            readiness_retryable=readiness_retryable,
            extension=extension,
            parallel_safe=parallel_safe,
            scheduling_target=scheduling_target,
            open_input_schema=open_input_schema,
            unadvertised_parameters=unadvertised_parameters,
            handler_validates_arguments=handler_validates_arguments,
            coerce_arguments=coerce_arguments,
            argument_normalizer=argument_normalizer,
            contextual_argument_normalizer=contextual_argument_normalizer,
            definition_profile_resolver=definition_profile_resolver,
            # Tool validates and normalizes the entries into a tuple.
            announce_changes=cast(tuple[str, ...], announce_changes),
            secret_sinks=dict(secret_sinks or {}),
        )
        self._tools = {**self._tools, name: tool}
        self._changed()
        return tool

    def add_change_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` after every change of the registered Tools; return the remover.

        It runs synchronously inside the registering call, so a Tool it reacts to
        cannot reach an Agent first. A failing listener is logged and never fails
        the registration.
        """
        self._change_listeners = (*self._change_listeners, listener)

        def remove() -> None:
            self._change_listeners = tuple(
                item for item in self._change_listeners if item is not listener
            )

        return remove

    def _changed(self) -> None:
        self.revision += 1
        for listener in self._change_listeners:
            try:
                listener()
            except Exception:
                _LOGGER.exception("A Tool registry change listener failed")

    def register_family(
        self,
        family_id: str,
        label: str,
        *,
        extension: str | None = None,
    ) -> ToolFamily:
        """Register presentation metadata for Tools that share one family."""
        family = ToolFamily(id=family_id, label=label, extension=extension)
        if family.id in self._families:
            raise ValueError(f"Tool family already registered: {family.id}")
        self._families = {**self._families, family.id: family}
        return family

    def unregister_family(self, family_id: str, *, extension: str | None = None) -> None:
        """Remove an Extension-owned family after its Tools are removed."""
        if extension is None:
            return
        family = self._families.get(family_id)
        if family is None or family.extension != extension:
            return
        if any(tool.family == family_id for tool in self._tools.values()):
            return
        self._families = {key: value for key, value in self._families.items() if key != family_id}

    def get_family(self, family_id: str) -> ToolFamily:
        """Return one registered family definition."""
        try:
            return self._families[family_id]
        except KeyError:
            raise ValueError(f"Tool family not found: {family_id}") from None

    def display_for_call(
        self,
        name: str,
        arguments: Any,
        *,
        context: ToolContext | None = None,
        result: JsonObject | None = None,
    ) -> JsonObject:
        """Return display metadata for a concrete tool invocation."""
        return self._display_payload(self.get(name).display, arguments, context, result)

    async def display_for_chat(
        self,
        name: str,
        arguments: Any,
        *,
        context: ToolContext | None = None,
        result: JsonObject | None = None,
    ) -> JsonObject:
        """Render optional callbacks and path inspection without blocking the chat loop."""
        tool = self.get(name)
        display = tool.display
        dynamic = any(
            builder is not None
            for builder in (
                display.summary_builder,
                display.parts_builder,
                display.fact_builder,
                display.detail_builder,
            )
        )
        paths = context is not None and any(
            field.kind == "path"
            for field in (*display.primary_candidates, *display.secondary_fields)
        )
        if not dynamic and not paths and type(display) is ToolDisplay:
            return self._display_payload(display, arguments, context, result)

        owner = (
            ("extension", tool.extension)
            if tool.extension is not None
            else ("session", context.project_id or "", context.agent_id, context.session_id)
            if context is not None
            else ("builtin", tool.name)
        )

        def current() -> bool:
            published = self._tools.get(name)
            return (
                published is not None
                and published._dispatch_identity is tool._dispatch_identity
                and published.display is display
            )

        mode = builtin_display_mode(display) if tool.extension is None else None
        if mode == "argument_paths":
            # The captured file profile and both host fallbacks need only the
            # failure message. Never walk a successful file body to mask the row.
            error = (
                dict.get(result, "error")
                if isinstance(result, dict) and dict.get(result, "ok") is False
                else None
            )
            message = dict.get(error, "message") if isinstance(error, dict) else None
            result = (
                {"ok": False, "error": {"message": message}} if isinstance(message, str) else None
            )
        elif (
            mode == "arguments_only"
            and display.fact_builder is None
            and display.detail_builder is None
            and type(result) is dict
            and result.get("ok") is True
            and small_projection_inputs(result, max_characters=None)
        ):
            # Only the fallback notice can read a result for this kind of display.
            # A successful plain envelope has no notice to copy or mask here.
            result = None

        def build(check: Callable[[], None]) -> JsonObject:
            profile = display.guarded(check) if dynamic else display
            if mode in ("memory", "argument_paths"):
                return self._display_payload(profile, arguments, context, result)
            # Arbitrary builders may outlive the call and mutate their inputs.
            detached_arguments, detached_result = copy.deepcopy((arguments, result))
            return self._display_payload(profile, detached_arguments, context, detached_result)

        if mode == "memory" and small_projection_inputs(arguments, result, context):
            try:
                payload = self._display_payload(display, arguments, context, result)
            except Exception:
                payload = None
        else:
            payload = await observe_display(owner, tool.extension, current, build)
        if not current():
            # This call has no current display declaration. Keep host-recorded
            # details without exposing raw arguments or consulting its successor.
            keys = (
                tuple(k for k in arguments if isinstance(k, str) and k)
                if isinstance(arguments, dict)
                else ()
            )
            return self._display_payload(
                ToolDisplay(hidden_argument_keys=keys, details=True), {}, context, result
            )
        if payload is not None:
            return payload
        fallback = ToolDisplay(
            hidden_argument_keys=display.hidden_argument_keys,
            details=display.details or display.detail_builder is not None,
            recorded_details_first=display.recorded_details_first,
        )
        return self._display_payload(fallback, {}, context, result)

    def _display_payload(
        self,
        display: ToolDisplay,
        arguments: Any,
        context: ToolContext | None,
        result: JsonObject | None,
    ) -> JsonObject:
        facts = context.presentation_facts if context is not None else ()
        if context is not None:
            masker = self.secret_masker_for(context)
            arguments = masker.mask_value(
                context.mask_prepared_secrets(arguments, include_keys=True), include_keys=True
            )
            result = masker.mask_value(
                context.mask_prepared_secrets(result, include_keys=True), include_keys=True
            )
        payload = display.to_payload(
            arguments,
            context=context,
            result=result,
            facts=facts,
        )
        if context is not None and context.presentation_media:
            payload["media_files"] = [dict(item) for item in context.presentation_media]
        if context is not None and context.presentation_secret_uses:
            masker = self.secret_masker_for(context)
            payload["secrets_used"] = project_secret_use_labels(
                context.presentation_secret_uses, masker
            )
        if context is not None and context.presentation_widget:
            payload["widget_reference"] = dict(context.presentation_widget)
        if context is not None and context.presentation_portal:
            payload["portal"] = dict(context.presentation_portal)
        if "details" in payload:
            payload["details"] = _detail_blocks(
                context,
                result,
                payload["details"],
                recorded_first=display.recorded_details_first,
            )
        return payload

    def get(self, name: str) -> Tool:
        """Return a registered tool by name."""
        try:
            return self._tools[name]
        except KeyError:
            raise ToolNotFoundError(f"Tool not found: {name}") from None

    def replace_owned_tools(self, previous: Sequence[Tool], candidates: Sequence[Tool]) -> None:
        """Atomically publish validated Tools, checking exact previous ownership."""
        owned = {tool.name: tool for tool in previous}
        for tool in candidates:
            existing = self._tools.get(tool.name)
            if (
                existing is not None and existing is not owned.get(tool.name)
            ) or reserved_model_name(tool.name):
                # A reserved name is how the Model already sees another Tool.
                raise DuplicateToolError(f"Tool already registered: {tool.name}")
            if existing is not None:
                tool._continue_publication(existing)
        tools = dict(self._tools)
        replacements = {tool.name: tool for tool in candidates}
        for name, tool in owned.items():
            if tools.get(name) is tool:
                retire_tool_readiness(tool, replacements.get(name))
                del tools[name]
        tools.update(replacements)
        self._tools = tools
        self._changed()

    def unregister(self, name: str) -> None:
        """Remove a registered tool when it exists."""
        if name in self._tools:
            retire_tool_readiness(self._tools[name])
            self._tools = {key: tool for key, tool in self._tools.items() if key != name}
            self._changed()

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

    def schema_fingerprint(self, name: str) -> str:
        """Return the deterministic canonical schema fingerprint for a Tool."""
        return self.get(name).contract.schema_fingerprint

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

    def list_tools(
        self,
        allowed_tools: Sequence[str] | None = None,
        *,
        include_internal: bool = False,
        include_session_scoped: bool = True,
        include_catalog_hidden: bool = True,
        ready_only: bool = False,
    ) -> list[Tool]:
        """Return registered tools filtered by an allowlist.

        The filter order is **registered → allowed → ready**: when *ready_only*
        is true (opt-in; default ``False``), the readiness predicate is applied
        **after** the allowlist/internal filters, so a not-ready tool is dropped
        only from the model-facing surfaces — it stays registered and keeps its
        persisted permissions. Callers that must keep seeing not-ready tools
        (collision detection, the effective-allowlist computation, the startup
        inventory count) leave *ready_only* at its default.
        """
        if allowed_tools is not None and TOOL_ALLOWLIST_WILDCARD not in allowed_tools:
            allowed_names = set(allowed_tools)
            tools = [tool for name, tool in self._tools.items() if name in allowed_names]
        else:
            tools = list(self._tools.values())

        if not include_internal:
            tools = [tool for tool in tools if not tool.internal]

        if not include_session_scoped:
            tools = [tool for tool in tools if not tool.session_scoped]

        if not include_catalog_hidden:
            tools = [tool for tool in tools if tool.catalog_visible]

        if ready_only:
            tools = ready_tools(tools)

        return sorted(tools, key=lambda tool: tool.name)

    async def list_ready_tools(
        self,
        allowed_tools: Sequence[str] | None = None,
        *,
        include_internal: bool = False,
        include_session_scoped: bool = True,
        include_catalog_hidden: bool = True,
    ) -> list[Tool]:
        """List allowed registrations whose current readiness has been observed."""
        tools = self.list_tools(
            allowed_tools,
            include_internal=include_internal,
            include_session_scoped=include_session_scoped,
            include_catalog_hidden=include_catalog_hidden,
        )
        return [
            tool for tool in await current_ready_tools(tools) if self._tools.get(tool.name) is tool
        ]

    async def provider_definitions_async(
        self,
        allowed_tools: Sequence[str] | None = None,
        *,
        include_internal: bool = False,
        session_grants: Sequence[str] = (),
        profile_context: ToolDefinitionProfileContext | None = None,
    ) -> list[JsonObject]:
        """Build a current Provider offer, waiting off the Event Loop for readiness and profiles."""
        candidates = self._model_facing_tools(
            allowed_tools,
            include_internal=include_internal,
            session_grants=session_grants,
            ready_only=False,
        )
        tools = await current_ready_tools([tool for tool in candidates if not tool.deferred])

        async def definition(tool: Tool) -> JsonObject | None:
            if profile_context is not None and tool.definition_profile_resolver is not None:
                return await _PROFILE_WORKERS.for_owner(id(tool)).run(
                    self._to_provider_definition, tool, profile_context
                )
            return self._to_provider_definition(tool, profile_context)

        definitions = await asyncio.gather(*(definition(tool) for tool in tools))
        return [
            entry
            for tool, entry in zip(tools, definitions, strict=True)
            if entry is not None and self._tools.get(tool.name) is tool
        ]

    async def prompt_definitions_async(
        self,
        allowed_tools: Sequence[str] | None = None,
        *,
        include_internal: bool = False,
        session_grants: Sequence[str] = (),
        profile_context: ToolDefinitionProfileContext | None = None,
    ) -> list[JsonObject]:
        """Return the current names and descriptions from the same offer as the Provider."""
        definitions = await self.provider_definitions_async(
            allowed_tools,
            include_internal=include_internal,
            session_grants=session_grants,
            profile_context=profile_context,
        )
        return [
            {"name": entry["name"], "description": entry["description"]} for entry in definitions
        ]

    def provider_definitions(
        self,
        allowed_tools: Sequence[str] | None = None,
        *,
        include_internal: bool = False,
        session_grants: Sequence[str] = (),
        ready_only: bool = True,
        profile_context: ToolDefinitionProfileContext | None = None,
    ) -> list[JsonObject]:
        """Return provider-ready tool definitions for allowed, ready tools.

        *ready_only* defaults to ``True``: provider definitions are a model-facing
        surface, so a not-ready tool is hidden by default.
        """
        definitions: list[JsonObject] = []
        for tool in self._model_facing_tools(
            allowed_tools,
            include_internal=include_internal,
            session_grants=session_grants,
            ready_only=ready_only,
        ):
            if tool.deferred:
                continue
            definition = self._to_provider_definition(tool, profile_context)
            if definition is not None:
                definitions.append(definition)
        return definitions

    def prompt_definitions(
        self,
        allowed_tools: Sequence[str] | None = None,
        *,
        include_internal: bool = False,
        session_grants: Sequence[str] = (),
        ready_only: bool = True,
        profile_context: ToolDefinitionProfileContext | None = None,
    ) -> list[JsonObject]:
        """Return prompt-ready name and description pairs for allowed, ready tools.

        *ready_only* defaults to ``True`` (a model-facing surface); a not-ready
        tool is absent from the prompt tool list and, through it, gate 2 of a
        ``tool:<name>``-owned prompt block.
        """
        definitions: list[JsonObject] = []
        for tool in self._model_facing_tools(
            allowed_tools,
            include_internal=include_internal,
            session_grants=session_grants,
            ready_only=ready_only,
        ):
            if tool.deferred:
                continue
            resolved = self._resolve_definition_profile(tool, profile_context)
            if resolved is None:
                continue
            description, _contract = resolved
            definitions.append({"name": tool.name, "description": description})
        return definitions

    def contracts_for_provider_definitions(
        self,
        definitions: Sequence[JsonObject],
    ) -> dict[str, ToolContract]:
        """Compile the exact model-facing input contracts for one Provider cycle.

        A definition whose Tool is no longer registered gets no contract: nothing
        can dispatch it, and only its registration would say whether its schema
        may stay open, as a Session's pinned definition of a removed Tool does.
        """
        contracts: dict[str, ToolContract] = {}
        for definition in definitions:
            name = definition.get("name")
            parameters = definition.get("parameters")
            if not isinstance(name, str) or not name:
                raise ValueError("Provider Tool definition name must be a non-empty string")
            if name in contracts:
                raise ValueError(f"Duplicate Provider Tool definition: {name}")
            if not isinstance(parameters, dict):
                raise ValueError(f"Provider Tool definition parameters must be an object: {name}")
            tool = self._tools.get(name)
            if tool is None:
                continue
            contracts[name] = compile_tool_contract(
                name=name,
                input_schema=parameters,
                result_schema=tool.contract.result_schema,
                parallel_safe=tool.parallel_safe,
                require_closed_input=not tool.open_input_schema,
            )
        return contracts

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
                self._unknown_tool_message(context, allowed_tools, arguments)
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

        def recheck_authority() -> None:
            self._require_current(context, tool, arguments, allowed_tools)
            if tool.ready is not None:
                if not current_sync_readiness(tool):
                    raise ToolAuthorityUnavailableError(self._readiness_failure(tool, context))
                self._require_current(context, tool, arguments, allowed_tools)

        async def recheck_authority_async() -> None:
            unavailable = await self._authorize_prepared(context, tool, arguments, allowed_tools)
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
                normalized_arguments, unavailable = await self._substitute_secrets(
                    context, tool, normalized_arguments, allowed_tools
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

    async def _substitute_secrets(
        self,
        context: ToolContext,
        tool: Tool,
        arguments: JsonObject,
        allowed_tools: Sequence[str] | None,
    ) -> tuple[JsonObject, JsonObject | None]:
        """The handler's copy of ``arguments`` with sink references replaced by values.

        Only declared sink arguments change; the persisted call, its events and
        its display keep the references. A refusal leaves nothing done.
        """
        secrets = self._secrets
        sinks = {
            name: cast(SinkClass, sink)
            for name, sink in tool.secret_sinks.items()
            if name in arguments and has_reference_or_escape(arguments[name])
        }
        if secrets is None or not sinks:
            return arguments, None

        external_literals: dict[str, str] = {}

        changed = dict(arguments)
        uses: list[SecretUse] = []
        for name, sink in sinks.items():
            literals: dict[str, str] = {}
            changed[name], found = await secrets.substitute_async(
                SessionAddress(context.project_id, context.agent_id, context.session_id),
                arguments[name],
                sink,
                passed_only=context.subagent_session,
                literals=literals,
            )
            if sink == "files":
                context.secret_literals.update(literals)
            elif sink == "external_tools":
                external_literals.update(literals)
            for use in found:
                field = use.secret.field_named(use.field) if use.secret else None
                if field is not None and field.concealed and use.value:
                    context.prepared_secret_literals[use.value] = literals[use.value]
            uses.extend(use for use in found if use not in uses)

        def commit_preparation() -> JsonObject | None:
            # Refused preparation must not spend a one-time grant.
            self._require_current(context, tool, arguments, allowed_tools)
            if uses and not tool.defer_secret_consumption:
                if context.is_cancelled():
                    raise asyncio.CancelledError
                if context.was_cancelled_by_user():
                    raise ToolApprovalCancelledError
                secrets.consume(
                    SessionAddress(context.project_id, context.agent_id, context.session_id),
                    uses,
                    passed_only=context.subagent_session,
                )
            return None

        if uses and not tool.defer_secret_consumption:
            try:
                unavailable = await secrets.run_guarded(
                    context.revalidate_permissions, commit_preparation
                )
            except ToolAuthorityUnavailableError as error:
                return changed, error.result
        else:
            unavailable = await self._authorize_prepared(context, tool, arguments, allowed_tools)
        if unavailable is not None:
            return changed, unavailable
        if external_literals:
            # Dispatch adapters may have substituted references before resolving
            # the final external Tool. Keep those values on the descended call.
            values = context.external_secret_values | frozenset(external_literals)
            object.__setattr__(context, "external_secret_values", values)
        if uses and tool.defer_secret_consumption:

            async def commit() -> None:
                def consume() -> None:
                    # A user Stop may arrive after admission but before the
                    # worker begins; never spend a Secret for that call.
                    if context.is_cancelled():
                        raise asyncio.CancelledError
                    if context.was_cancelled_by_user():
                        raise ToolApprovalCancelledError
                    self._require_current(context, tool, arguments, allowed_tools)
                    secrets.consume(
                        SessionAddress(context.project_id, context.agent_id, context.session_id),
                        uses,
                        passed_only=context.subagent_session,
                    )

                try:
                    # Source I/O must never run while holding a Secret Store lock.
                    await secrets.validate_prepared_values_async(uses)
                    # Recheck after worker admission as well: Rules, Computer,
                    # prompt state and cancellation may change during either wait.
                    await secrets.run_guarded(context.revalidate_permissions, consume)
                except SecretUseError as error:
                    raise ToolSecretCommitError(str(error)) from error
                context.record_secret_uses(describe_uses(uses))
                object.__setattr__(context, "secret_commit_hook", None)

            object.__setattr__(context, "secret_commit_hook", commit)
        elif uses:
            context.record_secret_uses(describe_uses(uses))
        return changed, unavailable

    def _unknown_tool_message(
        self, context: ToolContext, allowed_tools: Sequence[str] | None, arguments: Any
    ) -> str:
        """Name the Tools this caller can use instead of an unknown one.

        These are the Tools the Model was shown and the On-demand Tools it can
        load; an internal Tool counts only when the Model request listed it. When
        the arguments fit exactly one of them, the message names that Tool alone;
        the call never runs it, because the name alone did not say which Tool was
        meant. A name that belongs to an app the caller can search is an action
        the app does not offer now, so the message leads to that app instead.
        """
        app = next(
            (
                tool.name
                for tool in sorted(
                    self.list_tools(allowed_tools), key=lambda tool: len(tool.name), reverse=True
                )
                if tool.catalog_refresh is not None
                and context.tool_name.startswith(f"{tool.name}_")
                and tool.name in context.loadable_tools
                and context.can_call(tool.name)
            ),
            None,
        )
        if app is not None:
            search = json.dumps({"query": app})
            call = (
                f'tools.call("load_tools", {search})'
                if context.programmatic
                else f"load_tools: {search}"
            )
            return (
                f"Unknown Tool: {context.tool_name}. Nothing was run: {app} does not offer this "
                f"action now. Find its current actions with {call}."
            )
        available = [
            tool
            for tool in self.list_tools(allowed_tools, include_internal=True, ready_only=True)
            if not tool.deferred
            and tool.catalog_refresh is None
            and (context.ssh_directory is None or tool.supports_ssh_working_directory)
            and (not tool.session_scoped or tool.name in context.session_tool_grants)
            and not _needs_its_name(tool, allowed_tools)
            and (
                context.offers(tool.name)
                or (tool.name in context.loadable_tools and context.can_call(tool.name))
            )
            and (not tool.internal or tool.name in (context.offered_tools or ()))
        ]
        if not available:
            return f"Unknown Tool: {context.tool_name}. No Tools are available in this Run."
        fitting = [tool for tool in available if _arguments_fit(tool.contract, arguments)]
        if len(fitting) == 1:
            name = context.model_tool_name(fitting[0].name)
            return (
                f"Unknown Tool: {context.tool_name}. These arguments fit {name}; "
                f"call {name} with them."
            )
        names = [context.model_tool_name(tool.name) for tool in available]
        damage = _call_damage(context.tool_name, arguments)
        if damage:
            closest = _closest_tool_name(context.tool_name, names)
            choice = (
                f"The closest available Tool is {closest}."
                if closest is not None
                else f"Available Tools: {', '.join(names)}."
            )
            return f"Unknown Tool: {context.tool_name}. Nothing was run: {damage} {choice}"
        return (
            f"Unknown Tool: {context.tool_name}. Call one of the available Tools instead: "
            f"{', '.join(names)}."
        )

    def _model_facing_tools(
        self,
        allowed_tools: Sequence[str] | None,
        *,
        include_internal: bool,
        session_grants: Sequence[str],
        ready_only: bool,
    ) -> list[Tool]:
        """Return one model-facing set from Agent policy plus Session grants."""
        grants = set(session_grants)
        tools: list[Tool] = []
        for tool in self._tools.values():
            if tool.internal and not include_internal:
                continue
            if _needs_its_name(tool, allowed_tools):
                continue
            if tool.session_scoped:
                if tool.name not in grants:
                    continue
            elif not self._is_allowed(tool.name, allowed_tools):
                continue
            tools.append(tool)
        return sorted(ready_tools(tools) if ready_only else tools, key=lambda tool: tool.name)

    @staticmethod
    def _validate_tool(
        name: str,
        description: str,
        parameters: JsonObject,
        handler: ToolHandler,
        display: ToolDisplay | None = None,
        ready: ToolReadinessPredicate | None = None,
        definition_profile_resolver: ToolDefinitionProfileResolver | None = None,
    ) -> None:
        if not name:
            raise ValueError("Tool name is required")
        if not description:
            raise ValueError("Tool description is required")
        if not isinstance(parameters, dict):
            raise ValueError("Tool parameters must be a JSON Schema object")
        if not callable(handler):
            raise ValueError("Tool handler must be callable")
        if display is not None and not isinstance(display, ToolDisplay):
            raise ValueError("Tool display must be a ToolDisplay instance")
        if ready is not None and not callable(ready):
            raise ValueError("Tool ready predicate must be callable")
        if definition_profile_resolver is not None and not callable(definition_profile_resolver):
            raise ValueError("Tool definition profile resolver must be callable")

    @staticmethod
    def _is_allowed(
        name: str,
        allowed_tools: Sequence[str] | None,
        *,
        internal: bool = False,
    ) -> bool:
        if internal:
            return True
        return (
            allowed_tools is None
            or TOOL_ALLOWLIST_WILDCARD in allowed_tools
            or name in allowed_tools
        )

    def _to_provider_definition(
        self,
        tool: Tool,
        profile_context: ToolDefinitionProfileContext | None,
    ) -> JsonObject | None:
        resolved = self._resolve_definition_profile(tool, profile_context)
        if resolved is None:
            return None
        description, contract = resolved
        return {
            "name": tool.name,
            "description": description,
            "parameters": copy.deepcopy(contract.input_schema),
        }

    def _resolve_definition_profile(
        self,
        tool: Tool,
        profile_context: ToolDefinitionProfileContext | None,
    ) -> tuple[str, ToolContract] | None:
        resolver = tool.definition_profile_resolver
        if resolver is None or profile_context is None:
            return tool.description, tool.contract
        try:
            profile = resolver(profile_context)
        except (Exception, SystemExit) as error:
            _LOGGER.warning(
                "Tool %s definition profile resolver raised: %s",
                tool.name,
                error,
                exc_info=True,
            )
            return None
        if profile is None:
            return None

        # A resolver may finish after this registration has been replaced.
        profiles: dict[str, tuple[str, ToolContract]] = vars(tool).setdefault(
            "_definition_profiles", {}
        )
        cached = profiles.get(profile.key)
        if cached is not None:
            return cached
        contract = compile_tool_contract(
            name=tool.name,
            input_schema=profile.parameters,
            result_schema=tool.contract.result_schema,
            parallel_safe=tool.parallel_safe,
            require_closed_input=not tool.open_input_schema,
        )
        resolved = (profile.description, contract)
        profiles[profile.key] = resolved
        return resolved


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
