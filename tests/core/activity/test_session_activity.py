"""Session activity: working, waiting and idle across Runs, commands, results and Sub-Agents.

Runs come from a real ``ChatRunManager``; commands, held results and Sub-Agent
links are fakes the test sets. Time is a controlled clock: the idle settle
period passes only when the test lets it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio

from core.activity import (
    IDLE,
    IDLE_SETTLE_SECONDS,
    FinishedWork,
    SessionActivity,
    SessionActivityState,
    WaitingFor,
)
from core.runs import ChatRunManager, Run, RunAdmission
from core.sessions import SessionAddress
from core.subagents.links import SubAgentLink
from core.tools.command_manager import CommandNotFoundError
from core.utils.timestamps import format_canonical_timestamp

pytestmark = pytest.mark.asyncio

PARENT = SessionAddress("project", "lead", "parent")
CHILD = SessionAddress("project", "worker", "child")
GRANDCHILD = SessionAddress("project", "helper", "grandchild")
DIRECT = SessionAddress("project", "worker", "talks-to-user")
START = datetime(2026, 10, 21, 9, 0, tzinfo=UTC)

Callbacks = list[Callable[..., None]]


def _subscribe(callbacks: Callbacks, callback: Callable[..., None]) -> Callable[[], None]:
    callbacks.append(callback)
    return lambda: callbacks.remove(callback)


@dataclass
class _Clock:
    """Wall clock, monotonic time and the settle sleep, all under the test's control."""

    seconds: float = 0.0
    wall_offset: float = 0.0
    sleepers: list[asyncio.Future[None]] = field(default_factory=list)

    def now(self) -> datetime:
        return START + timedelta(seconds=self.seconds + self.wall_offset)

    def monotonic(self) -> float:
        return self.seconds

    async def sleep(self, delay: float) -> None:
        assert 0 < delay <= IDLE_SETTLE_SECONDS
        future = asyncio.get_running_loop().create_future()
        self.sleepers.append(future)
        await future

    async def settle(self) -> None:
        """Let the settle period of every Session waiting for it pass."""
        self.seconds += IDLE_SETTLE_SECONDS
        sleepers, self.sleepers = self.sleepers, []
        for sleeper in sleepers:
            if not sleeper.done():
                sleeper.set_result(None)
        await _turns()


@dataclass
class _Commands:
    pending: dict[SessionAddress, int] = field(default_factory=dict)
    owners: dict[str, SessionAddress] = field(default_factory=dict)
    callbacks: Callbacks = field(default_factory=list)

    def add_changed_callback(self, callback: Callable[[str], None]) -> Callable[[], None]:
        return _subscribe(self.callbacks, callback)

    def pending_wakes(self, owner: SessionAddress) -> int:
        return self.pending.get(owner, 0)

    def report(self, command_id: str) -> SimpleNamespace:
        if command_id not in self.owners:
            raise CommandNotFoundError(command_id)
        return SimpleNamespace(owner=self.owners[command_id])

    def set(self, command_id: str, owner: SessionAddress, pending: int) -> None:
        self.owners[command_id] = owner
        self.pending[owner] = pending
        for callback in list(self.callbacks):
            callback(command_id)


@dataclass
class _Completions:
    pending: dict[SessionAddress, int] = field(default_factory=dict)
    callbacks: Callbacks = field(default_factory=list)

    def add_completion_changed_callback(
        self, callback: Callable[[SessionAddress], None]
    ) -> Callable[[], None]:
        return _subscribe(self.callbacks, callback)

    def pending_completion_wakes(self, address: SessionAddress) -> int:
        return self.pending.get(address, 0)

    def set(self, address: SessionAddress, pending: int) -> None:
        self.pending[address] = pending
        for callback in list(self.callbacks):
            callback(address)


