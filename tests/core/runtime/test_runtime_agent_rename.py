"""Identity Agent rename through the Runtime: every reference owner, rollback, recovery."""

from __future__ import annotations

import asyncio
import inspect
import json
import threading
from collections.abc import Callable
from typing import Any

import pytest

import core.agents._workspace as workspace_ops
import core.channels._conversation_replies as replies_module
from core.agents import AgentReferencedError
from core.automation._cron_delivery import DeliveryTarget
from core.automation.cron import CronDelivery, CronService
from core.channels import ChannelConfig
from core.channels._telegram_inbox import TelegramInput
from core.channels.adapter import PendingReply, ReplyPlanFacts, RouteFacts, RunButtonBinding
from core.chat import ChatMessage
from core.runtime.runtime import Runtime
from core.secrets.agent_secrets import Lifetime
from core.sessions import SessionAddress
from core.sessions._types import SessionRunCompletion
from core.skills.policy import SkillPackageRef
from core.utils.config import Config
from core.utils.timestamps import utc_now_timestamp
from tests.core.channels.engine_test_support import FakeTransport, connect, settle_replies
from tests.core.runtime.runtime_test_support import write_agent_skill


class _Killed(BaseException):
    """The process dying at one step: no ``except Exception`` compensation runs."""


def _started(config: Config) -> Runtime:
    runtime = Runtime(config, safe_startup_mode="test")
    runtime.start()
    return runtime


async def _seed(runtime: Runtime, *, channel_enabled: bool = False) -> str:
    """Give ``coder`` a Session and one reference of every kind; return its current Session."""
    coder = runtime.agents.create("coder", "Coder")
    runtime.storage.update_settings_sections(
        {"live_assistant": {"agent_id": "coder", "session_mode": "active"}}
    )
    runtime.chat_sessions.create("coder", session_id="kept")
    channel_dir = runtime.storage.data_dir / "channels" / "tg-coder"
    channel_dir.mkdir(parents=True)
    (channel_dir / "channel.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "id": "tg-coder",
                "platform": "telegram",
                "agent_id": "coder",
                "dm_scope": "per_conversation",
                "allowed_chat_ids": [12345],
                "token_env_var": "TELEGRAM_BOT_TOKEN_TG_CODER",
                "enabled": channel_enabled,
            }
        ),
        encoding="utf-8",
    )
    await runtime.cron_service.create_job(
        agent_id="coder", prompt="Check in", schedule_type="interval", interval_seconds=3600
    )
    # A finished job the rename leaves as history, still holding a chat message
    # for the Agent's Channel, which follows the Channel.
    history = await runtime.cron_service.create_job(
        agent_id="coder",
        prompt="Report",
        schedule_type="once",
        run_at="2099-01-01T09:00:00+00:00",
        delivery=CronDelivery(kind="chat", channel_id="tg-coder", platform_target="12345"),
    )
    finished = runtime.cron_service._jobs[history.id]
    finished.status = "completed"
    runtime.cron_service._notifications.stage(
        finished, "Done.", target=DeliveryTarget.capture(history)
    )
    await runtime.cron_service._save_jobs_async()
    await runtime.cron_service.create_job(
        agent_id="coder", prompt="Verify", schedule_type="startup", startup_mode="once"
    )
    await runtime.cron_service.create_job(
        name="Build tasks", agent_id="coder", schedule_type="task"
    )
    # An Agent-wide Secret given in the Session (a grant path through it) and a
    # Session Secret.
    lifetimes: tuple[tuple[str, Lifetime], ...] = (("GITHUB", "permanent"), ("SCRATCH", "session"))
    for name, lifetime in lifetimes:
        runtime.agent_secrets.create(
            name=name,
            kind="token",
            values={"value": f"{name.lower()}-value-123"},
            actor="user",
            lifetime=lifetime,
            session_id="kept",
            agents=["coder"],
        )
    # The Agent both owns and receives shares; private package disables must
    # follow its directory too. Warm both registries before the rename.
    write_agent_skill(runtime.storage.data_dir, "coder", "deploy", "Deploy changes")
    write_agent_skill(runtime.storage.data_dir, "coder", "disabled", "Disabled instructions")
    write_agent_skill(runtime.storage.data_dir, "main", "review", "Review changes")
    runtime.skill_policy.set_shared("coder", "deploy", shared=True, receivers=["main"])
    runtime.skill_policy.set_shared("main", "review", shared=True, receivers=["coder"])
    runtime.skill_policy.set_package_disabled(
        SkillPackageRef("agent", "disabled", "coder"), disabled=True
    )
    runtime.invalidate_agent_skills()
    _assert_skills(runtime, "coder")
    return coder.current_session_id


