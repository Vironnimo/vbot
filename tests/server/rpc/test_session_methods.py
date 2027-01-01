"""Session RPCs: create, list, get, activity, read marks, rename, Policy, Agent overrides and
Channel links.

Fork and delete live in ``test_session_methods_fork.py`` and
``test_session_methods_delete.py``. Tests on ``stub_session_state`` check what the
RPC hands the Session store; tests on ``make_state`` run against a real store.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from core.activity import SessionActivityState, WaitingFor
from core.agents import AgentNotFoundError
from core.channels import ChannelConfig
from core.chat import ChatMessage
from core.database import write_bootstrap_marker
from core.sessions import FORK_SOURCE_META_KEY, ChatSessionManager, SessionAddress
from core.subagents.links import link_session
from core.utils.timestamps import canonical_timestamp
from server.events import ServerEventBus
from server.rpc.errors import RPC_ERROR_DOMAIN
from tests.core.sessions.history_fixtures import settle_run
from tests.server.rpc.project_methods_test_support import _make_state, _write_agent
from tests.server.rpc.session_methods_test_support import FakeSessions, stub_session_state
from tests.server.rpc_test_support import (
    JsonObject,
    StubAdapter,
    StubProject,
    StubSessionActivity,
    call,
    make_state,
    resource_changes,
    rpc_error,
    rpc_result,
)

_POLICY = {
    "enabled": True,
    "trigger": {"type": "input_tokens", "tokens": 100_000},
    "strategy": {"type": "continuation"},
}


def _assert_store_untouched(sessions: FakeSessions) -> None:
    assert sessions.created == []
    assert sessions.renamed == []
    assert sessions.forked == []
    assert sessions.archived == []
    assert sessions.list_page_calls == []
    assert sessions.activity_reads == []
    assert sessions.saved_metadata == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "named"),
    [
        ("session.create", {"agent_id": "builder@bad project"}, "bad project"),
        (
            "session.create",
            {"agent_id": "builder@vbot", "make_current": True},
            "make_current",
        ),
        ("session.get", {"agent_id": "builder", "session_id": "s1", "limit": 1}, "limit"),
        (
            "session.change_stats",
            {"agent_id": "builder", "session_id": "s1", "include_files": 1},
            "include_files",
        ),
        (
            "session.change_stats",
            {"agent_id": "builder", "session_id": "s1", "include_files": False, "cursor": "a"},
            "cursor",
        ),
        ("session.fork", {"agent_id": "builder", "session_id": "s1", "bogus": 1}, "bogus"),
        (
            "session.create_side_chat",
            {"agent_id": "builder", "session_id": "s1", "launch_id": "?"},
            "launch_id",
        ),
        (
            "session.create_side_chat",
            {"agent_id": "builder", "session_id": "s1", "launch_id": "first"},
            "source_generation_id",
        ),
        ("session.delete", {"agent_id": "builder", "session_id": "s1", "bogus": 1}, "bogus"),
        # An invalid permanent flag archives nothing either.
        (
            "session.delete",
            {"agent_id": "builder", "session_id": "s1", "permanent": "yes"},
            "permanent",
        ),
        (
            "session.rename",
            {"agent_id": "builder", "session_id": "s1", "title": "Hi", "bogus": 1},
            "bogus",
        ),
        ("session.rename", {"agent_id": "builder", "session_id": "s1", "title": 42}, "title"),
        (
            "session.set_pinned",
            {"agent_id": "builder", "session_id": "s1", "pinned": "yes"},
            "pinned",
        ),
        (
            "session.list",
            {
                "agent_id": "builder",
                "required_session": {"agent_id": "reviewer@vbot", "session_id": "s1"},
            },
            "required_session",
        ),
        # The retired ``active_sort`` cursor shape.
        (
            "session.list",
            {
                "agent_id": "builder",
                "cursor": {"active_sort": 2460000.5, "agent_id": "builder", "session_id": "one"},
            },
            "cursor",
        ),
        # Cursor timestamps must be canonical strings: a parseable variant, an
        # unparseable string and a number are all refused.
        *(
            (
                "session.list",
                {
                    "agent_id": "builder",
                    "cursor": {
                        "last_activity_at": timestamp,
                        "agent_id": "builder",
                        "session_id": "one",
                    },
                },
                "last_activity_at",
            )
            for timestamp in ("2026-09-20T10:00:00Z", "yesterday", 2460000.5)
        ),
        (
            "session.activity_list",
            {"agent_ids": ["builder", "reviewer@bad project"]},
            "bad project",
        ),
        (
            "session.set_compaction_policy",
            {
                "agent_id": "builder",
                "session_id": "s1",
                "policy": {"enabled": True, "trigger": {"type": "unknown"}},
            },
            "",
        ),
        ("session.create", {"agent_id": "builder", "agent_overrides": {"speed": 1}}, "speed"),
        # A new Session has nothing to clear.
        ("session.create", {"agent_id": "builder", "agent_overrides": {"model": None}}, "null"),
        (
            "session.set_agent_overrides",
            {
                "agent_id": "builder",
                "session_id": "s1",
                "agent_overrides": {"thinking_effort": "low"},
                "expected_generation_id": "",
            },
            "expected_generation_id",
        ),
        (
            "session.set_agent_overrides",
            {
                "agent_id": "builder",
                "session_id": "s1",
                "agent_overrides": {"thinking_effort": "low"},
                "expected_thinking_effort": "extreme",
            },
            "expected_thinking_effort",
        ),
        (
            "session.set_agent_overrides",
            {
                "agent_id": "builder",
                "session_id": "s1",
                "agent_overrides": {"thinking_effort": "low"},
                "expected_model": "openai/gpt-mini",
                "remember": True,
            },
            "expected_model",
        ),
        (
            "session.create",
            {"agent_id": "builder", "agent_overrides": {"thinking_effort": "extreme"}},
            "thinking_effort",
        ),
        (
            "session.set_agent_overrides",
            {"agent_id": "builder", "session_id": "s1", "agent_overrides": {}},
            "at least one",
        ),
        (
            "session.set_agent_overrides",
            {"agent_id": "builder", "session_id": "s1", "agent_overrides": {"speed": 1}},
            "speed",
        ),
        (
            "session.set_agent_overrides",
            {"agent_id": "builder", "session_id": "s1", "agent_overrides": {"temperature": "hot"}},
            "temperature",
        ),
        (
            "session.set_agent_overrides",
            {
                "agent_id": "builder",
                "session_id": "s1",
                "agent_overrides": {"model": "openai/gpt-mini"},
                "bogus": 1,
            },
            "bogus",
        ),
    ],
)
async def test_malformed_session_requests_are_rejected_before_the_store(
    method: str, params: JsonObject, named: str
) -> None:
    state, resolver, sessions = stub_session_state()

    error = await rpc_error(state, method, **params)

    assert error["code"] == "invalid_request"
    assert named in error["message"]
    assert resolver.resolved == []
    _assert_store_untouched(sessions)
    assert resource_changes(state) == []


# ---------------------------------------------------------------------------
# session.create
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent_id", "project_id", "current_updates"),
    [
        pytest.param(
            "builder", None, [{"builder": {"current_session_id": "new-session"}}], id="identity"
        ),
        # A Project Agent has no identity current-Session pointer to write.
        pytest.param("builder@vbot", "vbot", [], id="project"),
    ],
)
async def test_session_create_resolves_the_address_and_publishes_a_scoped_change(
    agent_id: str, project_id: str | None, current_updates: list[JsonObject]
) -> None:
    state, resolver, sessions = stub_session_state()

    result = await rpc_result(
        state, "session.create", agent_id=agent_id, make_current=project_id is None
    )

    assert result == {
        "agent_id": "builder",
        "session_id": "new-session",
        "working_project_id": project_id,
        "agent_overrides": {"model": "stub/model"},
    }
    assert resolver.resolved == [(project_id, "builder")]
    # A Team Agent's Session works in its Team's Project and stores no other.
    assert sessions.created == [
        {
            "agent_id": "builder",
            "session_id": None,
            "project_id": project_id,
            "working_project_id": None,
        }
    ]
    assert state._updates == current_updates
    # Scoped to the new Session with the bare Agent id (the Project rides
    # separately), so windows not listing this Agent ignore it.
    assert resource_changes(state) == [
        {
            "kind": "sessions",
            "scope": {"project_id": project_id, "agent_id": "builder", "session_id": "new-session"},
        }
    ]


@pytest.mark.asyncio
async def test_app_chat_launch_requires_its_builtin_and_retries_its_own_session(
    tmp_path: Path,
) -> None:
    state = _make_state(tmp_path)
    runtime = state.runtime
    params = {"profile": "app", "session_id": "popup-one"}
    try:
        assert (await rpc_error(state, "session.create_app_chat", **params))[
            "code"
        ] == "agent_not_found"
        runtime.agents.ensure_builtin_agents()
        runtime.agents.create("first", model="openai/gpt-5.2", thinking_effort="high")
        runtime.storage = SimpleNamespace(
            setup=SimpleNamespace(read=lambda: SimpleNamespace(agent_id="first"))
        )
        first, second = await asyncio.gather(
            rpc_result(state, "session.create_app_chat", **params),
            rpc_result(state, "session.create_app_chat", **params),
        )
        address = SessionAddress(None, "app-assistant", "popup-one")
        assert (
            first
            == second
            == {
                "agent_id": "app-assistant",
                "session_id": "popup-one",
                "generation_id": runtime.sessions.get(address).generation_id,
            }
        )
        assert len(resource_changes(state)) == 1
        assert runtime.agents.get("app-assistant").current_session_id == ""
        assert runtime.sessions.metadata_value(address, "agent_overrides") == {
            "model": "openai/gpt-5.2",
            "thinking_effort": "medium",
        }
        runtime.sessions.create("app-assistant", session_id="other-session")
        refused = await rpc_error(
            state, "session.create_app_chat", profile="app", session_id="other-session"
        )
        assert refused["code"] == "input_conflict"
        assert (await rpc_error(state, "session.create_app_chat", profile="unknown"))[
            "code"
        ] == "invalid_request"
    finally:
        runtime.sessions.close()


@pytest.mark.asyncio
async def test_session_create_stores_an_explicit_id_and_makes_it_current(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())

    result = await rpc_result(
        state, "session.create", agent_id="coder", session_id="session-one", make_current=True
    )

    assert result == {
        "agent_id": "coder",
        "session_id": "session-one",
        "working_project_id": None,
        "agent_overrides": {"model": "openai/gpt-5.2", "thinking_effort": "medium"},
    }
    address = SessionAddress(project_id=None, agent_id="coder", session_id="session-one")
    assert state.runtime.chat_sessions.get(address).id == "session-one"
    assert state.runtime.agents.get("coder").current_session_id == "session-one"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("default_project", "params", "working_project_id"),
    [
        pytest.param("vbot", {}, "vbot", id="the-agents-default-project"),
        pytest.param(None, {}, None, id="the-workspace-without-a-default"),
        pytest.param("vbot", {"working_project_id": None}, None, id="explicitly-the-workspace"),
        pytest.param(None, {"working_project_id": "vbot"}, "vbot", id="an-explicit-project"),
    ],
)
async def test_session_create_pins_the_working_project_of_the_new_session(
    tmp_path: Path, default_project: str | None, params: JsonObject, working_project_id: str | None
) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.projects.add(StubProject("vbot", "vBot", str(tmp_path)))
    state.runtime.agents.update("coder", root_project_id=default_project)
    sessions = state.runtime.chat_sessions

    result = await rpc_result(
        state, "session.create", agent_id="coder", session_id="session-one", **params
    )
    # A later change of the Agent's default Project leaves the Session where it works.
    state.runtime.agents.update("coder", root_project_id=None if default_project else "vbot")

    assert result["working_project_id"] == working_project_id
    address = SessionAddress(None, "coder", "session-one")
    assert sessions.metadata_value(address, "working_project_id") == working_project_id
    [summary] = (await rpc_result(state, "session.list", agent_id="coder"))["sessions"]
    assert summary["working_project_id"] == working_project_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent_id", "working_project_id", "code"),
    [
        pytest.param("coder", "ghost", "project_not_found", id="unknown-project"),
        pytest.param("coder", "Not A Project!", "invalid_request", id="invalid-project-id"),
        pytest.param("builder@vbot", "other", "invalid_request", id="team-agent"),
    ],
)
async def test_session_create_refuses_a_working_project_it_cannot_use(
    tmp_path: Path, agent_id: str, working_project_id: str, code: str
) -> None:
    state = make_state(tmp_path, StubAdapter())

    error = await rpc_error(
        state,
        "session.create",
        agent_id=agent_id,
        session_id="session-one",
        working_project_id=working_project_id,
    )

    assert error["code"] == code
    assert not state.runtime.chat_sessions.exists(SessionAddress(None, "coder", "session-one"))


@pytest.mark.asyncio
async def test_session_create_stores_its_agent_overrides(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.agent_resolver.models.unusable.add("openai/ghost")
    sessions = state.runtime.chat_sessions
    state.runtime.agents.update("coder", thinking_effort="low")
    overrides = {"model": "openai/gpt-mini", "thinking_effort": "high", "temperature": 0.4}

    refused = await rpc_error(
        state,
        "session.create",
        agent_id="coder",
        session_id="ghost",
        agent_overrides={"model": "openai/ghost"},
    )
    result = await rpc_result(
        state,
        "session.create",
        agent_id="coder",
        session_id="session-one",
        agent_overrides=overrides,
    )

    # A Model that cannot run fails before the Session exists.
    assert refused["code"] == "invalid_request"
    assert "openai/ghost" in refused["message"]
    assert not sessions.exists(SessionAddress(None, "coder", "ghost"))
    assert result == {
        "agent_id": "coder",
        "session_id": "session-one",
        "working_project_id": None,
        "agent_overrides": overrides,
    }
    address = SessionAddress(None, "coder", "session-one")
    stored = {**overrides, "permission_profile": "full_access"}
    assert sessions.metadata_value(address, "agent_overrides") == stored
    # The Session's row reports its overrides, so accessors can show them.
    row = await rpc_result(state, "session.get", agent_id="coder", session_id="session-one")
    assert row["session"]["agent_overrides"] == stored


@pytest.mark.asyncio
async def test_project_session_creation_accepts_a_usable_session_model(tmp_path: Path) -> None:
    state = _make_state(tmp_path)
    runtime = state.runtime
    repo = tmp_path / "repo"
    _write_agent(repo, "builder.md", model="openai/unavailable")
    runtime.projects.create("vbot", "vBot", repo)
    try:
        result = await rpc_result(
            state,
            "session.create",
            agent_id="builder@vbot",
            session_id="s1",
            agent_overrides={"model": "openai/gpt-mini"},
        )
        address = SessionAddress("vbot", "builder", "s1")
        assert result["agent_overrides"] == {
            "model": "openai/gpt-mini",
            "thinking_effort": "medium",
        }
        assert runtime.sessions.metadata_value(address, "agent_overrides") == {
            **result["agent_overrides"],
            "permission_profile": "restricted",
        }
    finally:
        runtime.sessions.close()


# ---------------------------------------------------------------------------
# session.list / session.get / session.activity_list
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent_id", "scope"),
    [("builder", ("builder", None)), ("builder@vbot", ("builder", "vbot"))],
    ids=["identity", "project"],
)
async def test_session_list_scopes_one_agent_and_resolves_the_effective_policy(
    agent_id: str, scope: tuple[str, str | None]
) -> None:
    state, _resolver, sessions = stub_session_state()
    activity = StubSessionActivity()
    activity.states[SessionAddress(scope[1], scope[0], "s1")] = SessionActivityState(
        "waiting", datetime(2026, 10, 21, 9, 0, tzinfo=UTC), WaitingFor(commands=2)
    )
    state.runtime.session_activity = activity

    result = await rpc_result(state, "session.list", agent_id=agent_id)

    [session] = result["sessions"]
    assert session["id"] == "s1"
    assert session["agent_address"] == agent_id
    # The row carries the Session's activity, as ``session_activity_changed`` reports it.
    assert (
        session["has_active_run"],
        session["activity_state"],
        session["work_started_at"],
        session["waiting_for"],
    ) == (
        False,
        "waiting",
        "2026-10-21T09:00:00.000000Z",
        {"subagents": 0, "commands": 2, "results": 0},
    )
    assert session["compaction_policy_override"] is None
    assert session["compaction_policy_effective"]["enabled"] is True
    assert sessions.listed == [scope]
    # Without a limit the page is bounded to the default size.
    [page_call] = sessions.list_page_calls
    assert page_call["limit"] == 100


@pytest.mark.asyncio
async def test_session_list_passes_the_bounded_filter_contract_for_an_agent_batch() -> None:
    state, resolver, sessions = stub_session_state()
    sessions.metadata_rows = [
        {
            "id": "s1",
            "created_at": "2026-09-01T10:00:00+00:00",
            "last_active_at": "2026-09-01T10:00:00+00:00",
        }
    ]

    result = await rpc_result(
        state,
        "session.list",
        agent_ids=["builder", "reviewer@vbot"],
        limit=35,
        include_subagents=False,
        include_memory_reflections=False,
        include_skill_reflections=False,
        include_cron=False,
        include_channels=False,
        required_session={"agent_id": "builder", "session_id": "s1"},
    )

    assert [session["agent_address"] for session in result["sessions"]] == [
        "builder",
        "reviewer@vbot",
    ]
    assert all("agent_id" not in session for session in result["sessions"])
    assert all("project_id" not in session for session in result["sessions"])
    assert result["next_cursor"] is None
    assert result["total_count"] == 2
    assert resolver.resolved == [(None, "builder"), ("vbot", "reviewer")]
    [page_call] = sessions.list_page_calls
    assert page_call["scopes"] == [(None, "builder"), ("vbot", "reviewer")]
    assert page_call["limit"] == 35
    assert page_call["filters"].include_subagents is False
    assert page_call["filters"].include_channels is False
    assert page_call["required_address"] == SessionAddress(None, "builder", "s1")


@pytest.mark.asyncio
async def test_session_list_pages_with_a_last_activity_cursor(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    sessions = state.runtime.chat_sessions
    for session_id in ("first", "second", "third"):
        sessions.create("coder", session_id=session_id).append(ChatMessage.user(session_id))

    first_page = await rpc_result(state, "session.list", agent_id="coder", limit=2)
    cursor = first_page["next_cursor"]
    second_page = await rpc_result(state, "session.list", agent_id="coder", limit=2, cursor=cursor)

    assert set(cursor) == {"last_activity_at", "agent_id", "session_id"}
    assert canonical_timestamp(cursor["last_activity_at"]) == cursor["last_activity_at"]
    assert cursor["agent_id"] == "coder"
    assert cursor["session_id"] == first_page["sessions"][-1]["id"]
    listed = [row["id"] for row in (*first_page["sessions"], *second_page["sessions"])]
    # The cursor resumes after the first page: every Session is listed exactly once.
    assert len(listed) == len(set(listed)) == first_page["total_count"]
    assert {"first", "second", "third"} <= set(listed)
    assert second_page["next_cursor"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "defined", [True, False], ids=["defined-team-member", "removed-team-member"]
)
async def test_session_project_groups_list_every_agent_by_working_project(
    tmp_path: Path, defined: bool
) -> None:
    state = _make_state(tmp_path)
    runtime = state.runtime
    runtime.chat_run_manager = state.chat_runs
    runtime.storage = SimpleNamespace(load_compaction_settings=lambda: {})
    repo = tmp_path / "repo"
    if defined:
        _write_agent(repo, "builder.md", model="openai/unavailable")
    else:
        repo.mkdir()
    runtime.projects.create("vbot", "vBot", repo)
    runtime.projects.create("idle", "Idle", tmp_path / "idle")
    runtime.agents.create("coder")
    # An Agent created before vBot reserved this id remains an ordinary Session owner.
    existing_dir = runtime.agents.data_dir / "agents" / "app-assistant"
    existing_dir.mkdir()
    (existing_dir / "agent.json").write_text(
        '{"format_version":1,"id":"app-assistant","name":"Existing Agent"}', encoding="utf-8"
    )
    runtime.agents.ensure_builtin_agents()
    sessions = runtime.sessions
    try:
        sessions.create("coder", session_id="workspace", working_project_id=None)
        sessions.create("coder", session_id="in-vbot", working_project_id="vbot")
        sessions.create("builder", session_id="team", project_id="vbot")
        # A built-in Agent's Session belongs to no group.
        sessions.create("librarian", session_id="pass", working_project_id="vbot")

        runtime.projects.reorder(["vbot", "idle"], expected_revision=0)

        result = await rpc_result(state, "session.project_groups", limit=1)

        # The groups follow the user's Project order; the Sessions in no Project come last.
        assert [group["project_id"] for group in result["groups"]] == ["vbot", "idle", None]
        vbot, idle, other = result["groups"]
        [row] = vbot["sessions"]
        assert (row["id"], row["agent_address"], vbot["total_count"]) == ("team", "builder@vbot", 2)
        assert row["compaction_policy_effective"]["enabled"] is True
        assert (idle["sessions"], idle["total_count"], idle["next_cursor"]) == ([], 0, None)
        assert [row["id"] for row in other["sessions"]] == ["workspace"]
        rest = await rpc_result(
            state, "session.list", working_project_id="vbot", cursor=vbot["next_cursor"]
        )
        assert [(row["id"], row["agent_address"]) for row in rest["sessions"]] == [
            ("in-vbot", "coder")
        ]
        sessions.set_pinned(SessionAddress("vbot", "builder", "team"), True)
        split = await rpc_result(state, "session.project_groups", limit=1, split_pinned=True)
        assert [row["agent_address"] for row in split["groups"][0]["pinned"]] == ["builder@vbot"]
        assert [row["id"] for row in split["groups"][0]["sessions"]] == ["in-vbot"]
        runtime.agents.update("coder", compaction_policy=_POLICY)
        compact = await rpc_result(
            state, "session.project_groups", limit=1, split_pinned=True, compact=True
        )
        defaults = compact["compaction_policy_defaults"]
        assert defaults["global"] == row["compaction_policy_effective"]
        assert set(defaults["agents"]) == {"coder"}
        [pinned] = compact["groups"][0]["pinned"]
        [recent] = compact["groups"][0]["sessions"]
        for item in (pinned, recent):
            assert "compaction_policy_effective" not in item
            assert "compaction_policy_override" not in item
            assert "has_active_run" not in item
            assert "waiting_for" not in item
            assert "activity_state" not in item
        assert pinned["agent_address"] == "builder@vbot"
        assert recent["agent_address"] == "coder"
        sessions.set_pinned(SessionAddress("vbot", "builder", "team"), False)
        single = await rpc_result(state, "session.list", agent_id="builder@vbot")
        assert [row["id"] for row in single["sessions"]] == ["team"]
        assert (
            single["sessions"][0]["compaction_policy_effective"]
            == row["compaction_policy_effective"]
        )
        batch = await rpc_result(state, "session.list", agent_ids=["coder", "builder@vbot"])
        assert {item["id"] for item in batch["sessions"]} == {"workspace", "in-vbot", "team"}
        assert batch["total_count"] == 3
        sessions.create("app-assistant", session_id="prior-chat", working_project_id="idle")
        old = await rpc_result(state, "session.list", working_project_id="idle")
        assert [(row["id"], row["agent_address"]) for row in old["sessions"]] == [
            ("prior-chat", "app-assistant")
        ]
        unknown = await rpc_error(state, "session.list", working_project_id="gone")
        assert "gone" in unknown["message"]
    finally:
        sessions.close()


@pytest.mark.asyncio
async def test_session_get_reads_one_summary_by_exact_address(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    sessions = state.runtime.chat_sessions
    source = sessions.create("coder", session_id="source")
    source.append(ChatMessage.user("hello"))
    sessions.set_title(source.address, "Release planning")
    goal = {"objective": "Ship", "status": "active", "turns": 2, "max_turns": 30}
    sessions.mutate_metadata(
        source.address,
        lambda metadata: metadata.update(goal={**goal, "status_run_id": "run-zero"}),
    )
    fork = await sessions.fork(source.address)
    settle_run(sessions, fork.address, "run-one", completed_at="2026-09-20T10:00:00Z")

    parent = await rpc_result(state, "session.get", agent_id="coder", session_id="source")
    child = await rpc_result(state, "session.get", agent_id="coder", session_id=fork.id)

    assert parent["session"]["id"] == "source"
    assert parent["session"]["agent_address"] == "coder"
    assert parent["session"]["title"] == "Release planning"
    assert "agent_id" not in parent["session"]
    assert "compaction_policy_effective" not in parent["session"]
    # The goal shows without its bookkeeping; a fork does not inherit it.
    assert parent["session"]["goal"] == goal
    assert "goal" not in child["session"]
    assert child["session"][FORK_SOURCE_META_KEY]["session_id"] == "source"
    assert child["session"]["unread_run_id"] == "run-one"


@pytest.mark.asyncio
async def test_session_get_reports_an_absent_session_as_none(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    sessions = state.runtime.chat_sessions
    archived = sessions.create("coder", session_id="archived")
    await sessions.archive(archived.address)
    sessions.create("builder", session_id="team", project_id="vbot")

    archived_result = await rpc_result(
        state, "session.get", agent_id="coder", session_id="archived"
    )
    # The Project rides in the address: the same Session id under the identity
    # Agent is a different Session.
    identity_result = await rpc_result(state, "session.get", agent_id="builder", session_id="team")
    team = await rpc_result(state, "session.get", agent_id="builder@vbot", session_id="team")

    assert archived_result == {"session": None}
    assert identity_result == {"session": None}
    assert team["session"]["agent_address"] == "builder@vbot"


@pytest.mark.asyncio
async def test_session_change_stats_and_rows_report_the_sessions_changed_lines(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    sessions = state.runtime.chat_sessions
    session = sessions.create("coder", session_id="work")
    await session.start_run("run-one").record_change_stats_async(
        {
            "files": 1,
            "added": 3,
            "removed": 1,
            "paths": ["/repo/a.py"],
            "file_stats": [{"path": "/repo/a.py", "added": 3, "removed": 1}],
        }
    )
    sessions.create("coder", session_id="idle")

    stats = await rpc_result(state, "session.change_stats", agent_id="coder", session_id="work")
    idle = await rpc_result(state, "session.change_stats", agent_id="coder", session_id="idle")
    row = await rpc_result(state, "session.get", agent_id="coder", session_id="work")
    listed = await rpc_result(state, "session.list", agent_id="coder")

    totals = {"files": 1, "added": 3, "removed": 1}
    assert stats == {
        "change_stats": {**totals, "file_stats": [{"path": "/repo/a.py", "added": 3, "removed": 1}]}
    }
    assert idle == {"change_stats": None}
    assert row["session"]["change_stats"] == totals
    assert {item["id"]: item.get("change_stats") for item in listed["sessions"]} == {
        "work": totals,
        "idle": None,
    }
    missing = await rpc_error(state, "session.change_stats", agent_id="coder", session_id="gone")
    assert missing["code"] == RPC_ERROR_DOMAIN

    # Asked to, the Session's Sub-Agents at every depth count as its own.
    parent = session.address
    for child_id, child_file in (("child", "/repo/b.py"), ("grandchild", "/repo/a.py")):
        child = sessions.create("helper", session_id=child_id)
        link_session(
            sessions,
            child.address,
            subagent_id=f"sub-{child_id}",
            parent=parent,
            run_id="run-one",
            tool_call_id=None,
            tool_call_index=None,
        )
        await child.start_run(f"run-{child_id}").record_change_stats_async(
            {
                "files": 1,
                "added": 2,
                "removed": 0,
                "paths": [child_file],
                "file_stats": [{"path": child_file, "added": 2, "removed": 0}],
            }
        )
        parent = child.address
    tree = await rpc_result(
        state, "session.change_stats", agent_id="coder", session_id="work", include_subagents=True
    )
    assert tree == {
        "change_stats": {
            "files": 2,
            "added": 7,
            "removed": 1,
            "file_stats": [
                {"path": "/repo/a.py", "added": 5, "removed": 1},
                {"path": "/repo/b.py", "added": 2, "removed": 0},
            ],
        },
        "subagents": 2,
    }
    folded = await rpc_result(
        state,
        "session.change_stats",
        agent_id="coder",
        session_id="work",
        include_subagents=True,
        include_files=False,
    )
    assert folded == {
        "change_stats": {"files": 2, "added": 7, "removed": 1, "listed_files": 2},
        "subagents": 2,
    }


@pytest.mark.asyncio
async def test_session_change_stats_pages_by_exact_path_with_whole_session_totals(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    session = state.runtime.chat_sessions.create("coder", session_id="work")
    paths = [f"/repo/{i:03d}.py" for i in range(499)] + ["/repo/x ", "/repo/y.py"]
    for start in range(0, len(paths), 200):
        batch = paths[start : start + 200]
        run = session.start_run(f"run-{start}")
        await run.record_change_stats_async(
            {"files": len(batch), "added": 1, "removed": 0, "paths": batch}
        )
    params = {"agent_id": "coder", "session_id": "work"}
    first = await rpc_result(state, "session.change_stats", **params)
    assert first["next_cursor"] == "/repo/x "
    second = await rpc_result(state, "session.change_stats", **params, cursor=first["next_cursor"])
    assert "next_cursor" not in second
    for page, expected in ((first, paths[:500]), (second, paths[500:])):
        stats = page["change_stats"]
        assert (stats["files"], stats["added"], stats["removed"]) == (501, 3, 0)
        assert [row["path"] for row in stats["file_stats"]] == expected
    revision = first["change_stats"]["files_revision"]
    assert second["change_stats"]["files_revision"] == revision

    # The last Run straddles the boundary. Neither a rename on the earlier
    # page nor a redistribution of lines changes the three totals.
    original = paths[400:]
    renamed = ["/repo/400.md", *original[1:]]
    for current, added_at in ((original, 0), (renamed, 0), (renamed, 1)):
        await run.record_change_stats_async(
            {
                "files": len(current),
                "added": 1,
                "removed": 0,
                "paths": current,
                "file_stats": [
                    {"path": path, "added": int(i == added_at), "removed": 0}
                    for i, path in enumerate(current)
                ],
            }
        )
        page = await rpc_result(
            state, "session.change_stats", **params, cursor=first["next_cursor"]
        )
        assert page["change_stats"]["files_revision"] != revision
        revision = page["change_stats"]["files_revision"]


@pytest.mark.asyncio
async def test_activity_list_returns_only_completed_sessions_per_address(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    sessions = state.runtime.chat_sessions
    for session_id in ("idle", "unread", "read"):
        sessions.create("coder", session_id=session_id)
    sessions.create("builder", session_id="team", project_id="vbot")
    unread = SessionAddress(project_id=None, agent_id="coder", session_id="unread")
    read = SessionAddress(project_id=None, agent_id="coder", session_id="read")
    team = SessionAddress(project_id="vbot", agent_id="builder", session_id="team")
    settle_run(sessions, unread, "run-unread", "failed", "2026-09-20T10:00:00Z")
    settle_run(sessions, read, "run-read", "completed", "2026-09-20T10:01:00Z")
    sessions.mark_terminal_run_read(read, "run-read")
    settle_run(sessions, team, "run-team", "completed", "2026-09-20T10:02:00Z")

    result = await rpc_result(
        state,
        "session.activity_list",
        agent_ids=["coder", "builder@vbot", "deleted-agent", "coder"],
    )

    assert [
        (agent["agent_id"], agent["project_id"], [row["id"] for row in agent["sessions"]])
        for agent in result["agents"]
    ] == [
        ("coder", None, ["read", "unread"]),
        ("builder", "vbot", ["team"]),
        ("deleted-agent", None, []),
    ]
    rows = {row["id"]: row for row in result["agents"][0]["sessions"]}
    assert rows["read"]["has_unread_completion"] is False
    assert rows["read"]["latest_completion_run_id"] == "run-read"
    assert rows["unread"]["unread_run_status"] == "failed"


@pytest.mark.asyncio
async def test_activity_list_reads_every_address_in_one_store_call_without_resolving() -> None:
    state, resolver, sessions = stub_session_state()

    result = await rpc_result(
        state, "session.activity_list", agent_ids=["builder", "reviewer@vbot", "builder"]
    )
    empty = await rpc_result(state, "session.activity_list", agent_ids=[])

    assert result == {
        "agents": [
            {"agent_id": "builder", "project_id": None, "sessions": sessions.activity_rows},
            {"agent_id": "reviewer", "project_id": "vbot", "sessions": sessions.activity_rows},
        ]
    }
    assert empty == {"agents": []}
    # Activity is a Session-store projection: no per-Agent resolution, one read,
    # and none at all for an empty batch.
    assert resolver.resolved == []
    assert sessions.activity_reads == [[(None, "builder"), ("vbot", "reviewer")]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("agent.list", {}),
        ("agent.get", {"id": "coder"}),
        ("agent.reorder", {"agent_ids": ["coder"], "expected_revision": 0}),
        ("session.list", {"agent_id": "coder"}),
        ("session.get", {"agent_id": "coder", "session_id": "s1"}),
        ("session.activity_list", {"agent_ids": ["coder"]}),
        ("session.rename", {"agent_id": "coder", "session_id": "s1", "title": "Renamed"}),
        ("chat.history", {"agent_id": "coder", "session_id": "s1"}),
        ("chat.run_result", {"agent_id": "coder", "session_id": "s1", "run_id": "run-one"}),
    ],
)
async def test_session_work_on_a_closed_session_database_is_a_domain_error(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    method: str,
    params: JsonObject,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.chat_sessions.create("coder", session_id="s1")
    state.runtime.chat_sessions.close()

    with caplog.at_level(logging.ERROR):
        error = await rpc_error(state, method, **params)

    assert error["code"] == RPC_ERROR_DOMAIN
    assert "Unexpected RPC request failure" not in caplog.text


# ---------------------------------------------------------------------------
# session.mark_read / session.rename
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_mark_read_through_leaves_later_and_other_results_unread(tmp_path: Path):
    state = make_state(tmp_path, StubAdapter())
    sessions = state.runtime.chat_sessions
    address = sessions.create("coder", session_id="s1").address
    other = sessions.create("coder", session_id="s2").address
    for run_id in ("older", "displayed", "later"):
        settle_run(sessions, address, run_id, run_kind="system")
    settle_run(sessions, other, "elsewhere", run_kind="system")
    target = {"agent_id": "coder", "session_id": "s1"}

    foreign = await rpc_result(state, "session.mark_read", **target, through="elsewhere")
    assert foreign["marked_read"] is False
    assert foreign["local_unread_count"] == 3
    result = await rpc_result(state, "session.mark_read", **target, through="displayed")
    assert result["marked_read"] is True
    assert result["notification_generation_id"] == sessions.get(address).generation_id
    assert result["notification_revision"] > foreign["notification_revision"]
    assert result["local_unread_count"] == 1
    assert result["unread_run_id"] == "later"
    assert sessions.summary(other)["local_unread_count"] == 1
    retry = await rpc_result(state, "session.mark_read", **target, through="displayed")
    assert retry["marked_read"] is False
    assert retry["notification_revision"] == result["notification_revision"]
    for run_id, allowed in (("older", False), ("displayed", False), ("later", True)):
        assert await rpc_result(state, "session.notification_status", **target, run_id=run_id) == {
            "allowed": allowed
        }
    selection = ["missing", "elsewhere", "later", "older"]
    for expected in (True, False):
        receipt = await rpc_result(state, "session.mark_read", **target, run_ids=selection)
        assert receipt["read_run_ids"] == ["later", "older"]
        assert receipt["marked_read"] is expected
        assert sessions.summary(other)["local_unread_count"] == 1
    missing = await rpc_result(state, "session.mark_read", **target, run_ids=selection[:2])
    assert missing["read_run_ids"] == [] and missing["marked_read"] is False


@pytest.mark.asyncio
async def test_session_mark_read_acknowledges_the_exact_run_without_a_list_refresh() -> None:
    state, resolver, sessions = stub_session_state()

    acknowledged = await rpc_result(
        state, "session.mark_read", agent_id="builder@vbot", session_id="s1", run_id="run-one"
    )
    sessions.mark_read_result.update(
        marked_read=False,
        has_unread_completion=True,
        latest_completion_run_id="run-newer",
        unread_run_id="run-newer",
    )
    stale = await rpc_result(
        state, "session.mark_read", agent_id="tmp_participant", session_id="s1", run_id="run-old"
    )

    assert resolver.resolved == []
    assert sessions.marked_read == [
        ("builder", "s1", "run-one", "vbot"),
        ("tmp_participant", "s1", "run-old", None),
    ]
    assert acknowledged["agent_id"] == "builder@vbot"
    assert acknowledged["marked_read"] is True
    # A stale acknowledgement reports the newer unread Run instead.
    assert stale["marked_read"] is False
    assert stale["unread_run_id"] == "run-newer"
    assert resource_changes(state) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "project_id", "passed_title", "title"),
    [
        pytest.param(
            {"agent_id": "builder", "title": "Release planning"},
            None,
            "Release planning",
            "Release planning",
            id="identity",
        ),
        pytest.param(
            {"agent_id": "builder@vbot", "title": "Release planning"},
            "vbot",
            "Release planning",
            "Release planning",
            id="project",
        ),
        # An absent title is the clear signal: the store receives "".
        pytest.param({"agent_id": "builder"}, None, "", None, id="clear"),
    ],
)
async def test_session_rename_sets_or_clears_the_title(
    params: JsonObject, project_id: str | None, passed_title: str, title: str | None
) -> None:
    state, _resolver, sessions = stub_session_state()

    result = await rpc_result(state, "session.rename", session_id="s1", **params)

    assert result == {"agent_id": "builder", "session_id": "s1", "title": title}
    assert sessions.renamed == [("builder", "s1", passed_title, project_id)]
    assert resource_changes(state) == [
        {
            "kind": "sessions",
            "scope": {"project_id": project_id, "agent_id": "builder", "session_id": "s1"},
        }
    ]


@pytest.mark.asyncio
async def test_session_pins_reach_split_lists_and_refresh_other_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.sessions import _store_queries

    monkeypatch.setattr(_store_queries, "_PINNED_READ_LIMIT", 1)
    state = make_state(tmp_path, StubAdapter())
    state.runtime.chat_sessions.create("coder", session_id="s1")
    state.runtime.chat_sessions.create("coder", session_id="s2")

    pinned = await rpc_result(
        state, "session.set_pinned", agent_id="coder", session_id="s1", pinned=True
    )

    assert pinned["pinned_at"] is not None
    assert resource_changes(state, "sessions")[-1]["scope"] == {
        "project_id": None,
        "agent_id": "coder",
        "session_id": "s1",
    }
    listed = await rpc_result(state, "session.list", agent_id="coder", split_pinned=True)
    assert [row["id"] for row in listed["pinned"]] == ["s1"]
    assert listed["pinned"][0]["agent_address"] == "coder"
    assert [row["id"] for row in listed["sessions"]] == ["s2"]
    assert listed["total_count"] == 2

    await rpc_result(state, "session.set_pinned", agent_id="coder", session_id="s2", pinned=True)
    for scope in ({"agent_id": "coder"}, {"agent_ids": ["coder", "builder"]}):
        first = await rpc_result(state, "session.list", split_pinned=True, **scope)
        assert first["next_cursor"]
        rest = await rpc_result(
            state, "session.list", split_pinned=True, cursor=first["next_cursor"], **scope
        )
        assert first["sessions"] == rest["sessions"] == []
        assert first["total_count"] == rest["total_count"] == 2
        assert {row["id"] for row in first["pinned"] + rest["pinned"]} == {"s1", "s2"}
        assert rest["next_cursor"] is None

    unpinned = await rpc_result(
        state, "session.set_pinned", agent_id="coder", session_id="s1", pinned=False
    )
    assert unpinned["pinned_at"] is None


# ---------------------------------------------------------------------------
# session.set_compaction_policy / session.set_agent_overrides / session.link_channel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_compaction_policy_override_and_clear() -> None:
    state, _resolver, sessions = stub_session_state()

    set_result = await rpc_result(
        state, "session.set_compaction_policy", agent_id="builder", session_id="s1", policy=_POLICY
    )
    clear_result = await rpc_result(
        state, "session.set_compaction_policy", agent_id="builder", session_id="s1", policy=None
    )

    assert set_result["override"] == _POLICY
    assert set_result["source"] == "session"
    assert clear_result["override"] is None
    assert clear_result["source"] == "agent_or_global"
    assert sessions.saved_metadata[("builder", "s1", None)] == {}


@pytest.mark.asyncio
async def test_session_policy_resolution_failure_does_not_persist_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, resolver, sessions = stub_session_state()

    def unresolved(*_args: object, **_options: object) -> None:
        raise AgentNotFoundError("missing Agent")

    monkeypatch.setattr(resolver, "resolve_agent", unresolved)
    error = await rpc_error(
        state,
        "session.set_compaction_policy",
        agent_id="assistant",
        session_id="s1",
        policy=_POLICY,
    )

    assert "missing Agent" in error["message"]
    assert sessions.saved_metadata == {}


@pytest.mark.asyncio
async def test_session_agent_overrides_change_only_the_fields_named(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.agent_resolver.models.unusable.add("openai/ghost")
    sessions = state.runtime.chat_sessions
    session = {"agent_id": "coder", "session_id": "session-one"}
    address = SessionAddress(None, "coder", "session-one")
    await rpc_result(
        state,
        "session.create",
        **session,
        agent_overrides={"model": "openai/gpt-mini", "thinking_effort": "high"},
    )

    refused = await rpc_error(
        state, "session.set_agent_overrides", **session, agent_overrides={"model": "openai/ghost"}
    )
    result = await rpc_result(
        state,
        "session.set_agent_overrides",
        **session,
        expected_model="openai/gpt-mini",
        expected_generation_id=sessions.get(address).generation_id,
        agent_overrides={"temperature": 0.4, "thinking_effort": None},
    )

    assert refused["code"] == "invalid_request"
    # A value sets its field, null clears one, and fields left out keep their value.
    assert result == {
        **session,
        "agent_overrides": {"model": "openai/gpt-mini", "temperature": 0.4},
        "effective": {
            "model": {"value": "openai/gpt-mini", "source": "session"},
            "thinking_effort": {
                "value": "medium",
                "source": "global_default",
                "inherited": "medium",
            },
            "temperature": {"value": 0.4, "source": "session"},
        },
    }
    stored = {**result["agent_overrides"], "permission_profile": "full_access"}
    assert sessions.metadata_value(address, "agent_overrides") == stored
    [row] = (await rpc_result(state, "session.list", agent_id="coder"))["sessions"]
    assert row["agent_overrides"] == stored
    assert resource_changes(state, "sessions")[-1]["scope"] == {
        "project_id": None,
        **session,
    }
    # Clearing the last override leaves the row without any.
    await rpc_result(
        state,
        "session.set_agent_overrides",
        **session,
        agent_overrides={"model": None, "temperature": None},
    )
    [row] = (await rpc_result(state, "session.list", agent_id="coder"))["sessions"]
    assert row["agent_overrides"] == {"permission_profile": "full_access"}

    inherited = await rpc_result(
        state,
        "session.set_agent_overrides",
        **session,
        expected_model=state.runtime.agents.get("coder").model,
        expected_thinking_effort="medium",
        agent_overrides={"thinking_effort": "minimal"},
    )
    assert inherited["agent_overrides"] == {"thinking_effort": "minimal"}

    generation = sessions.get(address).generation_id
    remembered = await rpc_result(
        state,
        "session.set_agent_overrides",
        **session,
        agent_overrides={"model": "openai/gpt-mini", "thinking_effort": "low"},
        remember=True,
        expected_generation_id=generation,
    )
    assert remembered["agent_overrides"] == {"model": "openai/gpt-mini", "thinking_effort": "low"}
    assert state.runtime.agents.get("coder").model == "openai/gpt-mini"
    assert state.runtime.agents.get("coder").thinking_effort == "low"
    assert resource_changes(state, "agents")[-1]["kind"] == "agents"

    # A delayed footer save must not capture inherited settings in the new
    # Session or update the Agent's start values for future Sessions.
    sessions.delete(address)
    sessions.create("coder", session_id=address.session_id)
    changes = resource_changes(state)
    stale = await rpc_error(
        state,
        "session.set_agent_overrides",
        **session,
        agent_overrides={"thinking_effort": "high"},
        remember=True,
        expected_generation_id=generation,
    )
    assert stale["code"] == "session_not_found"
    assert sessions.metadata_value(address, "agent_overrides") is None
    assert state.runtime.agents.get("coder").thinking_effort == "low"
    assert resource_changes(state) == changes


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["model", "thinking_effort", "generation"])
async def test_session_setting_preconditions_hold_inside_the_metadata_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    state = make_state(tmp_path, StubAdapter())
    sessions = state.runtime.chat_sessions
    session = {"agent_id": "coder", "session_id": "session-one"}
    original = "openai/gpt-mini::local:first"
    replacement = "openai/gpt-mini::local:second" if changed == "model" else original
    current_effort = "high" if changed == "model" else "medium"
    await rpc_result(
        state,
        "session.create",
        **session,
        agent_overrides={"model": original, "thinking_effort": "high"},
    )
    mutate = sessions.mutate_metadata
    address = SessionAddress(None, "coder", "session-one")
    generation = sessions.get(address).generation_id

    def change_before_write(
        address: SessionAddress, mutation: Callable[[Any], None], **kwargs: Any
    ) -> Any:
        if changed == "generation":
            sessions.delete(address)
            sessions.create(
                "coder",
                session_id="session-one",
                metadata={"agent_overrides": {"model": original, "thinking_effort": "medium"}},
            )
        else:
            mutate(
                address,
                lambda meta: meta["agent_overrides"].update(
                    model=replacement, thinking_effort=current_effort
                ),
            )
        return mutate(address, mutation, **kwargs)

    monkeypatch.setattr(sessions, "mutate_metadata", change_before_write)
    refused = await rpc_error(
        state,
        "session.set_agent_overrides",
        **session,
        expected_model=original,
        expected_thinking_effort="high",
        expected_generation_id=generation,
        agent_overrides={"thinking_effort": "minimal"},
    )
    assert refused["code"] == (
        "session_not_found" if changed == "generation" else "settings_conflict"
    )
    stored = sessions.metadata_value(address, "agent_overrides")
    assert stored["model"] == replacement
    assert stored["thinking_effort"] == current_effort


@pytest.mark.asyncio
async def test_session_link_channel_records_the_reply_target_for_the_channel_agent_only() -> None:
    state, _resolver, sessions = stub_session_state()
    config = ChannelConfig(id="tg-assistant", platform="telegram", agent_id="assistant")
    state.runtime.channel_service = SimpleNamespace(get_channel=AsyncMock(return_value=config))
    key = ("assistant", "s1", None)
    sessions.saved_metadata[key] = {"persisted": "value"}
    link = {"session_id": "s1", "channel_id": "tg-assistant", "platform_conv_id": "12345"}

    refused = await rpc_error(state, "session.link_channel", agent_id="writer", **link)
    assert refused["code"] == "channel_config_error"
    assert "tg-assistant" in refused["message"]
    assert sessions.saved_metadata == {key: {"persisted": "value"}}
    assert resource_changes(state) == []

    result = await rpc_result(state, "session.link_channel", agent_id="assistant", **link)

    assert result == {"ok": True}
    assert sessions.saved_metadata[key] == {
        "persisted": "value",
        "source_channel_id": "tg-assistant",
        "platform": "telegram",
        "platform_conv_id": "12345",
        "last_reply_target": {"channel_id": "tg-assistant", "platform_target": "12345"},
    }
    # Linking changes metadata only: the Session itself is never loaded, so no
    # note or reminder is written into it.
    assert sessions.got == []

    assert resource_changes(state, "sessions") == [
        {
            "kind": "sessions",
            "scope": {"agent_id": "assistant", "project_id": None, "session_id": "s1"},
        }
    ]
    await rpc_result(state, "session.link_channel", agent_id="assistant", **link)
    assert len(resource_changes(state, "sessions")) == 1

    config.platform = "whatsapp"
    state.runtime.channel_service.whatsapp_reply_target = AsyncMock(
        side_effect=["wa_first", "wa_second"]
    )
    link["platform_conv_id"] = "self"
    for route in ("wa_first", "wa_second"):
        await rpc_result(state, "session.link_channel", agent_id="assistant", **link)
        assert sessions.saved_metadata[key]["last_reply_target"]["platform_target"] == route
        assert sessions.saved_metadata[key]["platform_conv_id"] == "self"
    assert len(resource_changes(state, "sessions")) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["link_channel", "set_policy", "clear_policy"])
async def test_session_partial_mutation_preserves_concurrent_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    write_bootstrap_marker(tmp_path)
    sessions = ChatSessionManager(tmp_path)
    try:
        session = sessions.create("assistant")
        address = SessionAddress(None, "assistant", session.id)
        sessions.set_metadata(address, {"compaction_policy": _POLICY, "retained": "value"})
        replace = sessions.set_metadata
        mutate = sessions.mutate_metadata_with_previous
        concurrent_writes: list[SessionAddress] = []

        def concurrent_title(target: SessionAddress) -> None:
            # Reproduce another domain committing after any RPC pre-read but
            # immediately before its write. Both write APIs get the same race.
            concurrent_writes.append(target)
            mutate(target, lambda metadata: metadata.update({"title": "Concurrent title"}))

        def replace_after_title(target: SessionAddress, metadata: dict[str, Any]) -> None:
            concurrent_title(target)
            replace(target, metadata)

        def mutate_after_title(
            target: SessionAddress, mutation: Callable[[dict[str, Any]], None]
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            concurrent_title(target)
            return mutate(target, mutation)

        monkeypatch.setattr(sessions, "set_metadata", replace_after_title)
        monkeypatch.setattr(sessions, "mutate_metadata_with_previous", mutate_after_title)
        config = ChannelConfig(id="channel", platform="telegram", agent_id="assistant")

        async def resolve_agent_async(*_args: object, **_options: object) -> SimpleNamespace:
            return SimpleNamespace(compaction_policy=None)

        state = SimpleNamespace(
            runtime=SimpleNamespace(
                chat_sessions=sessions,
                channel_service=SimpleNamespace(get_channel=AsyncMock(return_value=config)),
                agent_resolver=SimpleNamespace(resolve_agent_async=resolve_agent_async),
                storage=SimpleNamespace(load_compaction_settings=lambda: _POLICY),
            ),
            event_bus=ServerEventBus(),
        )
        params = {"agent_id": "assistant", "session_id": session.id}
        if operation == "link_channel":
            response = await call(
                state,
                "session.link_channel",
                **params,
                channel_id="channel",
                platform_conv_id="conversation",
            )
        else:
            policy = None if operation == "clear_policy" else _POLICY
            response = await call(state, "session.set_compaction_policy", **params, policy=policy)

        assert response["ok"] is True, response
        stored = sessions.get_metadata(address)
        assert concurrent_writes == [address]
        assert stored["title"] == "Concurrent title"
        assert stored["retained"] == "value"
        if operation == "link_channel":
            assert stored["source_channel_id"] == "channel"
            assert stored["compaction_policy"] == _POLICY
        elif operation == "clear_policy":
            assert "compaction_policy" not in stored
        else:
            assert stored["compaction_policy"] == _POLICY
    finally:
        sessions.close()


@pytest.mark.asyncio
async def test_fast_mode_is_session_only_and_new_sessions_start_standard(tmp_path: Path) -> None:
    state = make_state(tmp_path, StubAdapter())
    sessions = state.runtime.chat_sessions
    target = {"agent_id": "coder", "session_id": "fast-chat"}
    await rpc_result(state, "session.create", **target)
    address = SessionAddress(None, "coder", "fast-chat")
    before = sessions.get_metadata(address)
    for enabled in (True, False):
        assert await rpc_result(state, "session.set_fast_mode", **target, enabled=enabled) == {
            "fast_mode": enabled
        }
        row = (await rpc_result(state, "session.get", **target))["session"]
        assert row.get("fast_mode", False) is enabled
        assert sessions.get_metadata(address) == {**before, "fast_mode": enabled}
    await rpc_result(state, "session.set_fast_mode", **target, enabled=True)
    await rpc_result(state, "session.create", agent_id="coder", session_id="another-chat")
    assert not sessions.metadata_value(SessionAddress(None, "coder", "another-chat"), "fast_mode")
    assert not resource_changes(state, "agents")
    error = await rpc_error(state, "session.set_fast_mode", **target, enabled="true")
    assert error["code"] == "invalid_request"
    assert sessions.metadata_value(address, "fast_mode") is True
