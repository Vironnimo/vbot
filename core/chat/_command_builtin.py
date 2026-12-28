"""Private Built-in Command Session actions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import AsyncExitStack
from functools import partial
from typing import TYPE_CHECKING, Any

from core.agents import is_builtin_agent
from core.chat.commands import (
    _COMMAND_WORKERS,
    _LOGGER,
    CommandExecutionContext,
    CommandFeedback,
    CommandNavigation,
    CommandOutcome,
    CommandResourceChange,
    CommandRun,
    NewSessionCommandContext,
    _command_session_io,
    _extract_text,
    _notice,
    _require_dependency,
    _session_change,
    _verify_command_session,
    create_side_chat,
    parse_agent_argument,
    parse_handoff_argument,
)
from core.chat.errors import ChatSessionError, CompactionUnavailableError
from core.chat.messages import ChatMessage
from core.projects import (
    AgentResolutionError,
    InvalidAgentAddressError,
    format_agent_address,
    parse_agent_address,
)
from core.projects.instructions import MAIN_INSTRUCTION_FILES
from core.prompts.briefs import learn_brief
from core.runs import ActiveRunError, ChatRunManager, RunAdmissionBlockedError
from core.sessions import (
    AGENT_DEFAULT_PROJECT,
    SUBAGENT_PARENT_META_KEY,
    SUBAGENT_SESSION_META_KEY,
    SessionAddress,
    SessionTakeover,
)
from core.sessions.errors import AccessorInputConflictError, SessionNotFoundError
from core.utils.errors import VBotError
from core.utils.ids import new_id
from core.utils.ssh_authority import ssh_work_authority
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.agents import AgentStore
    from core.automation import AutomationReference, AutomationReferences
    from core.automation.goals import GoalService
    from core.chat._takeover import TakeoverFollowUps
    from core.database import SnapshotBarrier
    from core.projects import AgentResolver, ProjectStore
    from core.sessions import ChatSessionManager


HANDOFF_FRAGMENT_NAME = "handoff.md"
# Reasons: ``.vorch/domain-maps/chat/commands.md`` -> Agent-facing text.
HANDOFF_INSTRUCTION_NOTE = (
    "The user's /handoff message after this note adds an instruction for this handoff. "
    "Follow it while writing, without dropping anything else that genuinely matters."
)

INIT_FRAGMENT_NAME = "init.md"
_INIT_MAIN_FILES = "{main_files}"

CHANNEL_SOURCE_META_KEY = "source_channel_id"

AGENT_TAKEOVER_NOTE = "This session was just moved to you from {source}."

# A built-in Agent (the Librarian, the Agents of a Live call) keeps its own Sessions.
BUILTIN_HANDOFF_REFUSAL = "Cannot handoff to {name}, an Agent built into vBot."
BUILTIN_MOVE_REFUSAL = (
    "{name} is built into vBot and keeps its own Sessions: none can move to it or away from it."
)


def _build_handoff_prompt(base_instruction: str, instruction: str | None) -> str:
    """The note before the user's ``/handoff`` message, which carries any instruction."""
    base = base_instruction.strip()
    if not (instruction or "").strip():
        return base
    return f"{base}\n\n{HANDOFF_INSTRUCTION_NOTE}"


async def _execute_btw(
    context: CommandExecutionContext,
    argument: str | None,
    *,
    sessions: ChatSessionManager | None,
) -> CommandOutcome:
    sessions = _require_dependency(sessions, "ChatSessionManager")
    source = SessionAddress(context.project_id, context.agent_id, context.session_id)
    if not argument:
        generation, latest = await sessions.latest_side_chat(source)
        destination = latest or source
        return CommandOutcome(
            command="btw",
            navigation=CommandNavigation(
                kind="open_side_chat" if latest is not None else "open_side_chat_draft",
                agent_id=destination.agent_id,
                project_id=destination.project_id,
                session_id=destination.session_id,
                generation_id=generation,
            ),
        )
    accessor = context.accessor_input
    if accessor is None:
        raise ChatSessionError("A WebUI side question requires an Accessor input.")
    child = await create_side_chat(
        sessions, source, request_id=accessor.input_id, request_hash=accessor.request_hash
    )
    change = _session_change(source.project_id, source.agent_id, child.id)
    context.report_change(change)
    runs: tuple[CommandRun, ...] = ()
    feedback = None
    try:
        run = await accessor.submit(child.address, argument, child.generation_id)
    except AccessorInputConflictError, SessionNotFoundError:
        raise
    except VBotError as exc:
        feedback = CommandFeedback(kind="notice", text=f"Could not send the side question. {exc}")
    else:
        if run is not None:
            runs = (CommandRun(role="follow_up", run=run),)
    return CommandOutcome(
        command="btw",
        feedback=feedback,
        facts={"question_draft": argument} if feedback is not None else {},
        navigation=CommandNavigation(
            kind="open_side_chat",
            agent_id=source.agent_id,
            project_id=source.project_id,
            session_id=child.id,
            generation_id=child.generation_id,
        ),
        runs=runs,
        resource_changes=(change,),
    )