@dataclass
class _SubAgents:
    links: dict[SessionAddress, SubAgentLink] = field(default_factory=dict)
    forwarding: set[SessionAddress] = field(default_factory=set)
    callbacks: Callbacks = field(default_factory=list)
    moved_callbacks: Callbacks = field(default_factory=list)

    def link(
        self,
        child: SessionAddress,
        parent: SessionAddress,
        reply_target: str,
        *,
        generation_id: str | None = None,
    ) -> None:
        self.links[child] = SubAgentLink(
            child.session_id, child, parent, "", reply_target, generation_id=generation_id
        )

    def live_generations(self) -> _SubAgents:
        return self

    def lookup(self, addresses: Sequence[SessionAddress]) -> tuple[str | None, ...]:
        return tuple(
            link.generation_id if (link := self.links.get(address)) else None
            for address in addresses
        )

    def add_moved_callback(
        self, callback: Callable[[SessionAddress, SessionAddress], None]
    ) -> Callable[[], None]:
        return _subscribe(self.moved_callbacks, callback)

    def move(self, source: SessionAddress, target: SessionAddress) -> None:
        if source in self.links:
            self.links[target] = replace(self.links.pop(source), session=target)
        for child, link in self.links.items():
            if link.parent == source:
                self.links[child] = replace(link, parent=target)
        for callback in list(self.moved_callbacks):
            callback(source, target)

    def add_forwarding_changed_callback(
        self, callback: Callable[[SessionAddress], None]
    ) -> Callable[[], None]:
        return _subscribe(self.callbacks, callback)

    def forwarding_pending(
        self, address: SessionAddress, *, generation_id: str | None = None
    ) -> bool:
        return address in self.forwarding

    async def parent_link(self, address: SessionAddress) -> SubAgentLink | None:
        return self.links.get(address)

    async def parent_links(
        self, addresses: Sequence[SessionAddress]
    ) -> dict[SessionAddress, SubAgentLink]:
        return {
            address: link
            for address in addresses
            if (link := await self.parent_link(address)) is not None
        }

    async def child_sessions(self, address: SessionAddress) -> list[SessionAddress]:
        return [link.session for link in self.links.values() if link.parent == address]

    async def parent_answer_pending(self, address: SessionAddress) -> bool:
        return False

    def forwarded(self, address: SessionAddress) -> None:
        self.forwarding.discard(address)
        self.forwarding_changed(address)

    def forwarding_changed(self, address: SessionAddress) -> None:
        for callback in list(self.callbacks):
            callback(address)


@dataclass
class _World:
    runs: ChatRunManager
    commands: _Commands
    completions: _Completions
    subagents: _SubAgents
    clock: _Clock
    activity: SessionActivity
    changes: list[tuple[SessionAddress, SessionActivityState, FinishedWork | None]]
    gates: dict[str, asyncio.Event] = field(default_factory=dict)

    async def start(
        self,
        address: SessionAddress,
        *,
        contributes: bool = True,
        publish: bool = True,
        generation_id: str | None = None,
    ) -> Run:
        gate = asyncio.Event()

        async def execute(_run: Run) -> str:
            await gate.wait()
            return "done"

        run = await self.runs.start(
            address,
            execute,
            admission=RunAdmission(
                contributes_to_agent_activity=contributes,
                expected_session_generation_id=generation_id,
            ),
        )
        self.gates[run.id] = gate
        if publish:
            await _turns()
        return run

    async def finish(self, run: Run) -> None:
        self.gates[run.id].set()
        await run.wait()
        await _turns()

    def states(self, address: SessionAddress) -> list[str]:
        return [state.state for changed, state, _work in self.changes if changed == address]


async def _turns(count: int = 30) -> None:
    for _ in range(count):
        await asyncio.sleep(0)