def _assert_skills(runtime: Runtime, agent_id: str) -> None:
    policy = runtime.skill_policy.load()
    assert policy.shared == {
        agent_id: {"deploy": frozenset({"main"})},
        "main": {"review": frozenset({agent_id})},
    }
    assert policy.disabled_packages == {SkillPackageRef("agent", "disabled", agent_id)}
    owned = {skill.name for skill in runtime.skills_for(None, agent_id).list_all()}
    received = {skill.name for skill in runtime.skills_for(None, "main").list_all()}
    assert {"deploy", "review"} <= owned
    assert "disabled" not in owned
    assert "deploy" in received


def _assert_agent_is(runtime: Runtime, agent_id: str, current_session_id: str) -> None:
    """The Agent and every reference to it name ``agent_id``, and the rename is finished."""
    assert sorted(agent.id for agent in runtime.agents.list()) == sorted(["main", agent_id])
    assert runtime.agents.get(agent_id).current_session_id == current_session_id
    assert runtime.storage.load_live_assistant_settings() == {
        "agent_id": agent_id,
        "session_mode": "active",
    }
    assert runtime.chat_sessions.exists(SessionAddress(None, agent_id, "kept"))
    assert {
        channel.id: channel.agent_id for channel in runtime.channel_service.list_channels()
    } == {"tg-coder": agent_id, "tg-previous": "main"}
    assert next(
        channel.telegram_grants
        for channel in runtime.channel_service.list_channels()
        if channel.id == "tg-previous"
    ) == {agent_id: ["12345"]}
    jobs = runtime.cron_service.list_jobs()
    assert [job.agent_id for job in jobs if job.status == "active"] == [agent_id] * 3
    assert [job.agent_id for job in jobs if job.status == "completed"] == ["coder"]
    assert [item.agent_id for job in jobs for item in job.notifications] == [agent_id]
    secrets = runtime.agent_secrets
    kept = SessionAddress(None, agent_id, "kept")
    assert [secret.name for secret in secrets.usable(kept)] == ["GITHUB", "SCRATCH"]
    assert [secret.name for secret in secrets.usable(kept, passed_only=True)] == [
        "GITHUB",
        "SCRATCH",
    ]
    assert len(secrets.naming_identity_agent(agent_id)) == len(secrets.all()) == 2
    _assert_skills(runtime, agent_id)
    assert not (runtime.storage.data_dir / "agents" / "rename-pending.json").exists()


def _record_channel_changes(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[asyncio.AbstractEventLoop], list[str]]:
    """Record the loop of each Channel update and every adapter start."""
    loops: list[asyncio.AbstractEventLoop] = []
    started: list[str] = []
    service = runtime.channel_service
    change_config = service._change_config

    async def recorded(*args: Any, **fields: Any) -> None:
        loops.append(asyncio.get_running_loop())
        await change_config(*args, **fields)

    monkeypatch.setattr(service, "_change_config", recorded)
    monkeypatch.setattr(
        service, "start_channel", lambda channel_id, **_: started.append(channel_id)
    )
    return loops, started


