"""Complete answers survive steering from real Chat Runs to the Parent Session."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override

import pytest

from core.activity import SessionActivity
from core.agents import TemporaryAgentConfig, TemporaryAgentRegistry
from core.agents.temporary_execution import TemporaryExecutionGroups
from core.automation import TriggerService
from core.chat import ChatMessage
from core.permissions import PermissionBoundary
from core.projects import AgentOverrides
from core.runs import (
    SILENT_ANSWER,
    ChatRunManager,
    Run,
    RunAdmission,
    RunExecutionOwner,
    RunInterruptedError,
    RunKind,
    RunNotFoundError,
)
from core.sessions import SessionAddress
from core.sessions.errors import SessionNotFoundError
from core.storage import TemporaryFileManager
from core.subagents import SubAgentCoordinator
from core.subagents.links import link_session
from core.tools import ToolContext
from core.tools.availability import ToolAccess
from tests.core.chat.chat_loop_support import StubAdapter, StubAgent, StubRuntime, build_chat_loop


class _SteeringAdapter(StubAdapter):
    """Hold the first answer until the Parent has steered its Run."""

    def __init__(self) -> None:
        super().__init__(
            [
                {"content": "MAIN_REPORT", "phase": "final_answer"},
                {"content": "ADDENDUM", "phase": "final_answer"},
                {"content": "LATER_REPORT", "phase": "final_answer"},
            ]
        )
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.second_entered = asyncio.Event()
        self.second_release = asyncio.Event()

    @override
    async def send(
        self, messages: list[dict[str, Any]], *, model_id: str, **kwargs: Any
    ) -> dict[str, Any]:
        if not self.requests:
            self.entered.set()
            await self.release.wait()
        elif len(self.requests) == 1:
            self.second_entered.set()
            await self.second_release.wait()
        return await super().send(messages, model_id=model_id, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery_kind", ["message", "owned_message", "answer", "reply_notice"])
async def test_parent_replacement_after_link_read_never_receives_child_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delivery_kind: str
) -> None:
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="coder", model="openai/gpt-5.2"),
        adapter=StubAdapter([]),
    )
    runtime.storage.temporary_files = TemporaryFileManager(tmp_path)
    runtime.terminal_manager = runtime.command_manager = None
    sessions, manager = runtime.chat_sessions, runtime.chat_run_manager
    parent = sessions.create("coder", session_id="parent")
    child = sessions.create("coder", session_id="child")
    link_session(
        sessions,
        child.address,
        subagent_id="sub_generation",
        parent=parent.address,
        run_id="old-parent-run",
        tool_call_id=None,
        tool_call_index=None,
    )
    if delivery_kind == "reply_notice":
        sessions.mutate_metadata(
            child.address, lambda metadata: metadata.update(subagent_reply_target="user")
        )
    runtime.chat_loop = build_chat_loop(runtime)
    service = TriggerService(runtime.chat_loop, manager, runtime, sessions=sessions)
    groups = None
    execution_owner = None
    if delivery_kind == "owned_message":
        identity = SimpleNamespace(name="fixture", epoch="registration")
        groups = TemporaryExecutionGroups(
            TemporaryAgentRegistry(sessions),
            runtime.chat_loop,
            lambda current: current is identity,
            identity,
            run_manager=manager,
        )
        binding = await groups.create(
            "group",
            "participant",
            TemporaryAgentConfig(
                model="openai/gpt-5.2",
                cwd=tmp_path,
                tool_access=ToolAccess(mode="selected", allowed=()),
                allowed_skills=[],
                tools={},
                name="Owner",
            ),
        )
        handle = await groups.open_group("group")
        execution_owner = RunExecutionOwner(
            "fixture", "group", "participant", binding.generation_id, handle.epoch
        )
        service.set_owned_completion_validator(
            lambda target, owner: groups.validate(target, RunAdmission(owner=owner))
        )
        service.set_owned_completion_starter(groups.continue_completion)
    coordinator = SubAgentCoordinator(runtime, service)
    submitted: asyncio.Queue[asyncio.Future[None]] = asyncio.Queue()
    submit, run_async = service.submit_completion, sessions.run_async
    replaced = False

    def record_submission(*args: Any, **kwargs: Any) -> asyncio.Future[None]:
        delivery = submit(*args, **kwargs)
        submitted.put_nowait(delivery)
        return delivery

    async def replace_after_parent_check(function: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal replaced
        result = await run_async(function, *args, **kwargs)
        if function == sessions.exists and args == (parent.address,) and not replaced:
            replaced = True
            async with manager.session_admission_guard(parent.address):
                await sessions.archive(parent.address)
                sessions.create("coder", session_id=parent.id)
        return result

    monkeypatch.setattr(service, "submit_completion", record_submission)
    monkeypatch.setattr(sessions, "run_async", replace_after_parent_check)
    try:
        if delivery_kind in {"message", "owned_message"}:
            result = await coordinator.message_parent(
                ToolContext(
                    agent_id="coder",
                    session_id=child.id,
                    run_id="user-run-without-parent-provenance",
                    tool_name="message_parent",
                    tool_call_id="message-parent",
                    tool_call_index=0,
                    workspace=tmp_path,
                    vbot_root=tmp_path,
                    data_root=tmp_path,
                    permissions=PermissionBoundary.UNRESTRICTED,
                    execution_owner=execution_owner,
                ),
                {"content": "OLD_PARENT_MESSAGE"},
            )
            assert result["ok"]
        elif delivery_kind == "answer":
            coordinator.install(manager)

            async def answer(_run: Run) -> ChatMessage:
                return ChatMessage.assistant(content="OLD_PARENT_ANSWER", model="fixture/model")

            run = await manager.start(
                child.address, answer, admission=RunAdmission(run_kind=RunKind.SUBAGENT)
            )
            await run.wait()
        else:
            await coordinator._forwarding._notify_user_reply(  # noqa: SLF001
                child.address, "user-message", child.generation_id
            )
        if delivery_kind == "reply_notice":
            # The target check at submission already sees the stale Parent link.
            assert submitted.empty()
        else:
            delivery = await asyncio.wait_for(submitted.get(), timeout=2)
            with pytest.raises(SessionNotFoundError):
                await asyncio.wait_for(delivery, timeout=2)
        assert replaced
        assert sessions.get(parent.address).load() == []
    finally:
        if groups is not None:
            await groups.quiesce()
        await manager.aclose()
        await service.aclose()
        await coordinator.drain_activity()
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("background_completion", [False, True])
async def test_subagent_results_keep_parent_automation_settings_after_origin_eviction(
    tmp_path: Path, background_completion: bool
) -> None:
    class HeldAdapter(StubAdapter):
        def __init__(self) -> None:
            responses = ["Parent waiting", SILENT_ANSWER if background_completion else "Report"]
            if background_completion:
                responses.append("Background report")
            responses.extend(["Parent handled report", "Manual answer"])
            super().__init__([{"content": content} for content in responses])
            self.parent_entered, self.parent_release = asyncio.Event(), asyncio.Event()
            self.child_entered, self.child_release = asyncio.Event(), asyncio.Event()

        @override
        async def send(self, messages, *, model_id, **kwargs):
            if any(message.get("content") == "Child task" for message in messages):
                self.child_entered.set()
                await self.child_release.wait()
            elif any(message.get("content") == "Automate" for message in messages):
                self.parent_entered.set()
                await self.parent_release.wait()
            return await super().send(messages, model_id=model_id, **kwargs)

    adapter = HeldAdapter()
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="coder", model="openai/gpt-5.2", thinking_effort="low"),
        adapter=adapter,
    )
    runtime.storage.temporary_files = TemporaryFileManager(tmp_path)
    runtime.terminal_manager = runtime.command_manager = None
    sessions = runtime.chat_sessions
    manager = ChatRunManager(persistence=sessions, completed_run_retention_limit=1)
    runtime.chat_runs = runtime.chat_run_manager = manager
    loop = runtime.chat_loop = build_chat_loop(runtime)
    service = TriggerService(loop, manager, runtime, sessions=sessions)
    coordinator = SubAgentCoordinator(runtime, service)
    coordinator.install(manager)
    overrides = AgentOverrides(model="openai/gpt-mini", thinking_effort="high")
    parent = await loop.start_run_in_new_session(
        "coder",
        "Automate",
        run_kind=RunKind.CRON,
        schedule_id="automation",
        run_overrides=overrides,
    )
    other_release = asyncio.Event()

    async def other_work(_run):
        await other_release.wait()
        return "done"

    other = await manager.start(SessionAddress(None, "coder", "unrelated"), other_work)
    continuations: asyncio.Queue[Run] = asyncio.Queue()
    manager.add_run_started_callback(
        lambda run: (
            continuations.put_nowait(run)
            if run.session_id == parent.session_id and run.run_kind is RunKind.SYSTEM
            else None
        )
    )
    try:
        await asyncio.wait_for(adapter.parent_entered.wait(), 2)
        result = await coordinator.spawn(
            ToolContext(
                agent_id="coder",
                session_id=parent.session_id,
                run_id=parent.id,
                tool_call_id="delegate",
                tool_name="subagent",
                tool_call_index=0,
                workspace=tmp_path,
                vbot_root=tmp_path,
                data_root=tmp_path,
                permissions=PermissionBoundary.UNRESTRICTED,
            ),
            {
                "action": "run",
                "description": "Review",
                "content": "Child task",
                "model": "openai/gpt-5.2",
                "thinking_effort": "low",
            },
        )
        assert result["ok"], result
        child_address = SessionAddress(None, "coder", result["data"]["session_id"])
        child = manager.active_run(
            agent_id="coder", session_id=child_address.session_id, project_id=None
        )
        assert child is not None
        await asyncio.wait_for(adapter.child_entered.wait(), 2)
        assert child.parent_source is not None and child.parent_source.run_overrides == overrides
        assert child.run_overrides is None and child.schedule_id is None
        active = await coordinator.inspect("coder", child_address.session_id, result["data"]["id"])
        assert active is not None
        assert (active["model"], active["thinking_effort"]) == ("openai/gpt-5.2", "low")
        assert active["reply_target"] == "parent"
        adapter.parent_release.set()
        await parent.wait()

        other_release.set()
        await other.wait()
        with pytest.raises(RunNotFoundError):
            manager.get(parent.id)
        adapter.child_release.set()
        await child.wait()
        inspection = await coordinator.inspect(
            "coder", child_address.session_id, result["data"]["id"]
        )
        assert inspection is not None and inspection["status"] == "completed"
        assert inspection["result"] == (None if background_completion else "Report")
        assert (inspection["model"], inspection["thinking_effort"]) == ("openai/gpt-5.2", "low")
        assert inspection["reply_target"] == "parent"
        if background_completion:
            await service.submit_completion(
                child_address,
                notice_id="child-command",
                origin_run_id=child.id,
                body="Child command completed",
            )
        follow_up = await asyncio.wait_for(continuations.get(), 2)
        answer = await follow_up.wait()
        assert answer.content == "Parent handled report"
        assert (answer.model, answer.thinking_effort) == ("openai/gpt-mini", "high")
        assert follow_up.schedule_id == "automation" and follow_up.run_overrides == overrides
        normal = await loop.start_run("coder", "Manual", session_id=parent.session_id)
        manual = await normal.wait()
        assert (manual.model, manual.thinking_effort) == ("openai/gpt-5.2", "low")
        child_settings = runtime.agent_resolver.session_overrides(child_address)
        assert (child_settings.model, child_settings.thinking_effort) == ("openai/gpt-5.2", "low")
    finally:
        adapter.parent_release.set()
        adapter.child_release.set()
        other_release.set()
        await manager.aclose()
        await service.aclose()
        await coordinator.drain_activity()
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial_parent", "steered_parent"), [(True, True), (True, False), (False, True)]
)
async def test_steered_answers_arrive_once_in_order_and_later_runs_do_not_replay_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial_parent: bool, steered_parent: bool
) -> None:
    adapter = _SteeringAdapter()
    runtime: Any = StubRuntime(
        data_dir=tmp_path, agent=StubAgent(id="coder", model="openai/gpt-5.2"), adapter=adapter
    )
    runtime.storage.temporary_files = TemporaryFileManager(tmp_path)
    runtime.terminal_manager = None
    runtime.command_manager = None
    sessions, manager = runtime.chat_sessions, runtime.chat_run_manager
    parent = sessions.create("coder", session_id="parent")
    child = sessions.create("coder", session_id="child")
    link_session(
        sessions,
        child.address,
        subagent_id="sub-review",
        parent=parent.address,
        run_id="parent-run",
        tool_call_id="delegate",
        tool_call_index=0,
    )
    loop = build_chat_loop(runtime)
    runtime.chat_loop = loop
    service = TriggerService(loop, manager, runtime, sessions=sessions)
    coordinator = SubAgentCoordinator(runtime, service)
    coordinator.install(manager)
    activity = SessionActivity(
        sessions=sessions,
        runs=manager,
        commands=SimpleNamespace(
            add_changed_callback=lambda callback: lambda: None,
            pending_wakes=lambda address: 0,
        ),
        completions=service,
        subagents=coordinator,
    )
    submitted = asyncio.Queue[asyncio.Future[None]]()
    submit = service.submit_completion

    def record_submission(*args: Any, **kwargs: Any) -> asyncio.Future[None]:
        receipt = submit(*args, **kwargs)
        submitted.put_nowait(receipt)
        return receipt

    monkeypatch.setattr(service, "submit_completion", record_submission)
    parent_release = asyncio.Event()

    async def parent_work(run: Run) -> ChatMessage:
        await parent_release.wait()
        run.iteration_count += 1
        return ChatMessage.assistant(model="fixture", content="reviewed")

    parent_run = await manager.start(
        parent.address,
        parent_work,
        admission=RunAdmission(expected_session_generation_id=parent.generation_id),
    )
    try:
        run = await manager.start(
            child.address,
            loop.run_executor("Review", parent_agent_input=initial_parent),
            admission=RunAdmission(
                run_kind=RunKind.SUBAGENT if initial_parent else RunKind.USER,
                parent_source=replace(parent_run.capture_continuation_source(), schedule_id="old"),
            ),
        )
        await asyncio.wait_for(adapter.entered.wait(), 5)
        if steered_parent:
            result = await coordinator.spawn(
                ToolContext(
                    agent_id="coder",
                    session_id=parent.id,
                    run_id=parent_run.id,
                    tool_call_id="send",
                    tool_name="subagent",
                    tool_call_index=0,
                    workspace=tmp_path,
                    vbot_root=tmp_path,
                    data_root=tmp_path,
                    permissions=PermissionBoundary.UNRESTRICTED,
                ),
                {
                    "action": "send",
                    "id": "sub-review",
                    "content": "Clarify",
                    "model": "openai/gpt-5.2",
                    "thinking_effort": "high",
                },
            )
            assert result["ok"] and result["data"]["status"] == "steered", result
            [item] = manager.list_queued("coder", "child", project_id=None)
            stored = await runtime.agent_resolver.session_overrides_async(child.address)
            assert (stored.model, stored.thinking_effort) == ("openai/gpt-5.2", "high")
        else:
            item = await manager.enqueue(
                child.address,
                loop.run_executor("Clarify", parent_agent_input=False),
                display_content="Clarify",
                steerable=True,
                admission=RunAdmission(run_kind=RunKind.SUBAGENT),
            )
            assert manager.steer_queued("coder", "child", item.item_id, project_id=None)
        adapter.release.set()
        await adapter.second_entered.wait()
        # MAIN_REPORT already committed to its original recipient. A later
        # user redirect cannot release the Parent's Goal while it is still
        # owed that answer, even before the steered Run ends and forwards it.
        link = await coordinator.parent_link(child.address)
        assert link is not None and link.reply_target == ("parent" if steered_parent else "user")
        inspection = await coordinator.inspect("coder", "child", "sub-review")
        assert inspection is not None and inspection["reply_target"] == link.reply_target
        assert await coordinator.parent_answer_pending(child.address) is initial_parent
        assert (await activity.pending_wakes(parent.address)).subagents == 1
        adapter.second_release.set()
        assert (await run.wait()).content == "ADDENDUM"
        assert await item.future is run
        assert run.parent_source == (
            parent_run.capture_continuation_source() if steered_parent else None
        )
        restored = await sessions.continuation_source(child.address, child.generation_id, run.id)
        if steered_parent:
            assert restored.parent_source is not None
            assert restored.parent_source.generation_id == parent.generation_id
            assert restored.parent_source.schedule_id is None
        else:
            assert restored.parent_source is None
        receipt = await asyncio.wait_for(submitted.get(), 5)
        assert not receipt.done()
        assert [record.run_id for record in sessions.pending_subagent_answers()] == [run.id]
        # A Run ending with Parent replies is read before, and without, delivery;
        # one ending with user replies stays unread for the user.
        summary = sessions.summary(child.address)
        assert summary is not None
        assert summary["has_unread_completion"] is (not steered_parent)
        # The live listing can time out independently of the delivery transcript.
        await coordinator.drain_activity()
        [activity_path] = (runtime.storage.temporary_files.root / "subagents").rglob("*.md")
        before = activity_path.read_text(encoding="utf-8")
        assert "Pending:" in before and "Delivered:" not in before
        assert await service.deliver_background_completions(parent_run, parent)
        await asyncio.wait_for(receipt, 5)
        assert not sessions.pending_subagent_answers()
        assert not await service.deliver_background_completions(parent_run, parent)
        assert not await coordinator.parent_answer_pending(child.address)
        assert (await activity.pending_wakes(parent.address)).subagents == 0
        answers = [m for m in await child.load_run_messages_async(run.id) if m.role == "assistant"]
        assert [m.content for m in answers] == ["MAIN_REPORT", "ADDENDUM"]
        [notice] = [m for m in parent.load() if m.role == "note"]
        body = str(notice.content)
        assert body.count("MAIN_REPORT") == int(initial_parent)
        assert body.count("ADDENDUM") == int(steered_parent)
        if initial_parent and steered_parent:
            assert body.index("MAIN_REPORT") < body.index("ADDENDUM")
        for answer, forwarded in zip(answers, (initial_parent, steered_parent), strict=True):
            assert body.count(answer.id) == int(forwarded)
        await coordinator.drain_activity()
        log = activity_path.read_text(encoding="utf-8")
        assert "Delivered: stored in the Parent Session." in log
        assert all(
            log.count(answer.id) == 2 * int(forwarded)
            for answer, forwarded in zip(answers, (initial_parent, steered_parent), strict=True)
        )

        later = await manager.start(
            child.address,
            loop.run_executor("More", parent_agent_input=True),
            admission=RunAdmission(run_kind=RunKind.SUBAGENT),
        )
        await later.wait()
        receipt = await asyncio.wait_for(submitted.get(), 5)
        assert await service.deliver_background_completions(parent_run, parent)
        await receipt
        bodies = [str(m.content) for m in parent.load() if m.role == "note"]
        assert len(bodies) == 2
        assert "LATER_REPORT" in bodies[1]
        assert "MAIN_REPORT" not in bodies[1] and "ADDENDUM" not in bodies[1]
    finally:
        adapter.release.set()
        adapter.second_release.set()
        parent_release.set()
        await activity.aclose()
        await manager.aclose()
        await service.aclose()
        await coordinator.drain_activity()
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("steer_to", [None, "parent", "user"])
async def test_restart_delivers_a_committed_answer_once_without_restarting_its_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    steer_to: str | None,
) -> None:
    adapter = _SteeringAdapter()
    runtime: Any = StubRuntime(
        data_dir=tmp_path, agent=StubAgent(id="coder", model="openai/gpt-5.2"), adapter=adapter
    )
    runtime.terminal_manager = runtime.command_manager = None
    sessions, manager = runtime.chat_sessions, runtime.chat_run_manager
    parent = sessions.create("coder", session_id="parent")
    child = sessions.create("coder", session_id="child")
    link_session(
        sessions,
        child.address,
        subagent_id="sub-review",
        parent=parent.address,
        run_id="origin",
        tool_call_id=None,
        tool_call_index=None,
    )
    loop = runtime.chat_loop = build_chat_loop(runtime)
    service = TriggerService(loop, manager, runtime, sessions=sessions)
    try:
        # No live forwarding consumer survives this handoff.
        run = await manager.start(
            child.address,
            loop.run_executor("Review", parent_agent_input=True),
            admission=RunAdmission(run_kind=RunKind.SUBAGENT),
        )
        await asyncio.wait_for(adapter.entered.wait(), 3)
        if steer_to is None:
            adapter.release.set()
            await run.wait()
        else:
            # One complete Parent answer precedes a Steer in this same Run.
            item = await manager.enqueue(
                child.address,
                loop.run_executor("Clarify", parent_agent_input=steer_to == "parent"),
                display_content="Clarify",
                steerable=True,
                admission=RunAdmission(run_kind=RunKind.SUBAGENT),
            )
            assert manager.steer_queued("coder", "child", item.item_id, project_id=None)
            adapter.release.set()
            await asyncio.wait_for(adapter.second_entered.wait(), 3)
            assert (
                sessions.subagent_link_metadata(child.address).metadata["subagent_reply_target"]
                == steer_to
            )
            await manager.cancel(run.id, reason="shutdown")
            await run.wait_settled()
            snapshot = sessions.claim_auto_resume_candidates(enabled=True, max_age_seconds=1800)
            assert [candidate.run_id for candidate in snapshot.candidates] == [run.id]
            await sessions.start_run(
                Run(
                    run_id="resumed",
                    agent_id=child.address.agent_id,
                    session_id=child.address.session_id,
                    project_id=child.address.project_id,
                    run_kind=RunKind.SUBAGENT,
                    auto_resume_of=run.id,
                )
            )
        assert [item.run_id for item in sessions.pending_subagent_answers()] == [run.id]
        caplog.set_level(logging.INFO, logger="vbot.runs")
        caplog.clear()
        submitted = asyncio.Queue[asyncio.Future[None]]()
        submit = service.submit_completion

        def observe(*args: Any, **kwargs: Any) -> asyncio.Future[None]:
            receipt = submit(*args, **kwargs)
            submitted.put_nowait(receipt)
            return receipt

        monkeypatch.setattr(service, "submit_completion", observe)
        pending_answers = sessions.pending_subagent_answers

        def mixed_handoffs() -> list[Any]:
            pending = pending_answers()
            if not pending:
                return []
            obsolete = replace(pending[0], run_kind="obsolete-kind", run_id="obsolete-run")
            return [obsolete, *pending]

        def unavailable_children(*_args: Any, **_kwargs: Any) -> Any:
            raise PermissionError("Activity metadata unavailable")

        monkeypatch.setattr(sessions, "pending_subagent_answers", mixed_handoffs)
        monkeypatch.setattr(sessions, "subagent_child_links", unavailable_children)
        for restart in range(2):
            coordinator = SubAgentCoordinator(runtime, service)
            coordinator.start_answer_recovery()
            recovery = coordinator._forwarding._recovery
            assert recovery is not None
            await recovery
            if restart == 0:
                receipt = await asyncio.wait_for(submitted.get(), 3)
                await asyncio.wait_for(receipt, 3)
            else:
                assert not coordinator._forwarding.followed_runs() and submitted.empty()
            await coordinator.close_forwarding()
        notes = [entry for entry in parent.load() if entry.role == "note"]
        assert len(notes) == 1 and str(notes[0].content).count("MAIN_REPORT") == 1
        assert "shut down" not in str(notes[0].content)
        assert "subagent action send" not in str(notes[0].content)
        assert "still running" not in str(notes[0].content)
        assert "still to come" not in str(notes[0].content)
        assert sessions.pending_subagent_answers() == []
        assert len(adapter.requests) == 1
        assert not any(
            record.name == "vbot.runs" and run.id in record.getMessage()
            for record in caplog.records
        )
    finally:
        await manager.aclose()
        await service.aclose()
        sessions.close()


@pytest.mark.parametrize(
    ("cause", "expected_status"),
    [
        ("shutdown", "cancelled"),
        ("update", "cancelled"),
        ("process_restart", "interrupted"),
        ("network", "interrupted"),
        (None, "failed"),
    ],
)
@pytest.mark.asyncio
async def test_restart_delivers_unfinished_subagent_turn_once_without_waking_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cause: str | None,
    expected_status: str,
) -> None:
    started = asyncio.Event()
    gate = asyncio.Event()

    async def execute(run: Run) -> None:
        started.set()
        if cause == "network":
            raise RunInterruptedError(cause)
        if cause is None:
            raise RuntimeError("failure before first answer")
        await gate.wait()

    adapter = StubAdapter([{"content": "Unused"}])
    runtime: Any = StubRuntime(
        data_dir=tmp_path, agent=StubAgent(id="coder", model="openai/gpt-5.2"), adapter=adapter
    )
    runtime.terminal_manager = runtime.command_manager = None
    sessions, manager = runtime.chat_sessions, runtime.chat_run_manager
    parent = sessions.create("coder", session_id="parent")
    child = sessions.create("coder", session_id="child")
    user_child = sessions.create("coder", session_id="user-child")
    for subagent_id, target in (("sub-backend", child), ("sub-user", user_child)):
        link_session(
            sessions,
            target.address,
            subagent_id=subagent_id,
            parent=parent.address,
            run_id="origin",
            tool_call_id=None,
            tool_call_index=None,
        )
    sessions.mutate_metadata(
        user_child.address, lambda meta: meta.update({"subagent_reply_target": "user"})
    )
    loop = runtime.chat_loop = build_chat_loop(runtime)
    service = TriggerService(loop, manager, runtime, sessions=sessions)
    try:
        if cause != "process_restart":
            run = await manager.start(
                child.address,
                execute,
                admission=RunAdmission(run_kind=RunKind.SUBAGENT),
            )
            await started.wait()
            started.clear()
            user_run = await manager.start(
                user_child.address,
                execute,
                admission=RunAdmission(run_kind=RunKind.SUBAGENT),
            )
            await started.wait()
            if cause in {"shutdown", "update"}:
                await manager.cancel(run.id, reason=cause)
                await manager.cancel(user_run.id, reason=cause)
            await asyncio.gather(run.wait_settled(), user_run.wait_settled())
            stopped_run_id = run.id
        else:
            stopped_run_id = "run_crashed_child"
            await sessions.start_run(
                Run(
                    run_id=stopped_run_id,
                    agent_id=child.address.agent_id,
                    session_id=child.address.session_id,
                    project_id=child.address.project_id,
                    run_kind=RunKind.SUBAGENT,
                    work_id="sub-backend",
                )
            )
            await sessions.start_run(
                Run(
                    run_id="run_crashed_user",
                    agent_id=user_child.address.agent_id,
                    session_id=user_child.address.session_id,
                    project_id=user_child.address.project_id,
                    run_kind=RunKind.SUBAGENT,
                    work_id="sub-user",
                )
            )
            sessions.recover_interrupted_runs()

        # Only the Parent-directed Sub-Agent leaves a restart handoff.
        pending = sessions.pending_subagent_answers()
        assert [(h.run_id, h.status, h.completion_reason) for h in pending] == [
            (stopped_run_id, expected_status, cause)
        ]
        # A redirect after settlement cannot change who was owed this outcome.
        sessions.mutate_metadata(
            child.address, lambda meta: meta.update({"subagent_reply_target": "user"})
        )

        submitted = asyncio.Queue[asyncio.Future[None]]()
        submit = service.submit_completion

        def observe(*args: Any, **kwargs: Any) -> asyncio.Future[None]:
            receipt = submit(*args, **kwargs)
            submitted.put_nowait(receipt)
            return receipt

        monkeypatch.setattr(service, "submit_completion", observe)
        for restart in range(2):
            coordinator = SubAgentCoordinator(runtime, service)
            coordinator.start_answer_recovery()
            recovery = coordinator._forwarding._recovery
            assert recovery is not None
            await recovery
            if restart == 0:
                receipt = await asyncio.wait_for(submitted.get(), 3)
                await asyncio.wait_for(receipt, 3)
            else:
                assert not coordinator._forwarding.followed_runs() and submitted.empty()
            await coordinator.close_forwarding()

        notes = [entry for entry in parent.load() if entry.role == "note"]
        assert len(notes) == 1
        note_text = str(notes[0].content)
        assert "sub-backend" in note_text and stopped_run_id in note_text
        if cause in {"shutdown", "update", "process_restart"}:
            assert ("restarted" if cause == "process_restart" else "shut down") in note_text
        else:
            assert expected_status in note_text
        assert "subagent action send" in note_text
        assert sessions.pending_subagent_answers() == []
        # Non-waking delivery never starts a Parent Model request.
        assert adapter.requests == []
    finally:
        gate.set()
        await manager.aclose()
        await service.aclose()
        sessions.close()


@pytest.mark.asyncio
async def test_message_parent_resumes_final_answer_delivery_in_a_user_run(tmp_path: Path) -> None:
    from core.subagents import SubAgentCoordinator
    from core.tools import ToolRegistry
    from core.tools.subagent import register_subagent_tools
    from tests.core.subagents.subagents_test_support import RecordingTriggerService

    adapter = StubAdapter(
        [
            {
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_parent",
                        "name": "message_parent",
                        "arguments": {"content": "FOUND_CAUSE"},
                    }
                ],
            },
            {"content": "FIXED_REPORT", "phase": "final_answer"},
        ]
    )
    registry = ToolRegistry()
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="coder", model="openai/gpt-5.2"),
        adapter=adapter,
        tools=registry,
    )
    runtime.storage.temporary_files = TemporaryFileManager(tmp_path)
    runtime.terminal_manager = None
    runtime.command_manager = None
    sessions, manager = runtime.chat_sessions, runtime.chat_run_manager
    parent, child = sessions.create("coder"), sessions.create("coder")
    link_session(
        sessions,
        child.address,
        subagent_id="sub_fix",
        parent=parent.address,
        run_id="parent-run",
        tool_call_id=None,
        tool_call_index=None,
    )
    service = RecordingTriggerService()
    coordinator = SubAgentCoordinator(runtime, service)
    register_subagent_tools(registry, coordinator)
    coordinator.install(manager)
    runtime.subagent_reply_target_changed = coordinator.subagent_reply_target_changed
    recipients: list[object] = []

    def observe_routing(address: SessionAddress) -> None:
        if coordinator.forwarding_pending(address):
            recipients.append(sessions.metadata_value(address, "subagent_reply_target"))

    coordinator.add_forwarding_changed_callback(observe_routing)
    loop = build_chat_loop(runtime)
    try:
        run = await loop.start_run("coder", "Here is why that failed", session_id=child.id)
        await run.wait()
        await asyncio.wait_for(service.wait_for_notice(f"subagent:{run.id}"), 5)
        assert recipients == ["user", "parent"]
        notices = service.to(parent.address)
        assert sum("FOUND_CAUSE" in notice.body for notice in notices) == 1
        assert sum("FIXED_REPORT" in notice.body for notice in notices) == 1
        # The message travels with its display record; a forwarded answer has none.
        [record] = [notice.subagent_message for notice in notices if notice.subagent_message]
        assert record.delivery_id.startswith("subagent-message")
        assert record.to_dict() == {
            "subagent_id": "sub_fix",
            "title": "sub_fix",
            "content": "FOUND_CAUSE",
            "delivery_id": record.delivery_id,
            "agent_id": "coder",
            "session_id": child.id,
        }
        assert sessions.metadata_value(child.address, "subagent_reply_target") == "parent"
        [answer] = [
            m for m in child.load() if m.role == "assistant" and m.content == "FIXED_REPORT"
        ]
        assert answer.subagent_reply_target == "parent"
    finally:
        await manager.aclose()
        await coordinator.drain_activity()
        sessions.close()
