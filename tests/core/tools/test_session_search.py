"""Session search: the Tool contract through production dispatch."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import override
from unittest.mock import AsyncMock, Mock

import pytest

from core.chat import ChatMessage
from core.permissions import BoundaryContext, PermissionBoundary, normalize_permission_rules
from core.recall import (
    CanonicalSessionRecallBackend,
    RecallBackendContext,
    RecallBackendRegistry,
    RecallSearchPage,
    RecallSearchRequest,
    SqliteFtsRecallBackend,
)
from core.runs import RunKind
from core.sessions import ChatSessionManager, SessionAddress
from core.subagents.links import link_session
from core.tools.session_search import SESSION_SEARCH_TOOL_NAME, register_session_search_tool
from core.tools.tools import ToolRegistry
from scripts.provider_probe.choices import SESSION_SEARCH_CASES
from scripts.provider_probe.scenario_history import _session_search_scenario
from tests.core.sessions.history_fixtures import admit_run
from tests.core.tools.session_search_test_support import (
    JsonObject,
    failure,
    search,
    success,
    timestamp,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("current_format_data_directory")]


@pytest.mark.parametrize("case", SESSION_SEARCH_CASES)
async def test_luna_matrix_arguments_execute_against_canonical_fixture(
    tmp_path: Path, case: str
) -> None:
    sessions = ChatSessionManager(tmp_path)
    for agent in ("coder", "tester"):
        sessions.create(agent, session_id="session-123").append(
            ChatMessage.user("Tool schema defaults", timestamp=timestamp(1).replace(month=7))
        )
    backend = SqliteFtsRecallBackend(RecallBackendContext(tmp_path, sessions))
    arguments = _session_search_scenario(case).expected_arguments
    assert arguments is not None
    data = success(await search(tmp_path, arguments, backend))
    assert len(data["items"]) == 1
    assert data["items"][0]["agent_id"] == arguments.get("agent_id", "coder")


async def test_registration_exposes_only_required_query_search(tmp_path: Path) -> None:
    sessions = ChatSessionManager(tmp_path)
    backends = RecallBackendRegistry.with_builtins()
    for name in backends.names():
        registry = ToolRegistry()
        backend = backends.create(name, RecallBackendContext(tmp_path, sessions))
        register_session_search_tool(registry, backend, sessions)
        search_tool = registry.get(SESSION_SEARCH_TOOL_NAME)
        assert "session_read" not in [tool.name for tool in registry.list_tools()]
        assert search_tool.parameters["required"] == ["query"]
        assert set(search_tool.parameters["properties"]) == {
            "query",
            "period",
            "agent_id",
            "session_id",
            "include_subagents",
        }
        assert "additionalProperties" not in search_tool.parameters


async def test_other_agent_same_session_id_remains_searchable(tmp_path: Path) -> None:
    sessions = ChatSessionManager(tmp_path)
    for agent in ("coder", "reviewer"):
        sessions.create(agent, session_id="current-session").append(ChatMessage.user("needle"))
    backend = CanonicalSessionRecallBackend(sessions)
    agents = {"coder": "Coder", "reviewer": "Rev"}
    own = success(
        await search(tmp_path, {"query": "needle"}, backend, agents=agents, skills=("vbot-docs",))
    )
    other = success(await search(tmp_path, {"query": "needle", "agent_id": "reviewer"}, backend))
    assert own["items"] == []
    # The caller's only Session is the current one: the result names the other Agents.
    assert "Your own Agent has no earlier Sessions" in own["guidance"]
    assert "set agent_id to its id or name. Agents: reviewer (Rev)." in own["guidance"]
    assert "search further with the vbot-docs Skill" in own["guidance"]
    assert other["items"][0]["agent_id"] == "reviewer"
    sessions.create("reviewer", session_id="other-past").append(ChatMessage.user("needle"))
    other_target = await search(tmp_path, {"query": "needle", "session_id": "other-past"}, backend)
    assert "reviewer" in failure(other_target, "session_unavailable")["message"]
    # A corrected call can select the other Agent's Session with this id, never our own.
    wrong_agent = await search(
        tmp_path,
        {"query": "needle", "agent_id": "third", "session_id": "current-session"},
        backend,
        agents={**agents, "third": "Third"},
    )
    correction = failure(wrong_agent, "session_unavailable")["message"]
    assert "reviewer" in correction and "coder" not in correction
    # A searchable exact id of another Agent takes precedence over an omission placeholder.
    delegated = sessions.create("reviewer", session_id="none")
    delegated.append(ChatMessage.user("needle"))
    await admit_run(sessions, delegated.address, RunKind.SUBAGENT)
    named = {"query": "needle", "session_id": "none"}
    wrong_owner = await search(tmp_path, named, backend)
    assert "reviewer" in failure(wrong_owner, "session_unavailable")["message"]
    corrected = success(await search(tmp_path, {**named, "agent_id": "reviewer"}, backend))
    assert [hit["session_id"] for hit in corrected["items"]] == ["none"]
    # Once own Sessions were searched, other query terms are the alternative.
    sessions.create("coder", session_id="past").append(ChatMessage.user("unrelated"))
    searched = success(await search(tmp_path, {"query": "needle"}, backend, agents=agents))
    assert "Your own Agent has no earlier Sessions" not in searched["guidance"]
    assert "Otherwise try fewer or different query terms" in searched["guidance"]
    unavailable = Mock(spec=dict)
    unavailable.items.side_effect = OSError("roster unavailable")
    without_hint = success(await search(tmp_path, {"query": "needle"}, backend, agents=unavailable))
    assert without_hint["items"] == []
    assert without_hint["searched_sessions"] == searched["searched_sessions"]
    assert "reviewer" not in without_hint["guidance"]
    unavailable.items.assert_called_once()
    unresolved = await search(
        tmp_path, {"query": "needle", "agent_id": "Rev"}, backend, agents=unavailable
    )
    failure(unresolved, "session_search_error")
    # Without the Skill, a search that still finds nothing ends with telling the user.
    missing = success(await search(tmp_path, {"query": "absent", "agent_id": "reviewer"}, backend))
    assert "Try fewer or different query terms" in missing["guidance"]
    assert "vbot-docs" not in missing["guidance"]
    assert "still find nothing, tell the user nothing was found" in missing["guidance"]


@pytest.mark.parametrize(
    ("agent_id", "searched", "said"),
    [
        ("ne\u0301mo", "copilot", 'agent_id "ne\u0301mo" was read as the Agent copilot (Némo).'),
        ("COPILOT", "copilot", None),
        ("Nemo", None, 'No Agent has the id or name "Nemo". Agents: coder (Coder), copilot (Némo)'),
        ("Café", None, 'Several Agents have the name "Café": left, right.'),
    ],
    ids=["display-name", "id-case", "unknown", "ambiguous-name"],
)
async def test_agent_id_takes_an_agent_name_and_refuses_one_nothing_matches(
    tmp_path: Path, agent_id: str, searched: str | None, said: str | None
) -> None:
    sessions = ChatSessionManager(tmp_path)
    sessions.create("copilot", session_id="past").append(ChatMessage.user("needle"))
    agents = {"coder": "Coder", "copilot": "Némo", "left": "Cafe\u0301", "right": "Café"}
    backend = CanonicalSessionRecallBackend(sessions)

    result = await search(
        tmp_path, {"query": "needle", "agent_id": agent_id}, backend, agents=agents
    )

    if searched is None:
        message = failure(result, "unknown_agent")["message"]
        assert message.startswith("Nothing was searched.")
        assert said is not None and said in message
        return
    data = success(result)
    assert [item["agent_id"] for item in data["items"]] == [searched]
    assert (said in data["guidance"]) if said else ("was read as" not in data["guidance"])
    if agent_id == "ne\u0301mo":
        sessions.create("copilot", project_id="project", session_id="project-past").append(
            ChatMessage.user("needle")
        )
        scoped = success(
            await search(
                tmp_path,
                {"query": "needle", "agent_id": agent_id},
                backend,
                project_id="project",
                agents=agents,
            )
        )
        assert [item["session_id"] for item in scoped["items"]] == ["project-past"]


async def test_exact_agent_ids_win_over_case_variants_in_both_sources(tmp_path: Path) -> None:
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    sessions.create("Other", session_id="past").append(ChatMessage.user("needle"))
    backend = CanonicalSessionRecallBackend(sessions)
    agents = {"other": "Reviewer"}

    async def lookup(agent_id: str) -> JsonObject:
        return await search(
            tmp_path, {"query": "needle", "agent_id": agent_id}, backend, agents=agents
        )

    # The roster's exact id has no Session yet. A similar owner cannot supply its history.
    empty = success(await lookup("other"))
    assert empty["agent_id"] == "other" and empty["items"] == []
    sessions.create("other", session_id="second").append(ChatMessage.user("needle"))
    assert [item["session_id"] for item in success(await lookup("Other"))["items"]] == ["past"]
    assert [item["session_id"] for item in success(await lookup("other"))["items"]] == ["second"]
    choices = failure(await lookup("OTHER"), "unknown_agent")["message"]
    assert "Other" in choices and "other" in choices


async def test_a_restricted_session_searches_only_its_own_agent(tmp_path: Path) -> None:
    sessions = ChatSessionManager(tmp_path)
    for agent in ("coder", "reviewer"):
        sessions.create(agent, session_id="past").append(ChatMessage.user("needle"))
    backend = CanonicalSessionRecallBackend(sessions)
    restricted = PermissionBoundary.build(
        normalize_permission_rules({"read": "work_area"}),
        BoundaryContext(workdir=tmp_path / "work", home=tmp_path / "home", data_dir=tmp_path),
    )

    own = await search(
        tmp_path, {"query": "needle", "agent_id": "coder"}, backend, permissions=restricted
    )
    other = await search(
        tmp_path, {"query": "needle", "agent_id": "reviewer"}, backend, permissions=restricted
    )

    assert [item["agent_id"] for item in success(own)["items"]] == ["coder"]
    assert "Omit agent_id" in failure(other, "permission_denied")["message"]
    delegated = sessions.create("reviewer", session_id="other-only")
    delegated.append(ChatMessage.user("needle"))
    await admit_run(sessions, delegated.address, RunKind.SUBAGENT)
    refused = await search(
        tmp_path,
        {"query": "needle", "session_id": "other-only"},
        backend,
        permissions=restricted,
    )
    assert "reviewer" not in failure(refused, "session_unavailable")["message"]
    excluded = await search(
        tmp_path,
        {"query": "needle", "session_id": "other-only", "include_subagents": False},
        backend,
    )
    assert "reviewer" not in failure(excluded, "session_unavailable")["message"]


async def test_an_inherited_ceiling_confines_search_to_the_conversation_tree(
    tmp_path: Path,
) -> None:
    sessions = ChatSessionManager(tmp_path)
    root = SessionAddress(project_id=None, agent_id="lead", session_id="root")
    current = SessionAddress(project_id=None, agent_id="coder", session_id="current-session")
    sessions.create("lead", session_id="root").append(ChatMessage.user("needle root"))
    for session_id, parent in (
        ("current-session", root),
        ("child", current),
        ("sibling", root),
        ("past", None),
    ):
        sessions.create("coder", session_id=session_id).append(
            ChatMessage.user(f"needle {session_id}")
        )
        if parent is not None:
            link_session(
                sessions,
                SessionAddress(project_id=None, agent_id="coder", session_id=session_id),
                subagent_id=f"sub_{session_id}",
                parent=parent,
                run_id="run",
                tool_call_id=None,
                tool_call_index=None,
            )
    backend = CanonicalSessionRecallBackend(sessions)
    context = BoundaryContext(workdir=tmp_path / "work", home=tmp_path / "home", data_dir=tmp_path)
    parent_rules = PermissionBoundary.build(
        normalize_permission_rules({"read": "work_area"}), context
    )
    ceiling = parent_rules.ceiling(source="parent")
    assert ceiling is not None
    inherited = PermissionBoundary.build(None, context, ceilings=(ceiling,))

    found = success(await search(tmp_path, {"query": "needle"}, backend, permissions=inherited))
    excluded = success(
        await search(
            tmp_path,
            {"query": "needle", "include_subagents": False},
            backend,
            permissions=inherited,
        )
    )
    outside = await search(
        tmp_path, {"query": "needle", "session_id": "past"}, backend, permissions=inherited
    )
    other = await search(
        tmp_path, {"query": "needle", "agent_id": "lead"}, backend, permissions=inherited
    )

    assert sorted(item["session_id"] for item in found["items"]) == ["child", "sibling"]
    assert excluded["items"] == []
    failure(outside, "permission_denied")
    assert "Omit agent_id" in failure(other, "permission_denied")["message"]
    # The Agent's own rules alone keep every Session of the Agent searchable.
    own = success(await search(tmp_path, {"query": "needle"}, backend, permissions=parent_rules))
    assert [item["session_id"] for item in own["items"]] == ["past"]


async def test_search_can_restrict_query_to_one_past_session(tmp_path: Path) -> None:
    sessions = ChatSessionManager(tmp_path)
    first = sessions.create("coder", session_id="first")
    first_message = ChatMessage.user("shared needle first", timestamp=timestamp(1))
    first.append(first_message)
    second = sessions.create("coder", session_id="second")
    second.append(ChatMessage.user("shared needle second", timestamp=timestamp(2)))
    backend = CanonicalSessionRecallBackend(sessions)

    scoped = success(
        await search(tmp_path, {"query": "shared needle", "session_id": "first"}, backend)
    )
    current_args = {"query": "needle", "session_id": "current-session"}
    current = await search(tmp_path, current_args, backend, skills=("vbot-docs",))
    no_shell = await search(
        tmp_path,
        current_args,
        backend,
        skills=("vbot-docs",),
        allowed_tools=("session_search", "skill"),
    )
    bad = await search(tmp_path, {"query": "needle", "session_id": "typo"}, backend)
    empty = success(await search(tmp_path, {"query": "absent", "session_id": "first"}, backend))
    omitted = success(await search(tmp_path, {"query": "needle", "session_id": "none"}, backend))
    sessions.create("coder", session_id="none").append(ChatMessage.user("needle literal id"))
    exact = success(await search(tmp_path, {"query": "needle", "session_id": "none"}, backend))

    assert [item["session_id"] for item in scoped["items"]] == ["first"]
    assert scoped["items"][0]["message_id"] == first_message.id
    assert (
        "references/session-search.md" in failure(current, "current_session_unavailable")["message"]
    )
    assert "vbot-docs" not in failure(no_shell, "current_session_unavailable")["message"]
    failure(bad, "session_unavailable")
    assert empty["items"] == [] and empty["searched_sessions"] == 1
    assert {item["session_id"] for item in omitted["items"]} == {"first", "second"}
    assert [item["session_id"] for item in exact["items"]] == ["none"]


async def test_explicit_session_removed_during_search_is_unavailable(tmp_path: Path) -> None:
    sessions = ChatSessionManager(tmp_path)
    target = sessions.create("coder", session_id="past")
    target.append(ChatMessage.user("needle"))

    class RemovedDuringRanking(CanonicalSessionRecallBackend):
        @override
        async def search_page(self, request: RecallSearchRequest) -> RecallSearchPage:
            sessions.delete(target.address)
            return await super().search_page(request)

    result = await search(
        tmp_path, {"query": "needle", "session_id": target.id}, RemovedDuringRanking(sessions)
    )
    failure(result, "session_unavailable")


@pytest.mark.parametrize(
    "arguments",
    (
        {},
        {"query": ""},
        {"query": " "},
        {"query": "needle", "period": "/"},
        {"query": "needle", "period": "2026-07-01", "since": "2026-07-02"},
        {"query": "needle", "period": "2026-07-unknown/2026-07-01"},
        {"query": "needle", "period": "2026-07-01Z/2026-07-02"},
        {"query": "needle", "period": "0001-01-01T00:00+02:00/"},
        {"query": "needle", "roles": ["user"]},
        {"query": "needle", "source": "user"},
        {"query": "needle", "include_tool_results": True},
        {"query": "needle", "case_sensitive": True},
        {"query": "needle", "before": "2026-07-01"},
        {"query": "needle", "date": "2026-07-01"},
        {"query": "needle", "from": "2026-07-01", "to": "2026-07-31"},
        {"query": "needle", "start": "2026-07-01", "end": "2026-07-31"},
        {"query": "needle", "match": "phrase"},
        {"query": "needle", "order": "oldest"},
        {"query": "needle", "limit": 0},
        {"query": "needle", "limit": 5.5},
        {"query": "needle", "limit": True},
        {"query": "needle", "limit": "some"},
        {"query": "needle", "limit": "\u00b2"},
        {"query": "needle", "page": 2},
        {"cursor": "opaque"},
        {"session_id": "past"},
        {"query": "needle", "include_subagents": "perhaps"},
        {"query": "needle", "q": "different request"},
        {"operation": "list"},
        {"query": "needle", "periods": "2026-07-01/2026-07-31"},
        {"request": '{"query":"needle","session_id":"one","session_id":"two"}'},
    ),
)
async def test_search_rejects_retired_advanced_and_ambiguous_arguments(
    tmp_path: Path,
    arguments: JsonObject,
) -> None:
    backend = CanonicalSessionRecallBackend(ChatSessionManager(tmp_path))
    backend.search_page = AsyncMock()  # type: ignore[method-assign]

    error = failure(await search(tmp_path, arguments, backend), "invalid_arguments")
    if "limit" in arguments:
        assert "1 to 10" in error["message"]
    backend.search_page.assert_not_awaited()


@pytest.mark.parametrize(
    "value, included",
    [
        (True, True),
        ("TRUE", True),
        ("yes", True),
        (1, True),
        (False, False),
        ("false", False),
        ("no", False),
        (0, False),
    ],
)
async def test_dispatch_accepts_unambiguous_boolean_encodings(
    tmp_path: Path, value: object, included: bool
) -> None:
    sessions = ChatSessionManager(tmp_path)
    session = sessions.create("coder", session_id="delegated")
    session.append(ChatMessage.user("needle"))
    await admit_run(sessions, session.address, RunKind.SUBAGENT)
    arguments = {"query": "needle", "include_subagents": value}
    data = success(await search(tmp_path, arguments, CanonicalSessionRecallBackend(sessions)))
    assert bool(data["items"]) is included
    assert arguments["include_subagents"] is value


@pytest.mark.parametrize(
    "arguments",
    [
        {"qurey": "needle", "sessionId": "past"},
        {"query": "needle", "q": " needle ", "session_id": " past ", "session": "past"},
        {"search_query": "needle", "agent": "coder", "session": "past"},
        {"search": "needle", "session": "past"},
        {"search": '{"q":"needle","session":"past"}'},
        {"request": {"operation": "SEARCH", "query": "needle", "session_id": "past"}},
        {"action": "search", "query": "needle", "session_id": "past"},
        {"query": "needle", "session_id": "past", "since": "2026-07-01", "until": "2026-07-31"},
        {"query": "needle", "session_id": "past", "period": "2026-07-31/2026-07-01"},
    ],
)
async def test_recognizable_search_intent_reaches_same_session(
    tmp_path: Path, arguments: JsonObject
) -> None:
    sessions = ChatSessionManager(tmp_path)
    for name in ("past", "other"):
        sessions.create("coder", session_id=name).append(
            ChatMessage.user("needle", timestamp=timestamp(1).replace(month=7))
        )
    original = copy.deepcopy(arguments)
    data = success(await search(tmp_path, arguments, CanonicalSessionRecallBackend(sessions)))
    assert [hit["session_id"] for hit in data["items"]] == ["past"]
    assert arguments == original


@pytest.mark.parametrize(
    "extra",
    [
        {"roles": ""},
        {"agent_id": ""},
        {"period": "none"},
        {"include_subagents": "<omit>"},
        {"limit": "null"},
        {"reason": "history lookup"},
        {"verbosity": "brief"},
    ],
)
async def test_empty_optional_arguments_are_dropped_and_the_search_runs(
    tmp_path: Path, extra: JsonObject
) -> None:
    sessions = ChatSessionManager(tmp_path)
    for name in ("past", "other"):
        sessions.create("coder", session_id=name).append(
            ChatMessage.user("needle", timestamp=timestamp(1))
        )

    result = await search(
        tmp_path,
        {"query": "needle", "session_id": "past", **extra},
        CanonicalSessionRecallBackend(sessions),
    )

    data = success(result)
    assert [hit["session_id"] for hit in data["items"]] == ["past"]
    for ignored in extra.keys() & {"reason", "verbosity"}:
        assert ignored in data["note"]
