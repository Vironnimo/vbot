"""``/agent <address> [task]``: move the current Session with its full history.

The dispatcher runs against recorded collaborators: the Session store, the
Agent store, Run admission, the Agent resolver, the Trigger service and the
Terminal manager.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Literal, cast, override
from unittest.mock import AsyncMock

import pytest

from core.agents import AgentPlacement
from core.automation import AutomationReference
from core.chat import (
    ChatMessage,
    CommandDispatcher,
    CommandOutcome,
    CommandResourceChange,
    ReplySurface,
)
from core.projects import AgentResolutionError, format_agent_address
from core.runs import ChatRunManager, RunAdmissionBlockedError
from core.sessions import SessionAddress
from core.tools.terminal_manager import TerminalOwner
from tests.core.chat.commands_test_support import _execute

pytestmark = pytest.mark.asyncio


class _MovedSession:
    def __init__(self) -> None:
        self.appended: list[ChatMessage] = []
        self.notes: list[str] = []

    def append(self, message: ChatMessage) -> None:
        self.appended.append(message)

    def add_note(self, content: str) -> None:
        self.notes.append(content)


class _OpenLock:
    async def __aenter__(self) -> _OpenLock:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _BlockedAdmissionGuard:
    async def __aenter__(self) -> None:
        raise RunAdmissionBlockedError("guarded")

    async def __aexit__(self, *args: Any) -> None:
        return None


class _MoveSessions:
    """Records the move call and serves the relocated Session's two writers."""

    def __init__(self, metadata: dict[str, Any] | None = None) -> None:
        self._metadata = metadata or {}
        self.move_calls: list[dict[str, Any]] = []
        self.destination = _MovedSession()
        self.move_started: asyncio.Event | None = None
        self.move_release: asyncio.Event | None = None

    async def move(self, source: SessionAddress, target: SessionAddress) -> _MovedSession:
        self.move_calls.append(
            {
                "source_agent_id": source.agent_id,
                "session_id": source.session_id,
                "target_agent_id": target.agent_id,
                "source_project_id": source.project_id,
                "target_project_id": target.project_id,
                "target_session_id": target.session_id,
            }
        )
        if self.move_started is not None:
            self.move_started.set()
        if self.move_release is not None:
            await self.move_release.wait()
        return self.destination

    def get_metadata(self, address: SessionAddress) -> dict[str, Any]:
        return dict(self._metadata)

    def write_lock(self, address: SessionAddress) -> _OpenLock:
        return _OpenLock()

    def get(self, address: SessionAddress) -> _MovedSession:
        return self.destination


_BUILTINS = {"librarian": "librarian", "live-voice": "live_voice"}


def _identity(agent_id: str) -> SimpleNamespace:
    """An Identity Agent; ``librarian`` and ``live-voice`` are built-in Agents."""
    return SimpleNamespace(
        id=agent_id,
        name=agent_id,
        builtin=_BUILTINS.get(agent_id),
        placement=AgentPlacement(kind="helper") if agent_id == "helper" else None,
    )


class _MoveAgents:
    def __init__(self) -> None:
        self.reset_calls: list[tuple[str, str]] = []
        self.update_calls: list[tuple[str, dict[str, Any]]] = []

    def find(self, agent_id: str) -> SimpleNamespace:
        return _identity(agent_id)

    def reset_current_after_session_removed(self, agent_id: str, removed_session_id: str) -> None:
        self.reset_calls.append((agent_id, removed_session_id))

    def update(self, agent_id: str, **changes: Any) -> None:
        self.update_calls.append((agent_id, changes))


class _MoveRuns:
    def __init__(
        self, active: Any = None, queued: list[Any] | None = None, *, guard_blocked: bool = False
    ) -> None:
        self._active = active
        self._queued = queued or []
        self._guard_blocked = guard_blocked

    def active_run(self, *, agent_id: str, session_id: str, project_id: str | None) -> Any:
        return self._active

    def list_queued(self, agent_id: str, session_id: str, *, project_id: str | None) -> list[Any]:
        return list(self._queued)

    def session_admission_guard(self, *session_keys: SessionAddress) -> Any:
        return _BlockedAdmissionGuard() if self._guard_blocked else _OpenLock()


class _Resolver:
    def __init__(self, error: Exception | None = None) -> None:
        self._error = error

    def resolve_agent(self, project_id: str | None, agent_id: str) -> Any:
        if self._error is not None:
            raise self._error
        return _identity(agent_id) if project_id is None else SimpleNamespace(id=agent_id)


