"""Chat Run lifecycle: run-end observers, admission records and failure outcomes."""

from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any, override

import pytest

import core.tools.change_tracker as change_tracker_module
from core.chat import ChatMessage, ChatSessionError
from core.chat.streaming import StreamingChunkTimeoutError
from core.extensions import ExtensionAPI, ExtensionRecord, ExtensionRegistry
from core.extensions.extensions import ExtensionDeclarations
from core.projects import ProjectStore
from core.providers.errors import NetworkError, ProviderError, ProviderTimeoutError
from core.runs import (
    PROVIDER_REQUEST_STATUS_EVENT,
    ActiveRunError,
    RunAdmission,
    RunAdmissionBlockedError,
    RunCancelledError,
    RunExecutionOwner,
    RunStatus,
)
from core.sessions.errors import SessionAlreadyExistsError, SessionNotFoundError
from core.tools.change_tracker import ChangeTracker
from core.utils.errors import VBotError
from tests.core.chat.chat_loop_support import (
    RecordingReflection,
    StubAdapter,
    StubAgent,
    StubProject,
    StubProjects,
    StubRuntime,
    build_chat_loop,
    history,
    session_address,
)

JsonObject = dict[str, Any]

MODEL = "openrouter/anthropic/claude-sonnet-4"
SESSION = session_address("coder", "session-one")


def _runtime(tmp_path: Path, responses: list[Any], **adapter_options: Any) -> Any:
    agent = StubAgent(id="coder", model=MODEL, allowed_tools=["*"])
    adapter = StubAdapter(responses, **adapter_options)
    runtime: Any = StubRuntime(data_dir=tmp_path, agent=agent, adapter=adapter)
    runtime.chat_sessions.create("coder", session_id="session-one")
    return runtime


def _answer(content: str = "Done") -> JsonObject:
    return {"content": content, "reasoning": None, "tool_calls": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", ["programmatic", "accessor"])
@pytest.mark.parametrize("boundary", ["resolution", "creation"])
async def test_new_session_admission_keeps_the_selected_project_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry_point: str, boundary: str
) -> None:
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="coder", model=MODEL, root_project_id="work"),
        adapter=StubAdapter([_answer()]),
    )
    projects = ProjectStore(tmp_path, sessions=runtime.chat_sessions)
    runtime.projects = projects
    original_repo, replacement_repo = tmp_path / "original", tmp_path / "replacement"
    original_repo.mkdir()
    replacement_repo.mkdir()
    projects.create("work", "Original", original_repo)
    entered, release = asyncio.Event(), asyncio.Event()
    if boundary == "resolution":
        resolve = runtime.agent_resolver.resolve_working_project_async

        async def held_resolution(*args, **kwargs):
            result = await resolve(*args, **kwargs)
            entered.set()
            await release.wait()
            return result

        monkeypatch.setattr(
            runtime.agent_resolver, "resolve_working_project_async", held_resolution
        )
    else:
        create = runtime.chat_sessions.create_async

        async def held_creation(*args, **kwargs):
            entered.set()
            await release.wait()
            return await create(*args, **kwargs)

        monkeypatch.setattr(runtime.chat_sessions, "create_async", held_creation)
    loop = build_chat_loop(runtime)
    request = (
        loop.start_run_in_new_session("coder", "Use my Project", session_id="new-input")
        if entry_point == "programmatic"
        else loop.submit_accessor_input(
            "coder",
            "Use my Project",
            input_id="input",
            request_hash="hash",
            new_session=True,
            session_id="new-input",
        )
    )
    pending = asyncio.create_task(request)
    reached_boundary = asyncio.create_task(entered.wait())
    try:
        await asyncio.wait((reached_boundary, pending), return_when=asyncio.FIRST_COMPLETED)
        if pending.done():
            await pending
            pytest.fail("admission completed before reaching the test boundary")
        with pytest.raises(RunAdmissionBlockedError):
            async with runtime.chat_runs.agent_admission_guard("coder", project_id=None):
                pytest.fail("the Agent must remain stable throughout preparation")
        if boundary == "resolution":
            async with runtime.chat_runs.project_admission_guard("work"):
                with projects.archive_files("work", tmp_path / "archived-project"):
                    runtime.agents._agent = replace(runtime.agents._agent, root_project_id=None)
            projects.create("work", "Replacement", replacement_repo)
            release.set()
            with pytest.raises(RunAdmissionBlockedError):
                await pending
            assert not runtime.chat_sessions.exists(session_address("coder", "new-input"))
            assert runtime.adapter.requests == []
        else:
            with pytest.raises(RunAdmissionBlockedError):
                async with runtime.chat_runs.project_admission_guard("work"):
                    pytest.fail("the selected Project must stay until Run installation")
            release.set()
            result: Any = await pending
            run = result if entry_point == "programmatic" else result.run
            assert run is not None
            await run.wait()
            assert run.working_project_id == "work"
            assert projects.get("work").display_name == "Original"
        # Success, refusal and cancellation release all preparation reservations.
        async with runtime.chat_runs.agent_admission_guard("coder", project_id=None):
            pass
    finally:
        reached_boundary.cancel()
        pending.cancel()
        await asyncio.gather(reached_boundary, pending, return_exceptions=True)
        await runtime.chat_runs.aclose()
        projects.close()
        runtime.chat_sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", ["start_run", "queue_run"])
