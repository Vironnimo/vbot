"""Tests for automation completion."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

import core.automation._completion as automation_module
from core.automation import TriggerService
from core.chat import ChatMessage, ChatSession, ChatSessionError, ChatSessionManager, ReplySurface
from core.chat.messages import SubAgentMessage
from core.projects import AgentOverrides
from core.runs import (
    ActiveRunError,
    ChatRunManager,
    Run,
    RunAdmission,
    RunAdmissionBlockedError,
    RunContinuationSource,
    RunExecutionOwner,
    RunKind,
)
from core.secrets.agent_secrets import AgentSecrets
from core.secrets.store import SecretStore, SecretStoreUnavailableError
from core.sessions import SessionAddress, SessionNotFoundError
from tests.core.chat.chat_loop_support import StubAdapter, StubAgent, StubRuntime, build_chat_loop

pytestmark = pytest.mark.asyncio


@pytest.fixture
def sessions(tmp_path: Path, current_format_data_directory: None) -> Iterator[ChatSessionManager]:
    manager = ChatSessionManager(tmp_path, maintain_search=False)
    try:
        yield manager
    finally:
        manager.close()


class _CompletionChatLoop:
    def __init__(self, run_manager: ChatRunManager) -> None:
        self._run_manager = run_manager
        self.messages: list[str] = []
        self.reply_surfaces: list[ReplySurface | None] = []
        self.context_notes: list[ChatMessage | None] = []
        self.start_attempts = 0
        self.runs: list[Run] = []

    async def start_run(
        self,
        agent_id: str,
        content: str,
        *,
        session_id: str,
        internal: bool,
        reply_surface: ReplySurface | None,
        project_id: str | None,
        input_persisted_hook: Callable[[], None],
        run_kind: RunKind,
        context_note: ChatMessage | None = None,
        run_overrides: AgentOverrides | None = None,
        continuation_source: RunContinuationSource | None = None,
        **schedule_options: Any,
    ) -> Run:
        assert internal is True
        assert run_kind is RunKind.SYSTEM
        self.start_attempts += 1

        async def executor(_run: Run) -> str:
            _run.run_overrides = run_overrides
            self.messages.append(content)
            self.reply_surfaces.append(reply_surface)
            self.context_notes.append(context_note)
            input_persisted_hook()
            return content

        run = await self._run_manager.start(
            SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session_id),
            executor,
            admission=RunAdmission(
                run_kind=run_kind,
                parent_source=continuation_source.parent_source if continuation_source else None,
                **schedule_options,
            ),
        )
        self.runs.append(run)
        return run


class _OwnerAdmission:
    """Admission double for owned completions: only open owners may receive work.

    Mirrors the group owner's contract: a group stops admitting its owners before
    it closes its resources, and a closed epoch or replaced generation never
    becomes admissible again.
    """

    def __init__(self, *owners: RunExecutionOwner) -> None:
        self.open = set(owners)
        self.checked: list[tuple[SessionAddress, RunExecutionOwner]] = []

    def __call__(self, address: SessionAddress, owner: RunExecutionOwner) -> None:
        self.checked.append((address, owner))
        if owner not in self.open:
            raise RunAdmissionBlockedError("This Session is no longer available.")


def _owned_starter(manager: ChatRunManager, started: list[str]) -> Callable[..., Any]:
    async def start(
        address: SessionAddress,
        owner: RunExecutionOwner,
        content: str,
        _notice_ids: tuple[str, ...],
        on_persisted: Callable[[], None],
    ) -> Run:
        async def executor(_run: Run) -> str:
            started.append(content)
            on_persisted()
            return content

        return await manager.start(address, executor, admission=RunAdmission(owner=owner))

    return start


async def _user_cancelled_origin(manager: ChatRunManager) -> Run:
    release = asyncio.Event()

    async def executor(_run: Run) -> str:
        await release.wait()
        return "unused"

    run = await manager.start(
        SessionAddress(project_id=None, agent_id="coder", session_id="session-one"), executor
    )
    return await manager.cancel(run.id, reason="user")


_ADDRESS = SessionAddress(project_id=None, agent_id="coder", session_id="session-one")
_DISCOVERED_KEY = "ghp_" + "aB3dE5fG7hJ9kL2mN4pQ6rS8tU0vW1xY3zA5"


def _hold_secret_capture(
    secrets: AgentSecrets,
    entered: asyncio.Event,
    release: threading.Event,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    capture = secrets.capture_api_keys

    def held_capture(*args: Any, **kwargs: Any) -> dict[str, str]:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(2)
        return capture(*args, **kwargs)

    monkeypatch.setattr(secrets, "capture_api_keys", held_capture)


async def _active_origin(manager: ChatRunManager) -> tuple[Run, asyncio.Event]:
    """Start the origin Run on the Session; it ends once the event is set."""
    release = asyncio.Event()

    async def executor(_run: Run) -> str:
        await release.wait()
        return "parent complete"

    return await manager.start(_ADDRESS, executor), release


def _completion_service(
    sessions: ChatSessionManager, manager: ChatRunManager
) -> tuple[TriggerService, _CompletionChatLoop, ChatSession]:
    session = sessions.create("coder", session_id="session-one")
    loop = _CompletionChatLoop(manager)
    return TriggerService(cast(Any, loop), manager, Mock(), sessions=sessions), loop, session


def _submit(service: TriggerService, notice_id: str, body: str, origin_run_id: str) -> Any:
    return service.submit_completion(
        SessionAddress(None, "coder", "session-one"),
        notice_id=notice_id,
        origin_run_id=origin_run_id,
        body=body,
    )


def _notes(session: ChatSession) -> list[str]:
    return [
        message.content
        for message in session.load()
        if message.role == "note" and isinstance(message.content, str)
    ]


_LIVE_OWNER = RunExecutionOwner("swarm", "group", "peer", "generation", "epoch")


@pytest.mark.parametrize("origin_user_cancelled", [False, True])
async def test_owned_completion_for_an_inadmissible_owner_is_rejected_at_submission(
    sessions: ChatSessionManager, origin_user_cancelled: bool
) -> None:
    # A user-cancelled origin would persist the result without a Run, bypassing
    # Run admission; the submission check rejects it before any state is kept.
    manager = ChatRunManager()
    service, loop, session = _completion_service(sessions, manager)
    admission = _OwnerAdmission(_LIVE_OWNER)
    stale_owner = RunExecutionOwner("swarm", "group", "peer", "generation", "closed-epoch")
    started: list[str] = []
    service.set_owned_completion_starter(_owned_starter(manager, started))
    service.set_owned_completion_validator(admission)
    origin_id = (await _user_cancelled_origin(manager)).id if origin_user_cancelled else "origin"

    delivery = service.submit_completion(
        SessionAddress(None, "coder", "session-one"),
        notice_id="stale",
        origin_run_id=origin_id,
        body="stale owned result",
        execution_owner=stale_owner,
    )

    assert delivery.cancelled()
    assert [owner for _address, owner in admission.checked] == [stale_owner]
    assert service.has_execution_work(stale_owner) is False
    for _ in range(3):
        await asyncio.sleep(0)
    assert _notes(session) == []
    assert started == []
    assert loop.messages == []
    await service.aclose()
    await manager.aclose()


@pytest.mark.parametrize("origin_user_cancelled", [False, True])
async def test_owned_completion_for_a_live_owner_is_delivered(
    sessions: ChatSessionManager, origin_user_cancelled: bool
) -> None:
    manager = ChatRunManager()
    service, loop, session = _completion_service(sessions, manager)
    admission = _OwnerAdmission(_LIVE_OWNER)
    started: list[str] = []
    service.set_owned_completion_starter(_owned_starter(manager, started))
    service.set_owned_completion_validator(admission)
    origin_id = (await _user_cancelled_origin(manager)).id if origin_user_cancelled else "origin"

    delivery = service.submit_completion(
        SessionAddress(None, "coder", "session-one"),
        notice_id="live",
        origin_run_id=origin_id,
        body="live owned result",
        execution_owner=_LIVE_OWNER,
    )
    await asyncio.wait_for(delivery, 2)

    address = SessionAddress(project_id=None, agent_id="coder", session_id="session-one")
    assert (address, _LIVE_OWNER) in admission.checked
    if origin_user_cancelled:
        # The cancelled origin gets a note without waking the Agent.
        assert started == []
        assert any("live owned result" in note for note in _notes(session))
    else:
        assert len(started) == 1
        assert "live owned result" in started[0]
        # The owner's Run is not one vBot started only for this delivery.
        assert automation_module.SILENT_COMPLETION_TEXT not in started[0]
    assert loop.messages == []
    await service.aclose()
    await manager.aclose()


@pytest.mark.parametrize("origin_user_cancelled", [False, True])
async def test_owned_completion_whose_owner_goes_stale_is_not_written_to_the_session(
    sessions: ChatSessionManager, origin_user_cancelled: bool
) -> None:
    # Admitted while live, but the owner goes stale before delivery. Its follow-up
    # Run admission fails terminally instead of retrying a Run that can never be
    # admitted, and the Session-write fallback for a user-cancelled origin
    # re-checks the owner instead of bypassing admission.
    admission = _OwnerAdmission(_LIVE_OWNER)

    def validate_run_admission(address: SessionAddress, run_admission: RunAdmission) -> None:
        # Runtime wires the same group check into Run admission.
        if run_admission.owner is not None:
            admission(address, run_admission.owner)

    manager = ChatRunManager(admission_validator=validate_run_admission)
    service, loop, session = _completion_service(sessions, manager)
    started: list[str] = []
    service.set_owned_completion_starter(_owned_starter(manager, started))
    service.set_owned_completion_validator(admission)
    origin_id = (await _user_cancelled_origin(manager)).id if origin_user_cancelled else "origin"

    delivery = service.submit_completion(
        SessionAddress(None, "coder", "session-one"),
        notice_id="stale-later",
        origin_run_id=origin_id,
        body="stale later result",
        execution_owner=_LIVE_OWNER,
    )
    admission.open.clear()

    with pytest.raises(RunAdmissionBlockedError):
        await asyncio.wait_for(delivery, 2)
    assert _notes(session) == []
    assert started == []
    assert service.has_execution_work(_LIVE_OWNER) is False
    await service.aclose()
    await manager.aclose()


async def test_closing_execution_groups_leaves_no_per_group_state(
    sessions: ChatSessionManager,
) -> None:
    manager = ChatRunManager()
    service, _loop, _session = _completion_service(sessions, manager)
    owners = [
        RunExecutionOwner("swarm", f"group-{index}", "peer", "generation", f"epoch-{index}")
        for index in range(3)
    ]
    admission = _OwnerAdmission(*owners)
    service.set_owned_completion_starter(_owned_starter(manager, []))
    service.set_owned_completion_validator(admission)
    coordinator = service._completion_delivery

    def state_sizes() -> dict[str, int]:
        return {
            name: len(value)
            for name, value in vars(coordinator).items()
            if isinstance(value, (dict, set, list))
        }

    baseline = state_sizes()
    deliveries = [
        service.submit_completion(
            SessionAddress(None, "coder", "session-one"),
            notice_id=f"owned-{owner.group_id}",
            origin_run_id="origin",
            body="owned result",
            execution_owner=owner,
        )
        for owner in owners
    ]
    for owner in owners:
        # The group owner stops admitting its owners before closing resources.
        admission.open.discard(owner)
        await service.close_execution_group(owner.extension, owner.group_id, owner.epoch)

    assert all(delivery.cancelled() for delivery in deliveries)
    for _ in range(20):
        if state_sizes() == baseline:
            break
        await asyncio.sleep(0)
    assert state_sizes() == baseline
    assert not any(service.has_execution_work(owner) for owner in owners)
    await service.aclose()
    await manager.aclose()


async def test_owned_completion_close_discards_only_matching_notice(sessions: ChatSessionManager):
    manager = ChatRunManager()
    service, loop, _session = _completion_service(sessions, manager)
    owner = RunExecutionOwner("swarm", "group", "peer", "generation", "epoch")
    admission = _OwnerAdmission(owner)
    service.set_owned_completion_validator(admission)
    owned = service.submit_completion(
        SessionAddress(None, "coder", "session-one"),
        notice_id="owned",
        origin_run_id="origin",
        body="owned result",
        execution_owner=owner,
    )
    ordinary = service.submit_completion(
        SessionAddress(None, "coder", "session-one"),
        notice_id="ordinary",
        origin_run_id="other",
        body="ordinary result",
    )
    admission.open.discard(owner)
    await service.close_execution_group("swarm", "group", "epoch")
    assert owned.cancelled()
    await asyncio.wait_for(ordinary, 2)
    assert len(loop.messages) == 1
    assert "ordinary result" in loop.messages[0]
    assert "owned result" not in loop.messages[0]
    late = service.submit_completion(
        SessionAddress(None, "coder", "session-one"),
        notice_id="late",
        origin_run_id="origin",
        body="late owned result",
        execution_owner=owner,
    )
    assert late.cancelled()
    # Only owned submissions are checked; ordinary results never consult it.
    assert [checked for _address, checked in admission.checked] == [owner, owner]
    await service.aclose()
    await manager.aclose()


async def test_owned_completion_admission_failure_cannot_fallback_to_session_write(
    sessions: ChatSessionManager,
):
    manager = ChatRunManager()
    service, loop, session = _completion_service(sessions, manager)
    owner = RunExecutionOwner("swarm", "group", "peer", "generation", "epoch")
    service.set_owned_completion_validator(_OwnerAdmission(owner))
    service.set_owned_completion_starter(AsyncMock(side_effect=ValueError("fixture rejection")))
    delivery = service.submit_completion(
        SessionAddress(None, "coder", "session-one"),
        notice_id="owned",
        origin_run_id="origin",
        body="owned result",
        execution_owner=owner,
    )
    with pytest.raises(ValueError):
        await asyncio.wait_for(delivery, 2)
    assert session.load() == []
    assert loop.messages == []
    await service.aclose()
    await manager.aclose()


async def test_idle_completion_relays_through_latest_channel_surface(
    sessions: ChatSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_manager = ChatRunManager()
    trigger_service, completion_loop, session = _completion_service(sessions, run_manager)
    surface = ReplySurface.channel(
        platform="telegram",
        platform_display_name="Telegram",
        channel_id="tg-main",
    )
    session.add_note(surface.to_note_content())
    latest_note = ChatSession.latest_note_async
    attempts = 0

    async def read_surface(session: ChatSession, prefix: str) -> ChatMessage | None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("Session storage is temporarily busy")
        return await latest_note(session, prefix)

    backoff = AsyncMock()
    monkeypatch.setattr(automation_module, "_sleep", backoff)
    monkeypatch.setattr(ChatSession, "latest_note_async", read_surface)
    monkeypatch.setattr(
        ChatSession,
        "load",
        Mock(side_effect=AssertionError("completion delivery must read only the latest note")),
    )

    relayed = asyncio.Event()

    async def relay(run: Run, reply_surface: ReplySurface) -> None:
        assert reply_surface == surface
        await run.wait()
        relayed.set()

    relay_mock = AsyncMock(side_effect=relay)
    trigger_service.set_completion_run_relay(relay_mock)

    delivered = trigger_service.submit_completion(
        SessionAddress(None, "coder", "session-one"),
        notice_id="terminal:one",
        origin_run_id="origin-run",
        body="terminal finished",
    )
    await asyncio.wait_for(delivered, timeout=1)
    await asyncio.wait_for(relayed.wait(), timeout=1)

    assert attempts == 2
    backoff.assert_awaited_once()
    assert completion_loop.reply_surfaces == [surface]
    relay_mock.assert_awaited_once()
    await trigger_service.aclose()
    await run_manager.aclose()


async def test_idle_completion_does_not_send_webui_surface_to_channel_relay(
    sessions: ChatSessionManager,
) -> None:
    run_manager = ChatRunManager()
    trigger_service, completion_loop, session = _completion_service(sessions, run_manager)
    session.add_note(ReplySurface.webui().to_note_content())
    relay_mock = AsyncMock()
    trigger_service.set_completion_run_relay(relay_mock)

    delivered = trigger_service.submit_completion(
        SessionAddress(None, "coder", "session-one"),
        notice_id="terminal:webui",
        origin_run_id="origin-run",
        body="terminal finished",
    )
    await asyncio.wait_for(delivered, timeout=1)

    relay_mock.assert_not_awaited()
    assert completion_loop.reply_surfaces == [ReplySurface.webui()]
    await trigger_service.aclose()
    await run_manager.aclose()


@pytest.mark.parametrize("waiting_for", ["active_run", "blocked_admission", "renamed"])
async def test_completion_delivery_aclose_persists_pending_results_and_rejects_later_ones(
    sessions: ChatSessionManager, monkeypatch: pytest.MonkeyPatch, waiting_for: str
) -> None:
    # A server stop, an update's included, closes completion delivery: a result
    # still waiting at shutdown must survive the restart as a System Reminder.
    run_manager = ChatRunManager()
    origin_run: Run | None = None
    origin_release = asyncio.Event()
    backoff_waits: list[float] = []
    backoff_entered = asyncio.Event()
    guards = AsyncExitStack()

    async def hold_backoff(delay: float) -> None:
        backoff_waits.append(delay)
        backoff_entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(automation_module, "_sleep", hold_backoff)
    if waiting_for == "active_run":
        origin_run, origin_release = await _active_origin(run_manager)
    else:
        await guards.enter_async_context(run_manager.session_admission_guard(_ADDRESS))
    session = sessions.create("coder", session_id="session-one")
    completion_loop = _CompletionChatLoop(run_manager)
    trigger_service = TriggerService(
        cast(Any, completion_loop),
        run_manager,
        cast(Any, Mock()),
        sessions=sessions,
    )
    trigger_service.set_owned_completion_validator(_OwnerAdmission(_LIVE_OWNER))
    origin_id = origin_run.id if origin_run is not None else "origin"
    pending = trigger_service.submit_completion(
        session.address,
        notice_id="bash:pending-at-shutdown",
        origin_run_id=origin_id,
        body="pending result",
        expected_session_generation_id=session.generation_id,
    )
    owned = trigger_service.submit_completion(
        SessionAddress(None, "coder", "session-one"),
        notice_id="owned:pending-at-shutdown",
        origin_run_id=origin_id,
        body="owned result",
        execution_owner=_LIVE_OWNER,
    )
    if origin_run is None:
        await asyncio.wait_for(backoff_entered.wait(), timeout=1)
    assert backoff_waits == ([] if origin_run is not None else [0.25])
    if waiting_for == "renamed":
        await sessions.run_async(sessions.retarget_identity_agent_sessions, "coder", "renamed")
        session = sessions.get(SessionAddress(None, "renamed", "session-one"))

    if origin_run is not None:
        await trigger_service.stop_completion_workers()
        await run_manager.aclose()
        # A command stopped after its Run must still reach the Session without a wake.
        stopped = _submit(trigger_service, "command:stopped", "stopped result", origin_id)
        await asyncio.sleep(0)
        assert not stopped.done()
    await trigger_service.aclose()

    await asyncio.wait_for(pending, timeout=1)
    notes = _notes(session)
    assert len(notes) == 1
    assert "pending result" in notes[0]
    if origin_run is not None:
        await asyncio.wait_for(stopped, timeout=1)
        assert "stopped result" in notes[0]
        assert completion_loop.start_attempts == 0
    # An owned result is withdrawn: its owner closed before completion delivery.
    assert owned.cancelled()
    assert "owned result" not in notes[0]
    assert completion_loop.messages == []
    late = _submit(trigger_service, "bash:after-shutdown", "late result", origin_id)
    assert late.cancelled()
    origin_release.set()
    await guards.aclose()
    await run_manager.aclose()


async def test_blocked_completion_admission_backs_off_until_admission_reopens(
    sessions: ChatSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Run Admission Guard blocks new Runs and announces no end, so a blocked
    # follow-up retries with a bounded backoff instead of spinning.
    manager = ChatRunManager()
    service, loop, _session = _completion_service(sessions, manager)
    delays: list[float] = []
    guards = AsyncExitStack()

    async def record_wait(delay: float) -> None:
        delays.append(delay)
        if len(delays) == 9:
            await guards.aclose()
        await asyncio.sleep(0)

    monkeypatch.setattr(automation_module, "_sleep", record_wait)
    await guards.enter_async_context(manager.session_admission_guard(_ADDRESS))

    delivery = _submit(service, "bash:blocked", "finished while guarded", "origin")
    await asyncio.wait_for(delivery, timeout=1)

    assert delays == [0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]
    assert loop.start_attempts == len(delays) + 1
    assert len(loop.messages) == 1
    assert "finished while guarded" in loop.messages[0]
    await service.aclose()
    await manager.aclose()


async def test_closing_during_a_reminder_write_persists_it_once(
    sessions: ChatSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Closing cancels the delivery worker mid-append; the append still lands and
    # counts as delivered, so closing does not write the same results again.
    manager = ChatRunManager()
    service, _loop, session = _completion_service(sessions, manager)
    origin = await _user_cancelled_origin(manager)
    entered = threading.Event()
    release = threading.Event()
    original_append = ChatSession.append_many

    def held_append(chat_session: ChatSession, messages: list[ChatMessage], **options: Any) -> None:
        entered.set()
        release.wait(5)
        original_append(chat_session, messages, **options)

    monkeypatch.setattr(ChatSession, "append_many", held_append)
    delivery = _submit(service, "bash:closing", "written while closing", origin.id)
    assert await asyncio.to_thread(entered.wait, 5)

    closing = asyncio.create_task(service.aclose())
    for _ in range(5):
        await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(closing, timeout=5)

    await asyncio.wait_for(delivery, timeout=1)
    notes = _notes(session)
    assert len(notes) == 1
    assert "written while closing" in notes[0]
    await manager.aclose()


@pytest.mark.parametrize(
    ("failure_stage", "stale_generation", "cancel_waiter"),
    [
        ("start", None, False),
        ("start", "continuation", False),
        ("start", "expected", False),
        ("execution", None, False),
        ("execution", None, True),
    ],
)
async def test_completion_start_failure_persists_system_reminder_without_run(
    tmp_path: Path,
    sessions: ChatSessionManager,
    failure_stage: str,
    stale_generation: str | None,
    cancel_waiter: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_manager = ChatRunManager()
    sessions.create("coder", session_id="session-one")

    async def fail_before_input(*_args: Any, **_kwargs: Any) -> Run:
        if failure_stage == "start":
            raise RuntimeError("provider unavailable")

        async def execute(_run: Run) -> None:
            raise RuntimeError("input could not be committed")

        return await run_manager.start(_ADDRESS, execute)

    completion_loop = SimpleNamespace(start_run=AsyncMock(side_effect=fail_before_input))
    secrets = AgentSecrets(SecretStore(tmp_path), clock=lambda: datetime.now(UTC))
    secrets.set_system_values({"GITHUB": "hunter2-very-secret"})
    discovered = _DISCOVERED_KEY
    trigger_service = TriggerService(
        cast(Any, completion_loop),
        run_manager,
        cast(Any, Mock()),
        sessions=sessions,
        secret_masker=lambda: secrets.masker,
        secrets=secrets,
    )

    persisted = asyncio.Event()
    append = ChatSession.append_many_async

    async def append_reminder(session: ChatSession, *args: Any, **kwargs: Any) -> Any:
        result = await append(session, *args, **kwargs)
        persisted.set()
        return result

    monkeypatch.setattr(ChatSession, "append_many_async", append_reminder)
    delivery = trigger_service.submit_completion(
        SessionAddress(None, "coder", "session-one"),
        notice_id="bash:fallback",
        origin_run_id="origin-run",
        body=f"background command finished: hunter2-very-secret {discovered}",
        subagent_message=SubAgentMessage(
            "child", f"child {discovered}", discovered, "message-secret", "coder", "child"
        ),
        continuation_source=(
            Run(
                run_id="old",
                agent_id="coder",
                session_id="session-one",
                expected_session_generation_id="retired",
                schedule_id="schedule",
            ).capture_continuation_source()
            if stale_generation == "continuation"
            else None
        ),
        expected_session_generation_id="retired" if stale_generation == "expected" else None,
    )
    if cancel_waiter:
        delivery.cancel()
    if stale_generation:
        with pytest.raises(SessionNotFoundError):
            await asyncio.wait_for(delivery, timeout=5)
        assert _notes(sessions.get(_ADDRESS)) == []
        await trigger_service.aclose()
        await run_manager.aclose()
        return
    await asyncio.wait_for(persisted.wait(), timeout=1)
    if cancel_waiter:
        assert delivery.cancelled()
    else:
        await asyncio.wait_for(delivery, timeout=5)

    completion_loop.start_run.assert_awaited_once()
    # Results reach the Run input and the Session masked.
    assert "background command finished: [redacted]" in completion_loop.start_run.await_args.args[1]
    notes = _notes(sessions.get(_ADDRESS))
    assert len(notes) == 1
    assert "background command finished: [redacted]" in notes[0]
    assert "hunter2" not in completion_loop.start_run.await_args.args[1] + notes[0]
    assert discovered not in completion_loop.start_run.await_args.args[1] + notes[0]
    captured = secrets.usable(_ADDRESS)
    assert len(captured) == 1 and captured[0].reference("value") in notes[0]
    environment = secrets.environment(_ADDRESS, captured[0].name)
    assert environment is not None and environment[0][captured[0].name] == discovered
    for path in tmp_path.glob("sessions.db*"):
        assert discovered.encode() not in path.read_bytes()
    assert trigger_service.pending_completion_wakes(_ADDRESS) == 0
    await trigger_service.aclose()
    await run_manager.aclose()


async def test_completion_capture_failure_keeps_output_pending_until_it_can_be_protected(
    tmp_path: Path, sessions: ChatSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions.create("coder", "session-one")
    runs = ChatRunManager()
    store = SecretStore(tmp_path)
    secrets = AgentSecrets(store, clock=lambda: datetime.now(UTC))
    update = store.update
    retrying, release = asyncio.Event(), asyncio.Event()

    def unavailable_once(change):
        monkeypatch.setattr(store, "update", update)
        raise SecretStoreUnavailableError("temporarily unavailable")

    async def wait_for_retry(_delay):
        retrying.set()
        await release.wait()

    monkeypatch.setattr(store, "update", unavailable_once)
    monkeypatch.setattr(automation_module, "_sleep", wait_for_retry)
    service = TriggerService(
        cast(Any, Mock()), runs, cast(Any, Mock()), sessions=sessions, secrets=secrets
    )
    key = _DISCOVERED_KEY
    delivery = service.submit_completion(
        _ADDRESS, notice_id="command:secret", origin_run_id="origin", body=key, wake=False
    )
    try:
        await asyncio.wait_for(retrying.wait(), 1)
        assert not delivery.done()
        assert _notes(sessions.get(_ADDRESS)) == []
        release.set()
        await asyncio.wait_for(delivery, 1)
        notes = _notes(sessions.get(_ADDRESS))
        assert len(notes) == 1 and "{{secret:GITHUB_TOKEN}}" in notes[0] and key not in notes[0]
    finally:
        release.set()
        await service.aclose()
        await runs.aclose()


@pytest.mark.parametrize("boundary", ["followup", "read", "append", "capture"])
@pytest.mark.parametrize("transition", ["rename", "replace"])
async def test_completion_keeps_its_session_across_a_concurrent_lifecycle_transition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str, transition: str
) -> None:
    runtime = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="coder", model="openai/test"),
        adapter=StubAdapter([{"content": "Done", "tool_calls": None}]),
    )
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    loop = build_chat_loop(runtime)
    secrets = AgentSecrets(SecretStore(tmp_path), clock=lambda: datetime.now(UTC))
    service = TriggerService(
        loop, runtime.chat_runs, cast(Any, runtime), sessions=runtime.chat_sessions, secrets=secrets
    )
    entered, release = asyncio.Event(), asyncio.Event()
    capture_release = threading.Event()
    first = True

    async def pause_once() -> None:
        nonlocal first
        if first:
            first = False
            entered.set()
            await release.wait()

    if boundary == "followup":
        start = loop.start_run

        async def held_start(*args: Any, **options: Any) -> Run:
            await pause_once()
            return await start(*args, **options)

        monkeypatch.setattr(loop, "start_run", held_start)
    elif boundary == "read":
        get = runtime.chat_sessions.get_async

        async def held_get(address: SessionAddress) -> ChatSession:
            await pause_once()
            return await get(address)

        monkeypatch.setattr(runtime.chat_sessions, "get_async", held_get)
    elif boundary == "append":
        append = ChatSession.append_many_async

        async def held_append(
            chat_session: ChatSession, messages: list[ChatMessage], **options: Any
        ) -> Any:
            await pause_once()
            return await append(chat_session, messages, **options)

        monkeypatch.setattr(ChatSession, "append_many_async", held_append)
    else:
        _hold_secret_capture(secrets, entered, capture_release, monkeypatch)
    key = _DISCOVERED_KEY
    delivery = service.submit_completion(
        session.address,
        notice_id="lifecycle-result",
        origin_run_id="original-run",
        body=f"Result belongs to the original conversation: {key}",
        expected_session_generation_id=session.generation_id,
        wake=boundary in {"followup", "capture"},
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        async with runtime.chat_runs.agent_admission_guard("coder", project_id=None):
            if transition == "rename":
                # This is the Agent-store rename's real Session transaction; it
                # does not acquire the async per-Session write lock.
                await runtime.chat_sessions.run_async(
                    runtime.chat_sessions.retarget_identity_agent_sessions, "coder", "renamed"
                )
                runtime.agents._agent = replace(runtime.agents._agent, id="renamed")
                await asyncio.to_thread(secrets.retarget_agent, "coder", "renamed")
                target = SessionAddress(None, "renamed", "session-one")
                runtime.chat_sessions.create("coder", session_id="session-one")
            else:
                await runtime.chat_sessions.run_async(runtime.chat_sessions.delete, session.address)
                await asyncio.to_thread(secrets.remove_session, session.address)
                runtime.chat_sessions.create("coder", session_id="session-one")
                target = session.address
        release.set()
        capture_release.set()
        if transition == "replace":
            with pytest.raises(SessionNotFoundError):
                await asyncio.wait_for(delivery, timeout=1)
            assert runtime.chat_sessions.get(target).load() == []
            assert secrets.usable(target) == []
        else:
            await asyncio.wait_for(delivery, timeout=1)
            notes = _notes(runtime.chat_sessions.get(target))
            [result_note] = [
                note for note in notes if "Result belongs to the original conversation" in note
            ]
            assert "{{secret:GITHUB_TOKEN}}" in result_note
            assert runtime.chat_sessions.get(target).generation_id == session.generation_id
            assert runtime.chat_sessions.get(session.address).load() == []
            assert len(secrets.usable(target)) == 1
            assert secrets.usable(session.address) == []
            assert all(key not in str(note) for note in notes)
    finally:
        release.set()
        capture_release.set()
        await service.aclose()
        await runtime.chat_runs.aclose()
        runtime.chat_sessions.close()


async def test_a_moved_unread_completion_uses_the_receiving_runs_request_counter(
    sessions: ChatSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = ChatRunManager()
    service, loop, session = _completion_service(sessions, manager)
    origin, origin_release = await _active_origin(manager)
    origin.iteration_count = 3
    result = service.submit_completion(
        session.address,
        notice_id="unread-before-rename",
        origin_run_id=origin.id,
        body="Persisted result",
        expected_session_generation_id=session.generation_id,
    )
    assert await service.deliver_background_completions(origin, session) is not None
    await result
    entered, release, moved, consumed = (asyncio.Event() for _ in range(4))

    async def unavailable_old_address(*args: Any, **kwargs: Any) -> Run:
        entered.set()
        await release.wait()
        raise SessionNotFoundError("the Session moved during preflight")

    start = AsyncMock(side_effect=unavailable_old_address)
    monkeypatch.setattr(loop, "start_run", start)
    target = SessionAddress(None, "renamed", "session-one")

    def changed(address: SessionAddress) -> None:
        if address == target:
            (moved if service.pending_completion_wakes(target) else consumed).set()

    service.add_completion_changed_callback(changed)
    origin_release.set()
    await origin.wait()
    await asyncio.wait_for(entered.wait(), timeout=1)
    await sessions.run_async(sessions.retarget_identity_agent_sessions, "coder", "renamed")
    target_release = asyncio.Event()

    async def receiving(run: Run) -> None:
        await target_release.wait()
        run.iteration_count = 1

    receiver = await manager.start(target, receiving)
    release.set()
    await asyncio.wait_for(moved.wait(), timeout=1)
    target_release.set()
    await receiver.wait()
    await asyncio.wait_for(consumed.wait(), timeout=1)
    assert start.await_count == 1
    assert len(_notes(sessions.get(target))) == 1
    await service.aclose()
    await manager.aclose()


@pytest.mark.parametrize("failure_boundary", ["read", "append", "generation"])
async def test_completion_fallback_retries_transient_persistence_failure(
    sessions: ChatSessionManager,
    monkeypatch: pytest.MonkeyPatch,
    failure_boundary: str,
) -> None:
    run_manager = ChatRunManager()
    session = sessions.create("coder", session_id="session-one")
    completion_loop = SimpleNamespace(
        start_run=AsyncMock(side_effect=RuntimeError("provider unavailable"))
    )
    trigger_service = TriggerService(
        cast(Any, completion_loop),
        run_manager,
        cast(Any, Mock()),
        sessions=sessions,
    )
    original_append = ChatSession.append_many
    attempts = 0

    def append_with_transient_failure(
        session: ChatSession, messages: list[ChatMessage], **options: Any
    ) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ChatSessionError("temporary append failure")
        original_append(session, messages, **options)

    original_get = sessions.get_async

    async def get_with_transient_failure(address: SessionAddress) -> ChatSession:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("temporary read failure")
        return await original_get(address)

    original_generation_address = sessions.generation_address

    def generation_with_transient_failure(generation: str) -> SessionAddress | None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("temporary generation read failure")
        return original_generation_address(generation)

    if failure_boundary == "read":
        monkeypatch.setattr(sessions, "get_async", get_with_transient_failure)
    elif failure_boundary == "append":
        monkeypatch.setattr(ChatSession, "append_many", append_with_transient_failure)
    else:
        monkeypatch.setattr(sessions, "generation_address", generation_with_transient_failure)
    delays: list[float] = []

    async def record_wait(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(automation_module, "_sleep", record_wait)

    delivery = trigger_service.submit_completion(
        SessionAddress(None, "coder", "session-one"),
        notice_id="bash:retry",
        origin_run_id="origin-run",
        body="retry this result",
        expected_session_generation_id=session.generation_id
        if failure_boundary == "generation"
        else None,
    )
    await asyncio.wait_for(delivery, timeout=5)

    assert attempts == (3 if failure_boundary == "generation" else 2)
    assert delays == [0.25]
    notes = _notes(sessions.get(_ADDRESS))
    assert len(notes) == 1
    assert "retry this result" in notes[0]


async def test_results_ready_at_run_end_coalesce_and_later_ones_get_a_new_delivery(
    sessions: ChatSessionManager,
) -> None:
    manager = ChatRunManager()
    origin, release = await _active_origin(manager)
    service, loop, _session = _completion_service(sessions, manager)

    first = _submit(service, "bash:one", "### Bash process — completed\nfirst", origin.id)
    second = _submit(service, "subagent:one", "### Sub-Agent worker — completed\nsecond", origin.id)
    await asyncio.sleep(0)
    assert loop.messages == []
    release.set()
    await origin.wait()
    later = _submit(service, "bash:later", "finished later", origin.id)
    await asyncio.wait_for(asyncio.gather(first, second, later), timeout=1)

    # Everything ready at the end of the Run arrives in one follow-up, in order.
    assert len(loop.messages) == 2
    assert loop.messages[0].index("first") < loop.messages[0].index("second")
    assert "finished later" not in loop.messages[0]
    assert "finished later" in loop.messages[1]
    # A Run started only for the delivery may end without a visible answer.
    assert all(automation_module.SILENT_COMPLETION_TEXT in message for message in loop.messages)


@pytest.mark.parametrize(
    ("ending", "follow_up"),
    [("answered", False), ("failed", True), ("user_cancelled", False)],
)
@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("first_append_fails", [False, True])
async def test_completion_delivery_joins_active_run_at_next_request_boundary(
    sessions: ChatSessionManager,
    ending: str,
    follow_up: bool,
    deferred: bool,
    first_append_fails: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = ChatRunManager()
    release = asyncio.Event()

    async def executor(run: Run) -> str:
        await release.wait()
        if ending == "failed":
            raise RuntimeError("the Provider failed before answering")
        run.iteration_count += 1  # The Model answered the request with the results.
        return "parent complete"

    origin = await manager.start(_ADDRESS, executor)
    service, loop, session = _completion_service(sessions, manager)
    # What Session activity counts at each announced change.
    wakes: list[tuple[SessionAddress, int]] = []
    service.add_completion_changed_callback(
        lambda address: wakes.append((address, service.pending_completion_wakes(address)))
    )
    delivery = _submit(service, "bash:in-run", "finished during the active run", origin.id)
    assert wakes == [(_ADDRESS, 1)]

    if deferred:
        session.begin_defer_notes()
    if first_append_fails:
        original_append = session.append_async
        append = AsyncMock(side_effect=ChatSessionError("temporary boundary append failure"))
        monkeypatch.setattr(session, "append_async", append)
        assert await service.deliver_background_completions(origin, session) is None
        assert not delivery.done()
        assert _notes(session) == []
        monkeypatch.setattr(session, "append_async", original_append)
    note = await service.deliver_background_completions(origin, session)
    assert note is not None
    await asyncio.wait_for(delivery, timeout=1)

    notes = _notes(session)
    assert len(notes) == 1
    assert "finished during the active run" in notes[0]
    # A note joins a running turn, which must not end silently.
    assert automation_module.SILENT_COMPLETION_TEXT not in notes[0]
    # In the Session now, but it wakes the Session until the Model answered.
    assert service.pending_completion_wakes(_ADDRESS) == 1
    if ending == "user_cancelled":
        await manager.cancel(origin.id, reason="user")
    else:
        release.set()
    await asyncio.gather(origin.wait(), return_exceptions=True)
    buckets = service._completion_delivery._buckets
    for _ in range(100):
        if _ADDRESS not in buckets:
            break
        await asyncio.sleep(0)

    # A Run that ended before its Model read the results wakes the Session
    # without storing them again; a user's Stop never does.
    assert _ADDRESS not in buckets
    assert len(_notes(session)) == 1
    assert service.pending_completion_wakes(_ADDRESS) == 0
    assert wakes[-1] == (_ADDRESS, 0)
    if follow_up:
        [message] = loop.messages
        assert automation_module.UNREAD_COMPLETION_TEXT in message
        assert "finished during the active run" not in message
    else:
        assert loop.messages == []


_SUBAGENT_MESSAGE = SubAgentMessage(
    subagent_id="sub_worker",
    title="Worker",
    content="Found the cause",
    delivery_id="subagent-message-one",
    agent_id="coder",
    session_id="child-session",
)


@pytest.mark.parametrize("path", ["follow_up_run", "request_boundary", "reminder"])
async def test_pending_completion_uses_the_body_permitted_at_delivery(
    sessions: ChatSessionManager, path: str
) -> None:
    manager = ChatRunManager()
    service, loop, session = _completion_service(sessions, manager)
    origin: Run | None = None
    release: asyncio.Event | None = None
    if path == "request_boundary":
        origin, release = await _active_origin(manager)
    readable = True

    async def filter_body(address: SessionAddress, body: str) -> str:
        assert address == _ADDRESS
        return body if readable else "Only the completion state is permitted."

    delivery = service.submit_completion(
        _ADDRESS,
        notice_id="terminal:example:attention:1",
        origin_run_id=origin.id if origin is not None else "origin-run",
        body="Previously permitted screen text.",
        wake=path != "reminder",
        filter_body=filter_body,
    )
    readable = False
    if origin is not None:
        assert await service.deliver_background_completions(origin, session) is not None
    await asyncio.wait_for(delivery, timeout=1)
    assert "Only the completion state is permitted." in " ".join([*_notes(session), *loop.messages])
    assert "Previously permitted screen text." not in " ".join([*_notes(session), *loop.messages])
    if release is not None:
        release.set()
    await service.aclose()
    await manager.aclose()


@pytest.mark.parametrize(
    "path", ["follow_up_run", "request_boundary", "reminder", "before_input", "after_input"]
)
async def test_a_subagent_message_record_rides_on_the_note_that_delivers_it(
    sessions: ChatSessionManager, path: str
) -> None:
    manager = ChatRunManager(persistence=sessions if path.endswith("_input") else None)
    service, loop, session = _completion_service(sessions, manager)
    origin: Run | None = None
    successor: Run | None = None
    release = asyncio.Event()
    if path == "request_boundary":
        origin, release = await _active_origin(manager)
    elif path == "reminder":
        loop.start_run = AsyncMock(side_effect=RuntimeError("provider unavailable"))  # type: ignore[method-assign]
    elif path.endswith("_input"):
        # A user Run can arrive while the attempted wake is in preflight.
        async def persist_input(run: Run) -> None:
            message = ChatMessage.user("New work")
            await session.for_run(run.id).append_async(message)
            run.emit("user_message_persisted", {"message": message.to_dict()})

        async def failed_start(*args: Any, **kwargs: Any) -> Run:
            nonlocal successor, release
            successor, release = await _active_origin(manager)
            await successor.wait_admitted()
            if path == "after_input":
                await persist_input(successor)
            raise RuntimeError("provider unavailable")

        loop.start_run = AsyncMock(side_effect=failed_start)  # type: ignore[method-assign]
    delivery = service.submit_completion(
        _ADDRESS,
        notice_id="subagent-message-one",
        origin_run_id=origin.id if origin is not None else "origin-run",
        body="### Message from Sub-Agent sub_worker — Worker",
        subagent_message=_SUBAGENT_MESSAGE,
    )
    if origin is not None:
        note = await service.deliver_background_completions(origin, session)
        assert note is not None
        origin.iteration_count += 1  # The Model answered the request with the message.
        release.set()
    await asyncio.wait_for(delivery, timeout=1)

    if path.endswith("_input"):
        assert successor is not None and successor.timeline is not None
        if path == "before_input":
            await persist_input(successor)
        user, block = successor.timeline.snapshot()
        assert user["type"] == "message" and user["message"]["content"] == "New work"
        expected = ["subagent_message"] if path == "after_input" else []
        assert [row["type"] for row in block["items"]] == expected
        saved = await session.load_run_messages_async(successor.id)
        assert [row.subagent_messages for row in saved if row.subagent_messages] == (
            [(_SUBAGENT_MESSAGE,)] if path == "after_input" else []
        )
        release.set()
        await successor.wait()
    records = [message.subagent_messages for message in session.load()]
    records = [record for record in records if record]
    if path == "follow_up_run":
        # The follow-up Run stores the record on its empty context note.
        [context_note] = loop.context_notes
        assert context_note is not None
        assert context_note.content == ""
        records.append(context_note.subagent_messages)
    assert records == [(_SUBAGENT_MESSAGE,)]
    await manager.aclose()


async def test_cancelled_pending_notice_does_not_start_empty_follow_up(
    sessions: ChatSessionManager,
) -> None:
    manager = ChatRunManager()
    origin, release = await _active_origin(manager)
    service, loop, _session = _completion_service(sessions, manager)

    delivery = _submit(service, "bash:manually-fetched", "already delivered manually", origin.id)
    assert service.cancel_completion(
        SessionAddress(None, "coder", "session-one"), notice_id="bash:manually-fetched"
    )
    assert delivery.cancelled()
    release.set()
    await origin.wait()
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert loop.messages == []


@pytest.mark.parametrize(
    "delivery", ["follow_up_run", "reminder", "request_boundary", "cancelled_request_boundary"]
)
async def test_a_result_its_delivery_claimed_cannot_be_withdrawn(
    sessions: ChatSessionManager, monkeypatch: pytest.MonkeyPatch, delivery: str
) -> None:
    # Once a delivery builds the message carrying a result, a withdrawal could
    # no longer keep it from the Agent: it is refused, and the result arrives once.
    manager = ChatRunManager()
    service, loop, session = _completion_service(sessions, manager)
    entered = asyncio.Event()
    release = asyncio.Event()
    request_delivery: asyncio.Task[ChatMessage | None] | None = None
    origin: Run | None = None
    origin_release: asyncio.Event | None = None
    if delivery.endswith("request_boundary"):
        origin, origin_release = await _active_origin(manager)
        origin_id = origin.id
        append = session.append_async

        async def held_append(note: ChatMessage) -> None:
            entered.set()
            await release.wait()
            await append(note)

        monkeypatch.setattr(session, "append_async", held_append)
    elif delivery == "follow_up_run":
        origin_id = "origin"
        start_run = loop.start_run

        async def held_start(*args: Any, **kwargs: Any) -> Run:
            entered.set()
            await release.wait()
            return await start_run(*args, **kwargs)

        monkeypatch.setattr(loop, "start_run", held_start)
    else:
        origin_id = (await _user_cancelled_origin(manager)).id
        append_many_async = ChatSession.append_many_async

        async def held_note_append(
            chat_session: ChatSession, messages: list[ChatMessage], **options: Any
        ) -> None:
            entered.set()
            await release.wait()
            await append_many_async(chat_session, messages, **options)

        monkeypatch.setattr(ChatSession, "append_many_async", held_note_append)

    result = _submit(service, "bash:claimed", "claimed result", origin_id)
    if origin is not None:
        request_delivery = asyncio.create_task(
            service.deliver_background_completions(origin, session)
        )
    await asyncio.wait_for(entered.wait(), timeout=1)

    assert not result.done()
    assert not service.cancel_completion(
        SessionAddress(None, "coder", "session-one"), notice_id="bash:claimed"
    )
    if delivery == "cancelled_request_boundary":
        assert request_delivery is not None
        request_delivery.cancel()
    release.set()
    if request_delivery is not None:
        assert await asyncio.wait_for(request_delivery, timeout=1) is not None
    await asyncio.wait_for(result, timeout=1)
    delivered = loop.messages if delivery == "follow_up_run" else _notes(session)
    assert len(delivered) == 1
    assert "claimed result" in delivered[0]
    if origin is not None:
        assert origin_release is not None
        origin.iteration_count += 1
        origin_release.set()
        await origin.wait()
    await service.aclose()
    await manager.aclose()


@pytest.mark.parametrize("user_finishes_before_preflight", [False, True])
async def test_a_claimed_follow_up_is_not_delivered_by_a_concurrent_user_run(
    sessions: ChatSessionManager,
    monkeypatch: pytest.MonkeyPatch,
    user_finishes_before_preflight: bool,
) -> None:
    manager = ChatRunManager()
    service, loop, session = _completion_service(sessions, manager)
    entered, release, blocked = asyncio.Event(), asyncio.Event(), asyncio.Event()
    start_run = loop.start_run

    async def held_start(*args: Any, **kwargs: Any) -> Run:
        entered.set()
        await release.wait()
        try:
            return await start_run(*args, **kwargs)
        except ActiveRunError:
            blocked.set()
            raise

    monkeypatch.setattr(loop, "start_run", held_start)
    result = _submit(service, "claimed-result", "RESULT_CLAIMED_FOR_FOLLOW_UP", "origin")
    await asyncio.wait_for(entered.wait(), timeout=1)
    user, user_release = await _active_origin(manager)
    try:
        # The follow-up already owns the handoff. A new request cannot also
        # consume its result while its asynchronous preflight is unfinished.
        assert await service.deliver_background_completions(user, session) is None
        assert _notes(session) == []
        if user_finishes_before_preflight:
            user.iteration_count += 1
            user_release.set()
            await user.wait()
        release.set()
        if not user_finishes_before_preflight:
            await asyncio.wait_for(blocked.wait(), timeout=1)
            # Let the failed admission return to the coordinator and release
            # its claim before the user's next Model-request boundary.
            for _ in range(3):
                await asyncio.sleep(0)
            assert await service.deliver_background_completions(user, session) is not None
            user.iteration_count += 1
            user_release.set()
            await user.wait()
        await asyncio.wait_for(result, timeout=1)
        assert loop.start_attempts == 1
        delivered = [*loop.messages, *_notes(session)]
        assert len(delivered) == 1
        assert "RESULT_CLAIMED_FOR_FOLLOW_UP" in delivered[0]
    finally:
        release.set()
        user_release.set()
        await service.aclose()
        await manager.aclose()


@pytest.mark.parametrize(
    "boundary",
    [
        "pending",
        "reply_surface",
        "preflight",
        "owned_preflight",
        "settling_admission",
        "capture",
        "closing_capture",
    ],
)
async def test_stopped_pending_wakes_keep_results_without_starting_a_run(
    tmp_path: Path, sessions: ChatSessionManager, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    manager = ChatRunManager()
    service, loop, session = _completion_service(sessions, manager)
    entered, release = asyncio.Event(), asyncio.Event()
    capture_release = threading.Event()
    start_run = loop.start_run
    late_runs: list[Run] = []

    async def held_start(*args: Any, **kwargs: Any) -> Run:
        entered.set()
        await release.wait()
        raise AssertionError("stopped completion must not finish admission")

    async def held_surface(_address: SessionAddress) -> None:
        entered.set()
        await release.wait()

    async def settling_start(*args: Any, **kwargs: Any) -> Run:
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            # Admission may need to finish an already admitted transaction.
            async def executor(_run: Run) -> None:
                await release.wait()
                raise AssertionError("stopped follow-up must not execute")

            run = await manager.start(_ADDRESS, executor)
            late_runs.append(run)
            return run
        raise AssertionError("admission was not cancelled")

    owner = None
    body = "RESULT_BEFORE_STOP"
    if boundary == "owned_preflight":
        owner = RunExecutionOwner("fixture", "group", "participant", "generation", "epoch")
        service.set_owned_completion_validator(_OwnerAdmission(owner))
        service.set_owned_completion_starter(held_start)
    elif boundary == "preflight":
        monkeypatch.setattr(loop, "start_run", held_start)
    elif boundary == "settling_admission":
        monkeypatch.setattr(loop, "start_run", settling_start)
    elif boundary == "reply_surface":
        service.set_completion_run_relay(AsyncMock())
        monkeypatch.setattr(service._completion_delivery, "_latest_reply_surface", held_surface)  # noqa: SLF001
    elif boundary in {"capture", "closing_capture"}:
        secrets = AgentSecrets(SecretStore(tmp_path), clock=lambda: datetime.now(UTC))
        _hold_secret_capture(secrets, entered, capture_release, monkeypatch)
        service._completion_delivery._secrets = secrets  # noqa: SLF001
        body += f" {_DISCOVERED_KEY}"

    result = service.submit_completion(
        _ADDRESS,
        notice_id="stopped-result",
        origin_run_id="stopped-origin",
        body=body,
        execution_owner=owner,
    )
    try:
        if boundary != "pending":
            await asyncio.wait_for(entered.wait(), 1)
        closing = None
        if boundary == "closing_capture":
            closing = asyncio.create_task(service.aclose())
            await asyncio.sleep(0)
        else:
            assert await service.suppress_completion_wakes([_ADDRESS]) == 1
            assert service.pending_completion_wakes(_ADDRESS) == 0
        release.set()
        capture_release.set()
        if closing is not None:
            await closing
        await result
        assert loop.messages == []
        [note] = _notes(session)
        assert "RESULT_BEFORE_STOP" in note
        if boundary in {"capture", "closing_capture"}:
            assert _DISCOVERED_KEY not in note and "{{secret:GITHUB_TOKEN}}" in note
        if closing is not None:
            return
        if boundary == "settling_admission":
            [late] = late_runs
            assert late.status.value == "cancelled"
            assert (late.cancel_reason, late.cancel_initiator) == ("user", "user_stop_all")

        # A stop applies to the held work, not to future independent work in
        # this Session or to its next automatic completion.
        monkeypatch.setattr(loop, "start_run", start_run)
        service.set_completion_run_relay(None)
        fresh = _submit(service, "fresh-result", "RESULT_AFTER_STOP", "fresh-origin")
        await fresh
        assert len(loop.messages) == 1
        assert "RESULT_AFTER_STOP" in loop.messages[0]
    finally:
        release.set()
        capture_release.set()
        await service.aclose()
        await manager.aclose()


async def test_user_cancelled_origin_gets_its_completions_as_notes_without_a_run(
    sessions: ChatSessionManager,
) -> None:
    manager = ChatRunManager()
    origin, _release = await _active_origin(manager)
    service, loop, session = _completion_service(sessions, manager)
    pending = _submit(service, "bash:cancelled-parent", "completed before cancellation", origin.id)

    await manager.cancel(origin.id, reason="user")
    await asyncio.wait_for(pending, timeout=1)
    # A completion arriving after the cancellation takes the same path.
    late = _submit(service, "bash:late-cancelled-parent", "completed after cancellation", origin.id)
    await asyncio.wait_for(late, timeout=1)

    assert loop.messages == []
    notes = _notes(session)
    assert any("completed before cancellation" in note for note in notes)
    assert any("completed after cancellation" in note for note in notes)


@pytest.mark.parametrize(
    "overrides", [None, AgentOverrides(model="openai/gpt-mini", thinking_effort="low")]
)
async def test_follow_up_of_scheduled_work_keeps_the_schedule_notification_source(
    sessions: ChatSessionManager, overrides
):
    runs = ChatRunManager()
    session = sessions.create(_ADDRESS.agent_id, session_id=_ADDRESS.session_id)
    session.add_note(
        ReplySurface.channel(
            platform="telegram", platform_display_name="Telegram", channel_id="tg-main"
        ).to_note_content()
    )

    def policy():
        return "errors"

    async def execute(_run):
        _run.run_overrides = overrides
        return "Waiting for the background command"

    origin = await runs.start(
        _ADDRESS,
        execute,
        admission=RunAdmission(
            run_kind=RunKind.CRON,
            schedule_id="schedule_a",
            schedule_scope="configuration",
            notification_policy=policy,
            completion_activity=lambda _status, _result: True,
            contributes_to_agent_activity=False,
        ),
    )
    await origin.wait()
    loop = _CompletionChatLoop(runs)
    trigger = TriggerService(cast(Any, loop), runs, cast(Any, Mock()), sessions=sessions)
    relay = AsyncMock()
    trigger.set_completion_run_relay(relay)
    try:
        delivered = trigger.submit_completion(
            _ADDRESS, notice_id="command:one", origin_run_id=origin.id, body="Command finished"
        )
        await asyncio.wait_for(delivered, timeout=1)
        [follow_up] = loop.runs
        await follow_up.wait()
        assert follow_up.schedule_id == "schedule_a"
        assert follow_up.schedule_scope == origin.schedule_scope
        assert loop.reply_surfaces == [None]
        relay.assert_not_awaited()
        assert follow_up.notification_policy is policy
        assert follow_up.completion_activity is origin.completion_activity
        assert follow_up.run_kind is RunKind.SYSTEM
        assert follow_up.run_overrides == overrides
    finally:
        await trigger.aclose()
        await runs.aclose()


@pytest.mark.parametrize("child_completion", [False, True])
async def test_follow_ups_keep_different_automation_settings_separate(child_completion):
    runs = ChatRunManager()
    settings = [
        AgentOverrides(model="openai/gpt-mini", thinking_effort="low"),
        AgentOverrides(model="openai/gpt-5.2", thinking_effort="high"),
    ]
    origins = []
    for overrides in settings:

        async def execute(run, captured=overrides):
            run.run_overrides = captured
            return "Waiting"

        origin = await runs.start(
            _ADDRESS, execute, admission=RunAdmission(run_kind=RunKind.CRON, schedule_id="one")
        )
        await origin.wait()
        if child_completion:

            async def child_work(_run):
                return "Child waiting"

            origin = await runs.start(
                SessionAddress(None, "coder", "child"),
                child_work,
                admission=RunAdmission(parent_source=origin.capture_continuation_source()),
            )
            await origin.wait()
        origins.append(origin)

    loop = _CompletionChatLoop(runs)
    trigger = TriggerService(cast(Any, loop), runs, cast(Any, Mock()))
    try:
        receipts = [
            trigger.submit_completion(
                SessionAddress(None, "coder", "child") if child_completion else _ADDRESS,
                notice_id=f"command:{index}",
                origin_run_id=origin.id,
                body=f"Result {index}",
            )
            for index, origin in enumerate(origins)
        ]
        await asyncio.wait_for(asyncio.gather(*receipts), timeout=1)
        for follow_up in loop.runs:
            await follow_up.wait()
        if child_completion:
            assert [run.parent_source.run_overrides for run in loop.runs] == settings
            assert all(run.run_overrides is None and run.schedule_id is None for run in loop.runs)
        else:
            assert [run.run_overrides for run in loop.runs] == settings
            assert all(run.schedule_id == "one" for run in loop.runs)
    finally:
        await trigger.aclose()
        await runs.aclose()