def _fail_when_retargeted_to(
    service: Any, name: str, agent_id: str, error: BaseException, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Make ``service.name`` raise ``error`` whenever it moves a reference to ``agent_id``."""
    original = getattr(service, name)
    failing: Any
    if inspect.iscoroutinefunction(original):

        async def failing(reference: Any, target: str) -> Any:
            if target == agent_id:
                raise error
            return await original(reference, target)

    else:

        def failing(reference: Any, target: str) -> Any:
            if target == agent_id:
                raise error
            return original(reference, target)

    monkeypatch.setattr(service, name, failing)


def _one_session_worker(runtime: Runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the Session pool a single worker; a call that would wait for it fails instead.

    On a pool of one worker, a call that holds the worker while it waits for
    another call on the pool never finishes. Failing at once keeps that
    starvation a test failure instead of a hang.
    """
    sessions = runtime.chat_sessions
    run_async = sessions.run_async
    busy = False

    async def one_worker(function: Callable[..., Any], *arguments: Any, **keywords: Any) -> Any:
        nonlocal busy
        assert not busy, "a Session pool call waited for the pool's only worker"
        busy = True
        try:
            return await run_async(function, *arguments, **keywords)
        finally:
            busy = False

    monkeypatch.setattr(sessions, "run_async", one_worker)


def _record_threads(
    owner: Any, names: tuple[str, ...], threads: set[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Record the thread of every call of the ``names`` of ``owner``."""
    for name in names:
        original = getattr(owner, name)
        recorded: Any
        if inspect.iscoroutinefunction(original):

            async def recorded(*args: Any, _original: Any = original) -> Any:
                threads.add(threading.get_ident())
                return await _original(*args)

        else:

            def recorded(*args: Any, _original: Any = original) -> Any:
                threads.add(threading.get_ident())
                return _original(*args)

        monkeypatch.setattr(owner, name, recorded)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fails", "channels_running"),
    [
        pytest.param(False, True, id="completes"),
        pytest.param(True, True, id="reverts"),
        pytest.param(False, False, id="channels-stopped"),
    ],
)
async def test_a_live_rename_moves_every_reference_or_none(
    config: Config, monkeypatch: pytest.MonkeyPatch, fails: bool, channels_running: bool
) -> None:
    runtime = _started(config)
    try:
        # A stopped Channel service (the test startup mode never starts it) must
        # not start the adapter of an enabled Channel it retargets.
        current_session_id = await _seed(runtime, channel_enabled=not channels_running)
        await _seed_owed_replies(runtime)
        if channels_running:
            runtime.channel_service.start()
        channel_loops, started_adapters = _record_channel_changes(runtime, monkeypatch)
        # The rename never holds a Session pool worker while its Cron step
        # waits for that pool, so a single worker serves it.
        _one_session_worker(runtime, monkeypatch)
        # Every read and change of the jobs the running services keep on the
        # Event Loop happens there, never on a worker.
        automation_threads: set[int] = set()
        for owner, names in (
            (
                runtime.cron_service,
                (
                    "reference_jobs",
                    "retarget_agent_async",
                    "retarget_notifications_async",
                    "_notify_changed",
                ),
            ),
        ):
            _record_threads(owner, names, automation_threads, monkeypatch)
        # Live Terminal Sessions, Portals and commands follow the Agent's
        # Sessions, and back on a revert.
        terminal_moves: list[tuple[str, str]] = []
        portal_moves: list[tuple[str, str]] = []
        command_moves: list[tuple[str, str]] = []
        move_terminals = runtime.terminal_manager.transfer_agent_scope
        move_portals = runtime.portals.transfer_agent_scope
        move_commands = runtime.command_manager.transfer_agent_scope

        async def record_terminal_move(agent_id: str, new_agent_id: str) -> int:
            terminal_moves.append((agent_id, new_agent_id))
            return await move_terminals(agent_id, new_agent_id)

        def record_portal_move(agent_id: str, new_agent_id: str) -> int:
            portal_moves.append((agent_id, new_agent_id))
            return move_portals(agent_id, new_agent_id)

        async def record_command_move(agent_id: str, new_agent_id: str) -> int:
            command_moves.append((agent_id, new_agent_id))
            if fails and new_agent_id == "researcher":
                # The last step fails after every reference moved.
                raise OSError("command scope is read-only")
            return await move_commands(agent_id, new_agent_id)

        monkeypatch.setattr(runtime.terminal_manager, "transfer_agent_scope", record_terminal_move)
        monkeypatch.setattr(runtime.portals, "transfer_agent_scope", record_portal_move)
        monkeypatch.setattr(runtime.command_manager, "transfer_agent_scope", record_command_move)
        if fails:
            with pytest.raises(OSError, match="read-only"):
                await runtime.rename_agent("coder", "researcher")
        else:
            outcome = await runtime.rename_agent("coder", "researcher")
            assert outcome.agent.id == "researcher"
            assert outcome.live_assistant_updated
            assert "settings:live_assistant" in await runtime.agent_references("researcher")
            assert outcome.channel_ids == ("tg-coder", "tg-previous")
            assert len(outcome.automation_ids) == 3

        _assert_agent_is(runtime, "coder" if fails else "researcher", current_session_id)
        await _assert_owed_replies(runtime, "coder" if fails else "researcher")
        # Every change of a running Channel, forward and back, runs on this Event
        # Loop, which owns the Channel adapters.
        changes = (4 if fails else 2) if channels_running else 0
        assert channel_loops == [asyncio.get_running_loop()] * changes
        assert started_adapters == []
        assert automation_threads == {threading.get_ident()}
        forward = ("coder", "researcher")
        assert terminal_moves == ([forward, forward[::-1]] if fails else [forward])
        assert portal_moves == command_moves == terminal_moves
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_reference", ["owner", "receiver", "disabled"])
async def test_a_rename_to_an_id_that_references_still_name_changes_nothing(
    config: Config, monkeypatch: pytest.MonkeyPatch, policy_reference: str
) -> None:
    runtime = _started(config)
    try:
        current_session_id = await _seed(runtime)
        # The rename and delete checks read every Channel config, off the Event Loop.
        channel_reads: set[int] = set()
        _record_threads(runtime.channel_service._storage, ("load_all",), channel_reads, monkeypatch)
        # A deleted ``researcher`` left a Cron job behind (an older vBot deleted
        # it unchecked): the renamed Agent would adopt it, and a revert would take
        # it along. Its delegation grant went with the deletion.
        runtime.agents.create("researcher", "Researcher")
        leftover = await runtime.cron_service.create_job(
            agent_id="researcher", prompt="Report", schedule_type="interval", interval_seconds=60
        )
        runtime.agent_secrets.create(
            name="LEFT",
            kind="token",
            values={"value": "left-value-123"},
            actor="user",
            agents=["researcher"],
        )
        runtime.agents.update("coder", tools={"subagent": {"allowed_agents": ["researcher"]}})
        with monkeypatch.context() as unchecked:
            unchecked.setattr(runtime.automation_references, "agent_references", lambda _id: ())
            await runtime.archive.archive_agent("researcher")
        assert runtime.agents.get("coder").tools["subagent"]["allowed_agents"] == []
        # Retained policy entries must not be adopted by a renamed namesake,
        # including a stale share whose package no longer exists.
        if policy_reference == "owner":
            runtime.skill_policy.set_shared("researcher", "old", shared=True, receivers=["main"])
        elif policy_reference == "receiver":
            runtime.skill_policy.set_shared("main", "old", shared=True, receivers=["researcher"])
        else:
            runtime.skill_policy.set_package_disabled(
                SkillPackageRef("agent", "old", "researcher"), disabled=True
            )
        policy_before = runtime.skill_policy.policy_path.read_bytes()

        with pytest.raises(AgentReferencedError) as refused:
            await runtime.rename_agent("coder", "researcher")

        # A Secret grant left for the id refuses the rename too; deletion checks only automations.
        assert refused.value.references == (
            f"automation:{leftover.id}",
            "secret:LEFT",
            "skill-policy:researcher",
        )
        assert runtime.skill_policy.policy_path.read_bytes() == policy_before
        assert await runtime.agent_references("researcher") == (f"automation:{leftover.id}",)
        # The archived Agent keeps its grant for a restore; a namesake may not take it.
        with pytest.raises(AgentReferencedError) as created:
            runtime.agents.create("researcher")
        assert created.value.references == ("secret:LEFT",)
        assert len(channel_reads) > 0
        assert threading.get_ident() not in channel_reads
        assert sorted(agent.id for agent in runtime.agents.list()) == ["coder", "main"]
        assert runtime.agents.get("coder").current_session_id == current_session_id
        assert sorted(job.agent_id for job in runtime.cron_service.list_jobs()) == [
            "coder",
            "coder",
            "coder",
            "coder",
            "researcher",
        ]
        assert [channel.agent_id for channel in runtime.channel_service.list_channels()] == [
            "coder"
        ]
        assert not (runtime.storage.data_dir / "agents" / "rename-pending.json").exists()
    finally:
        await runtime.aclose()


def _kill_moving_agent_files(runtime: Runtime, patch: pytest.MonkeyPatch) -> None:
    def die(*_args: Any) -> bool:
        raise _Killed

    patch.setattr(workspace_ops, "_move_renamed_tree", die)


def _kill_moving_bootstrap_jobs(runtime: Runtime, patch: pytest.MonkeyPatch) -> None:
    _fail_when_retargeted_to(
        runtime.cron_service, "retarget_agent_async", "researcher", _Killed(), patch
    )


def _kill_reverting_bootstrap_jobs(runtime: Runtime, patch: pytest.MonkeyPatch) -> None:
    # The last step fails after every reference moved, and the revert dies.
    _fail_when_retargeted_to(
        runtime.command_manager,
        "transfer_agent_scope",
        "researcher",
        OSError("command scope is read-only"),
        patch,
    )
    _fail_when_retargeted_to(
        runtime.cron_service, "retarget_agent_async", "coder", _Killed(), patch
    )


def _kill_reverting_owed_replies(runtime: Runtime, patch: pytest.MonkeyPatch) -> None:
    _fail_when_retargeted_to(
        runtime.command_manager,
        "transfer_agent_scope",
        "researcher",
        OSError("command scope is read-only"),
        patch,
    )
    service = runtime.channel_service
    retarget = service.retarget_agent_routes_async

    async def interrupt(source: str, target: str, keys: tuple[tuple[str, str], ...]) -> None:
        if target == "coder":
            raise _Killed
        await retarget(source, target, keys)

    patch.setattr(service, "retarget_agent_routes_async", interrupt)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kill", "expected"),
    [
        # The next start finishes the Agent's own files before anything reads the roster:
        # the current Session, already moved, is not replaced by a fresh one.
        pytest.param(_kill_moving_agent_files, "researcher", id="agent-files"),
        pytest.param(_kill_moving_bootstrap_jobs, "researcher", id="references"),
        pytest.param(_kill_reverting_bootstrap_jobs, "coder", id="reverting"),
        pytest.param(_kill_reverting_owed_replies, "coder", id="reverting-owed-replies"),
    ],
)
async def test_a_rename_killed_at_any_step_ends_on_the_next_start(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    kill: Callable[[Runtime, pytest.MonkeyPatch], None],
    expected: str,
) -> None:
    runtime = _started(config)
    try:
        current_session_id = await _seed(runtime)
        await _seed_owed_replies(runtime)
        with monkeypatch.context() as patch:
            kill(runtime, patch)
            with pytest.raises(_Killed):
                await runtime.rename_agent("coder", "researcher")
    finally:
        await runtime.aclose()
    record = config.data_dir / "agents" / "rename-pending.json"
    assert record.is_file()

    if kill is _kill_reverting_bootstrap_jobs:
        # A second failure, this time while recovering references, must not
        # send the already restored Agent back to the rejected destination.
        pending = record.read_bytes()
        attempted: list[str] = []

        def unavailable(_service: CronService, _job_id: str, target: str) -> None:
            attempted.append(target)
            raise OSError("job storage unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(CronService, "retarget_agent", unavailable)
            retry = _started(config)
            try:
                assert attempted == ["coder"]
                assert retry.agents.get("coder").id == "coder"
                assert record.read_bytes() == pending
            finally:
                await retry.aclose()

    if kill is _kill_reverting_owed_replies:
        # An unreadable catalog keeps the rollback pending until the next healthy start.
        jobs = config.data_dir / "cron" / "jobs.json"
        saved = jobs.read_bytes()
        pending = record.read_bytes()
        jobs.write_bytes(b"{")
        retry = _started(config)
        try:
            assert retry.agents.get("coder").id == "coder"
            assert record.read_bytes() == pending
            assert jobs.read_bytes() == b"{"
        finally:
            await retry.aclose()
        jobs.write_bytes(saved)

    restarted = _started(config)
    try:
        _assert_agent_is(restarted, expected, current_session_id)
        await _assert_owed_replies(restarted, expected)
    finally:
        await restarted.aclose()


async def _seed_owed_replies(runtime: Runtime) -> None:
    """Give the moving Session an owed reply, including on a now-reassigned Channel."""
    sessions = runtime.chat_sessions
    address = SessionAddress(None, "coder", "kept")
    session = sessions.get(address)
    state = runtime.channel_service._state
    await state.run_async(state.adopt, {"tg-coder": "telegram"})
    identity = runtime.agents.capture_creation_identity("coder")
    inbox = state.telegram_inbox("tg-coder", 12, identity)
    await state.run_async(inbox.receive, [TelegramInput(3, "held input", "12345")])
    await runtime.channel_service.create_channel(
        ChannelConfig(
            id="tg-previous",
            platform="telegram",
            agent_id="main",
            allowed_chat_ids=["12345"],
            telegram_grants={"coder": ["12345"]},
            token_env_var="TELEGRAM_BOT_TOKEN_TG_PREVIOUS",
            enabled=False,
        )
    )
    run_id = "rename-owned-run"
    session.start_run(run_id)
    session.for_run(run_id).append(ChatMessage.assistant(model="model", content="Complete answer"))
    now = utc_now_timestamp()
    for message_id, agent_identity in ((10, identity), (11, "retired-coder")):
        # A reused slug, even with a restored copy of the same Session generation,
        # is insufficient to carry a preceding Agent's message or button.
        origin = RouteFacts("coder", "kept", session.generation_id, agent_identity)
        await state.run_async(
            state.record_telegram_messages, "tg-previous", 12, "12345", None, (message_id,), origin
        )
        await state.run_async(
            state.save_run_button_binding,
            "tg-previous",
            RunButtonBinding(
                id=f"button-{message_id}",
                platform_target="12345",
                thread_id=None,
                origin_session_id="kept",
                original_button_data=("run:continue",),
                created_at=now,
                origin_agent_id="coder",
                origin_generation_id=session.generation_id,
                bot_id=12,
                origin_agent_identity=agent_identity,
            ),
        )
    session._store.execution.finish_run(
        address,
        SessionRunCompletion(
            run_id=run_id,
            status="completed",
            timing={"started_at": now, "completed_at": now, "duration_ms": 0},
            iteration_count=1,
        ),
    )
    for channel_id, reply_id, agent_id, recorded_run_id in (
        ("tg-coder", "owned", "coder", run_id),
        ("tg-coder", "stale-source", "coder", "an-older-run"),
        # This row already names the new id. Its reply id is never in the manifest.
        ("tg-coder", "stale-destination", "researcher", run_id),
        ("tg-previous", "historical", "coder", run_id),
    ):
        reply = PendingReply(
            id=reply_id,
            reply_plan=ReplyPlanFacts(
                channel_id=channel_id, platform_target="12345", thread_id="topic"
            ),
            owner="previous-engine",
            created_at=now,
            route=RouteFacts(agent_id=agent_id, session_id="kept"),
            run_id=recorded_run_id,
        )
        await state.run_async(state.owe_reply, channel_id, reply)


async def _assert_owed_replies(runtime: Runtime, agent_id: str) -> None:
    service = runtime.channel_service
    state = service._state
    identity = runtime.agents.capture_creation_identity(agent_id)
    inbox = state.telegram_inbox("tg-coder", 12, identity)
    assert await service._state.run_async(inbox.pending) == [(3, "held input", False)]
    assert not await service._state.run_async(inbox.replaced_owner_inputs)
    assert (await service.get_channel("tg-previous")).agent_id == "main"
    generation = runtime.chat_sessions.get(SessionAddress(None, agent_id, "kept")).generation_id
    for message_id, owner, stamp in ((10, agent_id, identity), (11, "coder", "retired-coder")):
        route = await state.run_async(
            state.telegram_message_origin, "tg-previous", 12, "12345", message_id
        )
        assert route == RouteFacts(owner, "kept", generation, stamp)
        claim = await state.run_async(
            state.claim_run_button_binding,
            "tg-previous",
            f"button-{message_id}",
            platform_target="12345",
            thread_id=None,
            bot_id=12,
        )
        assert claim.status == "claimed" and claim.binding is not None
        assert claim.binding.origin_agent_id == owner
        assert claim.binding.origin_generation_id == generation
        assert claim.binding.origin_agent_identity == stamp
        state.finish_run_button_claim("tg-previous", claim.binding.id)
    for channel_id, reply_id, expected in (
        ("tg-coder", "owned", agent_id),
        ("tg-coder", "stale-source", "coder"),
        ("tg-coder", "stale-destination", "researcher"),
        ("tg-previous", "historical", agent_id),
    ):
        assert await service._state.owed_run_reply_route(channel_id, reply_id) == RouteFacts(
            agent_id=expected, session_id="kept"
        )


@pytest.mark.asyncio
async def test_owed_reply_reads_renamed_history_in_its_existing_channel_engine(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _started(config)
    await _seed(runtime, channel_enabled=True)
    await _seed_owed_replies(runtime)
    service = runtime.channel_service
    state = service._state
    # Exercise a deliverable main-Agent reply. The disabled, reassigned
    # Telegram Channel must retire its historical reply before reading history.
    channel_id = "tg-coder"
    for stale in ("stale-source", "stale-destination"):
        await state.run_async(state.settle_reply, channel_id, stale)
    await state.run_async(state.release_reply, channel_id, "owned", "2099-01-01T00:00:00Z")
    retry_waiting, allow_retry, retry_due = asyncio.Event(), asyncio.Event(), asyncio.Event()
    sessions_moved, allow_retarget = asyncio.Event(), asyncio.Event()
    read_route = state.owed_run_reply_route
    retarget = service.retarget_agent_routes_async
    route_reads: list[tuple[str, str]] = []

    async def delayed_retry(_delay: float) -> None:
        retry_waiting.set()
        await allow_retry.wait()
        retry_due.set()

    async def record_route_read(channel_id: str, reply_id: str) -> RouteFacts | None:
        route_reads.append((channel_id, reply_id))
        return await read_route(channel_id, reply_id)

    async def hold_channel_retarget(
        agent_id: str, new_agent_id: str, keys: tuple[tuple[str, str], ...]
    ) -> None:
        sessions_moved.set()
        await allow_retarget.wait()
        await retarget(agent_id, new_agent_id, keys)

    monkeypatch.setattr(replies_module, "_retry_sleep", delayed_retry)
    monkeypatch.setattr(state, "owed_run_reply_route", record_route_read)
    monkeypatch.setattr(service, "retarget_agent_routes_async", hold_channel_retarget)
    engine = service._new_engine(await service.get_channel(channel_id))
    transport = FakeTransport()
    connect(engine, transport)
    engine.start()
    rename: asyncio.Task[Any] | None = None
    try:
        await retry_waiting.wait()
        rename = asyncio.create_task(runtime.rename_agent("coder", "researcher"))
        await sessions_moved.wait()
        assert runtime.chat_sessions.exists(SessionAddress(None, "researcher", "kept"))
        allow_retry.set()
        await retry_due.wait()
        assert route_reads == []
        allow_retarget.set()
        await rename
        await settle_replies(engine)
        assert route_reads == [(channel_id, "owned")]
        assert transport.sent == [("12345", "Complete answer")]
        assert transport.sent_thread_ids == ["topic"]
    finally:
        allow_retry.set()
        allow_retarget.set()
        if rename is not None:
            await asyncio.gather(rename, return_exceptions=True)
        await engine.stop()
        await runtime.aclose()