@pytest.mark.parametrize(
    ("session_state", "pause_at"),
    [
        ("missing", "get"),
        ("archived", "get"),
        ("recreated", "get"),
        ("archived", "working_project"),
        ("recreated", "working_project"),
    ],
)
async def test_start_run_without_an_existing_session_sends_and_creates_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry_point: str,
    session_state: str,
    pause_at: str,
) -> None:
    runtime = _runtime(tmp_path, [_answer()])
    if pause_at == "working_project":
        runtime.projects = StubProjects(
            {"old-project": StubProject("old-project", str(tmp_path), [])}
        )
        runtime.chat_sessions.delete(SESSION)
        runtime.chat_sessions.create(
            "coder", session_id=SESSION.session_id, working_project_id="old-project"
        )
    loop = build_chat_loop(runtime)
    start = getattr(loop, entry_point)

    if session_state == "missing":
        with pytest.raises(ChatSessionError):
            await start("coder", "Hi", session_id="missing-session")
        assert not runtime.chat_sessions.exists(session_address("coder", "missing-session"))
    else:
        # The initial presence check has completed, but Chat has not yet handed
        # the captured generation to Run admission.
        original = runtime.chat_sessions.get(SESSION)
        original.append(ChatMessage.user("Original history"))
        entered, release = asyncio.Event(), asyncio.Event()
        get_async = runtime.chat_sessions.get_async

        async def paused_get(address):
            session = await get_async(address)
            entered.set()
            await release.wait()
            return session

        if pause_at == "get":
            monkeypatch.setattr(runtime.chat_sessions, "get_async", paused_get)
        else:
            resolver = runtime.agent_resolver
            resolve = resolver.resolve_working_project_async

            async def paused_project(*args, **kwargs):
                project = await resolve(*args, **kwargs)
                entered.set()
                await release.wait()
                return project

            monkeypatch.setattr(resolver, "resolve_working_project_async", paused_project)
        pending = asyncio.create_task(start("coder", "Hi", session_id=SESSION.session_id))
        await asyncio.wait_for(entered.wait(), 5)
        with pytest.raises(RunAdmissionBlockedError):
            async with runtime.chat_runs.session_admission_guard(SESSION):
                pytest.fail("preflight must exclude the lifecycle transition")
        # Bypass the lifecycle caller deliberately: canonical generation admission
        # must still refuse an independently replaced address.
        await runtime.chat_sessions.archive(SESSION)
        if session_state == "recreated":
            replacement = runtime.chat_sessions.create("coder", session_id=SESSION.session_id)
            replacement.append(ChatMessage.user("Replacement history"))
        release.set()
        run = None
        with pytest.raises(ChatSessionError):
            admitted = await pending
            run = admitted if entry_point == "start_run" else await admitted.future
            await run.wait()
        if run is not None:
            assert run.events[-1].payload["history_persisted"] is False
        assert not runtime.chat_runs.has_activity_for_session(
            "coder", SESSION.session_id, project_id=None
        )
        if session_state == "recreated":
            assert [message.content for message in replacement.load()] == ["Replacement history"]
        else:
            assert not runtime.chat_sessions.exists(SESSION)

    assert runtime.adapter.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["user", "internal"])
