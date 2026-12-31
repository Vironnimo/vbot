"""Contract tests for Session goals: ``/goal``, automatic Runs and their pauses."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from core.automation.goals import (
    GOAL_LAST_TURN_TEXT,
    GOAL_RESUMED_TEXT,
    GoalService,
    goal_continuation_text,
)
from core.chat import ChatSessionManager, ReplySurface
from core.chat.commands import CommandExecutionContext
from core.chat.messages import ChatMessage
from core.database import DatabaseUnavailableError
from core.projects import AgentResolutionError
from core.runs import ChatRunManager, Run, RunAdmission, RunKind
from core.sessions import (
    SESSION_GOAL_META_KEY,
    SessionAddress,
    SessionNotFoundError,
    SessionTakeover,
    _store_mutations,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("current_format_data_directory")]

_ADDRESS = SessionAddress(project_id=None, agent_id="coder", session_id="session-one")
Turn = Callable[[Run], Awaitable[None]]


async def _works(_run: Run) -> None:
    """A turn that only answers: a goal continues without a Tool call."""


class _GoalChatLoop:
    """Start each Run with the next scripted turn; unscripted turns do work.

    Like Chat, a Run stores its context note in the History before it works.
    """

    def __init__(self, manager: ChatRunManager, sessions: ChatSessionManager) -> None:
        self._manager = manager
        self._sessions = sessions
        self.turns: list[Turn] = []
        self.started: list[tuple[str, RunKind]] = []
        # (internal, context note) of each started Run.
        self.inputs: list[tuple[bool, ChatMessage | None]] = []

    async def start_run(
        self,
        agent_id: str,
        content: str,
        *,
        session_id: str,
        internal: bool,
        reply_surface: ReplySurface | None,
        project_id: str | None,
        run_kind: RunKind,
        sender: Any = None,
        context_note: ChatMessage | None = None,
        expected_session_generation_id: str | None = None,
    ) -> Run:
        turn = self.turns.pop(0) if self.turns else _works
        address = SessionAddress(project_id, agent_id, session_id)

        async def executor(run: Run) -> str:
            run.internal = internal
            self.started.append((content, run_kind))
            self.inputs.append((internal, context_note))
            if context_note is not None:
                self._sessions.get(address).add_note_message(context_note)
            await turn(run)
            return "done"

        return await self._manager.start(
            address,
            executor,
            admission=RunAdmission(
                run_kind=run_kind,
                expected_session_generation_id=(
                    expected_session_generation_id or self._sessions.get(address).generation_id
                ),
            ),
        )


class _Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.runs = ChatRunManager()
        self.sessions = ChatSessionManager(tmp_path, maintain_search=False)
        self.sessions.create("coder", session_id="session-one")
        self.loop = _GoalChatLoop(self.runs, self.sessions)
        self.work_pending = False
        # (Session, whether the change separately appended a goal row)
        self.changes: list[tuple[SessionAddress, bool]] = []

        async def pending(_address: SessionAddress) -> bool:
            return self.work_pending

        self.goals = GoalService(
            sessions=self.sessions,
            run_manager=self.runs,
            chat_loop=cast(Any, self.loop),
            work_pending=pending,
        )
        self.goals.install()
        self.goals.add_changed_callback(
            lambda address, history: self.changes.append((address, history))
        )

    async def command(self, argument: str | None, *, generation_id: str | None = None) -> str:
        outcome = await self.goals.execute_command(
            CommandExecutionContext(
                agent_id="coder",
                session_id="session-one",
                project_id=None,
                reply_surface=ReplySurface.webui(),
                command_text=f"/goal {argument}" if argument else "/goal",
                expected_generation_id=generation_id,
            ),
            argument,
        )
        return outcome.feedback.text if outcome.feedback is not None else ""

    def goal(self) -> dict[str, Any]:
        return cast(dict[str, Any], self.sessions.metadata_value(_ADDRESS, SESSION_GOAL_META_KEY))

    def notes(self, address: SessionAddress = _ADDRESS) -> list[str]:
        return [
            cast(str, message.content)
            for message in self.sessions.get(address).load()
            if message.role == "note" and message.content
        ]

    def rows(self, address: SessionAddress = _ADDRESS) -> list[dict[str, Any]]:
        """The goal rows of the History, in order."""
        return [
            message.goal_event.to_dict()
            for message in self.sessions.get(address).load()
            if message.goal_event is not None
        ]

    async def settle(self) -> None:
        """Wait until no Run is active and every goal decision has run."""
        while True:
            runs = self.runs.active_runs()
            # A completed Task may still await its discard callback. Gathering
            # only completed Tasks returns eagerly and starves that callback.
            decisions = [task for task in self.goals._tasks if not task.done()]  # noqa: SLF001
            if not runs and not decisions:
                return
            # A decision may start another Run, whose completion spawns another
            # decision. Wait for each snapshot instead of racing Session workers.
            await asyncio.gather(*(run.wait() for run in runs), *decisions, return_exceptions=True)

    async def user_run(self, turn: Turn = _works) -> None:
        """A message the user sends: a visible user Run."""

        async def executor(run: Run) -> str:
            await turn(run)
            return "answer"

        await self.runs.start(_ADDRESS, executor)


@pytest_asyncio.fixture
async def harness(tmp_path: Path) -> AsyncIterator[_Harness]:
    harness = _Harness(tmp_path)
    try:
        yield harness
    finally:
        await harness.goals.aclose()
        await harness.runs.aclose()
        harness.sessions.close()


def _marks(goals: GoalService, status: Any) -> Turn:
    async def turn(run: Run) -> None:
        if status == "blocked":
            # These cases exercise stopped-goal lifecycle, after the blocking
            # threshold. The threshold itself is covered through Tool dispatch.
            goals._sessions.mutate_metadata(  # noqa: SLF001
                _ADDRESS, lambda metadata: metadata[SESSION_GOAL_META_KEY].update(turns=3)
            )
        await goals.update_from_agent(
            _ADDRESS,
            status,
            run_id=run.id,
            blocked_reason="Needs user input" if status == "blocked" else None,
        )

    return turn


async def test_goal_runs_automatically_until_the_agent_marks_it_complete(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.loop.turns = [_works, _works, _marks(harness.goals, "complete")]
    await harness.command("Ship <the> release")
    read_started, release_read = asyncio.Event(), asyncio.Event()
    metadata_value_async = harness.sessions.metadata_value_async

    async def held_read(address: SessionAddress, key: str) -> Any:
        read_started.set()
        await release_read.wait()
        return await metadata_value_async(address, key)

    monkeypatch.setattr(harness.sessions, "metadata_value_async", held_read)
    async with asyncio.TaskGroup() as tasks:
        settling = tasks.create_task(harness.settle())
        try:
            await read_started.wait()
            assert not settling.done()
        finally:
            release_read.set()

    first, *automatic = harness.loop.started
    assert first == ("/goal Ship <the> release", RunKind.USER)
    assert not harness.loop.inputs[0][0]
    set_note = next(
        message
        for message in harness.sessions.get(_ADDRESS).load()
        if message.goal_event is not None and message.goal_event.event == "set"
    )
    assert set_note.goal_event is not None and set_note.goal_event.event == "set"
    assert '"Ship \\u003cthe\\u003e release"' in cast(str, set_note.content)
    assert automatic == [
        (
            goal_continuation_text({"objective": "Ship <the> release", "turns": turn}),
            RunKind.SYSTEM,
        )
        for turn in (1, 2)
    ]
    assert all('"Ship \\u003cthe\\u003e release"' in content for content, _kind in automatic)
    assert all(f"{turn}/30" in content for turn, (content, _kind) in enumerate(automatic, 1))
    assert harness.goal()["status"] == "complete"
    assert harness.goal()["turns"] == 2
    assert await harness.command(None) == (
        "Goal (complete): Ship <the> release\nAutomatic turns: 2 of 30."
    )
    # Each change is a row of the conversation; the Agent's completion follows its Run.
    assert harness.rows() == [
        {"event": "set", "objective": "Ship <the> release", "max_turns": 30},
        {"event": "turn", "turn": 1, "max_turns": 30},
        {"event": "turn", "turn": 2, "max_turns": 30},
        {"event": "complete"},
    ]
    assert (_ADDRESS, True) in harness.changes


async def test_the_last_automatic_turn_says_so_and_the_limit_pauses_the_goal(
    harness: _Harness,
) -> None:
    await harness.command("Refactor the parser --max 2")
    await harness.settle()

    assert [content for content, _kind in harness.loop.started[1:]] == [
        goal_continuation_text({"objective": "Refactor the parser", "turns": turn, "max_turns": 2})
        for turn in (1, 2)
    ]
    assert harness.goal()["status"] == "paused"
    assert GOAL_LAST_TURN_TEXT in harness.loop.started[-1][0]
    assert harness.goal()["pause_reason"] == "limit"
    assert harness.goal()["objective"] == "Refactor the parser"
    assert harness.notes()[-1] == (
        "The goal was paused because it reached its limit of 2 automatic turns. "
        "The user can resume it with /goal resume."
    )
    assert harness.rows()[-1] == {"event": "paused", "reason": "limit", "max_turns": 2}


@pytest.mark.parametrize(
    ("turn", "reason", "note"),
    [
        ("fail", "run_failed", "your turn failed"),
        ("guarded", "run_failed", "your turn failed"),
        ("cancel", "stop", "the user stopped your turn"),
    ],
)
async def test_the_kernel_pauses_an_automatic_turn_that_cannot_go_on(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, turn: Any, reason: str, note: str
) -> None:
    async def fails(_run: Run) -> None:
        raise RuntimeError("provider down")

    async def cancelled(run: Run) -> None:
        harness.runs.cancel_by_session("coder", "session-one", project_id=None, reason="user")
        await asyncio.Event().wait()

    if turn == "guarded":
        start_run = harness.loop.start_run

        async def guard_automatic(*args: Any, **kwargs: Any) -> Run:
            if kwargs["run_kind"] == RunKind.SYSTEM:
                async with harness.runs.session_admission_guard(_ADDRESS):
                    return await start_run(*args, **kwargs)
            return await start_run(*args, **kwargs)

        monkeypatch.setattr(harness.loop, "start_run", guard_automatic)
    else:
        harness.loop.turns = [_works, {"fail": fails, "cancel": cancelled}[turn]]

    await harness.command("Fix the flaky test")
    await harness.settle()

    expected_turns = 0 if turn == "guarded" else 1
    assert len(harness.loop.started) == expected_turns + 1
    assert harness.goal()["turns"] == expected_turns
    assert harness.goal()["status"] == "paused"
    assert harness.goal()["pause_reason"] == reason
    assert harness.notes()[-1] == (
        f"The goal was paused because {note}. The user can resume it with /goal resume."
    )


@pytest.mark.parametrize("reason", ["Choose Tuesday or Friday", "Provide the room number", None])
async def test_goal_status_only_shows_the_current_blocker(
    harness: _Harness, reason: str | None
) -> None:
    goal: dict[str, Any] = {"objective": "Prepare meeting", "turns": 3, "max_turns": 30}
    if reason is not None:
        goal["blocked_reason"] = reason
    for status in ("blocked", "active", "paused", "complete"):
        goal["status"] = status
        harness.sessions.set_metadata(_ADDRESS, {SESSION_GOAL_META_KEY: goal})
        text = await harness.command(None)
        assert goal["objective"] in text
        if reason is not None:
            assert (reason in text) == (status == "blocked")
        else:
            assert "None" not in text


@pytest.mark.parametrize("queued_result", ["none", "same_generation", "new_generation"])
async def test_a_user_reply_reactivates_a_blocked_goal_but_background_results_do_not(
    harness: _Harness,
    queued_result: str,
) -> None:
    harness.loop.turns = [_marks(harness.goals, "blocked")]
    await harness.command("Deploy the service")
    await harness.settle()
    assert harness.goal()["status"] == "blocked"

    # A background result wakes the Session with an internal Run.
    harness.loop.turns = [_works]
    await harness.loop.start_run(
        "coder",
        "Background command finished.",
        session_id="session-one",
        internal=True,
        reply_surface=None,
        project_id=None,
        run_kind=RunKind.SYSTEM,
    )
    await harness.settle()
    assert harness.goal()["status"] == "blocked"
    assert len(harness.loop.started) == 2

    generation = harness.sessions.get(_ADDRESS).generation_id

    async def background(run: Run) -> None:
        run.terminal_payload_extras["history_generation_id"] = generation

    async def reply(run: Run) -> None:
        if queued_result != "none":
            run.terminal_payload_extras["history_generation_id"] = (
                "previous-session" if queued_result == "new_generation" else generation
            )
            await harness.runs.enqueue(
                _ADDRESS, background, internal=True, admission=RunAdmission(run_kind=RunKind.SYSTEM)
            )

    harness.loop.turns = [_marks(harness.goals, "complete")]
    await harness.user_run(reply)
    await harness.settle()
    if queued_result == "new_generation":
        assert harness.goal()["status"] == "blocked"
        assert [row["event"] for row in harness.rows()] == ["set", "blocked"]
        return

    assert harness.loop.started[-1] == (
        goal_continuation_text({"objective": "Deploy the service", "turns": 1}),
        RunKind.SYSTEM,
    )
    assert harness.goal()["status"] == "complete"
    assert harness.goal()["turns"] == 1
    assert [row["event"] for row in harness.rows()] == [
        "set",
        "blocked",
        "reactivated",
        "turn",
        "complete",
    ]


@pytest.mark.parametrize("unavailable", [False, True], ids=["pending", "unavailable"])
async def test_running_background_work_holds_the_next_automatic_turn(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, unavailable: bool
) -> None:
    async def pending(_address: SessionAddress) -> bool:
        if unavailable and harness.work_pending:
            raise PermissionError("Pending work unavailable")
        return harness.work_pending

    monkeypatch.setattr(harness.goals, "_work_pending", pending)
    harness.work_pending = True

    await harness.command("Run the benchmark suite")
    await harness.settle()
    assert len(harness.loop.started) == 1
    assert harness.goal()["turns"] == 0
    # Unknown wake state retains the same fallback as known pending work.
    assert _ADDRESS in harness.goals._deferred  # noqa: SLF001

    # The work's result wakes the Session; that Run's end continues the goal.
    harness.work_pending = False
    harness.loop.turns = [_works, _marks(harness.goals, "complete")]
    await harness.loop.start_run(
        "coder",
        "Background command finished.",
        session_id="session-one",
        internal=True,
        reply_surface=None,
        project_id=None,
        run_kind=RunKind.SYSTEM,
    )
    await harness.settle()

    assert harness.loop.started[-1] == (
        goal_continuation_text({"objective": "Run the benchmark suite", "turns": 1}),
        RunKind.SYSTEM,
    )
    assert harness.goal()["status"] == "complete"


@pytest.mark.parametrize("change", ["replace", "resume"])
async def test_a_new_goal_decision_supersedes_an_unfinished_pause(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    harness.work_pending = True
    entered, release = asyncio.Event(), asyncio.Event()
    # Hold an old failure before it reads the Goal, or a committed pause
    # while it waits for History. The next Goal must keep its own fallback.
    method = "_after_run" if change == "replace" else "_record"
    original = getattr(harness.goals, method)

    async def hold_once(*args: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(harness.goals, method, original)
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    async def fail(_run: Run) -> None:
        raise RuntimeError("provider down")

    monkeypatch.setattr(harness.goals, method, hold_once)
    if change == "replace":
        harness.loop.turns = [fail]
    await harness.command("Original goal")
    pause = None
    if change == "resume":
        await harness.settle()
        pause = asyncio.create_task(harness.goals.pause_for_stop(_ADDRESS))
    try:
        await entered.wait()
        await harness.command("New goal" if change == "replace" else "resume")
        if pause is not None:
            await harness.settle()
    finally:
        release.set()
        if pause is not None:
            await pause
    await harness.settle()
    assert harness.goal()["status"] == "active"
    assert _ADDRESS in harness.goals._deferred  # noqa: SLF001


async def test_queued_failure_supersedes_an_unreadable_success(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    successor_started = asyncio.Event()
    read = harness.sessions.metadata_value_async

    async def read_once(address: SessionAddress, key: str) -> Any:
        monkeypatch.setattr(harness.sessions, "metadata_value_async", read)
        await successor_started.wait()
        raise DatabaseUnavailableError("Session database busy")

    async def fail(_run: Run) -> str:
        successor_started.set()
        raise RuntimeError("provider down")

    async def queue_successor(_run: Run) -> None:
        monkeypatch.setattr(harness.sessions, "metadata_value_async", read_once)
        await harness.runs.enqueue(_ADDRESS, fail)

    harness.loop.turns = [queue_successor]
    await harness.command("Finish the report")
    await harness.settle()

    assert harness.goal()["pause_reason"] == "run_failed"
    assert harness.goal()["turns"] == 0
    assert _ADDRESS not in harness.goals._deferred  # noqa: SLF001


@pytest.mark.parametrize(
    "unreadable",
    [
        "pending-work",
        "reply-surface",
        "goal",
        "goal-failure",
        "goal-blocked",
        "goal-replaced",
        "goal-archived",
    ],
)
async def test_unavailable_session_input_keeps_the_goal_fallback(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, unreadable: str
) -> None:
    from core.automation import goals as module

    entered, release = asyncio.Event(), asyncio.Event()

    async def unavailable(_address: SessionAddress) -> bool:
        raise PermissionError("Pending work unavailable")

    async def fallback(delay: float) -> None:
        assert delay == (
            module.GOAL_WAIT_FALLBACK_SECONDS
            if unreadable == "pending-work"
            else module._GOAL_READ_RETRY_SECONDS
        )
        entered.set()
        await release.wait()

    if unreadable == "pending-work":
        monkeypatch.setattr(harness.goals, "_work_pending", unavailable)
    elif unreadable.startswith("goal"):
        read = harness.sessions.metadata_value_async

        async def read_once(address: SessionAddress, key: str) -> Any:
            monkeypatch.setattr(harness.sessions, "metadata_value_async", read)
            raise DatabaseUnavailableError("Session database busy")

        monkeypatch.setattr(harness.sessions, "metadata_value_async", read_once)
        if unreadable != "goal":

            async def fail(run: Run) -> None:
                if unreadable == "goal-blocked":
                    await _marks(harness.goals, "blocked")(run)
                raise RuntimeError("provider down")

            harness.loop.turns = [fail]
    else:
        session = harness.sessions.get(_ADDRESS)
        surface = ReplySurface.channel(
            platform="telegram", platform_display_name="Telegram", channel_id="tg-main"
        )
        session.add_note(surface.to_note_content())
        latest_note = type(session).latest_note_async

        async def read_surface(instance: Any, prefix: str) -> ChatMessage | None:
            if not release.is_set():
                raise PermissionError("Session storage unavailable")
            return await latest_note(instance, prefix)

        relay = AsyncMock()
        harness.goals.set_run_relay(relay)
        monkeypatch.setattr(type(session), "latest_note_async", read_surface)
    monkeypatch.setattr(module, "_sleep", fallback)
    await harness.command("Finish the report")
    await entered.wait()
    await harness.settle()
    assert len(harness.loop.started) == 1
    harness.loop.turns = [_marks(harness.goals, "complete")]
    deferred = harness.goals._deferred[_ADDRESS]  # noqa: SLF001
    if unreadable in ("goal-replaced", "goal-archived"):
        if unreadable == "goal-replaced":
            await harness.command("Review the budget")
        else:
            await harness.sessions.archive(_ADDRESS)
            session = harness.sessions.create(
                _ADDRESS.agent_id,
                _ADDRESS.session_id,
                metadata={
                    SESSION_GOAL_META_KEY: {"objective": "Review the budget", "status": "blocked"}
                },
            )

            async def reply(run: Run) -> None:
                run.terminal_payload_extras["history_generation_id"] = session.generation_id

            await harness.user_run(reply)
        await harness.settle()
        release.set()
        assert deferred.cancelled()
        assert harness.goal()["objective"] == "Review the budget"
        assert harness.goal()["status"] == "complete"
        return
    if unreadable in ("goal-failure", "goal-blocked"):
        generation = harness.sessions.get(_ADDRESS).generation_id
        await harness.runs.start(
            _ADDRESS, _works, admission=RunAdmission(expected_session_generation_id=generation)
        )
        await harness.settle()
    release.set()
    await deferred
    await harness.settle()
    if unreadable == "goal-failure":
        assert harness.goal()["pause_reason"] == "run_failed"
        assert len(harness.loop.started) == 1
        return
    if unreadable == "goal-blocked":
        assert [row["event"] for row in harness.rows()] == [
            "set",
            "blocked",
            "reactivated",
            "turn",
            "complete",
        ]
    assert len(harness.loop.started) == 2
    assert harness.loop.started[-1] == (
        goal_continuation_text({"objective": "Finish the report", "turns": 1}),
        RunKind.SYSTEM,
    )
    assert harness.goal()["status"] == "complete"
    if unreadable == "reply-surface":
        relay.assert_awaited_once()
        assert relay.await_args is not None and relay.await_args.args[1] == surface


async def test_shutdown_drains_a_goal_fallback_that_is_preparing_a_run(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.automation import goals as module

    harness.work_pending = True
    waiting, wake, preparing, admit = (asyncio.Event() for _ in range(4))
    start_run = harness.loop.start_run

    async def fallback(_delay: float) -> None:
        waiting.set()
        await wake.wait()

    async def held_start(*args: Any, **kwargs: Any) -> Run:
        if kwargs["run_kind"] is RunKind.SYSTEM:
            preparing.set()
            await admit.wait()
        return await start_run(*args, **kwargs)

    monkeypatch.setattr(module, "_sleep", fallback)
    monkeypatch.setattr(harness.loop, "start_run", held_start)
    await harness.command("Finish the report")
    await waiting.wait()
    deferred = harness.goals._deferred[_ADDRESS]  # noqa: SLF001
    try:
        wake.set()
        await preparing.wait()
        await harness.goals.aclose()
        assert deferred.done()
    finally:
        wake.set()
        admit.set()
        await asyncio.gather(deferred, return_exceptions=True)
    assert [kind for _, kind in harness.loop.started] == [RunKind.USER]
    assert harness.goal()["turns"] == 0


@pytest.mark.parametrize("command", ["pause", "clear"])
async def test_goal_commands_commit_one_row_with_the_original_generation(
    harness: _Harness, command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = harness.sessions
    goal = {"objective": "Original", "status": "active"}
    sessions.mutate_metadata(_ADDRESS, lambda meta: meta.update(goal=goal))
    generation = sessions.get(_ADDRESS).generation_id

    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise DatabaseUnavailableError("Session database busy")

    with monkeypatch.context() as outage:
        outage.setattr(_store_mutations, "append_messages", unavailable)
        with pytest.raises(DatabaseUnavailableError):
            await harness.command(command)
    assert harness.goal() == goal and not harness.rows() and not harness.changes

    await harness.command(command)
    await harness.command(command)
    moved = SessionAddress(None, "coder", "moved")
    await sessions.move(_ADDRESS, moved)
    replacement = {"objective": "Replacement", "status": "active"}
    sessions.create(
        _ADDRESS.agent_id, _ADDRESS.session_id, metadata={SESSION_GOAL_META_KEY: replacement}
    )
    with pytest.raises(SessionNotFoundError):
        await harness.command(command, generation_id=generation)
    assert harness.goal() == replacement and not harness.rows()
    assert harness.rows(moved) == (
        [{"event": "cleared"}] if command == "clear" else [{"event": "paused", "reason": "user"}]
    )
    assert harness.changes == [(_ADDRESS, True)]


async def test_goal_changes_stay_between_outputs_live_and_in_run_history(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = harness.sessions
    sessions.mutate_metadata(
        _ADDRESS, lambda meta: meta.update(goal={"objective": "Work", "status": "paused"})
    )
    manager = ChatRunManager(persistence=sessions)
    goals = GoalService(sessions=sessions, run_manager=manager, chat_loop=cast(Any, harness.loop))
    session = sessions.get(_ADDRESS)
    expected = ["Before", "paused", "resumed", "Working", "cleared", "After"]

    async def executor(run: Run) -> None:
        writer = session.for_run(run.id)

        async def answer(text: str) -> None:
            message = ChatMessage.assistant(model="test/model", content=text)
            await writer.append_async(message)
            run.emit("assistant_output", {"message": message.to_dict()})

        async def change(command: str) -> None:
            outcome = await goals.execute_command(
                CommandExecutionContext(
                    agent_id="coder",
                    session_id=_ADDRESS.session_id,
                    project_id=None,
                    reply_surface=ReplySurface.webui(),
                    command_text=f"/goal {command}",
                    expected_generation_id=session.generation_id,
                ),
                command,
            )
            assert not outcome.runs

        # No input or work yet. A change made during admission stays
        # before this Run, even if another display Note follows it.
        await change("resume")
        await answer("Before")
        await change("pause")

        # A busy resume has no new Run to carry the row. A failed write
        # must leave the goal paused and emit no phantom live change.
        def unavailable(*args: Any, **kwargs: Any) -> None:
            raise DatabaseUnavailableError("Session database busy")

        with monkeypatch.context() as outage:
            outage.setattr(_store_mutations, "append_messages", unavailable)
            with pytest.raises(DatabaseUnavailableError):
                await change("resume")
        assert harness.goal()["status"] == "paused"
        await change("resume")
        await answer("Working")
        await change("clear")
        await answer("After")
        assert run.timeline is not None
        block = next(row for row in run.timeline.snapshot() if row["type"] == "assistant_run")
        assert [child.get("event", child.get("content")) for child in block["items"]] == expected

    run = await manager.start(_ADDRESS, executor)
    await run.wait()
    assert [row["event"] for row in harness.rows()] == ["resumed", "paused", "resumed", "cleared"]
    saved = await session.load_run_messages_async(run.id)
    assert [
        row.goal_event.event if row.goal_event else row.content
        for row in saved
        if row.role in {"note", "assistant"}
    ] == expected


async def test_goal_commands_pause_resume_and_clear(harness: _Harness) -> None:
    harness.loop.turns = [_marks(harness.goals, "blocked")]
    await harness.command("Write the migration")
    await harness.settle()

    assert await harness.command("pause") == "Goal paused. Resume it with /goal resume."
    assert harness.goal()["pause_reason"] == "user"
    paused = dict(harness.goal())
    starts = list(harness.loop.started)
    for invalid in ("--max 0", "--max", "--max=", "Summarize --max ", "Summarize --max= "):
        assert await harness.command(invalid) == "Use --max with a number from 1 to 200."
        assert harness.goal() == paused and harness.loop.started == starts
    # The user paused it and knows; the Agent gets no pause note, only the row shows it.
    assert not any(note.startswith("The goal was paused") for note in harness.notes())
    assert harness.rows()[-1] == {"event": "paused", "reason": "user"}

    harness.loop.turns = [_marks(harness.goals, "complete")]
    await harness.command("resume")
    await harness.settle()
    assert harness.loop.started[-1] == ("/goal resume", RunKind.USER)
    resume_note = harness.loop.inputs[-1][1]
    assert resume_note is not None and resume_note.content == GOAL_RESUMED_TEXT
    assert harness.goal()["status"] == "complete"

    assert await harness.command("clear") == "Goal cleared."
    assert harness.rows()[-3:] == [
        {"event": "resumed"},
        {"event": "complete"},
        {"event": "cleared"},
    ]
    assert harness.sessions.metadata_value(_ADDRESS, SESSION_GOAL_META_KEY) is None
    assert await harness.command(None) == (
        "This session has no goal. Set one with /goal <objective>."
    )


@pytest.mark.parametrize("transition", ["set", "replace", "resume", "newer-goal"])
async def test_rejected_goal_command_restores_only_its_own_metadata(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, transition: str
) -> None:
    if transition in {"replace", "resume"}:
        harness.loop.turns = [_marks(harness.goals, "blocked")]
        await harness.command("Previous objective")
        await harness.settle()
        await harness.command("pause")
    previous = harness.sessions.metadata_value(_ADDRESS, SESSION_GOAL_META_KEY)
    rows = harness.rows()
    changed = harness.changes[:]
    newer = {"objective": "Newer objective", "status": "paused", "turns": 3}

    async def reject(*_args: Any, **_kwargs: Any) -> Run:
        if transition == "newer-goal":
            await harness.sessions.run_async(
                harness.sessions.mutate_metadata,
                _ADDRESS,
                lambda metadata: metadata.update({SESSION_GOAL_META_KEY: newer}),
            )
        raise AgentResolutionError("no usable route")

    monkeypatch.setattr(harness.loop, "start_run", reject)
    with pytest.raises(AgentResolutionError):
        await harness.command("resume" if transition == "resume" else "Requested objective")

    assert harness.sessions.metadata_value(_ADDRESS, SESSION_GOAL_META_KEY) == (
        newer if transition == "newer-goal" else previous
    )
    assert harness.rows() == rows
    assert harness.changes == changed
    assert harness.runs.active_runs() == []


async def test_a_goal_is_not_set_while_a_run_is_active(harness: _Harness) -> None:
    release = asyncio.Event()

    async def waits(_run: Run) -> None:
        await release.wait()

    await harness.user_run(waits)

    assert await harness.command("Ship it") == "Stop the current turn first, then set the goal."
    assert harness.sessions.metadata_value(_ADDRESS, SESSION_GOAL_META_KEY) is None
    release.set()
    await harness.settle()


@pytest.mark.parametrize(
    "pause",
    ["stop", "takeover", "restart", "restart-scan-busy", "restart-pause-busy", "restart-note-busy"],
)
async def test_stop_takeover_and_restart_pause_an_open_goal(
    harness: _Harness, pause: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.loop.turns = [_marks(harness.goals, "blocked")]
    await harness.command("Translate the docs")
    await harness.settle()
    harness.sessions.mutate_metadata(
        _ADDRESS, lambda metadata: metadata[SESSION_GOAL_META_KEY].update(status="active")
    )

    address = _ADDRESS
    if pause == "stop":
        assert await harness.goals.pause_for_stop(_ADDRESS)
    elif pause == "takeover":
        address = SessionAddress(None, "planner", _ADDRESS.session_id)
        takeover = SessionTakeover("move", _ADDRESS, address, None, None, None, "webui")
        await harness.sessions.move_for_takeover(
            takeover, (), finalize_metadata=harness.goals.stage_takeover_pause
        )
        harness.goals.takeover_committed(_ADDRESS, address, paused=True)
        assert harness.changes[-1] == (address, True)
    elif pause.startswith("restart-"):

        def unavailable(*_args: Any, **_kwargs: Any) -> Any:
            raise DatabaseUnavailableError("Session database busy")

        with monkeypatch.context() as outage:
            if pause == "restart-scan-busy":
                outage.setattr(harness.sessions, "live_addresses_with_metadata_field", unavailable)
            elif pause == "restart-pause-busy":
                outage.setattr(harness.sessions, "mutate_metadata_with_note", unavailable)
            else:
                outage.setattr(_store_mutations, "append_messages", unavailable)
            assert harness.goals.pause_after_restart() == 0
            assert harness.goal()["status"] == "active"
            assert not any(row["event"] == "paused" for row in harness.rows())
        if pause == "restart-note-busy":
            await harness.command(None)
            await harness.command(None)
            assert harness.goals.pause_after_restart() == 0
        else:
            await harness.user_run()
            await harness.settle()
        pause = "restart"
    else:
        assert harness.goals.pause_after_restart() == 1

    goal = await harness.goals.goal(address)
    assert goal is not None and goal["status"] == "paused"
    assert goal["pause_reason"] == pause
    assert [row for row in harness.rows(address) if row["event"] == "paused"] == [
        {"event": "paused", "reason": pause}
    ]
    assert harness.notes(address)[-1].startswith("The goal was paused because ")
    assert await harness.goals.pause_for_stop(address) is False


@pytest.mark.parametrize(
    "failure", ["live_addresses_with_metadata_field", "mutate_metadata_with_note"]
)
async def test_deferred_restart_pause_follows_the_original_session_only(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    exempt = SessionAddress(None, "coder", "exempt")
    moved = SessionAddress(None, "coder", "moved")
    replacement = {"objective": "Stay active", "status": "active"}
    harness.sessions.create(
        exempt.agent_id, exempt.session_id, metadata={SESSION_GOAL_META_KEY: replacement}
    )
    harness.sessions.mutate_metadata(
        _ADDRESS, lambda meta: meta.update(goal={"objective": "Pause me", "status": "active"})
    )

    def unavailable(*_args: Any, **_kwargs: Any) -> None:
        raise DatabaseUnavailableError("Session database busy")

    with monkeypatch.context() as outage:
        outage.setattr(harness.sessions, failure, unavailable)
        assert harness.goals.pause_after_restart(skip_addresses=[exempt]) == 0
    await harness.sessions.move(_ADDRESS, moved)
    await harness.sessions.move(exempt, _ADDRESS)
    await harness.command(None)
    assert harness.goal() == replacement
    assert harness.rows() == []

    context = CommandExecutionContext(moved.agent_id, moved.session_id, None, ReplySurface.webui())
    await asyncio.gather(*(harness.goals.execute_command(context, None) for _ in range(2)))
    goal = await harness.goals.goal(moved)
    assert goal is not None and goal["status"] == "paused"
    assert [m.goal_event.to_dict() for m in harness.sessions.get(moved).load() if m.goal_event] == [
        {"event": "paused", "reason": "restart"}
    ]
    assert harness.changes == [(moved, True)]


@pytest.mark.parametrize("has_goal", [False, True])
async def test_stop_leaves_a_queued_user_run_to_finish(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, has_goal: bool
) -> None:
    started, successor_started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def work(_run: Run) -> None:
        started.set()
        await asyncio.Event().wait()

    async def successor(_run: Run) -> str:
        successor_started.set()
        await release.wait()
        return "queued answer"

    if has_goal:
        harness.loop.turns = [_works, work]
        await harness.command("Finish the work")
    else:
        await harness.user_run(work)
    await started.wait()
    queued = await harness.runs.enqueue(_ADDRESS, successor)
    run_async = harness.sessions.run_async

    async def held_pause(operation: Any, *args: Any, **kwargs: Any) -> Any:
        if operation == harness.goals._pause_metadata:  # noqa: SLF001
            await successor_started.wait()
        return await run_async(operation, *args, **kwargs)

    monkeypatch.setattr(harness.sessions, "run_async", held_pause)
    harness.runs.cancel_by_session("coder", "session-one", project_id=None, reason="user")
    try:
        async with asyncio.timeout(2):
            await harness.goals.pause_for_stop(_ADDRESS)
        user_run = await queued.future
        assert user_run.run_kind == RunKind.USER
        assert not user_run.cancel_requested
        if has_goal:
            assert harness.goal()["status"] == "paused"
    finally:
        release.set()
    await harness.settle()


@pytest.mark.parametrize("command", ["pause", "clear", "resume", "stop"])
async def test_goal_commands_and_tool_updates_do_not_invert_the_history_lock(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    harness.loop.turns = [_marks(harness.goals, "blocked")]
    await harness.command("Finish the work")
    await harness.settle()
    if command != "resume":
        harness.sessions.mutate_metadata(
            _ADDRESS, lambda metadata: metadata[SESSION_GOAL_META_KEY].update(status="active")
        )
    tool_entered, waiting_for_history, release_run = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    write_lock = harness.sessions.write_lock

    def observe_wait(address: SessionAddress) -> Any:
        waiting_for_history.set()
        return write_lock(address)

    async def tool(run: Run) -> None:
        # Chat holds this lock through the assistant Tool calls and their results.
        async with harness.sessions.write_lock(_ADDRESS):
            tool_entered.set()
            await waiting_for_history.wait()
            await harness.goals.update_from_agent(_ADDRESS, "complete", run_id=run.id)
        await release_run.wait()

    await harness.user_run(tool)
    await tool_entered.wait()
    monkeypatch.setattr(harness.sessions, "write_lock", observe_wait)
    try:
        async with asyncio.timeout(2):
            if command == "stop":
                await harness.goals.pause_for_stop(_ADDRESS)
            else:
                await harness.command(command)
    finally:
        release_run.set()
    await harness.settle()


@pytest.mark.parametrize("transition", ["stop", "pause", "clear"])
@pytest.mark.parametrize("stage", ["surface", "admission"])
async def test_goal_transitions_serialize_with_automatic_admission(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    transition: str,
    stage: str,
) -> None:
    entered, release, release_run = asyncio.Event(), asyncio.Event(), asyncio.Event()
    start_run = harness.loop.start_run
    latest_surface = harness.goals._latest_reply_surface  # noqa: SLF001

    async def held_surface(address: SessionAddress) -> ReplySurface | None:
        if stage == "surface":
            entered.set()
            await release.wait()
        return await latest_surface(address)

    async def held_start(*args: Any, **kwargs: Any) -> Run:
        if stage == "admission" and kwargs["run_kind"] == RunKind.SYSTEM:
            entered.set()
            await release.wait()
        return await start_run(*args, **kwargs)

    async def work(run: Run) -> None:
        await release_run.wait()

    monkeypatch.setattr(harness.goals, "_latest_reply_surface", held_surface)
    monkeypatch.setattr(harness.loop, "start_run", held_start)
    harness.loop.turns = [_works, work]
    await harness.command("Finish the work")
    await entered.wait()

    async def change() -> None:
        if transition == "stop":
            assert await harness.goals.pause_for_stop(_ADDRESS)
        else:
            await harness.command(transition)

    changing = asyncio.create_task(change())
    try:
        if stage == "surface":
            await changing
        else:
            # The admitted start and the transition cannot both pass their boundary.
            await asyncio.sleep(0)
            assert not changing.done()
        release.set()
        await changing
        if stage == "admission" and transition == "stop":
            active = harness.runs.active_run(
                agent_id=_ADDRESS.agent_id, session_id=_ADDRESS.session_id, project_id=None
            )
            assert active is None or active.cancel_requested
        release_run.set()
        await harness.settle()
    finally:
        release.set()
        release_run.set()
        await changing

    automatic = [kind for _text, kind in harness.loop.started if kind == RunKind.SYSTEM]
    assert len(automatic) <= (1 if stage == "admission" else 0)
    goal = harness.sessions.metadata_value(_ADDRESS, SESSION_GOAL_META_KEY)
    if transition == "clear":
        assert goal is None
    else:
        assert goal["status"] == "paused"
        assert goal["pause_reason"] == ("stop" if transition == "stop" else "user")