class _References:
    """Automations selecting a Session; records whether each check held the lock."""

    def __init__(self, pinned: tuple[AutomationReference, ...] = ()) -> None:
        self.lock = asyncio.Lock()
        self._pinned = pinned
        self.checks: list[tuple[SessionAddress, bool]] = []

    def session_references(self, address: SessionAddress) -> tuple[AutomationReference, ...]:
        self.checks.append((address, self.lock.locked()))
        return self._pinned


class _ContendedReferencesLock(asyncio.Lock):
    def __init__(self) -> None:
        super().__init__()
        self.waiting = asyncio.Event()

    @override
    async def acquire(self) -> Literal[True]:
        if self.locked():
            self.waiting.set()
        return await super().acquire()


class _MoveHarness:
    """The move's collaborators plus what the dispatcher reported to them."""

    def __init__(
        self,
        *,
        metadata: dict[str, Any] | None = None,
        runs: Any = None,
        resolver_error: Exception | None = None,
        pinned: tuple[AutomationReference, ...] = (),
        source_agent: str = "builder",
        goals: Any = None,
    ) -> None:
        self.source_agent = source_agent
        self.references = _References(pinned)
        self.sessions = _MoveSessions(metadata)
        self.agents = _MoveAgents()
        self.goals = goals
        self.runs: Any = runs if runs is not None else _MoveRuns()
        self.resolver = _Resolver(resolver_error)
        self.trigger_calls: list[dict[str, Any]] = []
        self.terminal_transfers: list[tuple[TerminalOwner, TerminalOwner]] = []
        self.command_transfers: list[tuple[SessionAddress, SessionAddress]] = []
        self.changes: list[CommandResourceChange] = []

    async def _trigger_run(self, agent_id: str, message: Any, **kwargs: Any) -> Any:
        self.trigger_calls.append({"agent_id": agent_id, "message": message, **kwargs})
        return SimpleNamespace(id="task-run")

    async def move(self, message: str, *, project_id: str | None = None) -> CommandOutcome:
        dispatcher = CommandDispatcher(
            self.runs,
            agent_resolver=cast(Any, self.resolver),
            sessions=cast(Any, self.sessions),
            agents=cast(Any, self.agents),
            automation_references=cast(Any, self.references),
            goals=self.goals,
            trigger_service=SimpleNamespace(trigger_run=self._trigger_run),
            terminal_manager=cast(
                Any,
                SimpleNamespace(
                    transfer_scope=AsyncMock(
                        side_effect=lambda source, target: self.terminal_transfers.append(
                            (source, target)
                        )
                    )
                ),
            ),
            command_manager=cast(
                Any,
                SimpleNamespace(
                    transfer_scope=AsyncMock(
                        side_effect=lambda source, target: self.command_transfers.append(
                            (source, target)
                        )
                    )
                ),
            ),
        )
        return await _execute(
            dispatcher,
            message,
            agent_id=self.source_agent,
            session_id="s1",
            project_id=project_id,
            on_change=self.changes.append,
        )


@pytest.mark.parametrize(
    ("source_project", "target_address", "target_agent", "target_project", "reset", "update"),
    [
        (None, "planner", "planner", None, True, True),  # identity -> identity
        (None, "helper", "helper", None, True, True),  # hidden Identity target stays addressable
        (None, "planner@vbot", "planner", "vbot", True, False),  # identity -> project
        ("vbot", "assistant", "assistant", None, False, True),  # project -> identity
        ("vbot", "planner@acme", "planner", "acme", False, False),  # project -> project
    ],
)
async def test_move_directions_relocate_and_re_home_pointers(
    source_project: str | None,
    target_address: str,
    target_agent: str,
    target_project: str | None,
    reset: bool,
    update: bool,
) -> None:
    harness = _MoveHarness()

    outcome = await harness.move(f"/agent {target_address}", project_id=source_project)

    # The Session keeps its id; the command passes only the two addresses because
    # Sessions leaves the source Agent's prompt pins and seen Skills behind itself.
    assert harness.sessions.move_calls == [
        {
            "source_agent_id": "builder",
            "session_id": "s1",
            "target_agent_id": target_agent,
            "source_project_id": source_project,
            "target_project_id": target_project,
            "target_session_id": "s1",
        }
    ]
    # The "current" pointer follows the Session on each identity side only.
    assert (harness.agents.reset_calls == [("builder", "s1")]) is reset
    expected_updates = [(target_agent, {"current_session_id": "s1"})] if update else []
    assert harness.agents.update_calls == expected_updates

    # The relocation is announced like session.create/delete: a sessions change
    # for each side's list, plus one agents change when an identity current
    # pointer was re-aimed on either side. An identity side omits the project.
    changes = [
        {"kind": change.kind, **({"scope": dict(change.scope)} if change.scope else {})}
        for change in harness.changes
    ]
    source_scope = {
        "agent_id": "builder",
        "session_id": "s1",
        "moved_to_agent_id": format_agent_address(target_agent, target_project),
    }
    if source_project is not None:
        source_scope["project_id"] = source_project
    target_scope = {"agent_id": target_agent, "session_id": "s1"}
    if target_project is not None:
        target_scope["project_id"] = target_project
    assert {"kind": "sessions", "scope": source_scope} in changes
    assert {"kind": "sessions", "scope": target_scope} in changes
    agents_changes = [change for change in changes if change["kind"] == "agents"]
    assert (agents_changes == [{"kind": "agents"}]) is (reset or update)

    # A visible takeover divider and the silent note are persisted at the destination.
    [divider] = harness.sessions.destination.appended
    assert divider.role == "agent_takeover"
    assert json.loads(str(divider.content))["to"] == target_address
    assert harness.sessions.destination.notes
    assert harness.terminal_transfers == [
        (
            TerminalOwner(source_project, "builder", "s1"),
            TerminalOwner(target_project, target_agent, "s1"),
        )
    ]
    # Its commands follow it: their deliveries and cleanup go to the new address.
    assert harness.command_transfers == [
        (
            SessionAddress(source_project, "builder", "s1"),
            SessionAddress(target_project, target_agent, "s1"),
        )
    ]

    # Without a task the target waits; the outcome offers the same Session.
    assert harness.trigger_calls == []
    assert outcome.runs == ()
    assert outcome.navigation is not None
    assert outcome.navigation.kind == "offer_session"
    assert outcome.facts == {"session_id": "s1", "agent_id": target_address}