@pytest.mark.parametrize("cancel_at", [None, "adapter", "hook"])
async def test_run_end_notifies_the_reflection_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: str, cancel_at: str | None
) -> None:
    runtime = _runtime(tmp_path, [_answer("Hello")])
    session = runtime.chat_sessions.get(SESSION)
    closing, release = asyncio.Event(), asyncio.Event()
    hook_entered, hook_release = asyncio.Event(), asyncio.Event()
    cancel = cancel_at == "adapter"
    forks: list[asyncio.Task[Any]] = []
    extension_outcomes: list[str] = []

    async def first_hook(ctx: Any, *, outcome: str, **_kwargs: Any) -> None:
        extension_outcomes.append(outcome)
        ctx.add_note("first hook")
        if cancel_at == "hook":
            hook_entered.set()
            await hook_release.wait()

    async def second_hook(ctx: Any, *, outcome: str, **_kwargs: Any) -> None:
        extension_outcomes.append(outcome)
        ctx.add_note("second hook")

    extensions = ExtensionRegistry()
    extensions.install_handler("first", "run_end", first_hook)
    extensions.install_handler("second", "run_end", second_hook)
    runtime.extensions = extensions

    async def close_adapter() -> None:
        closing.set()
        await release.wait()

    monkeypatch.setattr(runtime.adapter, "aclose", close_adapter, raising=False)

    class ForkingReflection(RecordingReflection):
        @override
        def notify_run_end(self, run, agent, *, internal, outcome):
            # The notification itself must observe the durable terminal row,
            # even if adapter cleanup suspended after the last Model response.
            summary = session.find_run_summary(run_id=run.id)
            assert summary is not None
            assert summary.status == ("cancelled" if cancel else "completed")
            super().notify_run_end(run, agent, internal=internal, outcome=outcome)
            forks.append(asyncio.create_task(runtime.chat_sessions.fork(SESSION)))

    reflection = ForkingReflection()
    loop = build_chat_loop(runtime, reflection_service=reflection)

    run = await loop.start_run(
        "coder", "Hi", session_id="session-one", internal=origin == "internal"
    )
    try:
        await asyncio.wait_for(closing.wait(), 5)
        assert reflection.calls == []
        # Include a checkpoint created within this Run: an early fork would
        # discard both the completed answer and this new active Context.
        checkpoint = ChatMessage.compaction_checkpoint(
            summary="Current work checkpoint", projection=[], compacted_token_count=10
        )
        session.for_run(run.id).append(checkpoint)
        if cancel:
            run.request_cancel("user")
        release.set()
        if cancel_at == "hook":
            await hook_entered.wait()
            # The outcome already froze; this cannot interrupt either hook or
            # turn their successful Run into a cancellation afterwards.
            run.request_cancel("user")
            hook_release.set()
        if cancel:
            with pytest.raises(RunCancelledError):
                await run.wait()
        else:
            await run.wait()
    finally:
        release.set()
        hook_release.set()

    # The loop reports the internal flag verbatim; the service is the one that gates it.
    assert len(reflection.calls) == 1
    call = reflection.calls[0]
    assert (call["agent_id"], call["session_id"], call["agent"].id) == (
        "coder",
        "session-one",
        "coder",
    )
    assert call["iteration_count"] == 1
    assert call["internal"] is (origin == "internal")
    assert call["outcome"] == ("cancelled" if cancel else "success")
    assert extension_outcomes == [call["outcome"], call["outcome"]]
    assert [message.content for message in session.load()[-3:-1]] == [
        "first hook",
        "second hook",
    ]
    fork = await forks[0]
    assert fork.load_active() == session.load_active()
    assert checkpoint.id in {message.id for message in fork.load_active()}
    assert any(message.content == "Hello" for message in fork.load_active())


