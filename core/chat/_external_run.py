"""Runs whose turns a Model outside the Agentic Loop produces.

A realtime voice Model talks with the user on its own; vBot does not request
its turns. Its conversation is still one Run of its Agent in a Session of its
own: what the user and the Model said, notes about what vBot told the Model, and
every Tool call the Model made. Those calls run through the same Tool dispatch
as a Chat Run, with the Agent's Tools, events and stored results, in the
Session's Working Project and inside the Run's Permission Boundary, rebuilt
before a call once one of its rule sources changed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.agents.app_chats import app_chat_tool_grants
from core.chat._response_ingestion import ingest_tool_call
from core.chat._run_context import _RunProjectInputs
from core.chat._run_permissions import (
    RunPermissions,
    live_run_permission_boundary,
    require_ssh_prompt_access,
)
from core.chat._secret_history import project_secret_result
from core.chat._step_outcomes import _offered_tool_calls, _RegisteredNames, tool_result_facts
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.content_blocks import masked_content
from core.chat.errors import ChatError
from core.chat.events import _emit_message_event
from core.chat.messages import (
    ERROR_KIND_PROVIDER_ERROR,
    INPUT_ORIGIN_SPEECH_TRANSCRIPTION,
    ChatMessage,
    JsonObject,
    ToolCall,
    ToolCallRejection,
    _new_message_id,
)
from core.chat.tool_dispatch import ToolDispatchContext, ToolRound
from core.computers.policy import working_directory_execution
from core.permissions import PermissionBoundary
from core.projects import AgentOverrides, resolve_skill_scope
from core.prompts import format_app_catalog
from core.providers.adapter import build_tool_call_rejection, normalize_tool_call_candidate
from core.runs import (
    ASSISTANT_OUTPUT_EVENT,
    USER_MESSAGE_EVENT,
    ActiveRunError,
    Run,
    RunAdmission,
    RunKind,
)
from core.sessions import AGENT_DEFAULT_PROJECT, ChatSession, SessionAddress
from core.tools import ToolDefinitionProfileContext, called_tool_name, tool_failure
from core.tools.on_demand import tool_group_names
from core.utils.ids import new_id
from core.utils.logging import get_logger
from core.utils.ssh_authority import require_ssh_work, ssh_work_authority, ssh_work_scope
from core.utils.surrogates import replace_lone_surrogates
from core.utils.workers import finish_despite_cancel, settle_before_cancelling

if TYPE_CHECKING:
    from core.chat._request_builder import RequestBuilder
    from core.chat._run_state import ChatLoopDependencies
    from core.computers.ssh import SshDirectory
    from core.secrets.agent_secrets import SecretMasker
    from core.skills.skills import SkillRegistry
    from core.tools import ToolContract

_LOGGER = get_logger("chat")

# How long the end of a Run waits for Tool calls still running to store results.
_SETTLE_SECONDS = 5.0
# Agent-facing: the result of a Tool call stopped before it finished, because it
# took too long or the conversation ended.
_STOPPED = (
    "This Tool call was stopped before it finished; it may or may not have completed. "
    "Nothing was retried."
)


class ExternalRunFailedError(ChatError):
    """The external conversation ended because it failed; the Session says why."""


class ExternalRun:
    """The Run and Session of one externally driven conversation.

    Start it with :meth:`core.chat.ChatLoop.start_external_run`. Record what
    was said with :meth:`record_user` and :meth:`record_assistant`, and what
    vBot told the Model with :meth:`record_note`; run the Model's Tool calls
    with :meth:`run_tool`. :meth:`finish` ends the Run. When the user cancels
    the Run, ``on_cancel`` asks the owner to end the conversation, and calls
    that run meanwhile store a failure result.
    """

    def __init__(
        self,
        *,
        dependencies: ChatLoopDependencies,
        agent: Any,
        session: ChatSession,
        model: str,
        tool_definitions: Sequence[JsonObject],
        tool_contracts: Mapping[str, ToolContract],
        tool_groups: Mapping[str, str],
        allowed_tools: Sequence[str],
        extra_tools_only: bool,
        session_tool_grants: tuple[str, ...],
        on_cancel: Callable[[], None] | None,
        project_cwd: Path | None,
        ssh_directory: SshDirectory | None = None,
        skill_project_id: str | None,
        skill_registry: SkillRegistry,
    ) -> None:
        self._dependencies = dependencies
        self._agent = agent
        self._session = session
        self._model = model
        self._tool_definitions = tuple(dict(definition) for definition in tool_definitions)
        self._tool_contracts = tool_contracts
        self._tool_groups = tool_groups
        self._allowed_tools = tuple(allowed_tools)
        self._extra_tools_only = extra_tools_only
        self._session_tool_grants = session_tool_grants
        self._on_cancel = on_cancel
        self._project_cwd = project_cwd
        self._ssh_directory = ssh_directory
        self._skill_project_id = skill_project_id
        self._skill_registry = skill_registry
        # The Run's Permission Boundary, built once the Run is admitted
        # (:meth:`bind_permissions`); no Tool call runs without it.
        self._permissions: RunPermissions | None = None
        self._permissions_lock = asyncio.Lock()
        self._run: Run | None = None
        self._write_lock = asyncio.Lock()
        self._iteration = 0
        self._running_calls = 0
        # Calls whose turn is not stored yet, by the id of their Assistant turn.
        self._unstored_calls: dict[str, ToolCall] = {}
        self._calls_settled = asyncio.Event()
        self._calls_settled.set()
        self._done = asyncio.Event()
        self._failure: str | None = None

    @property
    def agent_id(self) -> str:
        return self._session.address.agent_id

    @property
    def session_id(self) -> str:
        return self._session.id

    @property
    def run(self) -> Run:
        """The Run; wait on it to learn how it ended."""
        return self._require_run()

    @property
    def secret_masker(self) -> SecretMasker:
        """The external Model's current Secret grants, including revocations during a call."""
        return self._dependencies.secret_masker_for(self._session.address, passed_only=False)

    @property
    def app_catalog(self) -> str:
        """The app names and summaries available to the external Model."""
        if not self._tool_groups:
            return ""
        return self.secret_masker.mask(format_app_catalog(self._tool_groups))

    @property
    def tool_definitions(self) -> tuple[JsonObject, ...]:
        """The Tools the Model can call: ``name``, ``description``, ``parameters`` each."""
        masker = self.secret_masker
        return tuple(
            masker.mask_value(dict(tool), include_keys=True) for tool in self._tool_definitions
        )

    def tool_name(self, name: str, *, arguments: object = None) -> str:
        """Resolve an incoming name against the Tools admitted to this Run."""
        return called_tool_name(
            name,
            self._allowed_tools,
            registered=_RegisteredNames(self._dependencies.tools),
            arguments=arguments,
            shell_name=self._ssh_directory.shell_name if self._ssh_directory else None,
        )

    def model_tool_result(self, name: str, result: JsonObject) -> JsonObject:
        """Project structured broker metadata and values when returning a result to this Model."""
        masker = self.secret_masker
        result = project_secret_result(result, self.tool_name(name), masker)
        return masker.mask_value(result, include_keys=True)

    @property
    def ended(self) -> bool:
        """Whether the Run ended; recording and Tool calls then do nothing."""
        return self._done.is_set() or self._run is None or self._run.cancel_requested

    async def record_user(self, text: str) -> str | None:
        """Store what the user said and return the saved Message id."""
        if text.strip():
            message = ChatMessage.user(
                masked_content(
                    replace_lone_surrogates(text),
                    self.secret_masker,
                ),
                input_origin=INPUT_ORIGIN_SPEECH_TRANSCRIPTION,
            )
            if await self._append([message]):
                _emit_message_event(self._require_run(), USER_MESSAGE_EVENT, message)
                return message.id
        return None

    async def record_assistant(self, text: str) -> str | None:
        """Store what the Model said and return the saved Message id."""
        if text.strip():
            message = ChatMessage.assistant(
                model=self._model, content=replace_lone_surrogates(text)
            )
            if await self._append([message]):
                _emit_message_event(self._require_run(), ASSISTANT_OUTPUT_EVENT, message)
                return message.id
        return None

    async def record_note(self, text: str) -> None:
        """Store something vBot told the Model, such as an update it should speak about."""
        if text.strip():
            await self._append([ChatMessage.note(text)])

    async def run_tool(self, call_id: str, name: str, arguments: Any) -> JsonObject:
        """Run one Tool call of the Model and store it; return its Tool result envelope.

        *name* resolves like a Chat Run's call: a namespace prefix such as
        ``functions.`` or another harness's name for an offered Tool runs that
        Tool. *arguments* are as the Model sent them: an object or its JSON text.
        The call and its result are stored together once it finished, after
        what was said while it ran. Calls can run concurrently; cancelling one
        stores a result saying it was stopped. A cancel that arrives once the
        call finished, while it is being stored, no longer stops it: the call is
        stored with its result, which is returned. A call still running when the
        Run ends is stored as stopped then.

        The call checks its accesses against the Run's Permission Boundary,
        rebuilt first when one of its rule sources changed; a rebuild that
        fails raises before anything runs.
        """
        run = self._require_run()
        if self.ended:
            return tool_failure("tool_stopped", _STOPPED)
        permissions = await self._current_permissions(run)
        # The Tool runs with exactly the arguments that are stored.
        candidate = ingest_tool_call(
            normalize_tool_call_candidate(
                tool_call_id=call_id,
                name=name,
                arguments=arguments,
                fallback_id=new_id("call"),
            )
        )
        [call] = _offered_tool_calls(
            [candidate],
            self._allowed_tools,
            self._dependencies.tools,
            shell_name=self._ssh_directory.shell_name if self._ssh_directory else None,
        )
        # Internal transports bypass normal allowlists and denial resolvers.
        # Reject after alias resolution, before dispatch or Extension hooks.
        if self._extra_tools_only and call.name not in self._tool_contracts and not call.rejection:
            call = replace(
                call,
                rejection=ToolCallRejection.from_dict(
                    build_tool_call_rejection(
                        code="tool_not_allowed",
                        message=(
                            "This Tool is unavailable here. "
                            "Use only the Tools listed for this call."
                        ),
                        name=call.name,
                        arguments=call.arguments,
                    )
                ),
            )
        self._iteration += 1
        assistant_id = _new_message_id()
        execution = await self._current_execution()
        if self.ended:
            return tool_failure("tool_stopped", _STOPPED)
        dispatch_context = self._dispatch_context(run, permissions, execution)
        tool_round = ToolRound(
            dispatch_context,
            assistant_message_id=assistant_id,
            iteration_number=self._iteration,
        )
        self._running_calls += 1
        self._unstored_calls[assistant_id] = call
        self._calls_settled.clear()
        try:
            try:
                tool_round.start([call])
                tool_messages, _media = await tool_round.finish()
            except asyncio.CancelledError:
                await tool_round.aclose()
                ended = _ended_result(call)
                await asyncio.shield(self._store_call(assistant_id, [ended]))
                raise
            await finish_despite_cancel(
                self._store_call(assistant_id, tool_messages, dispatch_context=dispatch_context)
            )
        finally:
            self._running_calls -= 1
            if self._running_calls == 0:
                self._calls_settled.set()
                if self._done.is_set():
                    # A Tool may outlast the bounded wait at the end of a call.
                    self._dependencies.change_tracker.discard_run((self._session.address, run.id))
        return _result_envelope(tool_messages[0].content if tool_messages else None)

    async def finish(self, *, failure: str | None = None) -> None:
        """End the Run once running Tool calls stored their results.

        A *failure* (what went wrong, for the user) is stored in the Session
        and fails the Run.
        """
        if self._done.is_set():
            return
        await self._settle_calls()
        if failure and self._run is not None and not self._run.cancel_requested:
            self._failure = failure
            await self._append([ChatMessage.error(ERROR_KIND_PROVIDER_ERROR, failure)])
        async with self._write_lock:
            self._done.set()

    async def discard(self) -> None:
        """End the Run of a conversation that never started and remove its Session."""
        await self.finish()
        if self._run is not None:
            with contextlib.suppress(Exception):
                await self._run.wait()
        assert self._session.generation_id is not None
        await _discard(
            self._dependencies,
            SessionAddress(project_id=None, agent_id=self.agent_id, session_id=self.session_id),
            self._session.generation_id,
        )

    async def execute(self, run: Run) -> None:
        """The Run's executor: it lasts until :meth:`finish` or a cancel."""
        try:
            await self._done.wait()
        except asyncio.CancelledError:
            if self._on_cancel is not None:
                try:
                    self._on_cancel()
                except Exception:
                    _LOGGER.warning(
                        "Ending an external conversation failed (run=%s)", run.id, exc_info=True
                    )
            await self._settle_calls()
            async with self._write_lock:
                self._done.set()
            raise
        finally:
            if not self._running_calls:
                self._dependencies.change_tracker.discard_run((self._session.address, run.id))
        if self._failure is not None:
            raise ExternalRunFailedError(self._failure)

    def bind(self, run: Run) -> None:
        self._run = run
        self._session = self._session.for_run(run.id)

    async def bind_permissions(self, project_root: Path | None) -> None:
        """Build the admitted Run's Permission Boundary as a Chat Run builds its own."""
        self._permissions = await self._build_permissions(self._require_run(), project_root)

    async def _build_permissions(self, run: Run, project_root: Path | None) -> RunPermissions:
        return await live_run_permission_boundary(
            self._dependencies,
            run,
            partial(
                self._dependencies.agent_resolver.resolve_agent_async,
                None,
                self.agent_id,
                session_id=self.session_id,
            ),
            generation_id=self._session.generation_id,
            address=SessionAddress(
                project_id=None, agent_id=self.agent_id, session_id=self.session_id
            ),
            project_root=project_root,
            skill_registry=self._skill_registry,
            ssh_work=self._ssh_directory is not None,
        )

    async def _current_permissions(self, run: Run, *, force: bool = False) -> PermissionBoundary:
        """The boundary for the next call, rebuilt when one of its rule sources changed.

        As a Chat Run refreshes it before each Tool round, the Agent is resolved
        again, so an edit of its rules or of the shared default applies to the
        next call.
        """
        async with self._permissions_lock:
            current = self._permissions
            if current is None:
                raise ChatError("the external Run has no Permission Boundary")
            if force or await current.changed(self._dependencies):
                current = await self._build_permissions(run, current.project_root)
                self._permissions = current
            return current.boundary

    async def _current_execution(self) -> JsonObject:
        dependencies = self._dependencies
        address = self._session.address
        if self._require_run().working_project_id is not None:
            current = await dependencies.sessions.run_async(
                dependencies.agent_resolver.session_ssh_directory, address
            )
            if current != self._ssh_directory:
                raise ChatError(
                    "The SSH working directory changed during this Run. Start a new Run."
                )
        execution = await dependencies.sessions.metadata_value_async(address, "execution")
        return working_directory_execution(execution, self._ssh_directory)

    def _require_run(self) -> Run:
        if self._run is None:
            raise ChatError("the external Run has not started")
        return self._run

    async def _settle_calls(self) -> None:
        """Wait for running calls to store their results; store the late ones as stopped."""
        try:
            async with asyncio.timeout(_SETTLE_SECONDS):
                await self._calls_settled.wait()
        except TimeoutError:
            _LOGGER.warning(
                "External Run ended before its Tool calls finished (run=%s calls=%d)",
                self.run.id,
                self._running_calls,
            )
            for assistant_id, call in list(self._unstored_calls.items()):
                await self._store_call(assistant_id, [_ended_result(call)])

    async def _store_call(
        self,
        assistant_id: str,
        tool_messages: list[ChatMessage],
        *,
        dispatch_context: ToolDispatchContext | None = None,
    ) -> None:
        """Store a call's turn with *tool_messages*, unless that turn is already stored."""
        call = self._unstored_calls.pop(assistant_id, None)
        if call is None:
            return
        turn = ChatMessage.assistant(
            model=self._model, content=None, tool_calls=[call], message_id=assistant_id
        )
        result_facts = tool_result_facts(tool_messages)
        if dispatch_context is not None:
            result_facts = dispatch_context.with_result_payloads(result_facts)
        stored = await self._append(
            [turn, *tool_messages],
            tool_results=result_facts,
            with_notes=True,
        )
        if stored and dispatch_context is not None:
            for message in tool_messages:
                assert message.tool_call_id is not None
                dispatch_context.notify_result_persisted(message.tool_call_id)

    async def _append(
        self,
        messages: list[ChatMessage],
        *,
        tool_results: Any | None = None,
        with_notes: bool = False,
    ) -> bool:
        """Store messages in order; ``False`` once the Run ended.

        *with_notes* adds the notes Tool calls left, after *messages*.
        """
        run = self._run
        if run is None:
            return False
        async with self._write_lock:
            if self._done.is_set():
                return False
            if with_notes:
                messages = [*messages, *self._session.take_deferred_notes()]
                self._session.begin_defer_notes()
            try:
                await self._session.append_many_async(messages, tool_results=tool_results)
            except Exception:
                _LOGGER.warning(
                    "External Run could not store messages (run=%s)", run.id, exc_info=True
                )
                return False
        return True

    def _dispatch_context(
        self, run: Run, permissions: PermissionBoundary, execution: JsonObject
    ) -> ToolDispatchContext:
        dependencies = self._dependencies

        async def refresh_approval(force: bool):
            with ssh_work_scope(self._ssh_directory or False):
                boundary = await self._current_permissions(run, force=force)
            execution = await self._current_execution()
            return boundary, execution

        return ToolDispatchContext(
            registry=dependencies.tools,
            extension_registry=dependencies.get_extension_registry(),
            agent=self._agent,
            session=self._session,
            run=run,
            vbot_root=Path(dependencies.get_system_prompts().vbot_root),
            data_root=Path(dependencies.storage.data_dir),
            permissions=permissions,
            approval_manager=dependencies.run_manager,
            approval_ancestors=dependencies.subagent_ancestors,
            approval_refresh_hook=refresh_approval,
            execution=execution,
            project_cwd=self._project_cwd,
            ssh_directory=self._ssh_directory,
            skill_project_id=self._skill_project_id,
            skill_registry=self._skill_registry,
            base_allowed_tools=self._allowed_tools,
            session_tool_grants=self._session_tool_grants,
            tool_contracts=self._tool_contracts,
            loadable_tools={name: {"name": name} for name in self._tool_groups},
            change_tracker=dependencies.change_tracker,
        )