async def _execute_compact(
    context: CommandExecutionContext, argument: str | None, *, trigger_service: Any | None
) -> CommandOutcome:
    trigger_service = _require_dependency(trigger_service, "TriggerService")
    try:
        run = await trigger_service.start_compaction_run(
            context.agent_id,
            context.session_id,
            argument,
            project_id=context.project_id,
        )
    except CompactionUnavailableError:
        return _notice("compact", "Compaction is not available.")
    except ActiveRunError:
        return _notice(
            "compact",
            "Cannot compact while a run is active for this session.",
        )
    return CommandOutcome(
        command="compact",
        runs=(CommandRun(role="primary", run=run),),
    )


async def _execute_handoff(
    context: CommandExecutionContext,
    argument: str | None,
    *,
    agent_resolver: AgentResolver | None,
    agents: AgentStore | None,
    chat_runs: ChatRunManager,
    sessions: ChatSessionManager | None,
    storage: Any | None,
    trigger_service: Any | None,
) -> CommandOutcome:
    resolver = _require_dependency(agent_resolver, "AgentResolver")
    sessions = _require_dependency(sessions, "ChatSessionManager")
    storage = _require_dependency(storage, "StorageManager")
    trigger_service = _require_dependency(trigger_service, "TriggerService")
    parsed = parse_handoff_argument(argument)
    try:
        if parsed.target_agent_id is None:
            target_agent_id, target_project_id = context.agent_id, context.project_id
        else:
            target_agent_id, target_project_id = parse_agent_address(parsed.target_agent_id)
    except InvalidAgentAddressError:
        return _notice(
            "handoff", f"Cannot handoff to invalid agent address: {parsed.target_agent_id}"
        )

    target_display = format_agent_address(target_agent_id, target_project_id)
    if (
        chat_runs.active_run(
            agent_id=context.agent_id,
            session_id=context.session_id,
            project_id=context.project_id,
        )
        is not None
    ):
        return _notice("handoff", "A handoff can be started after the current run finishes.")

    if (target_agent_id, target_project_id) != (context.agent_id, context.project_id):
        try:
            target = await _COMMAND_WORKERS.run(
                resolver.resolve_agent,
                target_project_id,
                target_agent_id,
            )
        except AgentResolutionError:
            return _notice("handoff", f"Cannot handoff to unknown agent: {target_display}")
        if is_builtin_agent(target):
            return _notice("handoff", BUILTIN_HANDOFF_REFUSAL.format(name=target.name))

    handoff_prompt = await _COMMAND_WORKERS.run(
        storage.read_prompt_fragment,
        HANDOFF_FRAGMENT_NAME,
    )
    # The user's command is the visible input; the brief is the note before it.
    handoff_run = await trigger_service.trigger_run(
        context.agent_id,
        context.command_text,
        session_id=context.session_id,
        project_id=context.project_id,
        sender=context.sender,
        reply_surface=context.reply_surface,
        context_note=_build_handoff_prompt(handoff_prompt, parsed.instruction),
    )
    handoff_message = await handoff_run.wait()
    handoff_text = _extract_text(handoff_message.content)
    if not handoff_text:
        return _notice("handoff", "Handoff could not be generated.")

    # A Team target works in its Team's Project; an Identity target continues
    # in the Project the handed-off Session works in.
    working_project_id = AGENT_DEFAULT_PROJECT
    ssh_options = {}
    if target_project_id is None:
        binding = await _command_session_io(
            sessions,
            "working_project_async",
            "working_project",
            SessionAddress(context.project_id, context.agent_id, context.session_id),
        )
        working_project_id = binding.project_id
        if binding.ssh_directory is not None:
            ssh_options["ssh_directory"] = binding.ssh_directory
    target_run = await trigger_service.trigger_run(
        target_agent_id,
        handoff_text,
        project_id=target_project_id,
        actor="command",
        working_project_id=working_project_id,
        **ssh_options,
        internal=False,
        reply_surface=context.reply_surface,
    )
    target_session_id = target_run.session_id
    if target_project_id is None:
        agents = _require_dependency(agents, "AgentStore")
        await _COMMAND_WORKERS.run(
            agents.update,
            target_agent_id,
            current_session_id=target_session_id,
        )
    change = _session_change(target_project_id, target_agent_id, target_session_id)
    context.report_change(change)
    _LOGGER.info(
        "Session handoff created "
        "(source_agent=%s source_session=%s target_agent=%s target_session=%s)",
        format_agent_address(context.agent_id, context.project_id),
        context.session_id,
        target_display,
        target_session_id,
    )
    return CommandOutcome(
        command="handoff",
        feedback=CommandFeedback(
            kind="notice",
            text=f"Handoff sent to {target_display}, session {target_session_id}.",
        ),
        facts={"session_id": target_session_id, "agent_id": target_display},
        navigation=CommandNavigation(
            kind="offer_session",
            agent_id=target_agent_id,
            session_id=target_session_id,
            project_id=target_project_id,
        ),
        runs=(CommandRun(role="follow_up", run=target_run),),
        resource_changes=(change,),
    )