@pytest.mark.parametrize(
    ("harness", "message"),
    [
        pytest.param(_MoveHarness, "/agent builder", id="same-pair"),
        pytest.param(
            lambda: _MoveHarness(runs=_MoveRuns(active=SimpleNamespace(id="run-1"))),
            "/agent planner",
            id="run-active",
        ),
        pytest.param(
            lambda: _MoveHarness(runs=_MoveRuns(queued=[SimpleNamespace(item_id="q-1")])),
            "/agent planner",
            id="run-queued",
        ),
        # The admission guard can win after the idle check.
        pytest.param(
            lambda: _MoveHarness(runs=_MoveRuns(guard_blocked=True)),
            "/agent planner",
            id="admission-guard",
        ),
        pytest.param(
            lambda: _MoveHarness(resolver_error=AgentResolutionError("no such agent")),
            "/agent ghost@vbot",
            id="unknown-target",
        ),
        pytest.param(_MoveHarness, "/agent agent:planner", id="invalid-address"),
        # A built-in Agent keeps its own Sessions.
        pytest.param(_MoveHarness, "/agent librarian", id="to-the-librarian"),
        pytest.param(_MoveHarness, "/agent live-voice", id="to-a-live-agent"),
        pytest.param(
            lambda: _MoveHarness(source_agent="librarian"), "/agent planner", id="from-librarian"
        ),
        pytest.param(
            lambda: _MoveHarness(metadata={"source_channel_id": "telegram-1"}),
            "/agent planner",
            id="channel-session",
        ),
        pytest.param(
            lambda: _MoveHarness(metadata={"is_subagent_session": True}),
            "/agent planner",
            id="subagent-session",
        ),
        pytest.param(
            lambda: _MoveHarness(metadata={"subagent_parent": "parent-run-1"}),
            "/agent planner",
            id="subagent-child",
        ),
    ],
)
async def test_move_is_refused_without_relocating(harness: Any, message: str) -> None:
    subject = harness()

    outcome = await subject.move(message)

    assert outcome.feedback is not None
    assert subject.sessions.move_calls == []
    # A refused move announces nothing; the changes follow only a relocation.
    assert subject.changes == []


async def test_move_of_a_session_an_automation_selects_is_refused_naming_it() -> None:
    harness = _MoveHarness(
        pinned=(
            AutomationReference("bootstrap", "boot-1", "Warm up"),
            AutomationReference("cron", "cron-1", "Daily report"),
        )
    )

    outcome = await harness.move("/agent planner")

    # The automations address the Session by Agent and id, so it stays where it is.
    assert harness.sessions.move_calls == []
    assert harness.changes == []
    assert outcome.feedback is not None
    assert outcome.feedback.text == (
        'This session cannot be moved while it is used by the Bootstrap job "Warm up" and the '
        'Cron job "Daily report". Choose another session for each of them or delete them first.'
    )
    # The source address is checked under the reference lock, so no automation can
    # select the Session between the check and the move.
    assert harness.references.checks == [
        (SessionAddress(project_id=None, agent_id="builder", session_id="s1"), True)
    ]