@pytest.mark.asyncio
@pytest.mark.parametrize("replaced", [False, True])
async def test_send_uses_the_generation_that_won_concurrent_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replaced: bool
) -> None:
    runtime = _runtime(tmp_path, [_answer("Accepted")])
    loop = build_chat_loop(runtime)
    address = session_address("coder", "concurrent")
    create = runtime.chat_sessions.create_async
    existing = None

    async def create_concurrently(*args, **kwargs):
        nonlocal existing
        existing = runtime.chat_sessions.create("coder", session_id=address.session_id)
        existing.append(ChatMessage.user("Earlier input"))
        try:
            return await create(*args, **kwargs)
        except SessionAlreadyExistsError:
            if replaced:
                await runtime.chat_sessions.archive(address)
                runtime.chat_sessions.create("coder", session_id=address.session_id)
            raise

    monkeypatch.setattr(runtime.chat_sessions, "create_async", create_concurrently)
    if replaced:
        with pytest.raises(SessionNotFoundError):
            await loop.send("coder", "New input", session_id=address.session_id)
        assert not runtime.chat_sessions.get(address).load()
        assert not runtime.adapter.requests
    else:
        result = await loop.send("coder", "New input", session_id=address.session_id)
        assert result.content == "Accepted"
        assert existing is not None
        assert [m.content for m in existing.load() if m.role == "user"] == [
            "Earlier input",
            "New input",
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("external", [False, True])
async def test_cancelling_during_session_creation_removes_the_unused_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, external: bool
) -> None:
    runtime = _runtime(tmp_path, [])
    loop = build_chat_loop(runtime)
    persisted, release = asyncio.Event(), asyncio.Event()
    create = runtime.chat_sessions.create_async

    async def held_creation(*args, **kwargs):
        created = await create(*args, **kwargs)
        persisted.set()
        await release.wait()
        return created

    monkeypatch.setattr(runtime.chat_sessions, "create_async", held_creation)
    pending = asyncio.create_task(
        loop.start_external_run("coder", model="voice-model", title="New call")
        if external
        else loop.start_run_in_new_session("coder", "Hello")
    )
    await persisted.wait()
    pending.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert runtime.chat_sessions.list_addresses(agent_id="coder") == [SESSION]
    assert not runtime.chat_runs.active_runs()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "used", ["unused", "missing-on-send", "running", "completed", "recreated", "history"]
)
async def test_refused_new_session_start_discards_only_its_unused_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, used: str
) -> None:
    runtime = _runtime(tmp_path, [_answer()])
    start = runtime.chat_runs.start
    release = asyncio.Event()
    other_run = None
    created = None

    async def refuse(address, *_args: Any, **_kwargs: Any) -> Any:
        nonlocal other_run, created
        created = address
        if used in {"running", "completed"}:

            async def execute(_run):
                await release.wait()

            other_run = await start(address, execute)
            await other_run.wait_admitted()
        if used in {"running", "completed", "history"}:
            runtime.chat_sessions.get(address).append(ChatMessage.user("Already stored"))
        if used == "completed":
            assert other_run is not None
            release.set()
            await other_run.wait()
        if used == "recreated":
            await runtime.chat_sessions.archive(address)
            runtime.chat_sessions.create(address.agent_id, session_id=address.session_id)
        raise RunAdmissionBlockedError("Session is being archived")

    monkeypatch.setattr(runtime.chat_runs, "start", refuse)

    try:
        with pytest.raises(ActiveRunError):
            loop = build_chat_loop(runtime)
            if used == "missing-on-send":
                await loop.send("coder", "Hi", session_id="new-chat")
            else:
                await loop.start_run_in_new_session("coder", "Hi")

        assert created is not None
        assert runtime.chat_sessions.exists(created) is (used not in {"unused", "missing-on-send"})
        if used in {"running", "completed", "history"}:
            assert runtime.chat_sessions.get(created).load()[0].content == "Already stored"
    finally:
        release.set()
        if other_run is not None:
            await other_run.wait()

    # Unrelated Sessions survive every cleanup outcome.
    assert runtime.chat_sessions.exists(SESSION)
    assert runtime.adapter.requests == []