async def _execute_init(
    context: CommandExecutionContext,
    argument: str | None,
    *,
    chat_runs: ChatRunManager,
    sessions: ChatSessionManager | None,
    storage: Any | None,
    trigger_service: Any | None,
) -> CommandOutcome:
    sessions = _require_dependency(sessions, "ChatSessionManager")
    storage = _require_dependency(storage, "StorageManager")
    trigger_service = _require_dependency(trigger_service, "TriggerService")
    if (
        chat_runs.active_run(
            agent_id=context.agent_id,
            session_id=context.session_id,
            project_id=context.project_id,
        )
        is not None
    ):
        return _notice("init", "/init can start after the current run finishes.")
    # Only a Project loads the file, so without one the Agent would write it for nobody.
    binding = await _command_session_io(
        sessions,
        "working_project_async",
        "working_project",
        SessionAddress(context.project_id, context.agent_id, context.session_id),
    )
    if binding.project_id is None:
        return _notice(
            "init", "/init needs a project. Start a session in a project and send it there."
        )
    fragment = await _COMMAND_WORKERS.run(storage.read_prompt_fragment, INIT_FRAGMENT_NAME)
    # The Agent looks for the file itself, so an SSH Project needs no remote read here.
    run = await trigger_service.trigger_run(
        context.agent_id,
        context.command_text,
        session_id=context.session_id,
        project_id=context.project_id,
        sender=context.sender,
        reply_surface=context.reply_surface,
        context_note=fragment.strip().replace(_INIT_MAIN_FILES, ", ".join(MAIN_INSTRUCTION_FILES)),
    )
    return CommandOutcome(command="init", runs=(CommandRun(role="primary", run=run),))


async def _execute_learn(
    context: CommandExecutionContext,
    argument: str | None,
    *,
    agent_resolver: AgentResolver | None,
    chat_runs: ChatRunManager,
    storage: Any | None,
    trigger_service: Any | None,
) -> CommandOutcome:
    resolver = _require_dependency(agent_resolver, "AgentResolver")
    storage = _require_dependency(storage, "StorageManager")
    trigger_service = _require_dependency(trigger_service, "TriggerService")
    if (
        chat_runs.active_run(
            agent_id=context.agent_id,
            session_id=context.session_id,
            project_id=context.project_id,
        )
        is not None
    ):
        return _notice("learn", "A skill can be authored after the current run finishes.")
    agent = await _COMMAND_WORKERS.run(
        resolver.resolve_agent,
        context.project_id,
        context.agent_id,
    )
    if not getattr(agent, "workspace", ""):
        return _notice("learn", "Skill authoring needs an identity agent with its own skill home.")
    learn_prompt = await _COMMAND_WORKERS.run(learn_brief, storage, argument)
    # The user's command is the visible input; the brief is the note before it.
    learn_run = await trigger_service.trigger_run(
        context.agent_id,
        context.command_text,
        session_id=context.session_id,
        project_id=context.project_id,
        sender=context.sender,
        reply_surface=context.reply_surface,
        context_note=learn_prompt,
    )
    learn_message = await learn_run.wait()
    summary = _extract_text(learn_message.content) or "Skill authoring run completed."
    return _notice("learn", summary)


