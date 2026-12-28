"""Identity Agent rename and delete RPCs: the rename mapping, delegation lists, refusals.

A delete moves the Agent into an archive entry through the real archive service.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.agents import AgentPlacement, AgentStore
from core.channels import ChannelConfig
from core.chat import ChatMessage
from core.database import DatabaseUnavailableError, SnapshotBarrier
from core.runs import Run, RunKind
from core.sessions import ArchiveEntryFilter, SessionAddress
from core.skills import SkillPolicyService
from tests.core.sessions.history_fixtures import settle_run
from tests.server.rpc_test_support import (
    InstrumentedAgentDeleteLock,
    JsonObject,
    StubAdapter,
    call,
    make_state,
    rpc_error,
    rpc_result,
)
from tests.server.rpc_test_support import _no_models_dev_fetch as _no_models_dev_fetch


def _agent_names(state: Any) -> dict[str, str]:
    return {agent.id: agent.name for agent in state.runtime.agents.list()}


def _job_service(jobs: list[SimpleNamespace]) -> SimpleNamespace:
    def retarget_agent(job_id: str, agent_id: str) -> SimpleNamespace:
        job = next(item for item in jobs if item.id == job_id)
        job.agent_id = agent_id
        return job

    async def retarget_agent_async(job_id: str, agent_id: str) -> SimpleNamespace:
        return retarget_agent(job_id, agent_id)

    return SimpleNamespace(
        reference_jobs=lambda: jobs,
        retarget_agent=retarget_agent,
        retarget_agent_async=retarget_agent_async,
        retarget_notifications=lambda _agent_id, _new_agent_id: (),
        retarget_notifications_async=_no_notifications,
    )


async def _no_notifications(_agent_id: str, _new_agent_id: str) -> tuple[str, ...]:
    return ()


@pytest.mark.asyncio
async def test_agent_rename_publishes_the_mapping_of_retargeted_references(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = make_state(tmp_path, StubAdapter())
    agents = AgentStore(tmp_path, sessions=state.runtime.chat_sessions)
    state.runtime.agents = agents
    state.runtime.skill_policy = SkillPolicyService(state.runtime.storage, agents=agents)
    monkeypatch.setattr(state.runtime.agent_resolver, "_agents", agents)
    agents.create("coder", tools={"subagent": {"allowed_agents": ["coder", "coder@vbot"]}})
    agents.create("manager", "Manager", tools={"subagent": {"allowed_agents": ["coder"]}})
    state.runtime.storage.update_settings_sections({"live_assistant": {"agent_id": "coder"}})
    state.runtime.skill_policy.set_shared("coder", "deploy", shared=True, receivers=["manager"])
    assert state.runtime.skill_policy.load().shared == {"coder": {"deploy": frozenset({"manager"})}}
    child = SessionAddress(project_id=None, agent_id="manager", session_id="child")
    state.runtime.chat_sessions.create("coder", session_id="parent")
    state.runtime.chat_sessions.create("manager", session_id="child")
    state.runtime.chat_sessions.set_metadata(
        child,
        {"subagent_parent": {"agent_id": "coder", "session_id": "parent", "project_id": None}},
    )
    channels = [ChannelConfig(id="telegram", platform="telegram", agent_id="coder")]
    # A data snapshot that finds a compound mutation in flight gives up at once.
    state.runtime.snapshot_barrier = SnapshotBarrier(capture_wait_seconds=0.0)
    snapshots_during_rename: list[str] = []

    async def retarget_agent_async(agent_id: str, new_agent_id: str) -> tuple[str, ...]:
        moved = [channel for channel in channels if channel.agent_id == agent_id]
        for channel in moved:
            channel.agent_id = new_agent_id
        try:
            with state.runtime.snapshot_barrier.capture():
                snapshots_during_rename.append("captured")
        except DatabaseUnavailableError:
            snapshots_during_rename.append("held off")
        return tuple(channel.id for channel in moved)

    async def list_channels_async() -> list[ChannelConfig]:
        return channels

    channel_service = state.runtime.channel_service
    monkeypatch.setattr(channel_service, "list_channels", lambda: channels)
    monkeypatch.setattr(channel_service, "list_channels_async", list_channels_async)
    monkeypatch.setattr(channel_service, "retarget_agent_async", retarget_agent_async)
    # Completed history stays as it ran; a Project-qualified job targets that
    # Project's Team Agent, not the same-named Identity Agent.
    cron_jobs = [
        SimpleNamespace(id="cron-job", agent_id="coder", project_id=None, status="active"),
        SimpleNamespace(id="history", agent_id="coder", project_id=None, status="completed"),
        SimpleNamespace(id="project", agent_id="coder", project_id="vbot", status="active"),
    ]
    state.runtime.cron_service = _job_service(cron_jobs)
    cron_jobs.append(
        SimpleNamespace(id="boot-job", agent_id="coder", project_id=None, status="paused")
    )

    try:
        result = await rpc_result(state, "agent.rename", id="coder", new_id="researcher")
        assert state.runtime.skill_policy.load().shared == {
            "researcher": {"deploy": frozenset({"manager"})}
        }
    finally:
        agents.close()

    assert result["id"] == "researcher"
    assert result["rename"] == {
        "old_id": "coder",
        "new_id": "researcher",
        "channels_updated": ["telegram"],
        "automations_updated": ["cron-job", "boot-job"],
        "agent_policies_updated": ["manager", "researcher"],
        "session_links_updated": 1,
    }
    assert [job.agent_id for job in cron_jobs] == ["researcher", "coder", "coder", "researcher"]
    # Retargeting references is part of one compound mutation with the rename.
    assert snapshots_during_rename == ["held off"]
    events = [event["payload"] for event in state.event_bus.events]
    assert events == [
        {
            "kind": "agents",
            "scope": {"old_agent_id": "coder", "new_agent_id": "researcher"},
        },
        {
            "kind": "sessions",
            "scope": {"old_agent_id": "coder", "new_agent_id": "researcher"},
        },
        {"kind": "settings"},
        {"kind": "channels"},
        {"kind": "cron"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("agent.rename", {"id": "coder", "new_id": "researcher"}),
        ("agent.delete", {"id": "coder"}),
    ],
)
async def test_an_agent_with_an_active_run_cannot_be_renamed_or_deleted(
    tmp_path: Path, method: str, params: JsonObject
) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.agents.create("writer", "Writer")
    release = asyncio.Event()
    coder = state.runtime.agents.get("coder")

    async def hold_run(_run: Run) -> str:
        await release.wait()
        return "done"

    run = await state.chat_runs.start(
        SessionAddress(project_id=None, agent_id="coder", session_id=coder.current_session_id),
        hold_run,
    )
    before = _agent_names(state)

    error = await rpc_error(state, method, **params)

    assert error["code"] == "agent_busy"
    if method == "agent.delete":
        assert error["data"]["agent_id"] == "coder"
    assert _agent_names(state) == before
    release.set()
    assert await run.wait() == "done"


def _open_subagent_relation(busy_agent_id: str) -> Callable[[Any], None]:
    def arrange(state: Any) -> None:
        state.runtime.subagents = SimpleNamespace(
            references_identity_agent=lambda agent_id: agent_id == busy_agent_id
        )

    return arrange


def _channel_references(*entries: JsonObject) -> Callable[[Any], None]:
    """Make the Channel service list *entries*."""

    def arrange(state: Any) -> None:
        listed = [ChannelConfig(platform="telegram", **entry) for entry in entries]

        async def list_channels_async() -> list[ChannelConfig]:
            return listed

        state.runtime.channel_service.list_channels = lambda: listed
        state.runtime.channel_service.list_channels_async = list_channels_async

    return arrange


def _listed_job(service: str, **fields: Any) -> Callable[[Any], None]:
    """List one live job of the Identity Agent ``coder`` on the runtime's cron or bootstrap service.

    *fields* override the job's attributes.
    """

    def arrange(state: Any) -> None:
        job = {
            "id": "job-coder",
            "name": "Report",
            "agent_id": "coder",
            "project_id": None,
            "session_id": None,
            "status": "active",
            **fields,
        }
        getattr(state.runtime, service).jobs.append(SimpleNamespace(**job))

    return arrange


def _existing_destination(state: Any) -> None:
    state.runtime.agents.create("researcher", "Researcher")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arrange", "code"),
    [
        pytest.param(_open_subagent_relation("coder"), "agent_busy", id="subagent-source"),
        pytest.param(_open_subagent_relation("researcher"), "agent_busy", id="subagent-target"),
        pytest.param(_existing_destination, "domain_error", id="existing-destination"),
        # A reverted rename would take along a reference that already named the new id.
        pytest.param(
            _channel_references({"id": "tg-old", "agent_id": "researcher"}),
            "agent_in_use",
            id="referenced-destination",
        ),
    ],
)
async def test_a_refused_agent_rename_leaves_every_agent_in_place(
    tmp_path: Path, arrange: Callable[[Any], None], code: str
) -> None:
    state = make_state(tmp_path, StubAdapter())
    arrange(state)
    before = _agent_names(state)

    error = await rpc_error(state, "agent.rename", id="coder", new_id="researcher")

    assert error["code"] == code
    assert _agent_names(state) == before
    assert state.event_bus.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arrange", "code", "named"),
    [
        pytest.param(
            _channel_references({"id": "tg-coder", "agent_id": "coder"}),
            "agent_in_use",
            "channel:tg-coder",
            id="channel",
        ),
        pytest.param(
            _channel_references(
                {"id": "tg-shared", "agent_id": "main", "telegram_grants": {"coder": ["1"]}}
            ),
            "agent_in_use",
            "channel:tg-shared",
            id="telegram-grant",
        ),
        pytest.param(
            lambda state: state.runtime.storage.update_settings_sections(
                {"live_assistant": {"agent_id": "coder"}}
            ),
            "agent_in_use",
            "settings:live_assistant",
            id="live-assistant",
        ),
        # A bare cron job (no Project) targets the identity Agent.
        pytest.param(
            _listed_job("cron_service"), "agent_in_use", "automation:job-coder", id="cron"
        ),
        pytest.param(
            _listed_job("cron_service", id="boot-coder"),
            "agent_in_use",
            "automation:boot-coder",
            id="bootstrap",
        ),
    ],
)
async def test_agent_delete_refuses_a_referenced_agent(
    tmp_path: Path, arrange: Callable[[Any], None], code: str, named: str
) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.agents.create("writer", "Writer")
    arrange(state)
    before = _agent_names(state)

    error = await rpc_error(state, "agent.delete", id="coder")

    assert error["code"] == code
    assert error["data"]["agent_id"] == "coder"
    assert named in error["message"]
    assert _agent_names(state) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("moved_review", [False, True])
@pytest.mark.parametrize("private_member", [False, True])
async def test_agent_delete_takes_the_agent_out_of_every_delegation_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moved_review: bool, private_member: bool
) -> None:
    state = make_state(tmp_path, StubAdapter())
    agents = AgentStore(tmp_path, sessions=state.runtime.chat_sessions)
    state.runtime.agents = agents
    monkeypatch.setattr(state.runtime.agent_resolver, "_agents", agents)
    archived_agent = agents.create("coder")
    state.runtime.chat_sessions.create("coder", session_id="work")
    if private_member:
        agents.create("worker", placement=AgentPlacement("private", "coder"))
        state.runtime.chat_sessions.create("worker", session_id="private-work")
    grant_holder = agents.create(
        "manager", "Manager", tools={"subagent": {"allowed_agents": ["coder", "coder@vbot"]}}
    )

    review = None
    if moved_review:
        sessions = state.runtime.chat_sessions
        sessions.create("manager", session_id="landing")
        source = sessions.create("manager", session_id="source")
        source.append(ChatMessage.user("reviewed history"))
        review = await sessions.fork(source.address, run_kind=RunKind.MEMORY_REFLECTION)
        await sessions.move(source.address, SessionAddress(None, "coder", source.id))
        settle_run(sessions, review.address, "manual", user_input="My follow-up")
        agents.update("manager", current_session_id=review.id)

    try:
        result = await rpc_result(state, "agent.delete", id="coder")
    finally:
        agents.close()

    # A delegation grant never blocks the delete, and the response shows it removed.
    [manager] = result["remaining_agents"]
    assert manager["tools"]["subagent"]["allowed_agents"] == ["coder@vbot"]
    # The delete created one archive entry that remembers the grant for a restore.
    entry = state.runtime.chat_sessions.archive_ledger.entry(result["archive_entry_id"])
    assert entry is not None and (entry.kind, entry.subject_id) == ("agent", "coder")
    assert (result["session_count"], result["purged"], result["purge_pending"]) == (
        (3 if moved_review else 1) + int(private_member),
        False,
        False,
    )
    assert entry.facts["grants"] == [
        {
            "agent_id": "manager",
            "agent_created_at": grant_holder.created_at,
            "target_created_at": archived_agent.created_at,
            "index": 0,
        }
    ]
    # The archived Sessions leave Recall.
    assert state.runtime.recall.removed_agents == (
        ["coder", "worker"] if private_member else ["coder"]
    )
    assert result["private_agent_ids"] == (["worker"] if private_member else [])

    if review is not None:
        assert manager["current_session_id"] == "landing"
        deletions = [
            event["payload"]["scope"]
            for event in state.event_bus.events
            if event["payload"].get("kind") == "sessions"
        ]
        assert deletions == [
            {
                "agent_id": "manager",
                "project_id": None,
                "deleted_session_id": review.id,
                "next_session_id": "landing",
            }
        ]


@pytest.mark.asyncio
async def test_agent_delete_refuses_the_last_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = make_state(tmp_path, StubAdapter())
    agents = AgentStore(tmp_path, sessions=state.runtime.chat_sessions)
    state.runtime.agents = agents
    monkeypatch.setattr(state.runtime.agent_resolver, "_agents", agents)
    agents.create("coder")
    agents.create("helper", placement=AgentPlacement("helper"))
    agents.create("leader", extension_owner="factory")
    try:
        error = await rpc_error(state, "agent.delete", id="coder")
        assert error["code"] == "last_agent"
        assert set(_agent_names(state)) == {"coder", "helper", "leader"}
        assert state.runtime.recall.removed_agents == []
        deleted = await rpc_result(state, "agent.delete", id="helper")
        assert [agent["id"] for agent in deleted["remaining_agents"]] == ["coder"]
        assert set(_agent_names(state)) == {"coder", "leader"}
    finally:
        agents.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arrange",
    [
        # A Project-qualified job targets that Project's Team Agent, not the
        # same-named identity Agent.
        pytest.param(_listed_job("cron_service", project_id="vbot"), id="project-qualified"),
        pytest.param(_listed_job("cron_service", status="completed"), id="terminal-history"),
    ],
)
async def test_agent_delete_ignores_automations_that_never_start_a_run_for_the_agent(
    tmp_path: Path, arrange: Callable[[Any], None]
) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.agents.create("writer", "Writer")
    arrange(state)

    result = await rpc_result(state, "agent.delete", id="coder")

    assert result["agent_id"] == "coder"
    assert list(_agent_names(state)) == ["writer"]


@pytest.mark.asyncio
async def test_agent_delete_serializes_minimum_one_check_and_delete(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.agents.create("writer", "Writer")
    agent_delete_lock = InstrumentedAgentDeleteLock()
    state.agent_delete_lock = agent_delete_lock

    responses = await asyncio.gather(
        call(state, "agent.delete", id="coder"),
        call(state, "agent.delete", id="writer"),
    )

    successes = [response for response in responses if response["ok"]]
    failures = [response for response in responses if not response["ok"]]
    assert len(successes) == 1
    assert len(failures) == 1
    assert failures[0]["error"]["code"] == "last_agent"
    assert len(state.runtime.agents.list()) == 1
    assert len(successes[0]["result"]["remaining_agents"]) == 1
    assert agent_delete_lock.max_active == 1


@pytest.mark.asyncio
async def test_agent_delete_permanent_leaves_no_agent_session_entry_or_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = make_state(tmp_path, StubAdapter())
    agents = AgentStore(tmp_path, sessions=state.runtime.chat_sessions)
    state.runtime.agents = agents
    monkeypatch.setattr(state.runtime.agent_resolver, "_agents", agents)
    agents.create("coder")
    agents.create("writer", "Writer")
    state.runtime.chat_sessions.create("coder", session_id="work")

    try:
        config = tmp_path / "agents" / "coder" / "agent.json"
        data = json.loads(config.read_text(encoding="utf-8"))
        del data["created_at"]
        config.write_text(json.dumps(data), encoding="utf-8")
        rows = (await rpc_result(state, "agent.list", compact=True))["agents"]
        stamp = next(row["created_at"] for row in rows if row["id"] == "coder")
        assert stamp == json.loads(config.read_text(encoding="utf-8"))["created_at"]
        result = await rpc_result(
            state, "agent.delete", id="coder", permanent=True, expected_incarnation=stamp
        )
        assert not agents.exists("coder")
    finally:
        agents.close()

    assert result["agent_id"] == "coder"
    assert result["archive_entry_id"].startswith("arc_")
    assert (result["purged"], result["purge_pending"], result["purge_reason"]) == (
        True,
        False,
        None,
    )
    assert result["session_count"] == 1
    assert not state.runtime.chat_sessions.archive_ledger.page(ArchiveEntryFilter()).entries
    with sqlite3.connect(tmp_path / "sessions.db") as connection:
        rows = connection.execute("SELECT 1 FROM sessions WHERE agent_id = 'coder'").fetchall()
    assert rows == []
    assert not any((tmp_path / "archive").rglob("*"))