@pytest.mark.asyncio
async def test_run_end_notification_failure_never_breaks_the_run(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, [_answer("Hello")])
    reflection = RecordingReflection(raise_on_notify=True)

    assistant = await build_chat_loop(runtime, reflection_service=reflection).send(
        "coder", "Hi", session_id="session-one"
    )

    assert assistant.content == "Hello"


@pytest.mark.asyncio
async def test_owned_descendant_records_its_admission_and_skips_titles_and_reflection(
    tmp_path: Path,
) -> None:
    runtime = _runtime(tmp_path, [_answer()])
    # The owner's participant binding lives in its own bound Session; the owned
    # Run executes in a descendant Session the owner continues.
    binding = runtime.chat_sessions.create_bound_temporary_session(
        session_address("coder", "participant-session"),
        owner_name="swarm",
        group_id="group",
        participant_id="participant",
        config={"allowed_skills": []},
    )
    declarations = ExtensionDeclarations()
    ExtensionAPI("swarm", declarations, config={}, logger=None).register_session_tool(
        "private_finish", "test-owned Tool", {"type": "object"}, lambda *_args: {}
    )
    runtime.extensions = ExtensionRegistry()
    runtime.extensions._records.append(  # noqa: SLF001 - live owner without optional callbacks
        ExtensionRecord(
            "swarm", tmp_path, tmp_path / "extension.py", "loaded", declarations=declarations
        )
    )
    runtime.extensions.apply_tools(runtime.tools)
    reflection = RecordingReflection()
    title_calls: list[dict[str, Any]] = []

    class Titles:
        def notify_user_message(self, **kwargs: Any) -> None:
            title_calls.append(kwargs)

    loop = build_chat_loop(runtime, reflection_service=reflection, session_title_service=Titles())
    owner = RunExecutionOwner("swarm", "group", "participant", binding.generation_id, "epoch")
    run = await runtime.chat_run_manager.start(
        SESSION,
        loop.run_executor("Continue the assigned task"),
        admission=RunAdmission(owner=owner, work_id="sub-work-one"),
    )
    await run.wait()

    assert reflection.calls == []
    assert title_calls == []
    owned = runtime.chat_sessions.owned_runs(owner_name="swarm", group_id="group")
    assert [(record.run_id, record.owner, record.address) for record in owned] == [
        (run.id, owner, SESSION)
    ]
    assert owned[0].terminal_status == "completed"
    summary = history(runtime)[-1]
    assert (summary.role, summary.run_id, summary.work_id) == (
        "run_summary",
        run.id,
        "sub-work-one",
    )