@pytest_asyncio.fixture
async def world() -> AsyncIterator[_World]:
    runs = ChatRunManager()
    commands, completions, subagents, clock = _Commands(), _Completions(), _SubAgents(), _Clock()
    activity = SessionActivity(
        sessions=subagents,
        runs=runs,
        commands=commands,
        completions=completions,
        subagents=subagents,
        clock=clock.now,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    changes: list[tuple[SessionAddress, SessionActivityState, FinishedWork | None]] = []
    activity.add_changed_callback(lambda *change: changes.append(change))
    world = _World(runs, commands, completions, subagents, clock, activity, changes)
    try:
        yield world
    finally:
        await activity.aclose()
        await runs.aclose()


async def test_a_session_waits_for_its_commands_and_results_and_ends_one_span(
    world: _World,
) -> None:
    run = await world.start(PARENT)
    span_id = world.activity.state(PARENT).work_span_id
    assert span_id
    assert world.activity.state(PARENT) == SessionActivityState(
        "working", START, work_span_id=span_id
    )
    world.commands.set("cmd", PARENT, 1)
    world.clock.seconds = 30
    await world.finish(run)

    # The command will wake the Session: waiting, in the same span.
    waiting = SessionActivityState("waiting", START, WaitingFor(commands=1), work_span_id=span_id)
    assert world.activity.state(PARENT) == waiting
    assert world.activity.snapshot() == [(PARENT, waiting)]
    assert await world.activity.pending_wakes(PARENT) == WaitingFor(commands=1)
    # Its result reaches completion delivery, which holds it until it wakes the Session.
    world.completions.set(PARENT, 1)
    world.commands.set("cmd", PARENT, 0)
    await _turns()
    assert world.activity.state(PARENT).waiting_for == WaitingFor(results=1)
    assert await world.activity.pending_wakes(PARENT) == WaitingFor(results=1)

    world.clock.seconds = 45
    world.completions.set(PARENT, 0)
    await _turns()
    world.clock.seconds = 46
    # Fresh admission queries do not inherit the display's settle period.
    assert not await world.activity.pending_wakes(PARENT)
    # Idle only after the settle period, confirmed by a recheck.
    assert world.activity.state(PARENT).state == "waiting"
    await world.clock.settle()

    assert world.activity.state(PARENT) == IDLE
    assert world.activity.snapshot() == []
    assert world.states(PARENT) == ["working", "waiting", "waiting", "idle"]
    # The span ends when the Session became idle, not when that was confirmed.
    assert world.changes[-1][2] == FinishedWork(
        started_at=START,
        finished_at=START + timedelta(seconds=45),
        duration_ms=45_000,
        work_span_id=span_id,
    )
    assert all(work is None for _address, _state, work in world.changes[:-1])


@pytest.mark.parametrize("contributes", [True, False])
async def test_a_run_that_finishes_before_the_first_recompute_still_records_its_span(
    world: _World, contributes: bool
) -> None:
    async def finish_immediately(_run: Run) -> str:
        world.clock.seconds = 3
        return "done"

    run = await world.runs.start(
        PARENT,
        finish_immediately,
        admission=RunAdmission(contributes_to_agent_activity=contributes),
    )
    await run.wait()
    events = [event async for event in run.subscribe()]
    assert events[-1].payload["timing"]["work_started_at"] == format_canonical_timestamp(START)
    span_id = events[-1].payload["timing"]["work_span_id"]
    assert world.activity.state(PARENT) == SessionActivityState(
        "working", START, contributes_to_agent_activity=contributes, work_span_id=span_id
    )
    await _turns()

    # A second fast Run in the same span supersedes the first idle time.
    async def finish_again(_run: Run) -> str:
        world.clock.seconds = 3.4
        return "done"

    second = await world.runs.start(PARENT, finish_again)
    await second.wait()
    await _turns()
    await world.clock.settle()

    assert world.states(PARENT) == ["working", "idle"]
    assert world.changes[-1][2] == FinishedWork(
        started_at=START,
        finished_at=START + timedelta(seconds=3.4),
        duration_ms=3400,
        work_span_id=span_id,
    )


@pytest.mark.parametrize("during_recheck", [False, True])
async def test_a_run_inside_the_settle_period_continues_the_span(
    world: _World, monkeypatch: pytest.MonkeyPatch, during_recheck: bool
) -> None:
    if during_recheck:
        world.subagents.link(CHILD, PARENT, "user")
        await world.start(CHILD)
    first = await world.start(PARENT)
    span_id = world.activity.state(PARENT).work_span_id
    world.clock.seconds = 10
    await world.finish(first)
    # Idle, but not yet confirmed: nothing is published.
    assert world.states(PARENT) == ["working"]

    release = asyncio.Event()
    if during_recheck:
        entered = asyncio.Event()
        parent_link = world.subagents.parent_link

        async def blocked_link(address: SessionAddress) -> SubAgentLink | None:
            if address == CHILD:
                entered.set()
                await release.wait()
            return await parent_link(address)

        monkeypatch.setattr(world.subagents, "parent_link", blocked_link)
        await world.clock.settle()
        await entered.wait()

    world.clock.seconds += 1
    # A Run excluded from Agent activity is work all the same.
    second = await world.start(PARENT, contributes=False)
    release.set()
    await world.clock.settle()
    assert world.activity.state(PARENT) == SessionActivityState(
        "working", START, contributes_to_agent_activity=False, work_span_id=span_id
    )
    assert all(work is None for address, _state, work in world.changes if address == PARENT)
    world.clock.seconds = 20
    await world.finish(second)
    await world.clock.settle()

    assert world.states(PARENT) == ["working", "working", "idle"]
    assert world.changes[-1][2] == FinishedWork(
        START, START + timedelta(seconds=20), 20_000, span_id
    )
    # Both Runs record the span they belong to with their terminal timing.
    assert [_work_started_at(run) for run in (first, second)] == [
        format_canonical_timestamp(START)
    ] * 2
    assert {run.events[-1].payload["timing"]["work_span_id"] for run in (first, second)} == {
        span_id
    }
    # A new span after idle remains distinct even if the clock repeats the start.
    world.clock.wall_offset = -world.clock.seconds
    third = await world.start(PARENT)
    await world.finish(third)
    assert _work_started_at(third) == _work_started_at(first)
    assert third.events[-1].payload["timing"]["work_span_id"] != span_id


def _work_started_at(run: Run) -> object:
    return run.events[-1].payload["timing"].get("work_started_at")


@pytest.mark.parametrize(
    ("immediate", "expected_generation"),
    [(False, "replacement"), (True, "replacement"), (False, None)],
)
async def test_a_reused_address_starts_a_fresh_span_and_follows_its_new_parent(
    world: _World, immediate: bool, expected_generation: str | None
) -> None:
    world.subagents.link(CHILD, PARENT, "parent")
    first = await world.start(CHILD, generation_id="old")
    world.clock.seconds = 10
    await world.finish(first)

    world.clock.seconds = 11
    new_start = world.clock.now()
    world.subagents.link(CHILD, DIRECT, "parent", generation_id="replacement")
    second = await world.start(CHILD, generation_id=expected_generation, publish=not immediate)
    if immediate:
        await world.finish(second)
    span_id = world.activity.state(CHILD).work_span_id
    assert span_id != first.events[-1].payload["timing"]["work_span_id"]
    assert world.activity.state(CHILD) == SessionActivityState(
        "working", new_start, work_span_id=span_id
    )
    assert world.activity.state(DIRECT).waiting_for == WaitingFor(subagents=1)
    assert world.states(CHILD) == ["working", "working"]
    await world.clock.settle()
    assert world.activity.state(PARENT) == IDLE
    if not immediate:
        await world.finish(second)
    assert _work_started_at(second) == format_canonical_timestamp(new_start)


@pytest.mark.parametrize("removal", ["remove", "clear", "steer", "abandon"])
async def test_queued_input_contributes_until_it_leaves_the_queue(
    world: _World, removal: str
) -> None:
    run = await world.start(PARENT, contributes=False)
    span_id = world.activity.state(PARENT).work_span_id

    async def execute(_run: Run) -> None:
        raise AssertionError("The queued input must leave the Queue before starting")

    item = await world.runs.enqueue(PARENT, execute, steerable=True)
    await _turns()
    assert world.activity.state(PARENT).contributes_to_agent_activity

    if removal == "remove":
        assert world.runs.remove_queued(
            PARENT.agent_id, PARENT.session_id, item.item_id, project_id=PARENT.project_id
        )
    elif removal == "clear":
        assert (
            await world.runs.clear_queued_async(
                PARENT.agent_id, PARENT.session_id, project_id=PARENT.project_id
            )
            == 1
        )
    elif removal == "steer":
        world.runs.steer_queued(
            PARENT.agent_id, PARENT.session_id, item.item_id, project_id=PARENT.project_id
        )

        async def persist(_item: object) -> None:
            pass

        assert await world.runs.deliver_steering(run, persist)
    else:
        item.future.cancel()
    await _turns()
    assert world.activity.state(PARENT) == SessionActivityState(
        "working", START, contributes_to_agent_activity=False, work_span_id=span_id
    )


async def test_a_parent_waits_for_sub_agents_answering_it_until_their_answers_arrive(
    world: _World,
) -> None:
    # A cancelled observer must not interrupt propagation up the tree.
    def cancelled_observer(
        address: SessionAddress, state: SessionActivityState, _finished: FinishedWork | None
    ) -> None:
        if address == GRANDCHILD and state.state == "working":
            raise asyncio.CancelledError

    world.activity.add_changed_callback(cancelled_observer)
    world.subagents.link(CHILD, PARENT, "parent")
    world.subagents.link(GRANDCHILD, CHILD, "parent")
    world.subagents.link(DIRECT, PARENT, "user")
    direct_run = await world.start(DIRECT, publish=False)
    assert world.activity.state(DIRECT) == IDLE
    assert not await world.activity.pending_wakes(PARENT)
    grandchild_run = await world.start(GRANDCHILD, publish=False)
    # No activity worker has learned the intermediate Parent link yet.
    assert world.activity.state(CHILD) == IDLE
    assert await world.activity.pending_wakes(PARENT) == WaitingFor(subagents=1)
    parent_run = await world.start(PARENT)
    await world.finish(parent_run)

    # The grandchild works for the child, which waits for it and so keeps the
    # Parent waiting; a Sub-Agent answering the user does not count.
    assert world.activity.state(CHILD).waiting_for == WaitingFor(subagents=1)
    assert world.activity.state(PARENT).waiting_for == WaitingFor(subagents=1)
    assert await world.activity.pending_wakes(PARENT) == WaitingFor(subagents=1)
    # Steering can change the recipient while the same child Run continues.
    for target, expected in (("parent", 2), ("user", 1)):
        world.subagents.link(DIRECT, PARENT, target)
        world.subagents.forwarding_changed(DIRECT)
        await _turns()
        assert world.activity.state(PARENT).waiting_for == WaitingFor(subagents=expected)
    await world.finish(direct_run)
    await world.clock.settle()
    assert world.activity.state(DIRECT) == IDLE

    # The grandchild's Run ended, but its answer is not handed over yet.
    world.subagents.forwarding.add(GRANDCHILD)
    await world.finish(grandchild_run)
    await world.clock.settle()
    assert world.activity.state(GRANDCHILD) == IDLE
    assert world.activity.state(CHILD).waiting_for == WaitingFor(subagents=1)
    assert await world.activity.pending_wakes(PARENT) == WaitingFor(subagents=1)
    # The answer reaches the child's completion delivery.
    world.completions.set(CHILD, 1)
    world.subagents.forwarded(GRANDCHILD)
    await _turns()
    assert world.activity.state(CHILD).waiting_for == WaitingFor(results=1)
    assert world.activity.state(PARENT).state == "waiting"
    assert await world.activity.pending_wakes(PARENT) == WaitingFor(subagents=1)

    world.completions.set(CHILD, 0)
    assert not await world.activity.pending_wakes(PARENT)
    await _turns()
    await world.clock.settle()
    assert world.activity.state(CHILD) == IDLE
    # The Parent settles only after the child it waited for.
    assert world.activity.state(PARENT).state == "waiting"
    await world.clock.settle()
    assert world.activity.state(PARENT) == IDLE
    assert world.states(PARENT)[-1] == "idle"


async def test_a_waiting_subagent_moves_with_its_active_children(world: _World) -> None:
    moved = SessionAddress(None, "new-owner", CHILD.session_id)
    world.subagents.link(CHILD, PARENT, "parent")
    world.subagents.link(GRANDCHILD, CHILD, "parent")
    work = await world.start(GRANDCHILD)
    assert world.activity.state(PARENT).waiting_for == WaitingFor(subagents=1)
    span_id = world.activity.state(CHILD).work_span_id

    world.clock.seconds = 120
    world.subagents.move(CHILD, moved)
    await _turns()
    await world.clock.settle()
    assert world.activity.state(CHILD) == IDLE
    assert world.activity.state(moved) == SessionActivityState(
        "waiting", START, WaitingFor(subagents=1), work_span_id=span_id
    )
    assert all(finished is None for _, _, finished in world.changes)
    assert world.states(PARENT) == ["waiting"]

    await world.finish(work)
    await world.clock.settle()
    await world.clock.settle()
    await world.clock.settle()
    assert world.activity.state(moved) == IDLE
    [finished] = [work for address, _, work in world.changes if address == moved and work]
    assert finished.started_at == START
    assert world.states(PARENT) == ["waiting", "idle"]


async def test_move_during_idle_confirmation_preserves_the_original_finish(world: _World) -> None:
    moved = SessionAddress(None, "new-owner", CHILD.session_id)
    run = await world.start(CHILD)
    span_id = world.activity.state(CHILD).work_span_id
    world.clock.seconds = 10
    await world.finish(run)
    world.clock.seconds = 11
    world.subagents.move(CHILD, moved)
    await _turns()
    await world.clock.settle()
    assert [(address, work) for address, _, work in world.changes if work] == [
        (moved, FinishedWork(START, START + timedelta(seconds=10), 10_000, span_id))
    ]


async def test_move_during_first_child_lookup_discards_the_old_parent(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    moved = SessionAddress(None, "new-owner", PARENT.session_id)
    world.subagents.link(CHILD, PARENT, "parent")
    entered, release = asyncio.Event(), asyncio.Event()
    read = world.subagents.parent_link

    async def blocked_link(address: SessionAddress) -> SubAgentLink | None:
        link = await read(address)
        if address == CHILD:
            entered.set()
            await release.wait()
        return link

    monkeypatch.setattr(world.subagents, "parent_link", blocked_link)
    await world.start(CHILD, publish=False)
    await entered.wait()
    world.subagents.move(PARENT, moved)
    release.set()
    await _turns()
    assert world.activity.state(PARENT) == IDLE
    assert world.activity.state(moved).waiting_for == WaitingFor(subagents=1)


@pytest.mark.parametrize("redirect_grandchild", [False, True])
async def test_slow_child_discovery_does_not_end_the_parents_span(
    world: _World, monkeypatch: pytest.MonkeyPatch, redirect_grandchild: bool
) -> None:
    parent_run = await world.start(PARENT)
    span_id = world.activity.state(PARENT).work_span_id
    world.subagents.link(CHILD, PARENT, "parent")
    if redirect_grandchild:
        world.subagents.link(GRANDCHILD, CHILD, "parent")
    worker = GRANDCHILD if redirect_grandchild else CHILD
    entered, release = asyncio.Event(), asyncio.Event()
    parent_link = world.subagents.parent_link

    async def slow_first_read(address: SessionAddress) -> SubAgentLink | None:
        if address == worker and not entered.is_set():
            entered.set()
            await release.wait()
        return await parent_link(address)

    monkeypatch.setattr(world.subagents, "parent_link", slow_first_read)
    child_run = await world.start(worker)
    await entered.wait()
    await world.finish(parent_run)
    await world.clock.settle()
    assert world.activity.state(PARENT) == SessionActivityState(
        "waiting", START, WaitingFor(subagents=1), work_span_id=span_id
    )

    if redirect_grandchild:
        # The intermediate child stays idle, so it never publishes a transition.
        world.subagents.link(GRANDCHILD, CHILD, "user")
        world.subagents.forwarding_changed(GRANDCHILD)
    release.set()
    if redirect_grandchild:
        await _turns()
        assert world.states(CHILD) == []
    else:
        await world.finish(child_run)
    await world.clock.settle()
    await world.clock.settle()
    assert world.states(PARENT) == ["working", "waiting", "idle"]


@pytest.mark.parametrize("lookup", ["parent_link", "parent_answer_pending"])
async def test_redirect_during_idle_recheck_keeps_the_parent_waiting(
    world: _World, monkeypatch: pytest.MonkeyPatch, lookup: str
) -> None:
    world.subagents.link(CHILD, PARENT, "user")
    await world.start(CHILD)
    parent_run = await world.start(PARENT)
    await world.finish(parent_run)
    entered, release = asyncio.Event(), asyncio.Event()
    read = (
        world.subagents.parent_link
        if lookup == "parent_link"
        else world.subagents.parent_answer_pending
    )

    async def hold_first_read(address: SessionAddress) -> SubAgentLink | None | bool:
        result = await read(address)
        if address == CHILD and not entered.is_set():
            entered.set()
            await release.wait()
        return result

    monkeypatch.setattr(world.subagents, lookup, hold_first_read)
    await world.clock.settle()
    assert entered.is_set()
    # A new wake changes the child's recipient without interrupting its Run.
    world.subagents.link(CHILD, PARENT, "parent")
    world.completions.set(CHILD, 1)
    await _turns()
    release.set()
    await _turns()
    assert world.states(PARENT) == ["working", "waiting"]
    assert world.activity.state(PARENT).waiting_for == WaitingFor(subagents=1)


@pytest.mark.parametrize("failed_read", ["parent_answer_pending", "parent_link"])
async def test_parent_waits_when_a_redirected_subagents_answers_cannot_be_read(
    world: _World, monkeypatch: pytest.MonkeyPatch, failed_read: str
) -> None:
    world.subagents.link(CHILD, PARENT, "user")
    await world.start(CHILD)
    parent_run = await world.start(PARENT)

    async def unavailable(_address: SessionAddress) -> bool:
        raise PermissionError("Sub-Agent history is unavailable")

    retry = asyncio.Event()

    async def wait_for_retry(_attempt: int) -> None:
        await retry.wait()

    monkeypatch.setattr("core.activity.activity.sleep_for_retry", wait_for_retry)
    with monkeypatch.context() as patch:
        patch.setattr(world.subagents, failed_read, unavailable)
        await world.finish(parent_run)
        assert world.activity.state(PARENT).state == "waiting"
        assert world.activity.state(PARENT).waiting_for == WaitingFor(subagents=1)
        with pytest.raises(PermissionError):
            await world.activity.pending_wakes(PARENT)

    # Storage recovers without a fresh Run or forwarding event.
    retry.set()
    await _turns()
    await world.clock.settle()
    assert world.activity.state(PARENT) == IDLE


async def test_pending_wakes_rechecks_related_changes_during_link_reads(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.subagents.link(CHILD, PARENT, "parent")
    world.subagents.link(DIRECT, PARENT, "parent")
    child_run = await world.start(CHILD)
    entered, release = asyncio.Event(), asyncio.Event()
    child_sessions = world.subagents.child_sessions

    async def blocked_links(address: SessionAddress) -> list[SessionAddress]:
        links = await child_sessions(address)
        if address == DIRECT and not release.is_set():
            entered.set()
            await release.wait()
        return links

    monkeypatch.setattr(world.subagents, "child_sessions", blocked_links)
    pending = asyncio.create_task(world.activity.pending_wakes(PARENT))
    await entered.wait()
    # CHILD was counted before reading DIRECT's subtree. Its Run ends during
    # that read, so the old count must be discarded despite its UI settle.
    await world.finish(child_run)
    release.set()
    assert not await pending


async def test_fresh_wakes_follow_a_child_moved_during_discovery(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    moved = SessionAddress(None, "new-owner", CHILD.session_id)
    world.subagents.link(CHILD, PARENT, "parent")
    world.subagents.link(GRANDCHILD, CHILD, "parent")
    await world.start(GRANDCHILD, publish=False)
    children = world.subagents.child_sessions

    async def move_after_read(address: SessionAddress) -> list[SessionAddress]:
        result = await children(address)
        if result == [CHILD]:
            world.subagents.move(CHILD, moved)
        return result

    monkeypatch.setattr(world.subagents, "child_sessions", move_after_read)
    assert await world.activity.pending_wakes(PARENT) == WaitingFor(subagents=1)


async def test_pending_wakes_ignores_unrelated_activity_and_propagates_unreadable_links(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = 0
    child_sessions = world.subagents.child_sessions

    async def changing_unrelated(address: SessionAddress) -> list[SessionAddress]:
        nonlocal reads
        reads += 1
        world.completions.set(DIRECT, reads)
        return await child_sessions(address)

    monkeypatch.setattr(world.subagents, "child_sessions", changing_unrelated)
    assert not await world.activity.pending_wakes(PARENT)
    assert reads == 1

    async def unavailable(_address: SessionAddress) -> list[SessionAddress]:
        raise PermissionError("Session metadata unavailable")

    monkeypatch.setattr(world.subagents, "child_sessions", unavailable)
    with pytest.raises(PermissionError):
        await world.activity.pending_wakes(PARENT)


@pytest.mark.parametrize("batch_available", [True, False])
async def test_active_siblings_share_one_fresh_link_read(
    world: _World, monkeypatch: pytest.MonkeyPatch, batch_available: bool
) -> None:
    world.subagents.link(CHILD, PARENT, "parent")
    world.subagents.link(DIRECT, PARENT, "parent")
    await world.start(CHILD)
    await world.start(DIRECT)
    parent_run = await world.start(PARENT)
    batch_reads: list[tuple[SessionAddress, ...]] = []
    point_reads: list[SessionAddress] = []
    original = world.subagents.parent_link

    async def batch(addresses: Sequence[SessionAddress]) -> dict[SessionAddress, SubAgentLink]:
        batch_reads.append(tuple(addresses))
        if not batch_available:
            raise PermissionError("Batched Session link read is unavailable")
        return {address: world.subagents.links[address] for address in addresses}

    async def point(address: SessionAddress) -> SubAgentLink | None:
        point_reads.append(address)
        return await original(address)

    monkeypatch.setattr(world.subagents, "parent_links", batch)
    monkeypatch.setattr(world.subagents, "parent_link", point)
    await world.finish(parent_run)
    assert world.activity.state(PARENT).waiting_for == WaitingFor(subagents=2)
    assert await world.activity.pending_wakes(PARENT) == WaitingFor(subagents=2)
    assert batch_reads == [(CHILD, DIRECT), (CHILD, DIRECT)]
    assert point_reads == ([] if batch_available else [CHILD, DIRECT, CHILD, DIRECT])


async def test_fresh_wakes_see_a_later_sibling_redirect_during_an_answer_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.subagents.link(CHILD, PARENT, "user")
    world.subagents.link(DIRECT, PARENT, "parent")
    await world.start(DIRECT)
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked_answer(address: SessionAddress) -> bool:
        if address == CHILD:
            entered.set()
            await release.wait()
        return False

    monkeypatch.setattr(world.subagents, "parent_answer_pending", blocked_answer)
    pending = asyncio.create_task(world.activity.pending_wakes(PARENT))
    await entered.wait()
    world.subagents.link(DIRECT, PARENT, "user")
    release.set()
    assert not await pending
