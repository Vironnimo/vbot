"""Registration, catalog publication and Model-facing offers for ToolRegistry."""

from __future__ import annotations

import asyncio
import copy
import threading
from collections.abc import Callable, Mapping, Sequence
from typing import Any, cast

from core.tools._tool_context import (
    TOOL_ALLOWLIST_WILDCARD,
    ToolBackgroundTasks,
    ToolContext,
    ToolHandler,
    ToolPreflight,
)
from core.tools._tool_definitions import (
    DuplicateToolError,
    Tool,
    ToolCatalogRefresh,
    ToolDefinitionProfileContext,
    ToolDefinitionProfileResolver,
    ToolFamily,
    ToolNotFoundError,
    ToolReadinessPredicate,
)
from core.tools._tool_display import ToolDisplay
from core.tools._tool_readiness import (
    current_ready_tools,
    ready_tools,
    retire_tool_readiness,
)
from core.tools.availability import (
    TOOL_ACTIVATION_CONFIGURABLE,
    TOOL_CONSTRAINT_LIVE_CALL,
)
from core.tools.contracts import (
    JsonObject,
    ToolContract,
    compile_tool_contract,
)
from core.tools.model_names import reserved_model_name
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


def _needs_its_name(tool: Tool, allowed_tools: Sequence[str] | None) -> bool:
    """Return whether an allowlist misses a Live Tool, which only its exact name allows.

    The unfiltered definition and dispatch paths never reach a Live Tool; the
    resolver lists it only for the Agents of a Live call (``live_call``).
    """
    return TOOL_CONSTRAINT_LIVE_CALL in tool.constraints and tool.name not in (allowed_tools or ())


class _ToolCatalog:
    """The registry's copy-on-write registrations and Definition Profiles."""

    def __init__(self) -> None:
        # Readers iterate immutable snapshots. Workers publishing live Extension
        # catalogs and the loop removing static registrations must also serialize
        # writes. ExtensionOperations holds this same lock while checking ownership.
        # A synchronous change listener can reenter and retire a catalog.
        self.publication_lock = threading.RLock()
        self._tools: dict[str, Tool] = {}
        self.revision = 0
        self._change_listeners: tuple[Callable[[], None], ...] = ()
        self._families: dict[str, ToolFamily] = {
            family_id: ToolFamily(id=family_id, label=label)
            for family_id, label in BUILTIN_TOOL_FAMILY_LABELS.items()
        }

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
        # Schema compilation above can overlap another registration or removal.
        with self.publication_lock:
            if name in self._tools:
                raise DuplicateToolError(f"Tool already registered: {name}")
            if family is not None and self._families.get(family) is not family_definition:
                raise ValueError(f"Tool family is not registered: {family}")
            self._tools = {**self._tools, name: tool}
            self._changed()
        return tool

    def add_change_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` after every change of the registered Tools; return the remover.

        It runs synchronously inside the registering call, so a Tool it reacts to
        cannot reach an Agent first. A failing listener is logged and never fails
        the registration.
        """
        with self.publication_lock:
            self._change_listeners = (*self._change_listeners, listener)

        def remove() -> None:
            with self.publication_lock:
                self._change_listeners = tuple(
                    item for item in self._change_listeners if item is not listener
                )

        return remove

    def _changed(self) -> None:
        self.revision += 1
        for listener in self._change_listeners:
            try:
                listener()
            except Exception, SystemExit, asyncio.CancelledError:
                # Publication has committed. A listener cannot roll back just
                # the Extension's ownership or prevent the next listener.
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
        with self.publication_lock:
            if family.id in self._families:
                raise ValueError(f"Tool family already registered: {family.id}")
            self._families = {**self._families, family.id: family}
        return family

    def unregister_family(self, family_id: str, *, extension: str | None = None) -> None:
        """Remove an Extension-owned family after its Tools are removed."""
        if extension is None:
            return
        with self.publication_lock:
            family = self._families.get(family_id)
            if family is None or family.extension != extension:
                return
            if any(tool.family == family_id for tool in self._tools.values()):
                return
            self._families = {
                key: value for key, value in self._families.items() if key != family_id
            }

    def get_family(self, family_id: str) -> ToolFamily:
        """Return one registered family definition."""
        try:
            return self._families[family_id]
        except KeyError:
            raise ValueError(f"Tool family not found: {family_id}") from None

    def get(self, name: str) -> Tool:
        """Return a registered tool by name."""
        try:
            return self._tools[name]
        except KeyError:
            raise ToolNotFoundError(f"Tool not found: {name}") from None

    def replace_owned_tools(self, previous: Sequence[Tool], candidates: Sequence[Tool]) -> None:
        """Atomically publish validated Tools, checking exact previous ownership."""
        owned = {tool.name: tool for tool in previous}
        replacements = {tool.name: tool for tool in candidates}
        with self.publication_lock:
            for tool in replacements.values():
                existing = self._tools.get(tool.name)
                if (
                    existing is not None and existing is not owned.get(tool.name)
                ) or reserved_model_name(tool.name):
                    # A reserved name is how the Model already sees another Tool.
                    raise DuplicateToolError(f"Tool already registered: {tool.name}")
                if existing is not None:
                    tool._continue_publication(existing)
            tools = dict(self._tools)
            for name, tool in owned.items():
                if tools.get(name) is tool:
                    retire_tool_readiness(tool, replacements.get(name))
                    del tools[name]
            tools.update(replacements)
            self._tools = tools
            self._changed()

    def unregister(self, name: str) -> None:
        """Remove a registered tool when it exists."""
        with self.publication_lock:
            if name in self._tools:
                retire_tool_readiness(self._tools[name])
                self._tools = {key: tool for key, tool in self._tools.items() if key != name}
                self._changed()

    def schema_fingerprint(self, name: str) -> str:
        """Return the deterministic canonical schema fingerprint for a Tool."""
        return self.get(name).contract.schema_fingerprint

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
            contracts[name] = _profile_contract(tool, name, parameters)
        return contracts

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
        contract = _profile_contract(tool, tool.name, profile.parameters)
        resolved = (profile.description, contract)
        profiles[profile.key] = resolved
        return resolved


def _profile_contract(tool: Tool, name: str, parameters: JsonObject) -> ToolContract:
    """Compile the offered parameters under the registration's execution contract."""
    return compile_tool_contract(
        name=name,
        input_schema=parameters,
        result_schema=tool.contract.result_schema,
        parallel_safe=tool.parallel_safe,
        require_closed_input=not tool.open_input_schema,
    )