@pytest.mark.asyncio
async def test_run_commit_failure_preserves_output_and_leaves_the_run_for_restart_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _runtime(tmp_path, [_answer("Verified")])
    session = runtime.chat_sessions.get(SESSION)
    reflection = RecordingReflection()

    async def fail_finish(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("injected Run transaction failure")

    monkeypatch.setattr(runtime.chat_sessions, "finish_run", fail_finish)

    run = await build_chat_loop(runtime, reflection_service=reflection).start_run(
        "coder", "Verify the update", session_id="session-one"
    )
    with pytest.raises(OSError):
        await run.wait()

    assert run.status is RunStatus.FAILED
    assert run.events[-1].payload["history_persisted"] is False
    assert reflection.calls[0]["outcome"] == "error"
    assert any(message.content == "Verified" for message in session.load())
    assert session.find_run_summary(run_id=run.id) is None
    runtime.chat_sessions.recover_interrupted_runs()
    assert session.find_run_summary(run_id=run.id).status == "interrupted"


@pytest.mark.asyncio
async def test_run_excluded_from_agent_activity_still_persists_its_session_history(
    tmp_path: Path,
) -> None:
    runtime = _runtime(tmp_path, [_answer("System work done")])

    run = await build_chat_loop(runtime).start_run(
        "coder",
        "internal note",
        session_id="session-one",
        internal=True,
        contributes_to_agent_activity=False,
        source_session_id="reviewed-session",
    )
    await run.wait()
    events = await runtime.timelines.events(run)

    assert run.source_session_id == "reviewed-session"
    persisted = history(runtime)
    assert [message.role for message in persisted] == ["note", "assistant", "run_summary"]
    assert persisted[-1].run_id == run.id
    assert persisted[-1].status == "completed"
    assert persisted[-1].iteration_count == 1
    assert events[-1].payload["iteration_count"] == 1
    activity = runtime.chat_sessions.list_summaries("coder")[0]
    assert activity["latest_completion_run_id"] is None
    assert activity["has_unread_completion"] is False
    assert all(event.contributes_to_agent_activity is False for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "error_kind"),
    [
        (ProviderTimeoutError("private-provider-detail"), "timeout"),
        (NetworkError("private-provider-detail"), "network_error"),
        (StreamingChunkTimeoutError("private-provider-detail"), "timeout"),
    ],
    ids=["provider-timeout", "network", "chunk-stall"],
)
async def test_provider_retry_is_visible_before_answer_without_leaking_error(
    tmp_path: Path,
    recovery_waits: list[float],
    failure: VBotError,
    error_kind: str,
) -> None:
    streamed_answer = [
        {"type": "content_delta", "text": "done"},
        {"type": "finish", "reason": "stop"},
    ]
    runtime = _runtime(tmp_path, [], stream_responses=[[failure], streamed_answer])

    run = await build_chat_loop(runtime).start_run("coder", "Hi", session_id="session-one")
    await run.wait()
    events = await runtime.timelines.events(run)

    status = [event.payload for event in events if event.type == PROVIDER_REQUEST_STATUS_EVENT]
    retrying = [item for item in status if item["state"] == "retrying"]
    # A stalled stream announces its retry before the recovery backoff does.
    assert [item["state"] for item in status] == [
        "waiting",
        *["retrying"] * len(retrying),
        "waiting",
        "finished",
    ]
    assert {item["error_kind"] for item in retrying} == {error_kind}
    scheduled = next(item for item in retrying if "attempt" in item)
    assert (scheduled["attempt"], scheduled["max_attempts"]) == (2, 9)
    assert "private-provider-detail" not in str(status)
    assert len(recovery_waits) == 1
    assert run.iteration_count == 1
    assert all(message.role != "error" for message in history(runtime))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "error_kind", "expected", "retries"),
    [
        (RuntimeError("private-internal-detail"), "internal_error", False, 0),
        (ProviderTimeoutError("timeout sentinel"), "timeout", True, 8),
        (ProviderError("provider failed", retryable=False), "provider_fatal", True, 0),
    ],
    ids=["unexpected", "exhausted-retries", "fatal-provider-error"],
)
async def test_run_failures_remain_visible_in_history_once(
    tmp_path: Path,
    recovery_waits: list[float],
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
    error_kind: str,
    expected: bool,
    retries: int,
) -> None:
    runtime = _runtime(tmp_path, [failure] * 9)

    run = await build_chat_loop(runtime).start_run("coder", "Hi", session_id="session-one")
    with pytest.raises(type(failure)) as raised:
        await run.wait()

    assert type(raised.value) is type(failure)
    assert (raised.value.args, str(raised.value)) == (failure.args, str(failure))
    if isinstance(failure, ProviderError):
        assert isinstance(raised.value, ProviderError)
        assert raised.value.retryable is failure.retryable
    if failure.__cause__ is None:
        assert raised.value.__cause__ is None
    else:
        assert type(raised.value.__cause__) is type(failure.__cause__)
        assert str(raised.value.__cause__) == str(failure.__cause__)
    with pytest.raises(type(failure)) as repeated:
        await run.wait()
    assert repeated.value is not raised.value
    assert repeated.value.args == failure.args
    assert run.error is not None and run.error.__traceback__ is None
    errors = [message for message in history(runtime) if message.role == "error"]
    assert len(errors) == 1
    assert errors[0].error_kind == error_kind
    assert "private-internal-detail" not in str(errors[0].content)
    assert run.events[-1].payload["error_message_id"] == errors[0].id
    assert run.events[-1].payload["context_usage"] is None
    # One terminal line reports the failure and its retry count; attempts log at DEBUG.
    diagnostics = [
        record
        for record in caplog.records
        if record.levelno >= logging.WARNING and f"run={run.id}" in record.getMessage()
    ]
    assert len(diagnostics) == 1
    assert diagnostics[0].name == "vbot.runs"
    assert diagnostics[0].levelno == (logging.WARNING if expected else logging.ERROR)
    assert bool(diagnostics[0].exc_info) is not expected
    assert f"retries={retries}" in diagnostics[0].getMessage()


