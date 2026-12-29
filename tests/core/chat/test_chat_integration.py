"""The chat loop on a real Runtime: Provider wiring, the read Tool, change statistics and prompts.

These tests start the production Runtime on fake Provider resources and route its Model
requests to a recording adapter; the chat-loop behavior itself is covered by the
``test_chat_loop_*`` suites on stub runtimes.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from core.agents import LIBRARIAN_AGENT_ID, SKILL_AGENT_CREATED_AT_KEY, SKILL_AGENT_ID_KEY
from core.runs import MODEL_STEP_USAGE_EVENT, RUN_CHANGE_STATS_EVENT
from core.skills.authoring import SkillAuthoringService
from core.tools import tool_success
from core.tools.memory import MEMORY_TOOL_DESCRIPTION, MEMORY_TOOL_PARAMETERS
from tests.core.chat.chat_integration_test_support import FakeAdapter, JsonObject, StartRuntime
from tests.core.chat.chat_integration_test_support import resources_dir as resources_dir
from tests.core.chat.chat_integration_test_support import start_runtime as start_runtime
from tests.core.chat.chat_loop_support import (
    RecordingReflection,
    build_chat_loop,
    history,
    session_address,
)
from tests.core.runs.runs_test_support import RunTimelines
from tests.core.tools.scheduling_tool_support import clock_at

# These tests drive Tools of their own, beyond the shared default's working set.
ALL_TOOLS = {"mode": "all"}


def _ok_tool_handler(_context: Any, _arguments: JsonObject) -> JsonObject:
    return tool_success({"content": "ok"})


@pytest.mark.asyncio
async def test_agent_sends_message_and_persists_assistant_response(
    start_runtime: StartRuntime,
) -> None:
    adapter = FakeAdapter({"content": "assistant response", "reasoning": None, "tool_calls": None})

    async with start_runtime(adapter) as runtime:
        runtime.agents.create(
            "coder", "Coder Agent", model="fake-provider/fake-model-v1", thinking_effort="high"
        )

        assistant = await build_chat_loop(runtime).send("coder", "Hello", session_id="session-one")

        messages = history(runtime)
        assert assistant.content == "assistant response"
        assert runtime.has_provider_credentials("fake-provider") is True
        assert runtime.get_provider_credentials("fake-provider") == "test-key"
        assert [message.role for message in messages] == [
            "user",
            "note",
            "assistant",
            "run_summary",
        ]
        assert messages[0].content == "Hello"
        assert isinstance(messages[1].content, str)
        announced = runtime.chat_sessions.metadata_value(
            session_address("coder", "session-one"), "scratch_announced"
        )
        assert messages[1].id == announced["note_id"]
        assert Path(announced["own"]).as_posix() in messages[1].content
        assert messages[2].model == "fake-provider/fake-model-v1"
        assert messages[-1].iteration_count == 1
        request = adapter.requests[0]
        assert request.model_id == "fake-model-v1"
        assert (request.kwargs["thinking_effort"], request.kwargs["temperature"]) == ("high", None)
        assert [message["role"] for message in request.messages] == ["system", "user", "user"]
        # Scratch is persisted as a note and sent as a System Reminder, never as
        # another real User turn or a provider-visible note role.
        assert request.messages[1]["content"] == "Hello"
        assert messages[1].content in request.messages[2]["content"]
        assert request.messages[2]["content"].startswith("<system-reminder>")


@pytest.mark.asyncio
async def test_switching_model_during_a_tool_turn_applies_to_the_waiting_run(
    start_runtime: StartRuntime,
) -> None:
    working, release = asyncio.Event(), asyncio.Event()

    async def work(_context: Any, _arguments: JsonObject) -> JsonObject:
        working.set()
        await release.wait()
        return tool_success({"value": "from the previous Model"})

    adapter = FakeAdapter(
        [
            {"content": None, "tool_calls": [{"id": "call_1", "name": "work", "arguments": {}}]},
            {"content": "Done."},
            {"content": "Continued."},
        ]
    )
    async with start_runtime(adapter) as runtime:
        runtime.agents.create(
            "coder",
            model="fake-provider/fake-model-v1",
            thinking_effort="low",
            tool_access={"mode": "selected", "allowed": ["work"]},
        )
        runtime.tools.register("work", "Work.", {"type": "object"}, work)
        address = runtime.chat_sessions.create("coder").address
        loop = runtime.chat_loop
        active = await loop.start_run("coder", "Start.", session_id=address.session_id)
        try:
            await working.wait()
            queued = await loop.queue_run("coder", "Continue.", session_id=address.session_id)
            await runtime.chat_sessions.run_async(
                runtime.agent_resolver.remember_session_settings,
                address,
                {"model": "fake-provider/fake-model-vision", "thinking_effort": "high"},
            )
        finally:
            release.set()
            await active.wait()
        resumed = await queued.future
        await resumed.wait()

        assert [(r.model_id, r.kwargs["thinking_effort"]) for r in adapter.requests] == [
            ("fake-model-v1", "low"),
            ("fake-model-v1", "low"),
            ("fake-model-vision", "high"),
        ]
        messages = adapter.requests[-1].messages
        assert "fake-model-vision" in messages[0]["content"]
        assert any(
            m["role"] == "tool" and "from the previous Model" in m["content"] for m in messages
        )
        assert [m.model for m in history(runtime, address.session_id) if m.role == "assistant"] == [
            "fake-provider/fake-model-v1",
            "fake-provider/fake-model-v1",
            "fake-provider/fake-model-vision",
        ]


@pytest.mark.asyncio
async def test_switching_between_readable_and_encrypted_reasoning_keeps_each_routes_history(
    start_runtime: StartRuntime,
) -> None:
    async def work(_context: Any, _arguments: JsonObject) -> JsonObject:
        return tool_success({"value": "recorded result"})

    readable = "Check the intermediate value."
    signed = {"signature": "route-one-signature"}
    encrypted = {"response_output": [{"type": "reasoning", "encrypted_content": "route-two-only"}]}
    adapter = FakeAdapter(
        [
            {
                "reasoning": readable,
                "reasoning_meta": signed,
                "tool_calls": [{"id": "first", "name": "work", "arguments": {}}],
            },
            {"reasoning": "Already answered.", "content": "First answer."},
            {
                "reasoning_meta": encrypted,
                "tool_calls": [{"id": "second", "name": "work", "arguments": {}}],
            },
            {"content": "Second answer."},
            {"content": "Back on the first Model."},
            {"content": "Back on the second Model."},
        ]
    )
    first, second = "fake-provider/fake-model-v1", "fake-provider/fake-model-vision"
    async with start_runtime(adapter) as runtime:
        runtime.agents.create(
            "coder", model=first, tool_access={"mode": "selected", "allowed": ["work"]}
        )
        runtime.tools.register("work", "Work.", {"type": "object"}, work)
        address = runtime.chat_sessions.create("coder").address
        for model in (first, second, first, second):
            await runtime.chat_sessions.run_async(
                runtime.agent_resolver.update_session_overrides, address, {"model": model}
            )
            await runtime.chat_loop.send("coder", "Continue.", session_id=address.session_id)

        # Each foreign turn carries its readable work once, in the same position.
        for index in (2, 5):
            incoming = str(adapter.requests[index].messages)
            assert incoming.count(readable) == 1
            assert incoming.count("Already answered.") == 1
            answers = [m for m in adapter.requests[index].messages if m["role"] == "assistant"]
            assert answers[0]["content"] == readable
            assert answers[1]["content"] == "Already answered.\n\nFirst answer."
            assert "route-one-signature" not in incoming
        for index, own in ((4, signed), (5, encrypted)):
            messages = adapter.requests[index].messages
            assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == [
                "first",
                "second",
            ]
            assert [m["reasoning_meta"] for m in messages if "reasoning_meta" in m] == [own]
        assert "route-two-only" not in str(adapter.requests[4].messages)
        assert [m.reasoning for m in history(runtime, address.session_id) if m.tool_calls] == [
            readable,
            None,
        ]


@pytest.mark.asyncio
async def test_local_midnight_appends_one_reminder_and_preserves_the_request_prefix(
    start_runtime: StartRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = datetime(2026, 12, 5, 22, 59, tzinfo=UTC)
    after = datetime(2026, 12, 5, 23, 0, tzinfo=UTC)
    monkeypatch.setattr("core.chat.local_date.datetime", clock_at(before))
    adapter = FakeAdapter(
        [
            {
                "content": None,
                "tool_calls": [{"id": "work", "name": "finish_work", "arguments": {}}],
            },
            {"content": "Done."},
            {"content": "Later."},
            {"content": "Welcome back."},
        ]
    )

    def finish_work(_context: Any, _arguments: JsonObject) -> JsonObject:
        monkeypatch.setattr("core.chat.local_date.datetime", clock_at(after))
        return tool_success({})

    async with start_runtime(adapter) as runtime:
        runtime.storage.save_settings(
            {**runtime.storage.load_settings(), "timezone": "Europe/Berlin"}
        )
        runtime.agents.create(
            "coder",
            "Coder",
            model="fake-provider/fake-model-v1",
            tool_access={"mode": "selected", "allowed": ["finish_work"]},
        )
        runtime.tools.register("finish_work", "Finish the work.", {"type": "object"}, finish_work)
        await runtime.chat_loop.send("coder", "Start.", session_id="session-one")
        await runtime.chat_loop.send("coder", "Continue.", session_id="session-one")
        monkeypatch.setattr(
            "core.chat.local_date.datetime", clock_at(datetime(2026, 12, 9, tzinfo=UTC))
        )
        await runtime.chat_loop.send("coder", "Back.", session_id="session-one")

        requests = [
            [(m["role"], m.get("content")) for m in req.messages] for req in adapter.requests
        ]
        first, midnight, later, resumed = requests
        for earlier, newer in pairwise(requests):
            assert newer[: len(earlier)] == earlier
        system = first[0][1]
        assert isinstance(system, str) and "Europe/Berlin" in system and "2026-12-05" not in system
        notices = [
            ("user", f"<system-reminder>\nLocal date: 2026-12-{day}.\n</system-reminder>")
            for day in ("05", "06", "09")
        ]
        assert first.index(notices[0]) < first.index(("user", "Start."))
        assert midnight[-1] == notices[1] and midnight[-2][0] == "tool"
        assert [m for m in later if m in notices] == notices[:2]
        assert resumed[-2:] == [notices[2], ("user", "Back.")]
        assert [
            m.content
            for m in history(runtime)
            if m.role == "note" and str(m.content).startswith("Local date:")
        ] == [
            "Local date: 2026-12-05.",
            "Local date: 2026-12-06.",
            "Local date: 2026-12-09.",
        ]


@pytest.mark.asyncio
async def test_read_tool_batch_persists_each_result_and_counts_one_iteration_per_response(
    start_runtime: StartRuntime,
) -> None:
    adapter = FakeAdapter(
        [
            {
                "content": None,
                "reasoning": "Read both files together.",
                "tool_calls": [
                    {"id": "call_note", "name": "read", "arguments": {"path": "note.txt"}},
                    {"id": "call_missing", "name": "read", "arguments": {"path": "missing.txt"}},
                ],
            },
            {"content": "One file was missing.", "reasoning": "Compare.", "tool_calls": None},
        ]
    )

    async with start_runtime(adapter) as runtime:
        timelines = RunTimelines(runtime.chat_run_manager)
        reflection = RecordingReflection()
        agent = runtime.agents.create(
            "coder", "Coder Agent", model="fake-provider/fake-model-v1", tool_access=ALL_TOOLS
        )
        Path(agent.workspace).joinpath("note.txt").write_text("file content", encoding="utf-8")

        assistant = await build_chat_loop(runtime, reflection_service=reflection).send(
            "coder", "Read both", session_id="session-one"
        )

        messages = history(runtime)
        run = runtime.chat_run_manager.get(str(messages[-1].run_id))
        assert assistant.content == "One file was missing."
        assert [message.role for message in messages] == [
            "user",
            "note",
            "assistant",
            "tool",
            "tool",
            "assistant",
            "run_summary",
        ]
        found, missing = (json.loads(str(message.content)) for message in messages[3:5])
        assert (found["ok"], found["data"], found["error"], found["artifacts"]) == (
            True,
            {"content": "1| file content"},
            None,
            [],
        )
        assert (missing["ok"], missing["data"], missing["artifacts"]) == (False, None, [])
        assert missing["error"]["code"] == "file_not_found"
        assert "missing.txt" in missing["error"]["message"]
        # The next request replays exactly the persisted Tool results.
        assert [m["content"] for m in adapter.requests[1].messages if m["role"] == "tool"] == [
            messages[3].content,
            messages[4].content,
        ]
        # Two Tool calls in one Model response still count as one iteration.
        assert (run.iteration_count, run.tool_call_count) == (2, 2)
        assert [
            event.payload["iteration_count"]
            for event in await timelines.events(run)
            if event.type == MODEL_STEP_USAGE_EVENT
        ] == [1, 2]
        assert messages[-1].status == "completed" and messages[-1].timing is not None
        assert messages[-1].iteration_count == 2
        assert reflection.calls[0]["iteration_count"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["reply", "tool", "finalization"])
async def test_change_stats_stream_after_each_tool_round_and_match_terminal(
    start_runtime: StartRuntime, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    adapter = FakeAdapter(
        [
            {
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_write_a",
                        "name": "apply_patch",
                        "arguments": {"patch": "*** Add File: a.txt\n+one\n+two"},
                    }
                ],
            },
            {
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_write_b",
                        "name": "apply_patch",
                        "arguments": {"patch": "*** Add File: b.txt\n+x"},
                    }
                ],
            },
            {"content": "Both files written.", "tool_calls": None},
        ]
    )
    assert isinstance(adapter.response, list)
    if ending == "tool":
        adapter.response[1]["tool_calls"].append(
            {"id": "call_finish", "name": "finish", "arguments": {}}
        )
        adapter.response.pop()
    elif ending == "finalization":
        adapter.response[2:] = [
            {
                "content": None,
                "tool_calls": [
                    {"id": f"call_refused_{index}", "name": "apply_patch", "arguments": {}}
                ],
            }
            for index in range(3)
        ]

    async with start_runtime(adapter) as runtime:
        if ending == "tool":

            def finish(context: Any, _arguments: Any) -> Any:
                context.request_turn_end()
                return tool_success({"ended": True})

            runtime.tools.register("finish", "Finish the request", {"type": "object"}, finish)
        timelines = RunTimelines(runtime.chat_run_manager)
        agent = runtime.agents.create(
            "coder", "Coder Agent", model="fake-provider/fake-model-v1", tool_access=ALL_TOOLS
        )
        workspace = Path(agent.workspace)
        tracker = runtime.change_tracker
        threads: dict[str, list[int]] = {"peek_run_stats": [], "take_run_stats": []}
        for name, calls in threads.items():
            original = getattr(tracker, name)

            def recording(run_key: Any, original: Any = original, calls: list[int] = calls) -> Any:
                calls.append(threading.get_ident())
                return original(run_key)

            monkeypatch.setattr(tracker, name, recording)
        store = runtime.chat_sessions._store.execution
        stored: list[Any] = []
        record_run_changes = store.record_run_changes

        def record(address: Any, run_id: str, change_stats: Any, **kwargs: Any) -> None:
            stored.append(change_stats)
            record_run_changes(address, run_id, change_stats, **kwargs)

        monkeypatch.setattr(store, "record_run_changes", record)

        await build_chat_loop(runtime, max_tool_iterations=2).send(
            "coder", "Write files", session_id="session-one"
        )

        # Live and terminal diffs run off the Event Loop; finalization computes once.
        assert [len(calls) for calls in threads.values()] == [
            5 if ending == "finalization" else 2,
            1,
        ]
        assert threading.get_ident() not in [*threads["peek_run_stats"], *threads["take_run_stats"]]
        messages = history(runtime)
        run = runtime.chat_run_manager.get(str(messages[-1].run_id))
        live_stats = [
            event.payload["change_stats"]
            for event in await timelines.events(run)
            if event.type == RUN_CHANGE_STATS_EVENT
        ]
        a_stats = {"path": str(workspace / "a.txt"), "added": 2, "removed": 0}
        b_stats = {"path": str(workspace / "b.txt"), "added": 1, "removed": 0}
        assert live_stats == [
            {
                "files": 1,
                "added": 2,
                "removed": 0,
                "paths": [a_stats["path"]],
                "file_stats": [a_stats],
            },
            {
                "files": 2,
                "added": 3,
                "removed": 0,
                "paths": [a_stats["path"], b_stats["path"]],
                "file_stats": [a_stats, b_stats],
            },
        ]
        # Each streamed value was stored on the running Run, so a restart keeps it.
        assert stored == live_stats
        assert run.terminal_payload_extras["change_stats"] == live_stats[-1]
        assert messages[-1].change_stats == live_stats[-1]
        if ending != "reply":
            assistant = next(
                message for message in reversed(messages) if message.role == "assistant"
            )
            assert assistant.usage is not None
            assert (
                run.terminal_payload_extras["context_usage"]["tokens"]
                > assistant.usage["context_usage"]["tokens"]
            )


@pytest.mark.asyncio
async def test_a_librarian_session_works_on_the_skills_of_its_agent(
    start_runtime: StartRuntime,
) -> None:
    release = "---\nname: release\ndescription: Ship a release.\n---\n\n# Release\n"
    adapter = FakeAdapter(
        [
            {
                "content": None,
                "reasoning": None,
                "tool_calls": [
                    {
                        "id": "call_create",
                        "name": "skill_manage",
                        "arguments": {"action": "create", "name": "release", "content": release},
                    }
                ],
            },
            {"content": "Done.", "reasoning": None, "tool_calls": None},
        ]
    )

    async with start_runtime(adapter) as runtime:
        runtime.agents.create(
            "coder", "Coder Agent", model="fake-provider/fake-model-v1", tool_access=ALL_TOOLS
        )
        agents_dir = runtime.storage.data_dir / "agents"
        _write_skill(agents_dir / "coder", "triage", "Sort new bugs")
        runtime.agents.update(LIBRARIAN_AGENT_ID, model="fake-provider/fake-model-v1")
        session = runtime.chat_sessions.create(LIBRARIAN_AGENT_ID)
        runtime.chat_sessions.mutate_metadata(
            session.address,
            lambda metadata: metadata.update(
                {
                    SKILL_AGENT_ID_KEY: "coder",
                    SKILL_AGENT_CREATED_AT_KEY: runtime.agents.get("coder").created_at,
                }
            ),
        )

        await build_chat_loop(runtime).send(LIBRARIAN_AGENT_ID, "Tidy up", session_id=session.id)

        messages = history(runtime, session.id, LIBRARIAN_AGENT_ID)
        system_prompt = adapter.requests[0].messages[0]["content"]
        # The System Prompt lists the subject's own Skills, and the write lands in its home.
        assert "Your own skills:\n- triage: Sort new bugs" in system_prompt
        assert json.loads(str(messages[2].content))["ok"] is True
        home = agents_dir / "coder" / "skills"
        assert (home / "release" / "SKILL.md").is_file()
        assert not (agents_dir / LIBRARIAN_AGENT_ID / "skills").exists()
        revision = SkillAuthoringService().history(home, "release")[0]
        assert (revision.actor, revision.session_id, revision.run_id) == (
            "librarian",
            session.id,
            messages[-1].run_id,
        )


@pytest.mark.asyncio
async def test_runtime_prompt_includes_workspace_files_and_filtered_tool_skill_metadata(
    start_runtime: StartRuntime,
) -> None:
    async with start_runtime() as runtime:
        _write_skill(runtime.storage.data_dir, "agent-cli", "Delegate coding tasks")
        _write_skill(runtime.storage.data_dir, "news", "Fetch news")
        runtime.reload_skills()
        runtime.tools.register(
            "read_file", "Read a workspace file.", {"type": "object"}, _ok_tool_handler
        )
        runtime.tools.register(
            "shell", "Run a shell command.", {"type": "object"}, _ok_tool_handler
        )
        agent = runtime.agents.create(
            "coder",
            "Coder Agent",
            model="fake-provider/fake-model-v1",
            tool_access={"mode": "selected", "allowed": ["read_file"]},
            allowed_skills=["agent-cli"],
        )

        prompt = runtime.system_prompts.build_system_prompt(agent)
        tool_definitions = runtime.system_prompts.provider_tool_definitions(agent)

        assert "Soul template for integration" in prompt
        assert "Version test-version" in prompt
        # Memory files are lazy: with nothing written yet, the user scope renders its
        # heading label and the empty-scope placeholder rather than a seeded template.
        assert "# User Profile" in prompt
        assert "No entries yet." in prompt
        assert "- read_file: Read a workspace file." in prompt
        assert "- shell:" not in prompt
        assert "- agent-cli:" not in prompt
        assert "news" not in prompt
        # skill and skill_manage are ordinary Tools that this Agent's selection filters out.
        assert tool_definitions == [
            {
                "name": "memory",
                "description": MEMORY_TOOL_DESCRIPTION,
                "parameters": MEMORY_TOOL_PARAMETERS,
            },
            {
                "name": "read_file",
                "description": "Read a workspace file.",
                "parameters": {"type": "object"},
            },
        ]

        # Skill guidance and its catalog appear only with the callable skill Tool.
        agent = runtime.agents.update(
            "coder", tool_access={"mode": "selected", "allowed": ["read_file", "skill"]}
        )
        prompt = runtime.system_prompts.build_system_prompt(agent)
        assert "- agent-cli: Delegate coding tasks" in prompt
        assert "- news:" not in prompt
        assert "skill" in {
            definition["name"]
            for definition in runtime.system_prompts.provider_tool_definitions(agent)
        }


def _write_skill(data_dir: Path, name: str, description: str) -> None:
    skill_dir = data_dir / "skills" / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n# {name}\n",
        encoding="utf-8",
    )