async def _execute_reflect(
    context: CommandExecutionContext,
    argument: str | None,
    *,
    agent_resolver: AgentResolver | None,
    chat_runs: ChatRunManager,
    reflection_service: Any | None,
) -> CommandOutcome:
    resolver = _require_dependency(agent_resolver, "AgentResolver")
    reflection = _require_dependency(reflection_service, "ReflectionService")
    if (
        chat_runs.active_run(
            agent_id=context.agent_id,
            session_id=context.session_id,
            project_id=context.project_id,
        )
        is not None
    ):
        return _notice("reflect", "A reflection can run after the current run finishes.")
    agent = await _COMMAND_WORKERS.run(
        resolver.resolve_agent,
        context.project_id,
        context.agent_id,
    )
    if not getattr(agent, "workspace", ""):
        return _notice(
            "reflect", "Reflection needs an identity agent with its own memory and skill home."
        )
    if reflection.available_review_scope(agent) is None:
        return _notice(
            "reflect",
            "Reflection needs the memory Tool, or both the skill and skill_manage Tools, "
            "to be available to this Agent.",
        )
    changes: list[CommandResourceChange] = []

    def report_fork(fork_id: str) -> None:
        change = _session_change(context.project_id, context.agent_id, fork_id)
        changes.append(change)
        context.report_change(change)

    result = await reflection.run_review(
        context.agent_id,
        context.session_id,
        project_id=context.project_id,
        focus=argument,
        on_fork_created=report_fork,
        reply_surface=context.reply_surface,
        consume_counters=True,
    )
    return CommandOutcome(
        command="reflect",
        feedback=CommandFeedback(kind="notice", text=result.summary or "Reflection completed."),
        facts={"session_id": result.session_id, "agent_id": context.agent_id},
        resource_changes=tuple(changes),
    )