@pytest.mark.asyncio
async def test_preparation_failure_reaches_summary_and_completion_observers(
    tmp_path: Path,
) -> None:
    class BrokenTitles:
        def notify_user_message(self, **_kwargs: Any) -> None:
            raise RuntimeError("preparation sentinel")

    runtime = _runtime(tmp_path, [])
    reflection = RecordingReflection()
    loop = build_chat_loop(
        runtime, reflection_service=reflection, session_title_service=BrokenTitles()
    )

    run = await loop.start_run("coder", "Hi", session_id="session-one")
    with pytest.raises(RuntimeError):
        await run.wait()

    messages = history(runtime)
    assert (messages[-1].role, messages[-1].status) == ("run_summary", "failed")
    assert (messages[-2].role, messages[-2].error_kind) == ("error", "internal_error")
    assert reflection.calls[0]["outcome"] == "error"
    assert run.status is RunStatus.FAILED
    assert run.iteration_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_final_change_stats_allow_loop_progress_and_survive_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    runtime = _runtime(tmp_path, [{"content": "Done"}])
    tracker = ChangeTracker()
    runtime.change_tracker = tracker
    session = runtime.chat_sessions.get(SESSION)
    entered = asyncio.Event()
    release = threading.Event()
    event_loop = asyncio.get_running_loop()
    event_loop_thread = threading.get_ident()
    diff_threads: list[int] = []
    original_diff = change_tracker_module._counts

    def slow_diff(before: str | None, after: str | None) -> tuple[int, int]:
        diff_threads.append(threading.get_ident())
        event_loop.call_soon_threadsafe(entered.set)
        assert release.wait(5), "Event Loop did not progress while final statistics were computed"
        return original_diff(before, after)

    monkeypatch.setattr(change_tracker_module, "_counts", slow_diff)
    run = await build_chat_loop(runtime).start_run("coder", "Work", session_id=session.id)
    key = (session.address, run.id)
    tracker.record_write(key, tmp_path / "file.txt", "before\n", "after\n")
    try:
        await asyncio.wait_for(entered.wait(), 5)
        # The work detached its input before the diff and cannot leak it to another Run.
        assert tracker.peek_run_stats(key) is None
        assert run.status == RunStatus.RUNNING
        if cancel:
            run.request_cancel(reason="user")
        release.set()
        if cancel:
            with pytest.raises(RunCancelledError):
                await run.wait()
        else:
            await run.wait()
        assert diff_threads and all(thread != event_loop_thread for thread in diff_threads)
        assert len(diff_threads) == 1
        assert run.terminal_payload_extras["change_stats"] == {
            "files": 1,
            "added": 1,
            "removed": 1,
            "paths": [str(tmp_path / "file.txt")],
            "file_stats": [{"path": str(tmp_path / "file.txt"), "added": 1, "removed": 1}],
        }
        messages = session.load()
        assert messages[-1].change_stats == run.terminal_payload_extras["change_stats"]
    finally:
        release.set()
        await runtime.chat_runs.aclose()