async def start_external_run(
    dependencies: ChatLoopDependencies,
    requests: RequestBuilder,
    agent_id: str,
    *,
    model: str,
    title: str,
    run_kind: RunKind,
    extra_tools: Sequence[str],
    extra_tools_only: bool = False,
    on_cancel: Callable[[], None] | None,
) -> ExternalRun:
    """Create the Session and start the Run of an external conversation at *agent_id*."""
    async with dependencies.run_manager.prepare_admission(agent_id, project_id=None) as preparation:
        resolver = dependencies.agent_resolver
        agent = await resolver.resolve_agent_async(None, agent_id)
        working_project_id = await resolver.resolve_working_project_async(
            None, agent, requested=AGENT_DEFAULT_PROJECT
        )
        await preparation.bind_working_project(working_project_id)
        # The Working Project's cwd and repository, read off the Event Loop as a
        # Chat Run reads them; an unavailable repository refuses the start.
        project_inputs = _RunProjectInputs(dependencies)
        project_cwd, prompt_project = (
            await _CHAT_TRANSFORM_WORKERS.run(
                project_inputs.working_project,
                working_project_id,
                True,
                ssh_work_authority(),
                partial(require_ssh_prompt_access, agent, None),
            )
            if working_project_id is not None
            else (None, None)
        )
        require_ssh_work(prompt_project.ssh_directory if prompt_project else None)
        skill_project_id, identity_agent_id = resolve_skill_scope(None, prompt_project, agent)
        skill_registry = await _CHAT_TRANSFORM_WORKERS.run(
            project_inputs.skills, skill_project_id, identity_agent_id
        )
        grants: tuple[str, ...] = ()
        definitions: list[JsonObject] = []
        groups: frozenset[str] = frozenset()
        on_demand: Mapping[str, str] = {}
        if not extra_tools_only:
            grants = app_chat_tool_grants(agent, ())
            listing, _ = await requests.tool_catalog.preview_prompt_inputs(
                agent,
                session_tool_grants=grants,
                ssh_directory=prompt_project.ssh_directory if prompt_project else None,
            )
            definitions = list(listing.offered)
            groups = listing.tool_groups
            on_demand = listing.on_demand
        offered = {str(definition["name"]) for definition in definitions}
        extra = [name for name in dict.fromkeys(extra_tools) if name not in offered]
        if extra:
            candidates = await dependencies.tools.provider_definitions_async(
                extra, profile_context=ToolDefinitionProfileContext.for_agent(agent)
            )
            definitions = [
                *definitions,
                *(
                    definition
                    for definition in candidates
                    if definition.get("name") in extra
                    and (
                        not prompt_project
                        or not prompt_project.ssh_directory
                        or requests.tool_catalog.supports_ssh(str(definition["name"]))
                    )
                ),
            ]
        allowed = [str(definition["name"]) for definition in definitions]
        if extra:
            groups = groups.union(
                tool_group_names(dependencies.tools.list_tools(extra)).intersection(allowed)
            )
        definitions = [tool for tool in definitions if tool["name"] not in groups]
        tool_contracts = await _CHAT_TRANSFORM_WORKERS.run(
            dependencies.tools.contracts_for_provider_definitions, definitions
        )
        session = await preparation.create_session(
            dependencies.sessions,
            run_kind=run_kind,
            metadata={
                **AgentOverrides().capture_access(agent).session_metadata(),
                "auto_title": title,
                "auto_title_initialized": True,
            },
            working_project_id=working_project_id,
        )
        session.begin_defer_notes()
        handle = ExternalRun(
            dependencies=dependencies,
            agent=agent,
            session=session,
            model=model,
            tool_definitions=_neutral_definitions(
                definitions, ssh_directory=prompt_project.ssh_directory if prompt_project else None
            ),
            tool_contracts=tool_contracts,
            tool_groups={name: on_demand.get(name, "") for name in groups},
            allowed_tools=allowed,
            extra_tools_only=extra_tools_only,
            session_tool_grants=grants,
            on_cancel=on_cancel,
            project_cwd=project_cwd,
            ssh_directory=prompt_project.ssh_directory if prompt_project else None,
            skill_project_id=skill_project_id,
            skill_registry=skill_registry,
        )
        address = SessionAddress(project_id=None, agent_id=agent_id, session_id=session.id)
        try:
            run = await dependencies.run_manager.start(
                address,
                handle.execute,
                admission=RunAdmission(
                    working_project_id=working_project_id,
                    run_kind=run_kind,
                    contributes_to_agent_activity=False,
                    expected_session_generation_id=session.generation_id,
                ),
            )
            handle.bind(run)
            await run.wait_admitted()
            await handle.bind_permissions(
                prompt_project.local_cwd if prompt_project is not None else None
            )
        except BaseException:
            # The Run ends before its Session goes: a Run left on a removed Session
            # could never store its end, also when the caller was cancelled.
            preparation.release()
            await settle_before_cancelling(handle.discard())
            raise
        return handle


