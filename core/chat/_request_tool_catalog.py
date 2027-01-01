"""Prompt-epoch Tool catalogs, route projection, contracts and persisted pins."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Any

from core.chat._request_targets import RequestTargets
from core.chat._run_state import _RequestState
from core.chat._tool_epoch import (
    LiveToolCatalog,
    ToolChange,
    ToolEpochView,
    definition_source,
    initial_offered_tools,
)
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.errors import ChatError
from core.chat.events import _close_adapter
from core.chat.messages import (
    JsonObject,
)
from core.chat.model_resolution import _model_family
from core.sessions import (
    ChatSession,
)
from core.tools import (
    ANALYZE_IMAGE_TOOL_NAME,
    EditDialect,
    Tool,
    ToolAccess,
    ToolContract,
    ToolNotFoundError,
    current_tool_readiness,
    edit_dialect,
    known_edit_dialect,
    offer_edit_dialect,
)
from core.tools._ssh_process_definitions import project_ssh_process_definitions
from core.tools.availability import TOOL_ACCESS_MODE_NONE
from core.tools.image import SSH_ANALYSIS_IMAGES_DESCRIPTION
from core.tools.on_demand import (
    CALL_TOOL_NAME,
    LOAD_TOOLS_TOOL_NAME,
    TOOL_TRANSPORT_NAMES,
    ToolListing,
    loads_tools_on_demand,
    on_demand_tool_entries,
    tool_group_names,
)
from core.tools.terminal import project_terminal_tool_definitions
from core.utils.errors import VBotError

if TYPE_CHECKING:
    from core.chat._run_state import ChatLoopDependencies, _RunExecutionContext
    from core.computers.ssh import SshDirectory

from core.chat._request_epoch import _live_session_tool_grants, _withheld_session_tools


class RequestToolCatalog:
    """Measure the available catalog and evolve the Model's prompt-epoch Tool knowledge."""

    def __init__(self, dependencies: ChatLoopDependencies, targets: RequestTargets) -> None:
        self._dependencies = dependencies
        self.targets = targets

    async def startup_catalog(
        self, context: _RunExecutionContext, state: _RequestState
    ) -> tuple[int, bool, LiveToolCatalog]:
        revision = self._dependencies.tools.revision
        goal = context.goal_session
        saved = state.startup_catalog
        if (
            context.request.temporary_binding is None
            and saved is not None
            and saved[:2] == (revision, goal)
        ):
            return saved
        epoch = state.tool_epoch
        catalog = await self.live_tool_catalog(
            context,
            known=epoch.allowed_names if epoch else state.allowed_tool_names,
            told=epoch.known_names if epoch else (),
        )
        return revision, goal, catalog

    async def live_tool_catalog(
        self,
        context: _RunExecutionContext,
        *,
        known: Collection[str] = (),
        told: Collection[str] = (),
    ) -> LiveToolCatalog:
        """Measure the Tools the Run's Agent may use now, on the Run's primary route.

        *known* names the Tools the Model may call now; only for these does a
        withdrawn image-understanding backend count as a removal. *told* names
        every Tool the Model was told about in this prompt epoch; its file edit
        Tools keep their dialect after a Model change.
        """
        capability = None
        extension_registry = self._dependencies.get_extension_registry()
        if context.request.temporary_binding is not None and extension_registry is not None:
            capability = extension_registry.session_capability(
                context.request.temporary_binding, self._dependencies.tools
            )
        target = context.primary_target
        return await self._live_tool_catalog(
            context.agent,
            session_tool_grants=_live_session_tool_grants(
                capability,
                agent=context.agent,
                subagent_session=context.subagent_session,
                goal_session=context.goal_session,
            ),
            withheld_tools=_withheld_session_tools(
                subagent_tool_withheld=context.subagent_tool_withheld
            ),
            input_modalities=target.input_modalities,
            wire_media_types=target.wire_media_types,
            model_family=target.model_family,
            known=known,
            told=told,
            ssh_directory=context.ssh_directory,
        )

    async def announce_tool_changes(
        self,
        state: _RequestState,
        catalog: LiveToolCatalog,
        session: ChatSession,
        *,
        list_all: bool,
    ) -> _RequestState:
        """Add a note for each Tool change since *state*'s Tool epoch and adopt it.

        Returns *state* with the dispatch allowlist, contracts and request Tools
        of the announced knowledge, and with the definitions *catalog* gives
        the On-demand Tools the Model may load; unchanged when nothing changed.
        """
        tool_epoch = state.tool_epoch
        if tool_epoch is None:
            return state
        changes = tool_epoch.plan(catalog)
        for change in changes:
            note = (
                replace(change, shell_name=state.model_shell_name)
                if change.tool == "bash" and state.model_shell_name
                else change
            )
            session.add_note(note.note_content())
        tool_epoch = tool_epoch.with_changes(changes)
        tool_loads = tool_epoch.loads(catalog)
        if (
            not changes
            and tool_loads == (state.tool_loads or {})
            and state.tool_groups == catalog.tool_groups
        ):
            if state.tool_loads is None and tool_epoch.loadable_names:
                return replace(state, tool_loads=tool_loads)
            return state
        tools, allowed_tool_names, session_tool_grants, tool_contracts = await self._tool_fields(
            tool_epoch,
            catalog.session_tool_grants,
            list_all=list_all,
            ssh_work=state.model_shell_name is not None,
            tool_loads=tool_loads,
        )
        return replace(
            state,
            tools=tools,
            allowed_tool_names=allowed_tool_names,
            session_tool_grants=session_tool_grants,
            tool_contracts=tool_contracts,
            tool_epoch=tool_epoch,
            tool_loads=tool_loads,
            tool_groups=catalog.tool_groups,
        )

    async def adopt_tool_changes(
        self,
        state: _RequestState,
        changes: Sequence[ToolChange],
        *,
        list_all: bool,
    ) -> _RequestState:
        """Return *state* after *changes* the Run persisted itself (Tools ``load_tools`` loaded).

        Every route, a fallback included, keeps sending the same Tool list.
        """
        tool_epoch = state.tool_epoch
        if tool_epoch is None or not changes:
            return state
        tool_epoch = tool_epoch.with_changes(changes)
        tools, allowed_tool_names, session_tool_grants, tool_contracts = await self._tool_fields(
            tool_epoch,
            state.session_tool_grants,
            list_all=list_all,
            ssh_work=state.model_shell_name is not None,
            tool_loads=state.tool_loads,
        )
        return replace(
            state,
            tools=tools,
            allowed_tool_names=allowed_tool_names,
            session_tool_grants=session_tool_grants,
            tool_contracts=tool_contracts,
            tool_epoch=tool_epoch,
        )

    async def _tool_fields(
        self,
        tool_epoch: ToolEpochView,
        live_tool_grants: Sequence[str],
        *,
        list_all: bool = False,
        ssh_work: bool = False,
        tool_loads: Mapping[str, ToolChange] | None = None,
    ) -> tuple[list[JsonObject], tuple[str, ...], tuple[str, ...], Mapping[str, ToolContract]]:
        """Return request Tools, allowlist, grants and contracts of *tool_epoch*.

        An On-demand Tool the Model may load gets its contract from *tool_loads*
        (the definition a load would return), so a call made without loading
        it first validates against the same definition. *list_all* (a listed-only
        fallback route) lists every Tool the Model may call, On-demand Tools
        included, unless the epoch's proxy already reaches them.
        """
        allowed_tool_names = tool_epoch.allowed_names
        loads = tool_loads or {}
        request_tools = (
            tool_epoch.fallback_request_tools(loads) if list_all else tool_epoch.request_tools()
        )
        definitions = [
            *tool_epoch.definitions(),
            *(
                definition
                for name in tool_epoch.loadable_names
                if (change := loads.get(name)) is not None
                and (definition := change.definition) is not None
            ),
        ]
        # Older ordinary Sessions could pin the App Agent's private CLI Tool.
        # Withdraw that definition even from an existing prompt epoch.
        withheld = (
            {"vbot"}
            if "vbot" in tool_epoch.known_names and "vbot" not in live_tool_grants
            else set()
        )
        if ssh_work:
            withheld.update(tool_epoch.ssh_hidden_names)
            withheld.update(name for name in tool_epoch.known_names if not self.supports_ssh(name))
        if withheld:
            request_tools = [tool for tool in request_tools if tool["name"] not in withheld]
            allowed_tool_names = tuple(name for name in allowed_tool_names if name not in withheld)
            definitions = [tool for tool in definitions if tool["name"] not in withheld]
        allowed = set(allowed_tool_names)
        tool_contracts = await _CHAT_TRANSFORM_WORKERS.run(
            self._dependencies.tools.contracts_for_provider_definitions, definitions
        )
        return (
            request_tools,
            allowed_tool_names,
            tuple(name for name in live_tool_grants if name in allowed),
            tool_contracts,
        )

    async def _live_tool_catalog(
        self,
        agent: Any,
        *,
        session_tool_grants: Sequence[str],
        withheld_tools: Collection[str] = (),
        input_modalities: frozenset[str],
        wire_media_types: frozenset[str],
        model_family: str,
        ssh_directory: SshDirectory | None = None,
        known: Collection[str] = (),
        told: Collection[str] = (),
    ) -> LiveToolCatalog:
        """Measure the Tools *agent* may use now on one route.

        Every Agent whose Tool access is not exact gets the transport Tools:
        it calls every Tool its Tool list does not show through ``call_tool``.
        *withheld_tools* are not usable although the Agent's Tool policy allows
        them: the Session has no use for them.
        """
        definitions = await self._dependencies.get_system_prompts().provider_tool_definitions_async(
            agent,
            session_tool_grants=session_tool_grants,
            ready_only=False,
        )
        ssh_hidden: frozenset[str] = frozenset()
        if ssh_directory is not None:
            names = set(told).union(str(tool["name"]) for tool in definitions)
            ssh_hidden = frozenset(name for name in names if not self.supports_ssh(name))
            definitions = [tool for tool in definitions if tool["name"] not in ssh_hidden]
        if withheld_tools:
            definitions = [
                definition
                for definition in definitions
                if definition.get("name") not in withheld_tools
            ]
        tools = [self._registered_tool(str(definition["name"])) for definition in definitions]

        readiness = await current_tool_readiness([tool for tool in tools if tool is not None])
        ready, sources, announce_changes = await _CHAT_TRANSFORM_WORKERS.run(
            self._measure_tool_definitions, definitions, tools, readiness
        )
        offered = await self._route_tool_definitions(
            ready,
            tool_access=agent.tool_access,
            input_modalities=input_modalities,
            wire_media_types=wire_media_types,
            # A prompt epoch keeps the file edit dialect its Model was told about.
            edit_dialect=known_edit_dialect(told) or edit_dialect(model_family),
            ssh_work=ssh_directory is not None,
        )
        if ssh_directory is not None:
            names = {tool["name"] for tool in offered}
            if ssh_directory.shell_name == "powershell" and {"bash", "powershell"} <= names:
                raise ChatError(
                    "The Windows SSH shell and another enabled Tool both use the name "
                    "powershell. Disable one before starting this Session."
                )
            offered = project_ssh_process_definitions(offered, shell_name=ssh_directory.shell_name)
        usable = {str(definition["name"]) for definition in definitions}
        if (
            ANALYZE_IMAGE_TOOL_NAME in usable
            and ANALYZE_IMAGE_TOOL_NAME in known
            and all(definition.get("name") != ANALYZE_IMAGE_TOOL_NAME for definition in offered)
            and not await self._dependencies.image_understanding_available()
        ):
            usable.discard(ANALYZE_IMAGE_TOOL_NAME)
        # The initial definitions include disabled apps so we can measure
        # readiness off the Event Loop. Only an offered app needs transports.
        registered_groups = tool_group_names(tools)
        groups = registered_groups.intersection(tool["name"] for tool in offered)
        usable.difference_update(registered_groups - groups)
        if not groups and not loads_tools_on_demand(agent):
            offered = [tool for tool in offered if tool["name"] not in TOOL_TRANSPORT_NAMES]
            usable.difference_update(TOOL_TRANSPORT_NAMES)
        # Ordinary Agents retain call_tool for additions and keep a pinned loader.
        if not agent.tool_access.exact and agent.tool_access.mode != TOOL_ACCESS_MODE_NONE:
            if CALL_TOOL_NAME not in usable:
                for control in self._dependencies.tools.provider_definitions(
                    [CALL_TOOL_NAME], include_internal=True
                ):
                    offered.append(control)
                    usable.add(CALL_TOOL_NAME)
                    sources[CALL_TOOL_NAME] = definition_source(control)
            if LOAD_TOOLS_TOOL_NAME in known and self._registered_tool(LOAD_TOOLS_TOOL_NAME):
                usable.add(LOAD_TOOLS_TOOL_NAME)
        on_demand = await _CHAT_TRANSFORM_WORKERS.run(
            partial(
                on_demand_tool_entries,
                self._dependencies.tools,
                agent,
                offered,
                session_tool_grants=session_tool_grants,
                tool_groups=groups,
            )
        )
        return LiveToolCatalog(
            usable=frozenset(usable),
            offered=tuple(offered),
            sources=sources,
            session_tool_grants=tuple(session_tool_grants),
            announce_changes={
                name: parts for name, parts in announce_changes.items() if name in usable
            },
            on_demand=dict(on_demand),
            tool_groups=groups,
            ssh_hidden=ssh_hidden,
        )

    def _measure_tool_definitions(
        self,
        definitions: Sequence[JsonObject],
        tools: Sequence[Tool | None],
        readiness: Mapping[str, bool],
    ) -> tuple[list[JsonObject], dict[str, str], dict[str, tuple[str, ...]]]:
        """Return the ready *definitions*, every fingerprint and announced definition parts.

        Compute fingerprints on a Chat worker after independent readiness checks settle.
        """
        ready: list[JsonObject] = []
        sources: dict[str, str] = {}
        announce_changes: dict[str, tuple[str, ...]] = {}
        for definition, tool in zip(definitions, tools, strict=True):
            name = str(definition["name"])
            available = tool is None or readiness[name]
            if available and self._registered_tool(name) is tool:
                ready.append(definition)
            sources[name] = definition_source(definition)
            if tool is not None and tool.announce_changes:
                announce_changes[name] = tool.announce_changes
        return ready, sources, announce_changes

    def supports_ssh(self, name: str) -> bool:
        tool = self._registered_tool(name)
        return tool is None or tool.supports_ssh_working_directory

    def _registered_tool(self, name: str) -> Tool | None:
        try:
            return self._dependencies.tools.get(name)
        except ToolNotFoundError:
            return None

    async def _route_tool_definitions(
        self,
        tools: list[JsonObject],
        *,
        tool_access: ToolAccess,
        input_modalities: frozenset[str],
        wire_media_types: frozenset[str],
        edit_dialect: EditDialect,
        ssh_work: bool,
    ) -> list[JsonObject]:
        """Apply effective Model-route gates to route-dependent Tools.

        Of the file edit Tools, only those of *edit_dialect* are offered.
        """

        tools = offer_edit_dialect(tools, edit_dialect)
        tools = project_terminal_tool_definitions(tools)
        analysis = next(
            (
                definition
                for definition in tools
                if definition.get("name") == ANALYZE_IMAGE_TOOL_NAME
            ),
            None,
        )
        if analysis is None:
            return tools
        route_can_view_images = "image" in input_modalities and any(
            media_type.startswith("image/") for media_type in wire_media_types
        )
        image_task_available = (
            False
            if route_can_view_images and ANALYZE_IMAGE_TOOL_NAME not in tool_access.granted
            else await self._dependencies.image_understanding_available()
        )
        if image_task_available:
            if ssh_work and (images := analysis["parameters"].get("properties", {}).get("images")):
                images["description"] = SSH_ANALYSIS_IMAGES_DESCRIPTION
            return tools
        return [
            definition for definition in tools if definition.get("name") != ANALYZE_IMAGE_TOOL_NAME
        ]

    async def preview_prompt_inputs(
        self,
        agent: Any,
        *,
        session_tool_grants: Sequence[str] = (),
        ssh_directory: SshDirectory | None = None,
    ) -> tuple[ToolListing, str]:
        """Inspect the offered Tools and direct inputs using the same Model route."""
        try:
            target = await self.targets.for_agent(agent)
        except VBotError:
            catalog = await self._live_tool_catalog(
                agent,
                session_tool_grants=session_tool_grants,
                ssh_directory=ssh_directory,
                input_modalities=frozenset(),
                wire_media_types=frozenset(),
                model_family=_model_family(self._dependencies, agent),
            )
            return (
                ToolListing(initial_offered_tools(catalog), catalog.on_demand, catalog.tool_groups),
                "",
            )
        try:
            catalog = await self._live_tool_catalog(
                agent,
                session_tool_grants=session_tool_grants,
                ssh_directory=ssh_directory,
                input_modalities=target.input_modalities,
                wire_media_types=target.wire_media_types,
                model_family=target.model_family,
            )
            return ToolListing(
                initial_offered_tools(catalog), catalog.on_demand, catalog.tool_groups
            ), target.direct_inputs
        finally:
            await _close_adapter(target.adapter)