@pytest.mark.parametrize("cancel", [False, True], ids=["target-removed", "accessor-cancelled"])
async def test_move_waiting_for_lifecycle_lock_has_not_started(cancel: bool) -> None:
    harness = _MoveHarness()
    lock = _ContendedReferencesLock()
    harness.references.lock = lock

    async with lock:
        move = asyncio.create_task(harness.move("/agent planner"))
        await asyncio.wait_for(lock.waiting.wait(), timeout=1)
        if cancel:
            move.cancel()
        else:
            harness.resolver._error = AgentResolutionError("target removed")

    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(move, timeout=1)
    else:
        outcome = await asyncio.wait_for(move, timeout=1)
        assert outcome.navigation is None
    assert harness.sessions.move_calls == []
    assert harness.changes == []


@pytest.mark.parametrize("cancel_accessor", [False, True])
async def test_move_guard_rejects_source_and_destination_runs_during_storage_wait(
    cancel_accessor: bool,
) -> None:
    runs = ChatRunManager()
    harness = _MoveHarness(runs=runs)
    harness.sessions.move_started = asyncio.Event()
    harness.sessions.move_release = asyncio.Event()

    move = asyncio.create_task(harness.move("/agent planner@vbot finish the task"))
    await asyncio.wait_for(harness.sessions.move_started.wait(), timeout=1)

    for address in (
        SessionAddress(project_id=None, agent_id="builder", session_id="s1"),
        SessionAddress(project_id="vbot", agent_id="planner", session_id="s1"),
    ):
        with pytest.raises(RunAdmissionBlockedError):
            await runs.start(address, lambda _run: asyncio.sleep(0))

    if cancel_accessor:
        move.cancel()
    harness.sessions.move_release.set()
    if cancel_accessor:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(move, timeout=1)
    else:
        outcome = await asyncio.wait_for(move, timeout=1)
        assert outcome.facts == {"session_id": "s1", "agent_id": "planner@vbot"}

    # Once storage moved the Session, cancellation cannot leave its History,
    # background work, pointer or requested follow-up at the old owner.
    assert [message.role for message in harness.sessions.destination.appended] == ["agent_takeover"]
    assert harness.sessions.destination.notes
    assert harness.agents.reset_calls == [("builder", "s1")]
    assert len(harness.terminal_transfers) == len(harness.command_transfers) == 1
    assert harness.trigger_calls[0]["message"] == "finish the task"
    assert harness.trigger_calls[0]["agent_id"] == "planner"
    assert harness.changes
    assert not harness.references.lock.locked()


@pytest.mark.parametrize(
    ("message", "agent_id", "project_id", "task"),
    [
        ("/agent planner do the thing", "planner", None, "do the thing"),
        ("/agent planner@vbot ship it", "planner", "vbot", "ship it"),
    ],
    ids=["identity-target", "project-target"],
)
async def test_move_with_task_starts_it_as_the_targets_first_visible_turn(
    message: str, agent_id: str, project_id: str | None, task: str
) -> None:
    harness = _MoveHarness()

    outcome = await harness.move(message)

    # Identity and project targets use the same trigger seam.
    assert harness.trigger_calls == [
        {
            "agent_id": agent_id,
            "message": task,
            "session_id": "s1",
            "project_id": project_id,
            "internal": False,
            "reply_surface": ReplySurface.webui(),
        }
    ]
    assert [(run.role, run.run.id) for run in outcome.runs] == [("follow_up", "task-run")]
    assert outcome.feedback is not None


async def test_takeover_pauses_the_goal_before_reopening_destination_admission() -> None:
    runs = ChatRunManager()
    observed: list[SessionAddress] = []

    async def pause(address: SessionAddress) -> None:
        observed.append(address)
        with pytest.raises(RunAdmissionBlockedError):
            await runs.start(address, lambda _run: asyncio.sleep(0))

    harness = _MoveHarness(runs=runs, goals=SimpleNamespace(pause_for_takeover=pause))
    try:
        await harness.move("/agent planner")
        assert observed == [SessionAddress(None, "planner", "s1")]
    finally:
        await runs.aclose()


async def test_move_divider_and_note_carry_both_addresses() -> None:
    harness = _MoveHarness()

    await harness.move("/agent planner@vbot", project_id="acme")

    [divider] = harness.sessions.destination.appended
    assert json.loads(str(divider.content)) == {
        "from": format_agent_address("builder", "acme"),
        "to": format_agent_address("planner", "vbot"),
    }
    # The silent note names the source so the receiver knows who it took over from.
    assert "builder@acme" in harness.sessions.destination.notes[0]