async def _discard(
    dependencies: ChatLoopDependencies, address: SessionAddress, generation_id: str
) -> None:
    """Remove the Session of a conversation that never started, unless a Run still holds it."""
    sessions = dependencies.sessions
    try:
        async with dependencies.run_manager.session_admission_guard(address, created_session=True):
            if await sessions.run_async(sessions.generation_address, generation_id) == address:
                await sessions.run_async(sessions.delete, address)
    except ActiveRunError:
        # A Run that has not ended yet owns the Session; it stays.
        return
    except Exception:
        _LOGGER.warning(
            "Could not remove the unused Session (agent=%s session=%s)",
            address.agent_id,
            address.session_id,
            exc_info=True,
        )


def _neutral_definitions(
    definitions: Sequence[JsonObject], *, ssh_directory: SshDirectory | None = None
) -> list[JsonObject]:
    return [
        {
            "name": ssh_directory.shell_name
            if ssh_directory and definition.get("name") == "bash"
            else definition.get("name"),
            "description": definition.get("description", ""),
            "parameters": definition.get("parameters") or {"type": "object", "properties": {}},
        }
        for definition in definitions
    ]


def _ended_result(call: ToolCall) -> ChatMessage:
    return ChatMessage.tool(
        tool_call_id=call.id,
        name=call.name,
        content=json.dumps(
            tool_failure("tool_stopped", _STOPPED),
            ensure_ascii=False,
            separators=(",", ":"),
        ),
    )


def _result_envelope(content: object) -> JsonObject:
    try:
        result = json.loads(content) if isinstance(content, str) else None
    except ValueError:
        result = None
    if isinstance(result, dict):
        return result
    return tool_failure("tool_failed", "The Tool returned no result.")