async def _execute_agent(
    context: CommandExecutionContext,
    argument: str | None,
    *,
    agent_resolver: AgentResolver | None,
    agents: AgentStore | None,
    automation_references: AutomationReferences | None,
    chat_runs: ChatRunManager,
    projects: ProjectStore | None,
    sessions: ChatSessionManager | None,
    snapshot_barrier: SnapshotBarrier,
    takeovers: TakeoverFollowUps | None,
    goals: GoalService | None = None,
) -> CommandOutcome:
    if argument is None:
        return CommandOutcome(
            command="agent",
            feedback=CommandFeedback(
                kind="detail",
                text=await _COMMAND_WORKERS.run(
                    partial(
                        _build_agent_directory,
                        agent_resolver=agent_resolver,
                        agents=agents,
                        projects=projects,
                    )
                ),
            ),
        )

    resolver = _require_dependency(agent_resolver, "AgentResolver")
    sessions = _require_dependency(sessions, "ChatSessionManager")
    agents = _require_dependency(agents, "AgentStore")
    references = _require_dependency(automation_references, "AutomationReferences")
    takeovers = _require_dependency(takeovers, "TakeoverFollowUps")
    parsed = parse_agent_argument(argument)
    source_display = format_agent_address(context.agent_id, context.project_id)
    try:
        target_agent_id, target_project_id = parse_agent_address(parsed.address)
    except InvalidAgentAddressError:
        return _notice("agent", f"Cannot move to invalid agent address: {parsed.address}")
    target_display = format_agent_address(target_agent_id, target_project_id)
    if (target_agent_id, target_project_id) == (context.agent_id, context.project_id):
        return _notice("agent", f"This session already belongs to {target_display}.")
    if (
        chat_runs.active_run(
            agent_id=context.agent_id,
            session_id=context.session_id,
            project_id=context.project_id,
        )
        is not None
    ):
        return _notice("agent", "This session can be moved once its current run finishes.")
    if chat_runs.list_queued(context.agent_id, context.session_id, project_id=context.project_id):
        return _notice("agent", "This session can be moved once its queued run finishes.")
    source_address = SessionAddress(
        project_id=context.project_id, agent_id=context.agent_id, session_id=context.session_id
    )
    target_address = SessionAddress(
        project_id=target_project_id, agent_id=target_agent_id, session_id=context.session_id
    )

    async def complete_takeover(
        guards: AsyncExitStack, source_incarnation: str | None
    ) -> CommandOutcome:
        target_selection = (
            await sessions.run_async(agents.current_session_selection, target_agent_id)
            if target_project_id is None
            else None
        )
        takeover = SessionTakeover(
            new_id("tko"),
            source_address,
            target_address,
            source_incarnation,
            target_selection,
            parsed.task,
            context.reply_surface.kind,
            ssh_work_authority(),
        )
        paused_goal = False

        def finalize_metadata(metadata: dict[str, Any]) -> ChatMessage | None:
            nonlocal paused_goal
            assert goals is not None
            note = goals.stage_takeover_pause(metadata)
            paused_goal = note is not None
            return note

        async with snapshot_barrier.compound_mutation_async():
            moved = await sessions.move_for_takeover(
                takeover,
                (
                    ChatMessage.agent_takeover(
                        from_address=source_display, to_address=target_display
                    ),
                    ChatMessage.note(AGENT_TAKEOVER_NOTE.format(source=source_display)),
                ),
                finalize_metadata=finalize_metadata if goals is not None else None,
                expected_generation_id=context.expected_generation_id,
            )
            if goals is not None:
                goals.takeover_committed(source_address, target_address, paused=paused_goal)
            owned = await takeovers.apply_ownership(takeover)

        # The follow-up must be able to start at the destination.
        await guards.aclose()
        source_change = _session_change(context.project_id, context.agent_id, context.session_id)
        changes = [
            CommandResourceChange(
                kind="sessions",
                scope={**source_change.scope, "moved_to_agent_id": target_display},
            ),
            _session_change(target_project_id, target_agent_id, context.session_id),
        ]
        if context.project_id is None or target_project_id is None:
            changes.append(CommandResourceChange(kind="agents"))
        for change in changes:
            context.report_change(change)

        _LOGGER.info(
            "Session moved between Agents (session=%s source_agent=%s target_agent=%s)",
            context.session_id,
            source_display,
            target_display,
        )

        assert moved.generation_id is not None
        task_run, accepted = await takeovers.finish(takeover, moved.generation_id, owned=owned)
        runs = (CommandRun(role="follow_up", run=task_run),) if task_run is not None else ()
        reply = f"Session moved to {target_display}."
        if parsed.task is not None:
            if task_run is not None:
                reply = f"{reply} It is now running your task."
            elif accepted:
                reply = f"{reply} Your task was accepted."
            else:
                reply = f"{reply} vBot will retry starting your task."
        return CommandOutcome(
            command="agent",
            feedback=CommandFeedback(kind="notice", text=reply),
            facts={"session_id": context.session_id, "agent_id": target_display},
            navigation=CommandNavigation(
                kind="offer_session",
                agent_id=target_agent_id,
                session_id=context.session_id,
                project_id=target_project_id,
            ),
            runs=runs,
            resource_changes=tuple(changes),
        )

    async with references.lock, AsyncExitStack() as guards:
        # Agent lifecycle mutations and new automation references use this same lock.
        try:
            await guards.enter_async_context(
                chat_runs.session_admission_guard(source_address, target_address)
            )
        except RunAdmissionBlockedError:
            return _notice(
                "agent", "This session can be moved once its source and destination are idle."
            )
        try:
            target = await _COMMAND_WORKERS.run(
                resolver.resolve_agent, target_project_id, target_agent_id
            )
        except AgentResolutionError:
            return _notice("agent", f"Cannot move to unknown agent: {target_display}")
        source = (
            await _COMMAND_WORKERS.run(agents.find, context.agent_id)
            if context.project_id is None
            else None
        )
        for agent in (target, source):
            if agent is not None and is_builtin_agent(agent):
                return _notice("agent", BUILTIN_MOVE_REFUSAL.format(name=agent.name))
        await _verify_command_session(context, sessions)
        metadata = await _command_session_io(
            sessions, "get_metadata_async", "get_metadata", source_address
        )
        refusal = _session_move_block_reason(metadata)
        if refusal is not None:
            return _notice("agent", refusal)
        pinned = references.session_references(source_address)
        if pinned:
            return _notice("agent", _pinned_session_refusal(pinned))

        source_creation = (
            (await sessions.run_async(agents.current_session_selection, context.agent_id))[0]
            if source is not None
            else None
        )
        # Once the move starts, finish its history, ownership and follow-up transition.
        return await settle_before_cancelling(complete_takeover(guards, source_creation))


def _pinned_session_refusal(references: Sequence[AutomationReference]) -> str:
    names = [_reference_phrase(reference) for reference in references]
    listed = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
    return (
        f"This session cannot be moved while it is used by {listed}. Choose another "
        "session for each of them or delete them first."
    )


