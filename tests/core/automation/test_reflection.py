"""Tests for the background reflection service (cadence + fork review orchestration)."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import core.automation.reflection as reflection_module
from core.automation.reflection import (
    COUNTER_GENERATION_KEY,
    MEMORY_REFLECTION_TOOL_RESTRICTION,
    REFLECTION_COUNTERS_META_KEY,
    REFLECTION_TOOL_RESTRICTION,
    SKILL_REFLECTION_TOOL_RESTRICTION,
    ReflectionService,
    ReflectionUnavailableError,
)
from core.chat import ChatMessage
from core.prompts.briefs import ReflectionScope, learn_brief, reflection_brief
from core.runs import ChatRunManager, Run, RunKind
from core.sessions import ChatSessionManager, SessionAddress
from core.storage import StorageManager
from core.tools.availability import ToolAccess
from core.tools.load_tools import register_load_tools_tool
from core.tools.memory import MEMORY_TOOL_PARAMETERS
from core.tools.skill import SKILL_TOOL_PARAMETERS
from core.tools.skill_manage import SKILL_MANAGE_TOOL_PARAMETERS
from core.tools.tools import ToolContext, ToolRegistry, tool_success
from tests.core.chat.chat_loop_support import build_chat_loop, history
from tests.core.chat.chat_loop_tools_test_support import (
    final,
    tool_results,
    tool_runtime,
    tool_turn,
)
from tests.core.sessions.history_fixtures import admit_run, settle_run

# Registered Tools, with the activation the Tools domain declares for them.
_TOOLS = (
    SimpleNamespace(name="read"),
    SimpleNamespace(name="memory", activation="memory_mode", constraints=("identity_agent",)),
    SimpleNamespace(name="skill"),
    SimpleNamespace(name="skill_manage", constraints=("identity_agent",)),
)


class _FakeRun:
    """Minimal stand-in for a chat Run: identity fields plus a final message."""

    def __init__(
        self,
        *,
        agent_id: str = "main",
        session_id: str = "s1",
        project_id: str | None = None,
        iteration_count: int = 0,
        cancel_reason: str | None = None,
        tool_call_names: set[str] | None = None,
        memory_write_called: bool | None = None,
        final_content: str = "Saved a memory about the user.",
        expected_session_generation_id: str | None = None,
    ) -> None:
        self.id = "run_test"
        self.agent_id = agent_id
        self.session_id = session_id
        self.project_id = project_id
        self.iteration_count = iteration_count
        self.cancel_reason = cancel_reason
        self.tool_call_names = set(tool_call_names or ())
        self.memory_write_called = (
            "memory" in self.tool_call_names if memory_write_called is None else memory_write_called
        )
        self.expected_session_generation_id = expected_session_generation_id
        self._final_content = final_content
        self.wait_gate: asyncio.Event | None = None

    async def wait(self) -> Any:
        if self.wait_gate is not None:
            await self.wait_gate.wait()
        return SimpleNamespace(content=self._final_content)


class _FakeSessions:
    """In-memory session manager stub: metadata sidecars, titles, forks."""

    def __init__(self) -> None:
        self.metadata: dict[str, dict[str, Any]] = {}
        self.titles: list[tuple[str, str]] = []
        self.forks: list[dict[str, Any]] = []
        self.fork_counter = 0
        self.mutation_threads: list[int] = []

    def get_metadata(self, address: SessionAddress) -> dict[str, Any]:
        return dict(self.metadata.get(address.session_id, {}))

    async def get_async(self, address: SessionAddress) -> Any:
        return SimpleNamespace(generation_id=f"generation-{address.session_id}")

    async def metadata_value_async(self, address: SessionAddress, key: str) -> Any:
        return self.get_metadata(address).get(key)

    def set_metadata(self, address: SessionAddress, data: dict[str, Any]) -> None:
        self.metadata[address.session_id] = dict(data)

    def mutate_metadata(
        self, address: SessionAddress, mutation: Any, *, expected_generation_id: str | None = None
    ) -> dict[str, Any]:
        if expected_generation_id is not None:
            assert expected_generation_id == f"generation-{address.session_id}"
        self.mutation_threads.append(threading.get_ident())
        metadata = self.get_metadata(address)
        mutation(metadata)
        self.set_metadata(address, metadata)
        return metadata

    async def fork(
        self,
        source: SessionAddress,
        *,
        title: str | None = None,
        run_kind: RunKind | None = None,
        **kwargs: Any,
    ) -> Any:
        # Title and run kind commit with the fork; there is no follow-up write.
        self.fork_counter += 1
        fork_id = f"fork-{self.fork_counter}"
        self.forks.append(
            {
                "source_agent_id": source.agent_id,
                "session_id": source.session_id,
                **kwargs,
            }
        )
        if title is not None:
            self.titles.append((fork_id, title))
        if run_kind is not None:
            self.metadata.setdefault(fork_id, {})["run_kinds"] = [run_kind.value]
        return SimpleNamespace(id=fork_id, generation_id=f"generation-{fork_id}")


class _FakeLoop:
    def __init__(self) -> None:
        self.started: list[dict[str, Any]] = []
        self.final_content = "Saved a memory about the user."
        self.raise_on_start: Exception | None = None
        self.wait_gate: asyncio.Event | None = None
        self.run_started = asyncio.Event()

    async def start_run(self, agent_id: str, content: str, **kwargs: Any) -> _FakeRun:
        if self.raise_on_start is not None:
            raise self.raise_on_start
        self.started.append({"agent_id": agent_id, "message": content, **kwargs})
        run = _FakeRun(final_content=self.final_content)
        run.wait_gate = self.wait_gate
        self.run_started.set()
        return run


def _make_service(
    *,
    enabled: bool = True,
    memory_turn_interval: int = 3,
    skill_model_step_interval: int = 10,
    chat_sessions: ChatSessionManager | None = None,
    agent: Any = None,
    librarian_running: set[str] | None = None,
    librarian_wait: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[ReflectionService, _FakeSessions, _FakeLoop]:
    """Build the service over the fake Sessions, or over real ``chat_sessions``.

    ``agent`` is the effective Agent a review resolves when it starts, and
    ``librarian_running`` names the Agents a Librarian pass curates. Every
    prompt fragment reads as its bracketed name.
    """
    sessions = _FakeSessions()
    loop = _FakeLoop()
    review_agent = _identity_agent() if agent is None else agent

    async def resolve_agent_async(
        _project_id: str | None, _agent_id: str, *, session_id: str | None = None
    ) -> Any:
        return review_agent

    runtime = SimpleNamespace(
        storage=SimpleNamespace(
            load_reflection_settings=lambda: {
                "enabled": enabled,
                "memory_turn_interval": memory_turn_interval,
                "skill_model_step_interval": skill_model_step_interval,
            },
            read_prompt_fragment=lambda name: f"[{name}]",
        ),
        agent_resolver=SimpleNamespace(resolve_agent_async=resolve_agent_async),
        chat_sessions=sessions if chat_sessions is None else chat_sessions,
        chat_loop=loop,
        chat_run_manager=ChatRunManager(),
        tools=SimpleNamespace(list_tools=lambda: list(_TOOLS)),
    )
    curated = librarian_running if librarian_running is not None else set()

    async def wait_for_pass(agent_id: str) -> None:
        if librarian_wait is not None:
            await librarian_wait(agent_id)

    service = ReflectionService(
        cast("Any", runtime),
        librarian_running=curated.__contains__,
        librarian_wait=wait_for_pass,
    )
    return service, sessions, loop


def _counters(sessions: _FakeSessions, session_id: str = "s1") -> dict[str, int]:
    raw = cast("dict[str, int]", sessions.metadata[session_id][REFLECTION_COUNTERS_META_KEY])
    return {
        "turns_since_memory_review": raw["turns_since_memory_review"],
        "iterations_since_skill_review": raw["iterations_since_skill_review"],
    }


def _counter_generation(sessions: _FakeSessions, session_id: str = "s1") -> int:
    raw = cast("dict[str, int]", sessions.metadata[session_id][REFLECTION_COUNTERS_META_KEY])
    return raw[COUNTER_GENERATION_KEY]


def _identity_agent(
    *,
    memory_prompt_mode: str = "agent_user",
    tool_access: ToolAccess | None = None,
    project_memory_enabled: bool = False,
) -> Any:
    return SimpleNamespace(
        id="main",
        name="Main Agent",
        workspace="/data/workspace-main",
        memory_prompt_mode=memory_prompt_mode,
        project_memory_enabled=project_memory_enabled,
        tool_access=tool_access or ToolAccess(),
    )


def _without(*, memory: bool = False, skill_manage: bool = False, skill: bool = False) -> Any:
    """An identity Agent that cannot call the named learning Tools."""
    denied = tuple(
        name for name, missing in (("skill", skill), ("skill_manage", skill_manage)) if missing
    )
    return _identity_agent(
        memory_prompt_mode="off" if memory else "agent_user",
        tool_access=ToolAccess(denied=denied),
    )


async def _drain(service: ReflectionService) -> None:
    while service._background_tasks:
        await asyncio.gather(*list(service._background_tasks))


async def _account_during_review(
    service: ReflectionService, run: _FakeRun, *, outcome: str = "success"
) -> None:
    """Account one Run end while an earlier review of the same Agent still runs."""
    running = set(service._background_tasks)
    service.notify_run_end(cast("Any", run), _identity_agent(), internal=False, outcome=outcome)
    await asyncio.gather(*(service._background_tasks - running))


@pytest.mark.asyncio
async def test_aclose_cancels_and_drains_background_reflection_tasks() -> None:
    service, _sessions, _loop = _make_service()
    started = asyncio.Event()

    async def blocking_review() -> None:
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(blocking_review())
    service._background_tasks.add(task)
    service._agents_in_review.add("main")
    await started.wait()

    await service.aclose()

    assert task.cancelled()
    assert service._background_tasks == set()
    assert service._agents_in_review == set()
    service.notify_run_end(
        cast("Any", _FakeRun()),
        _identity_agent(),
        internal=False,
        outcome="success",
    )
    assert service._background_tasks == set()


@pytest.mark.asyncio
async def test_run_end_accounting_writes_metadata_off_the_event_loop() -> None:
    service, sessions, _loop = _make_service()

    service.notify_run_end(
        cast("Any", _FakeRun()), _identity_agent(), internal=False, outcome="success"
    )
    await _drain(service)

    # The Session write may wait for a busy writer, so it must not block the loop.
    assert _counters(sessions)["turns_since_memory_review"] == 1
    assert sessions.mutation_threads
    assert threading.get_ident() not in sessions.mutation_threads


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reset_tool", "expected"),
    [("memory", (1, 10)), ("skill_manage", (2, 7))],
)
async def test_run_end_resets_do_not_erase_later_run_activity(
    monkeypatch: pytest.MonkeyPatch, reset_tool: str, expected: tuple[int, int]
) -> None:
    service, sessions, _loop = _make_service(
        memory_turn_interval=100, skill_model_step_interval=100
    )
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    calls = 0

    async def delayed_worker(function: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            first_started.set()
            await release_first.wait()
        return function(*args, **kwargs)

    monkeypatch.setattr(
        reflection_module, "_REFLECTION_WORKERS", SimpleNamespace(run=delayed_worker)
    )
    service.notify_run_end(
        cast("Any", _FakeRun(iteration_count=3, tool_call_names={reset_tool})),
        _identity_agent(),
        internal=False,
        outcome="success",
    )
    await first_started.wait()
    service.notify_run_end(
        cast("Any", _FakeRun(iteration_count=7)),
        _identity_agent(),
        internal=False,
        outcome="success",
    )
    # Give the second notification its turn while the first worker is blocked.
    await asyncio.sleep(0)
    release_first.set()
    await _drain(service)

    assert _counters(sessions) == {
        "turns_since_memory_review": expected[0],
        "iterations_since_skill_review": expected[1],
    }


# --- notify_run_end inline gates ---------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("service_options", "run", "agent", "internal", "outcome"),
    [
        pytest.param({}, {}, _identity_agent(), True, "success", id="internal-run"),
        pytest.param({}, {"iteration_count": 3}, _identity_agent(), False, "error", id="failed"),
        pytest.param(
            {},
            {"cancel_reason": "shutdown", "iteration_count": 3},
            _identity_agent(),
            False,
            "cancelled",
            id="shutdown-cancel",
        ),
        pytest.param(
            {},
            {"cancel_reason": "user", "iteration_count": 0},
            _identity_agent(),
            False,
            "cancelled",
            id="user-cancel-before-any-model-step",
        ),
        pytest.param(
            {},
            {},
            SimpleNamespace(id="builder", workspace=""),
            False,
            "success",
            id="config-agent-without-workspace",
        ),
        pytest.param(
            {"memory_turn_interval": 1, "skill_model_step_interval": 1},
            {"iteration_count": 20, "tool_call_names": {"memory", "skill_manage"}},
            _without(memory=True, skill_manage=True),
            False,
            "success",
            id="agent-without-learning-tools",
        ),
        pytest.param(
            {"enabled": False}, {}, _identity_agent(), False, "success", id="reflection-disabled"
        ),
    ],
)
async def test_run_ends_that_do_not_count_write_nothing(
    service_options: dict[str, Any],
    run: dict[str, Any],
    agent: Any,
    internal: bool,
    outcome: str,
) -> None:
    service, sessions, loop = _make_service(**service_options)

    service.notify_run_end(cast("Any", _FakeRun(**run)), agent, internal=internal, outcome=outcome)
    await _drain(service)

    assert sessions.metadata == {}
    assert loop.started == []


# --- cadence accounting -------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", [{"is_subagent_session": True}, {"ephemeral": True}])
async def test_subagent_and_ephemeral_sessions_are_excluded(metadata: dict[str, Any]) -> None:
    service, sessions, loop = _make_service(memory_turn_interval=1)
    sessions.metadata["s1"] = dict(metadata)

    service.notify_run_end(
        cast("Any", _FakeRun()), _identity_agent(), internal=False, outcome="success"
    )
    await _drain(service)

    assert sessions.metadata["s1"] == metadata
    assert loop.started == []


_REVIEWS: dict[str, tuple[tuple[str, ...], RunKind]] = {
    "memory": (MEMORY_REFLECTION_TOOL_RESTRICTION, RunKind.MEMORY_REFLECTION),
    "skill": (SKILL_REFLECTION_TOOL_RESTRICTION, RunKind.SKILL_REFLECTION),
    "combined": (REFLECTION_TOOL_RESTRICTION, RunKind.REFLECTION),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("intervals", "counters", "run", "outcome", "expected", "brief"),
    [
        pytest.param(
            (3, 10), None, {"iteration_count": 4}, "success", (1, 4), None, id="below-thresholds"
        ),
        pytest.param(
            None,
            (2, 4),
            {"iteration_count": 3, "tool_call_names": {"memory"}},
            "success",
            (0, 4),
            None,
            id="disabled-memory-write-resets-only-memory",
        ),
        # Turns reset (memory reviewed); Iterations keep accumulating (skill not due).
        pytest.param(
            (2, 100),
            (1, 5),
            {"iteration_count": 2},
            "success",
            (0, 7),
            "memory",
            id="memory-due",
        ),
        pytest.param(
            (100, 5),
            None,
            {"iteration_count": 6},
            "success",
            (1, 0),
            "skill",
            id="skill-due",
        ),
        pytest.param(
            (1, 1), None, {"iteration_count": 3}, "success", (0, 0), "combined", id="both-due"
        ),
        pytest.param(
            (2, 5),
            (1, 3),
            {"cancel_reason": "user", "iteration_count": 2},
            "cancelled",
            (0, 0),
            "combined",
            id="user-cancel-after-a-model-step-counts",
        ),
        # A memory or skill_manage call resets its own dimension without counting
        # the Run for it, even when the Run later fails.
        pytest.param(
            (3, 100),
            (2, 4),
            {"iteration_count": 3, "tool_call_names": {"memory", "read"}},
            "success",
            (0, 7),
            None,
            id="memory-call-resets-memory",
        ),
        pytest.param(
            (5, 100),
            (2, 4),
            {
                "iteration_count": 3,
                "tool_call_names": {"memory"},
                "memory_write_called": False,
            },
            "success",
            (3, 7),
            None,
            id="read-only-memory-call-does-not-reset-memory",
        ),
        pytest.param(
            (3, 10),
            (2, 4),
            {"iteration_count": 3, "tool_call_names": {"memory"}},
            "error",
            (0, 4),
            None,
            id="memory-call-in-failed-run-resets-memory",
        ),
        pytest.param(
            (1, 3),
            None,
            {"iteration_count": 3, "tool_call_names": {"memory"}},
            "success",
            (0, 0),
            "skill",
            id="memory-call-leaves-only-skill-due",
        ),
        pytest.param(
            (100, 10),
            (2, 9),
            {"iteration_count": 3, "tool_call_names": {"skill_manage", "read"}},
            "success",
            (3, 0),
            None,
            id="skill-call-resets-skill",
        ),
        pytest.param(
            (3, 10),
            (2, 9),
            {"iteration_count": 3, "tool_call_names": {"skill_manage"}},
            "error",
            (2, 0),
            None,
            id="skill-call-in-failed-run-resets-skill",
        ),
        pytest.param(
            (1, 100),
            (0, 90),
            {"iteration_count": 3, "tool_call_names": {"skill_manage"}},
            "success",
            (0, 0),
            "memory",
            id="skill-call-leaves-only-memory-due",
        ),
    ],
)
async def test_run_end_accounting_follows_the_review_cadence(
    intervals: tuple[int, int] | None,
    counters: tuple[int, int] | None,
    run: dict[str, Any],
    outcome: str,
    expected: tuple[int, int],
    brief: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    if intervals is None:
        service, sessions, loop = _make_service(enabled=False)
    else:
        service, sessions, loop = _make_service(
            memory_turn_interval=intervals[0], skill_model_step_interval=intervals[1]
        )
    caplog.set_level(logging.DEBUG, logger="vbot.automation.reflection")
    loop.final_content = "Saved: the user's partner is called model-output-sentinel."
    if counters is not None:
        sessions.metadata["s1"] = {
            REFLECTION_COUNTERS_META_KEY: {
                "turns_since_memory_review": counters[0],
                "iterations_since_skill_review": counters[1],
                "future_field": {"value": 7},
            }
        }

    service.notify_run_end(
        cast("Any", _FakeRun(**run)), _identity_agent(), internal=False, outcome=outcome
    )
    await _drain(service)

    assert _counters(sessions) == {
        "turns_since_memory_review": expected[0],
        "iterations_since_skill_review": expected[1],
    }
    if counters is not None:
        assert sessions.metadata["s1"][REFLECTION_COUNTERS_META_KEY]["future_field"] == {"value": 7}
    if brief is None:
        assert loop.started == []
        return
    [review] = loop.started
    tool_restriction, run_kind = _REVIEWS[brief]
    assert review["message"] == reflection_brief(service._runtime.storage, cast("Any", brief))
    assert review["tool_restriction"] == tool_restriction
    assert review["run_kind"] is run_kind
    # The review is an internal Run in a fork of the reviewed Session.
    assert review["internal"] is True
    assert review["session_id"] == "fork-1"
    assert "tool_grants" not in review
    # The review's closing summary is Model output, which never enters the log.
    assert "model-output-sentinel" not in caplog.text
    assert [record.levelno for record in caplog.records].count(logging.INFO) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent", "intervals", "counters", "run", "expected", "scope"),
    [
        # Without Memory the turns counter is frozen: neither counted nor reset.
        pytest.param(
            _without(memory=True),
            (1, 3),
            (5, 1),
            {"iteration_count": 3, "tool_call_names": {"memory"}},
            (5, 0),
            "skill",
            id="memory-unavailable",
        ),
        pytest.param(
            _identity_agent(
                memory_prompt_mode="off",
                project_memory_enabled=True,
                tool_access=ToolAccess(denied=("skill_manage",)),
            ),
            (1, 1),
            (1, 5),
            {"iteration_count": 3},
            (0, 5),
            "memory",
            id="project-memory-only",
        ),
        pytest.param(
            _identity_agent(
                memory_prompt_mode="off",
                project_memory_enabled=True,
                tool_access=ToolAccess(denied=("memory", "skill_manage")),
            ),
            (1, 1),
            (1, 5),
            {"iteration_count": 3},
            (1, 5),
            None,
            id="project-memory-tool-denied",
        ),
        pytest.param(
            _without(skill_manage=True),
            (2, 1),
            (1, 5),
            {"iteration_count": 3, "tool_call_names": {"skill_manage"}},
            (0, 5),
            "memory",
            id="skill-manage-unavailable",
        ),
        pytest.param(
            _without(skill=True),
            (100, 1),
            (1, 5),
            {"iteration_count": 3},
            (2, 5),
            None,
            id="skill-unavailable",
        ),
        # The built-in Librarian can call skill and skill_manage but is never reviewed.
        pytest.param(
            SimpleNamespace(
                **{
                    **vars(_without(memory=True)),
                    "id": "librarian",
                    "builtin": "librarian",
                    "tool_access": ToolAccess(mode="selected", allowed=("skill", "skill_manage")),
                }
            ),
            (1, 1),
            (1, 5),
            {"iteration_count": 3, "tool_call_names": {"skill_manage"}},
            (1, 5),
            None,
            id="librarian",
        ),
        # The Live Agents are built in as well and never reviewed.
        pytest.param(
            SimpleNamespace(
                **{
                    **vars(_without(memory=True)),
                    "id": "live-backend",
                    "builtin": "live_backend",
                    "tool_access": ToolAccess(mode="selected", allowed=("skill", "skill_manage")),
                }
            ),
            (1, 1),
            (1, 5),
            {"iteration_count": 3, "tool_call_names": {"skill_manage"}},
            (1, 5),
            None,
            id="live-agent",
        ),
    ],
)
async def test_unavailable_dimension_is_neither_counted_nor_reviewed(
    agent: Any,
    intervals: tuple[int, int],
    counters: tuple[int, int],
    run: dict[str, Any],
    expected: tuple[int, int],
    scope: str | None,
) -> None:
    service, sessions, loop = _make_service(
        memory_turn_interval=intervals[0], skill_model_step_interval=intervals[1], agent=agent
    )
    sessions.metadata["s1"] = {
        REFLECTION_COUNTERS_META_KEY: {
            "turns_since_memory_review": counters[0],
            "iterations_since_skill_review": counters[1],
        }
    }

    service.notify_run_end(cast("Any", _FakeRun(**run)), agent, internal=False, outcome="success")
    await _drain(service)

    assert _counters(sessions) == {
        "turns_since_memory_review": expected[0],
        "iterations_since_skill_review": expected[1],
    }
    assert [review["tool_restriction"] for review in loop.started] == (
        [] if scope is None else [_REVIEWS[scope][0]]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("review_agent", "expected", "scope"),
    [
        pytest.param(_without(skill_manage=True), (0, 3), "memory", id="narrowed-to-memory"),
        pytest.param(_without(memory=True, skill=True), (1, 3), None, id="nothing-callable"),
    ],
)
async def test_background_review_follows_tool_access_when_it_starts(
    review_agent: Any,
    expected: tuple[int, int],
    scope: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Both dimensions are due at the Run end, but Tool access changed before
    # the review resolved its Agent.
    service, sessions, loop = _make_service(
        memory_turn_interval=1, skill_model_step_interval=1, agent=review_agent
    )

    service.notify_run_end(
        cast("Any", _FakeRun(iteration_count=3)),
        _identity_agent(),
        internal=False,
        outcome="success",
    )
    await _drain(service)

    # Only the dimensions actually reviewed consume their counts.
    assert _counters(sessions) == {
        "turns_since_memory_review": expected[0],
        "iterations_since_skill_review": expected[1],
    }
    assert [review["tool_restriction"] for review in loop.started] == (
        [] if scope is None else [_REVIEWS[scope][0]]
    )
    assert "main" not in service._agents_in_review
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
async def test_review_fork_leaves_source_bindings_and_run_kinds_behind(tmp_path: Path) -> None:
    sessions = ChatSessionManager(tmp_path)
    try:
        service, _fake, loop = _make_service(chat_sessions=sessions)
        source = sessions.create("main", session_id="s1")
        source.append(ChatMessage.user("Plan the parser refactor"))
        bindings = {
            "source_channel_id": "telegram-main",
            "platform": "telegram",
            "platform_conv_id": "chat-1",
            "last_reply_target": {"chat_id": "chat-1"},
            "is_subagent_session": True,
            "subagent_parent": {
                "id": "sub_work",
                "agent_id": "lead",
                "session_id": "lead-session",
                "run_id": "lead-run",
                "tool_call_id": "call-1",
                "tool_call_index": 0,
                "project_id": None,
            },
            REFLECTION_COUNTERS_META_KEY: {
                "turns_since_memory_review": 3,
                "iterations_since_skill_review": 4,
                COUNTER_GENERATION_KEY: 1,
            },
        }
        sessions.set_metadata(source.address, {"title": "Refactor plan", **bindings})
        await admit_run(sessions, source.address, RunKind.CHANNEL)

        result = await service.run_review("main", "s1", review_scope="memory")

        fork = SessionAddress(project_id=None, agent_id="main", session_id=result.session_id)
        metadata = sessions.get_metadata(fork)
        # The fork keeps the reviewed history but none of the source's bindings.
        assert not bindings.keys() & metadata.keys()
        assert metadata["title"] == "Main Agent: Refactor plan"
        assert metadata["run_kinds"] == ["memory_reflection"]
        assert metadata["fork_source"]["session_id"] == "s1"
        assert sessions.get(fork).load_active() == source.load_active()
        assert loop.started[0]["session_id"] == result.session_id
        assert loop.started[0]["run_kind"] is RunKind.MEMORY_REFLECTION
        source_metadata = sessions.get_metadata(source.address)
        assert {key: source_metadata.get(key) for key in bindings} == bindings
        assert source_metadata["run_kinds"] == ["channel"]
    finally:
        sessions.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
@pytest.mark.parametrize("transition", ["before-accounting", "after-fork"])
async def test_background_review_keeps_counters_in_its_original_session_generation(
    tmp_path: Path, transition: str
) -> None:
    sessions = ChatSessionManager(tmp_path)
    service, _, loop = _make_service(chat_sessions=sessions, memory_turn_interval=1)
    loop.wait_gate = asyncio.Event()
    source = sessions.create("main", session_id="s1")
    old_run = _FakeRun(expected_session_generation_id=source.generation_id)
    replacement_counts = {
        "turns_since_memory_review": 4,
        "iterations_since_skill_review": 3,
        COUNTER_GENERATION_KEY: 0,
    }

    async def replace() -> None:
        await sessions.archive(source.address)
        await sessions.create_async(
            "main", session_id="s1", metadata={REFLECTION_COUNTERS_META_KEY: replacement_counts}
        )

    try:
        if transition == "before-accounting":
            await replace()
        service.notify_run_end(
            cast("Any", old_run), _identity_agent(), internal=False, outcome="success"
        )
        if transition == "after-fork":
            await asyncio.wait_for(loop.run_started.wait(), timeout=5)
            await replace()
        loop.wait_gate.set()
        await _drain(service)
        assert len(loop.started) == int(transition == "after-fork")
        assert (
            await sessions.metadata_value_async(source.address, REFLECTION_COUNTERS_META_KEY)
            == replacement_counts
        )
    finally:
        loop.wait_gate.set()
        await service.aclose()
        sessions.close()


@pytest.mark.asyncio
async def test_in_flight_guard_skips_review_but_keeps_counters() -> None:
    service, sessions, loop = _make_service(memory_turn_interval=1)
    service._agents_in_review.add("main")

    service.notify_run_end(
        cast("Any", _FakeRun()), _identity_agent(), internal=False, outcome="success"
    )
    await _drain(service)

    # The due counter is preserved so the next run end retries the review.
    assert _counters(sessions) == {
        "turns_since_memory_review": 1,
        "iterations_since_skill_review": 0,
    }
    assert loop.started == []


@pytest.mark.asyncio
async def test_skill_review_waits_while_a_librarian_pass_curates_the_skills() -> None:
    curated = {"main"}
    service, sessions, loop = _make_service(
        memory_turn_interval=1, skill_model_step_interval=1, librarian_running=curated
    )

    service.notify_run_end(
        cast("Any", _FakeRun(iteration_count=2)),
        _identity_agent(),
        internal=False,
        outcome="success",
    )
    await _drain(service)

    # Only Memory is reviewed; the Skill counts stay due for the next Run end.
    assert [review["run_kind"] for review in loop.started] == [RunKind.MEMORY_REFLECTION]
    assert _counters(sessions) == {
        "turns_since_memory_review": 0,
        "iterations_since_skill_review": 2,
    }
    curated.clear()
    service.notify_run_end(
        cast("Any", _FakeRun(iteration_count=1)),
        _identity_agent(),
        internal=False,
        outcome="success",
    )
    await _drain(service)

    assert loop.started[-1]["run_kind"] is RunKind.REFLECTION
    assert _counters(sessions)["iterations_since_skill_review"] == 0


@pytest.mark.asyncio
async def test_failed_review_releases_guard_and_keeps_cycle_due_for_next_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, sessions, loop = _make_service(memory_turn_interval=1)
    loop.raise_on_start = RuntimeError("provider down")

    service.notify_run_end(
        cast("Any", _FakeRun()), _identity_agent(), internal=False, outcome="success"
    )
    await _drain(service)

    assert "main" not in service._agents_in_review
    assert _counters(sessions)["turns_since_memory_review"] == 1
    assert any(
        "Reflection review failed" in record.getMessage()
        for record in caplog.records
        if record.name == "vbot.automation.reflection"
    )

    loop.raise_on_start = None
    service.notify_run_end(
        cast("Any", _FakeRun()), _identity_agent(), internal=False, outcome="success"
    )
    await _drain(service)

    assert len(loop.started) == 1
    assert _counters(sessions)["turns_since_memory_review"] == 0


@pytest.mark.asyncio
async def test_successful_review_preserves_activity_recorded_while_it_runs() -> None:
    service, sessions, loop = _make_service(memory_turn_interval=1)
    loop.wait_gate = asyncio.Event()

    service.notify_run_end(
        cast("Any", _FakeRun()), _identity_agent(), internal=False, outcome="success"
    )
    await loop.run_started.wait()

    await _account_during_review(service, _FakeRun())
    assert _counters(sessions)["turns_since_memory_review"] == 2

    loop.wait_gate.set()
    await _drain(service)

    assert _counters(sessions)["turns_since_memory_review"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("manual_finishes_first", [True, False])
async def test_overlapping_reviews_consume_their_shared_activity_only_once(
    manual_finishes_first: bool,
) -> None:
    service, sessions, loop = _make_service(memory_turn_interval=1)
    automatic_gate = asyncio.Event()
    loop.wait_gate = automatic_gate

    service.notify_run_end(
        cast("Any", _FakeRun()), _identity_agent(), internal=False, outcome="success"
    )
    await loop.run_started.wait()

    manual_gate = asyncio.Event()
    loop.wait_gate = manual_gate
    loop.run_started.clear()
    manual = asyncio.create_task(service.run_review("main", "s1", consume_counters=True))
    await loop.run_started.wait()
    await _account_during_review(service, _FakeRun())
    assert _counters(sessions)["turns_since_memory_review"] == 2

    if manual_finishes_first:
        manual_gate.set()
        await manual
    else:
        automatic_gate.set()
        await _drain(service)
    manual_gate.set()
    automatic_gate.set()
    await manual
    await _drain(service)

    assert _counters(sessions)["turns_since_memory_review"] == 1
    assert _counter_generation(sessions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "counter"),
    [
        ("memory", "turns_since_memory_review"),
        ("skill_manage", "iterations_since_skill_review"),
    ],
)
async def test_tool_reset_during_review_preserves_activity_after_reset(
    tool_name: str, counter: str
) -> None:
    service, sessions, loop = _make_service(memory_turn_interval=1, skill_model_step_interval=1)
    loop.wait_gate = asyncio.Event()
    service.notify_run_end(
        cast("Any", _FakeRun(iteration_count=1)),
        _identity_agent(),
        internal=False,
        outcome="success",
    )
    await loop.run_started.wait()

    await _account_during_review(service, _FakeRun(tool_call_names={tool_name}), outcome="failed")
    assert _counters(sessions)[counter] == 0
    await _account_during_review(service, _FakeRun(iteration_count=1))
    assert _counters(sessions)[counter] == 1

    loop.wait_gate.set()
    await _drain(service)

    assert _counters(sessions)[counter] == 1


# --- run_review orchestration --------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["memory", "skill", "combined"])
async def test_manual_review_coordinates_skill_writes_with_librarian(
    scope: ReflectionScope,
) -> None:
    pass_finished = asyncio.Event()
    waiting = asyncio.Event()

    async def wait_for_pass(_agent_id: str) -> None:
        waiting.set()
        await pass_finished.wait()

    service, sessions, loop = _make_service(
        librarian_running={"main"}, librarian_wait=wait_for_pass
    )
    review = asyncio.create_task(service.run_review("main", "s1", review_scope=scope))
    if scope != "memory":
        await waiting.wait()
        assert service.reviewing("main")
        assert sessions.forks == []
        assert loop.started == []
        pass_finished.set()
    result = await review
    assert result.scope == scope
    assert len(loop.started) == 1
    assert not service.reviewing("main")
    assert waiting.is_set() is (scope != "memory")


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
async def test_retry_preserves_the_review_fork_scope_and_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    agent = _identity_agent()
    curated = {"main"}
    service, _, loop = _make_service(chat_sessions=sessions, agent=agent, librarian_running=curated)
    manager = service._runtime.chat_run_manager
    finish = asyncio.Event()

    async def execute(_run: Run) -> None:
        await finish.wait()

    async def start_run(agent_id: str, content: str, **kwargs: Any) -> Run:
        loop.started.append(kwargs)
        return await manager.start(SessionAddress(None, agent_id, kwargs["session_id"]), execute)

    monkeypatch.setattr(loop, "start_run", start_run)
    try:
        source = sessions.create("main", session_id="s1")
        kind = RunKind.SKILL_REFLECTION
        fork = await sessions.fork(source.address, run_kind=kind)
        assert fork.generation_id is not None
        generation = fork.generation_id
        settle_run(sessions, fork.address, "failed-review", status="failed", run_kind=kind.value)
        counters = {"turns_since_memory_review": 2, "iterations_since_skill_review": 9}
        sessions.set_metadata(source.address, {REFLECTION_COUNTERS_META_KEY: counters})

        async def retry() -> Run:
            return await service.retry_review(
                fork.address,
                generation_id=generation,
                run_id="failed-review",
                run_kind=kind,
                message="Retry sentinel",
            )

        with pytest.raises(ReflectionUnavailableError):
            await retry()
        curated.clear()
        agent.tool_access = _without(skill_manage=True).tool_access
        with pytest.raises(ReflectionUnavailableError):
            await retry()
        assert not loop.started
        agent.tool_access = ToolAccess()
        run = await retry()
        assert service.reviewing("main")
        with pytest.raises(ReflectionUnavailableError):
            await retry()
        with pytest.raises(ReflectionUnavailableError):
            await service.run_review("main", source.id, review_scope="skill")
        [start] = loop.started
        assert start["session_id"] == fork.id
        assert start["expected_session_generation_id"] == generation
        assert start["retry_of"] == "failed-review"
        assert start["source_session_id"] == source.id
        assert start["run_kind"] is kind
        assert start["internal"] and not start["contributes_to_agent_activity"]
        assert start["tool_restriction"] == SKILL_REFLECTION_TOOL_RESTRICTION
        assert start["tool_denial_resolver"]("memory")
        finish.set()
        await run.wait()
        assert not service.reviewing("main")
        assert sessions.get_metadata(source.address)[REFLECTION_COUNTERS_META_KEY] == counters
    finally:
        finish.set()
        await manager.aclose()
        sessions.close()


@pytest.mark.asyncio
async def test_cancelled_manual_review_releases_its_wait_without_forking() -> None:
    waiting = asyncio.Event()
    pass_finished = asyncio.Event()

    async def wait_for_pass(_agent_id: str) -> None:
        waiting.set()
        await pass_finished.wait()

    service, sessions, loop = _make_service(librarian_wait=wait_for_pass)
    review = asyncio.create_task(service.run_review("main", "s1"))
    await waiting.wait()
    review.cancel()
    with pytest.raises(asyncio.CancelledError):
        await review
    assert not service.reviewing("main")
    assert sessions.forks == []
    assert loop.started == []
    assert not pass_finished.is_set()
    pass_finished.set()
    await service.run_review("main", "s1")
    assert len(loop.started) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["admission", "running", "repeated_cancel", "shutdown"])
async def test_cancelled_review_drains_its_run_before_releasing_skill_ownership(
    phase: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, sessions, loop = _make_service(memory_turn_interval=1, skill_model_step_interval=1)
    manager = ChatRunManager()
    cast(Any, service._runtime).chat_run_manager = manager
    admitting = asyncio.Event()
    admitted = asyncio.Event()
    cleanup_started = asyncio.Event()
    cleanup_finished = asyncio.Event()
    started: list[Run] = []

    async def execute(run: Run) -> Any:
        admitted.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup_started.set()
            await cleanup_finished.wait()

    async def start_run(agent_id: str, content: str, **kwargs: Any) -> Run:
        admitting.set()
        if phase == "admission":
            await asyncio.Event().wait()
        run = await manager.start(
            SessionAddress(kwargs.get("project_id"), agent_id, kwargs["session_id"]), execute
        )
        started.append(run)
        return run

    monkeypatch.setattr(loop, "start_run", start_run)
    closing: asyncio.Task[None] | None = None
    review: asyncio.Task[Any]
    if phase == "shutdown":
        service.notify_run_end(
            cast(Any, _FakeRun(iteration_count=1)),
            _identity_agent(),
            internal=False,
            outcome="success",
        )
        review = next(iter(service._background_tasks))
    else:
        review = asyncio.create_task(service.run_review("main", "s1", review_scope="skill"))
    try:
        await admitting.wait()
        if phase == "admission":
            review.cancel()
            with pytest.raises(asyncio.CancelledError):
                await review
            assert not started
            assert not manager.active_runs()
            assert not service.reviewing("main")
            return
        await admitted.wait()
        if phase == "shutdown":
            # Runtime withdraws readiness before closing Reflection.
            del cast(Any, service._runtime).chat_run_manager
            closing = asyncio.create_task(service.aclose())
        else:
            review.cancel()
        await cleanup_started.wait()
        assert service.reviewing("main")
        assert not review.done()
        if phase == "repeated_cancel":
            review.cancel()
            await asyncio.sleep(0)
            assert not review.done()
        if phase != "shutdown":
            successor = asyncio.create_task(service.run_review("main", "s2", review_scope="skill"))
            await asyncio.sleep(0)
            assert len(sessions.forks) == 1
            successor.cancel()
            with pytest.raises(asyncio.CancelledError):
                await successor
        cleanup_finished.set()
        if closing is not None:
            await closing
        with pytest.raises(asyncio.CancelledError):
            await review
        assert not manager.active_runs()
        assert not service.reviewing("main")
        assert started[0].cancel_reason == ("shutdown" if phase == "shutdown" else "user")
    finally:
        cleanup_finished.set()
        review.cancel()
        await asyncio.gather(review, return_exceptions=True)
        if closing is not None:
            await closing
        await manager.aclose()


@pytest.mark.asyncio
async def test_run_review_reports_fork_before_run_and_returns_summary() -> None:
    service, sessions, loop = _make_service()
    loop.final_content = "Patched the deploy skill."
    fork_seen_before_run: list[tuple[str, int]] = []

    result = await service.run_review(
        "main",
        "s1",
        focus="skills",
        on_fork_created=lambda fork_id: fork_seen_before_run.append((fork_id, len(loop.started))),
    )

    # The callback fired with the fork id while no review run existed yet.
    assert fork_seen_before_run == [("fork-1", 0)]
    assert (result.session_id, result.scope) == ("fork-1", "combined")
    assert result.summary == "Patched the deploy skill."
    assert sessions.titles == [("fork-1", "Main Agent")]
    assert loop.started[0]["message"] == reflection_brief(
        service._runtime.storage, "combined", focus="skills"
    )
    assert loop.started[0]["reply_surface"] is None
    assert "tool_grants" not in loop.started[0]
    # Like every Run of the Agent, a review runs under Chat's own iteration limit.
    assert "max_tool_iterations" not in loop.started[0]
    assert loop.started[0]["run_kind"] is RunKind.REFLECTION
    assert loop.started[0]["contributes_to_agent_activity"] is False
    # The review Run carries the Session it examines for accessor attribution.
    assert loop.started[0]["source_session_id"] == "s1"
    assert sessions.metadata["fork-1"]["run_kinds"] == ["reflection"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent", "requested", "scope"),
    [
        pytest.param(_without(memory=True), "combined", "skill", id="combined-without-memory"),
        pytest.param(
            _without(skill_manage=True), "combined", "memory", id="combined-without-skill-manage"
        ),
        pytest.param(_without(memory=True), "skill", "skill", id="skill-without-memory"),
        pytest.param(_without(skill=True), "skill", None, id="skill-without-skill"),
        pytest.param(
            _without(memory=True, skill_manage=True), "combined", None, id="nothing-callable"
        ),
        pytest.param(
            SimpleNamespace(**{**vars(_identity_agent()), "workspace": ""}),
            "combined",
            None,
            id="config-agent",
        ),
    ],
)
async def test_run_review_narrows_to_the_callable_scope_or_refuses_before_forking(
    agent: Any, requested: str, scope: str | None
) -> None:
    service, sessions, loop = _make_service(agent=agent)

    if scope is None:
        with pytest.raises(ReflectionUnavailableError):
            await service.run_review("main", "s1", review_scope=cast("Any", requested))
        assert (sessions.forks, loop.started) == ([], [])
        return
    result = await service.run_review("main", "s1", review_scope=cast("Any", requested))

    assert result.scope == scope
    [review] = loop.started
    tool_restriction, run_kind = _REVIEWS[scope]
    assert review["tool_restriction"] == tool_restriction
    assert review["run_kind"] is run_kind
    assert review["message"] == reflection_brief(service._runtime.storage, cast("Any", scope))


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["memory", "skill", "combined"])
async def test_review_run_names_and_reaches_only_the_tools_of_its_scope(
    tmp_path: Path, scope: ReflectionScope
) -> None:
    bundled = StorageManager(data_dir=tmp_path / "data")
    service, _sessions, loop = _make_service()
    service._runtime.storage.read_prompt_fragment = bundled.read_prompt_fragment  # type: ignore[method-assign]

    await service.run_review("main", "s1", review_scope=cast("Any", scope))

    [review] = loop.started
    tools = _REVIEWS[scope][0]
    assert review["tool_restriction"] == tools
    # A review that can write Skills learns that the list marks the ones it cannot change.
    assert ("does not mark as read-only; all other Skills are read-only" in review["message"]) == (
        "skill_manage" in tools
    )
    # The brief names the scope's Tools; shared Tool-loading guidance supplies
    # the loader. Backticked identifiers are Tool names unless they are parameters
    # of those Tools or values those parameters take. ``skill_manage`` accepts ``absorbed_into``
    # without advertising it; the briefs that need it teach it.
    properties = [
        (name, schema)
        for tool in tools
        for name, schema in _TOOL_PARAMETERS[tool]["properties"].items()
    ]
    parameters = {name for name, _schema in properties}
    if "skill_manage" in tools:
        parameters.add("absorbed_into")
    values = {value for _name, schema in properties for value in schema.get("enum", ())}
    identifiers = {token for token in review["message"].split("`")[1::2] if token.isidentifier()}
    assert identifiers - parameters - values == set(tools)
    # The loader can describe permitted Tools without granting another capability.
    deny = review["tool_denial_resolver"]
    all_tools = ["read", *REFLECTION_TOOL_RESTRICTION]
    dispatched: list[str] = []

    def record(context: ToolContext, _arguments: dict[str, Any]) -> dict[str, Any]:
        dispatched.append(context.tool_name)
        return tool_success({"tool": context.tool_name})

    registry = ToolRegistry()
    register_load_tools_tool(registry)
    descriptions = {name: f"{name} definition sentinel." for name in all_tools}
    for name in all_tools:
        registry.register(name, descriptions[name], {"type": "object"}, record)
    runtime = tool_runtime(
        tmp_path / "chat",
        registry,
        [
            tool_turn(("load", "load_tools", {"names": all_tools})),
            tool_turn(*[(name, name) for name in all_tools]),
            final("done"),
        ],
        allowed_tools=all_tools,
        tool_loading={"on_demand": True, "always_loaded": []},
    )
    runtime.chat_sessions.create("coder", session_id="session-one")
    run = await build_chat_loop(runtime).start_run(
        "coder",
        review["message"],
        session_id="session-one",
        internal=True,
        run_kind=review["run_kind"],
        tool_restriction=tools,
        tool_denial_resolver=deny,
    )
    await run.wait()
    loaded, *results = tool_results(history(runtime))
    assert loaded["ok"], loaded
    for name, result in zip(all_tools, results, strict=True):
        if name in tools:
            assert descriptions[name] in loaded["data"]["content"]
            assert result == tool_success({"tool": name})
        else:
            assert descriptions[name] not in loaded["data"]["content"]
            assert result["error"]["code"] == "tool_not_allowed"
    assert sorted(dispatched) == sorted(tools)


_TOOL_PARAMETERS: dict[str, Any] = {
    "memory": MEMORY_TOOL_PARAMETERS,
    "skill": SKILL_TOOL_PARAMETERS,
    "skill_manage": SKILL_MANAGE_TOOL_PARAMETERS,
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope", "expected"),
    [("combined", (1, 2)), ("memory", (1, 14)), ("skill", (8, 2))],
)
async def test_manual_review_consumes_only_covered_activity_in_its_dimensions(
    scope: str, expected: tuple[int, int]
) -> None:
    service, sessions, loop = _make_service(memory_turn_interval=100, skill_model_step_interval=100)
    loop.wait_gate = asyncio.Event()
    sessions.metadata["s1"] = {
        "title": "kept",
        REFLECTION_COUNTERS_META_KEY: {
            "turns_since_memory_review": 7,
            "iterations_since_skill_review": 12,
        },
    }

    review = asyncio.create_task(
        service.run_review("main", "s1", review_scope=cast("Any", scope), consume_counters=True)
    )
    await loop.run_started.wait()
    await _account_during_review(service, _FakeRun(iteration_count=2))
    loop.wait_gate.set()
    await review

    assert sessions.metadata["s1"]["title"] == "kept"
    assert _counters(sessions) == {
        "turns_since_memory_review": expected[0],
        "iterations_since_skill_review": expected[1],
    }
    assert _counter_generation(sessions) == 1


@pytest.mark.parametrize("prompt", ["skill_maintenance.md", "skill", "combined", "learn"])
def test_real_skill_authoring_prompts_do_not_teach_removed_fields(
    tmp_path: Path, prompt: str
) -> None:
    bundled = StorageManager(data_dir=tmp_path / "data")
    text = (
        bundled.read_prompt_fragment(prompt)
        if prompt.endswith(".md")
        else learn_brief(bundled, None)
        if prompt == "learn"
        else reflection_brief(bundled, cast("Any", prompt))
    )

    # Retired authoring fields are not taught.
    for removed in ("file_content", "`match`"):
        assert removed not in text
    # The catalog shows origin headings, not origin tags.
    assert "origin `agent`" not in text
