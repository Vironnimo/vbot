"""Generation-safe Sub-Agent sends and accepted-input settings preparation."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext

import pytest

from core.chat import ChatMessage
from core.database import DatabaseUnavailableError
from core.runs import Run, RunAdmissionBlockedError
from core.sessions import SessionAddress
from core.subagents.links import children, find_link, link_session
from tests.core.subagents.subagents_test_support import SubAgentHarness
from tests.core.subagents.subagents_test_support import harness as harness

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("replace", [False, True], ids=["archived", "replaced"])
async def test_a_missing_parent_generation_receives_no_children_or_answers(
    harness: SubAgentHarness, replace: bool
) -> None:
    harness.loop.hold("review")
    child = await harness.spawn("review")
    child_address = harness.subagent_session(child["id"])
    async with harness.manager.session_admission_guard(harness.parent):
        await harness.sessions.archive(harness.parent)
        if replace:
            harness.sessions.create(
                harness.parent.agent_id,
                harness.parent.session_id,
                project_id=harness.parent.project_id,
            )

    assert await harness.coordinator.parent_link(child_address) is None
    assert await harness.coordinator.child_sessions(harness.parent) == []
    assert not (await harness.message_parent("old child's message", child_address))["ok"]
    await harness.finished("review")
    assert harness.triggers.notices == []


@pytest.mark.parametrize("replace", [False, True], ids=["archived", "replaced"])
async def test_run_does_not_recreate_a_generation_archived_before_admission(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch, replace: bool
) -> None:
    harness.secrets.create(
        name="API",
        kind="token",
        values={"value": "test"},
        actor="user",
        lifetime="session",
        session_id=harness.parent.session_id,
        agents=[harness.parent.agent_id],
    )
    start = harness.manager.start
    created: list[SessionAddress] = []

    async def archive_before_start(address: SessionAddress, executor, **kwargs):
        created.append(address)
        with pytest.raises(RunAdmissionBlockedError):
            async with harness.manager.session_admission_guard(address):
                pytest.fail("preflight must exclude the lifecycle transition")
        # Independently exercise the canonical generation fence too.
        await harness.sessions.archive(address)
        if replace:
            replacement = harness.sessions.create(
                address.agent_id, address.session_id, project_id=address.project_id
            )
            replacement.append(ChatMessage.user("replacement history"))
        return await start(address, executor, **kwargs)

    monkeypatch.setattr(harness.manager, "start", archive_before_start)
    result = await harness.call(
        {"description": "Review", "content": "not executed", "secrets": ["API"]}
    )
    await harness.settle()

    assert result["ok"] is False
    [address] = created
    assert not harness.secrets.usable(address, passed_only=True)
    assert harness.sessions.exists(address) is replace
    assert all(turn.run is None for turn in harness.loop.turns)
    assert harness.manager.waiting_work_count() == 0
    if replace:
        assert [message.content for message in harness.sessions.get(address).load()] == [
            "replacement history"
        ]


@pytest.mark.parametrize("selector", ["stale-index", "id", "session_id", "both"])
async def test_send_keeps_the_recipient_selected_before_admission(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch, selector: str
) -> None:
    child = await harness.spawn()
    await harness.settle()
    address = harness.subagent_session(child["id"])
    arguments = {"action": "send", "content": "follow-up", "model": "fixture/rejected"}
    if selector != "session_id":
        arguments["id"] = child["id"]
    if selector in {"session_id", "both"}:
        arguments["session_id"] = address.session_id

    async def replace_child() -> None:
        async with harness.manager.session_admission_guard(address):
            await harness.sessions.archive(address)
            harness.sessions.create(address.agent_id, address.session_id)
            link_session(
                harness.sessions,
                address,
                subagent_id="sub_other" if selector == "stale-index" else child["id"],
                parent=harness.parent,
                run_id="new-run",
                tool_call_id=None,
                tool_call_index=None,
            )
            harness.resolver.update_session_overrides(address, {"model": "fixture/replacement"})

    if selector == "stale-index":
        # The id index returned this address just before it was reused.
        await replace_child()
        monkeypatch.setattr(harness.sessions, "subagent_session", lambda _id: address)
    else:
        invoke = harness.sessions.run_async

        async def replace_after_lookup(operation, *args, **kwargs):
            result = await invoke(operation, *args, **kwargs)
            if operation is (find_link if selector == "id" else children):
                monkeypatch.setattr(harness.sessions, "run_async", invoke)
                await replace_child()
            return result

        monkeypatch.setattr(harness.sessions, "run_async", replace_after_lookup)

    result = await harness.call(arguments)
    assert not result["ok"] and result["error"]["code"] == "subagent_not_found"
    assert (await harness.resolver.session_overrides_async(address)).model == "fixture/replacement"
    assert harness.sessions.get(address).load() == []
    assert len(harness.loop.turns) == 1


@pytest.mark.parametrize("replace", [False, True], ids=["archived", "replaced"])
async def test_send_refuses_a_generation_archived_during_preflight(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch, replace: bool
) -> None:
    child = await harness.spawn("review", model="fixture/original")
    await harness.settle()
    address = harness.subagent_session(child["id"])
    generation = harness.sessions.get(address).generation_id
    entered, release = asyncio.Event(), asyncio.Event()
    resolve = harness.resolver.session_working_project_async

    async def held_resolution(target):
        result = await resolve(target)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(harness.resolver, "session_working_project_async", held_resolution)
    sending = asyncio.create_task(
        harness.call(
            {
                "action": "send",
                "id": child["id"],
                "content": "follow-up",
                "model": "fixture/rejected",
                "thinking_effort": "high",
            }
        )
    )
    await entered.wait()
    with pytest.raises(RunAdmissionBlockedError):
        async with harness.manager.session_admission_guard(address):
            pytest.fail("send preflight must exclude the lifecycle transition")
    # The storage fence remains necessary even without the lifecycle caller.
    await harness.sessions.archive(address)
    if replace:
        replacement = harness.sessions.create(
            address.agent_id, address.session_id, project_id=address.project_id
        )
        assert replacement.generation_id != generation
        harness.resolver.update_session_overrides(address, {"model": "fixture/replacement"})
        replacement.append(ChatMessage.user("replacement history"))
    notices_before = list(harness.triggers.notices)
    release.set()
    result = await sending
    await harness.settle()

    assert result["ok"] is False
    assert result["error"]["code"] == "subagent_not_found"
    assert harness.sessions.exists(address) is replace
    assert find_link(harness.sessions, child["id"]) is None
    assert len(harness.loop.turns) == 1
    assert harness.triggers.notices == notices_before
    assert harness.manager.waiting_work_count() == 0
    if replace:
        stored = await harness.resolver.session_overrides_async(address)
        assert (stored.model, stored.thinking_effort) == ("fixture/replacement", None)
        assert [message.content for message in harness.sessions.get(address).load()] == [
            "replacement history"
        ]


@pytest.mark.parametrize("rejection", ["capacity", "transition", "shutdown", "persistence"])
async def test_rejected_send_keeps_settings_and_waiting_capacity(
    harness: SubAgentHarness, rejection: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if rejection == "capacity":
        harness.loop.hold("review")
    child = await harness.spawn("review", model="fixture/original", thinking_effort="low")
    address = harness.subagent_session(child["id"])
    reservations = []
    if rejection == "capacity":
        reservations = [
            harness.manager.reserve_waiting_work(scope="fixture:inbound", scope_limit=32)
            for _ in range(32)
        ]
    else:
        await harness.settle()
        if rejection == "shutdown":
            await harness.manager.aclose()
        if rejection == "persistence":

            async def refuse(_run: Run) -> None:
                raise DatabaseUnavailableError("admission unavailable")

            monkeypatch.setattr(harness.sessions, "start_run", refuse)
    notices_before = list(harness.triggers.notices)
    before = harness.manager.waiting_work_count()
    guard = (
        harness.manager.session_admission_guard(address)
        if rejection == "transition"
        else nullcontext()
    )
    async with guard:
        result = await harness.call(
            {
                "action": "send",
                "id": child["id"],
                "content": "rejected",
                "model": "fixture/rejected",
                "thinking_effort": "high",
            }
        )

    assert result["ok"] is False
    if rejection == "persistence":
        assert result["error"]["code"] == "delivery_unavailable"
        assert result["error"]["retryable"] is True
        await harness.settle()
        assert harness.triggers.notices == notices_before
    assert harness.manager.waiting_work_count() == before
    assert (
        harness.manager.list_queued(
            address.agent_id, address.session_id, project_id=address.project_id
        )
        == []
    )
    stored = await harness.resolver.session_overrides_async(address)
    assert (stored.model, stored.thinking_effort) == ("fixture/original", "low")
    assert all(turn.run is None for turn in harness.loop.turns if turn.content == "rejected")
    for reservation in reservations:
        assert harness.manager.release_waiting_work(reservation)
    assert harness.manager.waiting_work_count() == 0


async def test_a_send_waiting_for_the_child_leaves_tree_control_available(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.loop.hold("child")
    child = await harness.spawn("child")
    address = harness.subagent_session(child["id"])
    child_lock = harness.sessions.write_lock(address)
    write_lock = harness.sessions.write_lock
    begin, waiting = asyncio.Event(), asyncio.Event()

    def observe_lock(target):
        if target == address:
            waiting.set()
        return write_lock(target)

    async def send():
        await begin.wait()
        return await harness.call({"action": "send", "id": child["id"], "content": "follow-up"})

    # The Parent task must not inherit the Child's reentrant Session lease.
    sending = asyncio.create_task(send())
    monkeypatch.setattr(harness.sessions, "write_lock", observe_lock)
    try:
        async with child_lock:
            begin.set()
            await waiting.wait()
            snapshot = await asyncio.wait_for(harness.coordinator.work_snapshot(harness.parent), 2)
            assert snapshot["background_work_running"]
            await harness.spawn("nested", address)
            sending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sending
            assert await harness.coordinator.stop_tree(harness.parent) >= 1
    finally:
        await asyncio.gather(sending, return_exceptions=True)
    assert not any(turn.content == "follow-up" for turn in harness.loop.turns)


@pytest.mark.parametrize(
    "scenario", ["idle", "busy", "drained-during-preparation", "drained-and-refused"]
)
async def test_send_preparation_claims_work_without_blocking_other_sessions(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    busy = scenario != "idle"
    refused = scenario == "drained-and-refused"
    if busy:
        harness.loop.hold("review")
    child = await harness.spawn("review", model="fixture/original", thinking_effort="low")
    if not busy:
        await harness.settle()
    address = harness.subagent_session(child["id"])
    generation = harness.sessions.get(address).generation_id
    entered, release, executed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    run_async = harness.sessions.run_async
    build_executor = harness.loop.run_executor

    async def held_write(function, *args, **kwargs):
        if function == harness.resolver.update_session_overrides:
            entered.set()
            await release.wait()
        return await run_async(function, *args, **kwargs)

    def observe_executor(content, **kwargs):
        executor = build_executor(content, **kwargs)

        async def execute(run: Run):
            if content == "more":
                stored = await harness.resolver.session_overrides_async(address)
                assert (stored.model, stored.thinking_effort) == ("fixture/accepted", "high")
                assert run.expected_session_generation_id == generation
                executed.set()
            return await executor(run)

        return execute

    monkeypatch.setattr(harness.sessions, "run_async", held_write)
    monkeypatch.setattr(harness.loop, "run_executor", observe_executor)
    sending = asyncio.create_task(
        harness.call(
            {
                "action": "send",
                "id": child["id"],
                "content": "more",
                "model": "fixture/accepted",
                "thinking_effort": "high",
            }
        )
    )
    try:
        await entered.wait()
        assert not executed.is_set()
        assert harness.manager.waiting_work_count() == int(busy)
        if busy:
            [queued] = harness.manager.list_queued(
                address.agent_id, address.session_id, project_id=address.project_id
            )
            assert not queued.steerable and not queued.steering
            assert queued.admission.expected_session_generation_id == generation
        else:
            admitted = harness.manager.active_run(
                agent_id=address.agent_id,
                session_id=address.session_id,
                project_id=address.project_id,
            )
            assert admitted is not None
            await admitted.wait_admitted()
        with pytest.raises(RunAdmissionBlockedError):
            async with harness.manager.session_admission_guard(address):
                pytest.fail("preparing input must protect its Session from lifecycle changes")

        # No global Run-manager lock is held across the stalled settings write.
        unrelated = await harness.start_turn(harness.parent, "unrelated")
        await unrelated.wait()
        if scenario == "drained-during-preparation" or refused:
            initial_run = harness.manager.active_run(
                agent_id=address.agent_id,
                session_id=address.session_id,
                project_id=address.project_id,
            )
            assert initial_run is not None
            if refused:

                async def refuse(_run: Run) -> None:
                    raise DatabaseUnavailableError("admission unavailable")

                monkeypatch.setattr(harness.sessions, "start_run", refuse)
            harness.loop.hold("review").set()
            await initial_run.wait()
            drained = await queued.future
            assert drained is not initial_run
            if refused:
                with pytest.raises(DatabaseUnavailableError):
                    await drained.wait_admitted()
            else:
                await drained.wait_admitted()
            assert not executed.is_set()
            assert harness.manager.waiting_work_count() == 0
        sending.cancel()
        await asyncio.sleep(0)
        assert not sending.done()
    finally:
        release.set()
    result = await sending
    if refused:
        assert result["error"]["code"] == "delivery_unavailable"
        assert result["error"]["retryable"] is True
        stored = await harness.resolver.session_overrides_async(address)
        assert (stored.model, stored.thinking_effort) == ("fixture/accepted", "high")
    else:
        assert result["ok"], result
    if busy:
        await harness.finished("review")
    else:
        await harness.settle()
    assert executed.is_set() is not refused
    assert harness.manager.waiting_work_count() == 0


async def test_withdrawn_input_stays_ineligible_when_preparation_finishes(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.loop.hold("review")
    child = await harness.spawn("review")
    address = harness.subagent_session(child["id"])
    entered, release = asyncio.Event(), asyncio.Event()
    run_async = harness.sessions.run_async

    async def held_write(function, *args, **kwargs):
        if function == harness.resolver.update_session_overrides:
            entered.set()
            await release.wait()
        return await run_async(function, *args, **kwargs)

    monkeypatch.setattr(harness.sessions, "run_async", held_write)
    sending = asyncio.create_task(
        harness.call(
            {"action": "send", "id": child["id"], "content": "withdrawn", "model": "fixture/new"}
        )
    )
    try:
        await entered.wait()
        [item] = harness.manager.list_queued(
            address.agent_id, address.session_id, project_id=address.project_id
        )
        assert harness.manager.remove_queued(
            address.agent_id, address.session_id, item.item_id, project_id=address.project_id
        )
        assert harness.manager.waiting_work_count() == 0
    finally:
        release.set()
    result = await sending
    assert result["error"]["code"] == "delivery_unavailable"
    assert result["error"]["retryable"] is False
    assert (await harness.resolver.session_overrides_async(address)).model == "fixture/new"
    assert item.future.cancelled() and not item.steerable and not item.steering
    await harness.finished("review")
    assert all(turn.run is None for turn in harness.loop.turns if turn.content == "withdrawn")


@pytest.mark.parametrize("busy", [False, True], ids=["idle", "busy"])
async def test_failed_override_preparation_never_executes_input_or_leaks_capacity(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch, busy: bool
) -> None:
    if busy:
        harness.loop.hold("review")
    child = await harness.spawn("review", model="fixture/original")
    if not busy:
        await harness.settle()
    address = harness.subagent_session(child["id"])
    run_async = harness.sessions.run_async

    async def failed_write(function, *args, **kwargs):
        if function == harness.resolver.update_session_overrides:
            raise ValueError("fixture preparation failure")
        return await run_async(function, *args, **kwargs)

    monkeypatch.setattr(harness.sessions, "run_async", failed_write)
    result = await harness.call(
        {"action": "send", "id": child["id"], "content": "not executed", "model": "fixture/new"}
    )
    assert result["ok"] is False
    if not busy:
        await harness.settle()
    assert harness.manager.waiting_work_count() == 0
    assert (
        harness.manager.list_queued(
            address.agent_id, address.session_id, project_id=address.project_id
        )
        == []
    )
    assert (await harness.resolver.session_overrides_async(address)).model == "fixture/original"
    assert all(turn.run is None for turn in harness.loop.turns if turn.content == "not executed")


@pytest.mark.parametrize(
    "scenario",
    [
        "owner",
        "sibling",
        "outsider",
        "replaced-owner",
        "helper",
        "replaced-helper",
        "changed-under-lock",
    ],
)
async def test_placement_admission_uses_live_owner_and_helper_proofs(
    harness: SubAgentHarness, scenario
):
    from contextlib import asynccontextmanager
    from dataclasses import replace
    from types import SimpleNamespace
    from typing import Any, cast

    from core.agents import AgentPlacement, AgentStore

    agents = AgentStore(harness.storage.data_dir, sessions=harness.sessions)
    parent = agents.create("parent", model="fixture/model")
    agents.create("outside", model="fixture/model")
    helper = scenario in ("helper", "replaced-helper")
    worker = agents.create(
        "worker",
        model="fixture/model",
        placement=AgentPlacement("helper") if helper else AgentPlacement("private", "parent"),
    )
    if scenario == "outsider":
        agents.update("worker", placement=AgentPlacement("private", "outside"))
    elif scenario == "sibling":
        agents.update("worker", placement=AgentPlacement("private", "outside"))
        agents.update("parent", placement=AgentPlacement("private", "outside"))
    elif scenario == "replaced-owner":
        agents._write_agent(replace(parent, created_at="2020-01-01T00:00:00Z"))
    elif scenario == "replaced-helper":
        agents._write_agent(replace(worker, created_at="2020-01-01T00:00:00Z"))

    @asynccontextmanager
    async def reference_lock():
        if scenario == "changed-under-lock":
            agents.update("worker", placement=AgentPlacement("private", "outside"))
        yield

    harness.runtime.agents = agents
    harness.runtime.automation_references = SimpleNamespace(lock=reference_lock())
    harness.resolver._agents = cast(Any, agents)
    result = await harness.call(
        {"agent_id": "worker", "description": "Review", "content": "placement admission"},
        allowed_agents=["*", "worker"] if helper or scenario == "outsider" else [],
        delegation_bindings={"worker": worker.created_at},
    )
    if scenario in ("owner", "sibling", "helper"):
        assert result["ok"], result
        await harness.settle()
    else:
        assert result["error"]["code"] == "agent_not_allowed"
        assert not harness.loop.turns
    agents.close()