def _reference_phrase(reference: AutomationReference) -> str:
    return f'the automation "{reference.name}"'


def _session_move_block_reason(metadata: Mapping[str, object]) -> str | None:
    if metadata.get(CHANNEL_SOURCE_META_KEY):
        return "A channel-bound session cannot be moved to another agent."
    if metadata.get(SUBAGENT_SESSION_META_KEY) or metadata.get(SUBAGENT_PARENT_META_KEY):
        return "A sub-agent session cannot be moved to another agent."
    return None


async def _execute_new(
    context: CommandExecutionContext,
    argument: str | None,
    *,
    agent_resolver: AgentResolver | None,
    agents: AgentStore | None,
    chat_runs: ChatRunManager,
) -> CommandOutcome:
    """Open a new conversation with the Agent; its next message creates the Session.

    No Session is created here. An Identity Agent's current-Session pointer is
    cleared, so the Agent opens the new conversation too.
    """
    resolver = _require_dependency(agent_resolver, "AgentResolver")
    if (
        chat_runs.active_run(
            agent_id=context.agent_id,
            session_id=context.session_id,
            project_id=context.project_id,
        )
        is not None
    ):
        return _notice("new", "A new session can be started after the current run finishes.")
    agent = await resolver.resolve_agent_async(context.project_id, context.agent_id)
    changes: tuple[CommandResourceChange, ...] = ()
    if context.project_id is None and agent.current_session_id:
        agents = _require_dependency(agents, "AgentStore")
        await _COMMAND_WORKERS.run(agents.update, context.agent_id, current_session_id="")
        changes = (CommandResourceChange(kind="agents"),)
    return CommandOutcome(
        command="new",
        feedback=CommandFeedback(
            kind="notice", text="New session: it starts with your next message."
        ),
        navigation=CommandNavigation(
            kind="new_session", agent_id=context.agent_id, project_id=context.project_id
        ),
        resource_changes=changes,
    )


async def _execute_new_without_session(
    context: NewSessionCommandContext, argument: str | None
) -> CommandOutcome:
    """``/new`` in a conversation that has no Session yet changes nothing."""
    return _notice("new", "This is already a new session: it starts with your first message.")


async def _execute_rename(
    context: CommandExecutionContext, argument: str | None, *, sessions: ChatSessionManager | None
) -> CommandOutcome:
    sessions = _require_dependency(sessions, "ChatSessionManager")
    stored_title = await _command_session_io(
        sessions,
        "set_title_async",
        "set_title",
        SessionAddress(
            project_id=context.project_id,
            agent_id=context.agent_id,
            session_id=context.session_id,
        ),
        argument or "",
    )
    reply = f"Session renamed to {stored_title}." if stored_title else "Session name cleared."
    return CommandOutcome(
        command="rename",
        feedback=CommandFeedback(kind="notice", text=reply),
        facts={"session_id": context.session_id, "title": stored_title},
    )


def _build_agent_directory(
    *,
    agent_resolver: AgentResolver | None,
    agents: AgentStore | None,
    projects: ProjectStore | None,
) -> str:
    """List the move targets: personal agents plus every project's team.

    Bare ids are personal agents; team agents are shown project-qualified as
    ``name@project`` through the one address seam, so the card itself teaches
    the addressing the move expects. A project whose scan fails is skipped
    rather than failing the whole card.
    """
    lines = ["Move this session to another agent with /agent <id> [task].", ""]

    personal = (
        sorted(agent.id for agent in agents.personal_roster().agents if agent.placement is None)
        if agents
        else []
    )
    lines.append("Personal agents:")
    if personal:
        lines.extend(f"  {format_agent_address(agent_id, None)}" for agent_id in personal)
    else:
        lines.append("  (none)")

    if projects is not None and agent_resolver is not None:
        for project in projects.list():
            try:
                team = agent_resolver.scan_project_report(project).team
            except Exception:
                _LOGGER.warning(
                    "Failed to scan project %r while building the /agent directory",
                    project.project_id,
                    exc_info=True,
                )
                continue
            if not team:
                continue
            lines.append("")
            lines.append(f"Team — {project.display_name} ({project.project_id}):")
            lines.extend(
                f"  {format_agent_address(member.agent_id, project.project_id)}"
                for member in sorted(team, key=lambda member: member.agent_id)
            )
    return "\n".join(lines)
