"""A committed checkpoint starts a new prompt epoch with refreshed pinned prompt context."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast, override

import pytest

from core.agents.temporary import TemporaryAgentConfig, TemporaryAgentRegistry
from core.chat import ChatMessage
from core.chat import _soft_compaction as soft_compaction
from core.chat._effort_epoch import EffortPin
from core.chat._prompt_block_epoch import PromptBlockPin
from core.chat._queued_input import rebuild_after_steering
from core.chat._run_permissions import PermissionInputs
from core.chat._run_state import RequestBuildInputs, _RunRequest
from core.chat._soft_compaction import RetireImages
from core.chat._tool_epoch import ToolEpochPin
from core.chat.compaction_host import ChatCompactionHost
from core.chat.content_blocks import MediaBlock
from core.chat.messages import ModelFallback, ToolCall
from core.chat.wire_shaping import PINNED_IMAGE_DELIVERY_SLOT, PINNED_IMAGE_RETIREMENT_SLOT
from core.compaction.errors import CompactionPromptChangedError
from core.extensions import ExtensionAPI, ExtensionRecord, ExtensionRegistry
from core.extensions.extensions import ExtensionDeclarations
from core.memory import MemoryPromptMode, MemoryService
from core.model_tasks import TASK_IMAGE_UNDERSTANDING
from core.projects import AgentOverrides, ProjectNotFoundError
from core.prompts import BlockCatalog, RenderedBlock
from core.prompts.pinned_context import (
    PINNED_AGENT_BODY_SLOT,
    PINNED_DYNAMIC_BLOCKS_SLOT,
    PINNED_MEMORY_FILES_SLOT,
    PINNED_SKILL_CATALOG_SLOT,
    PINNED_SOUL_CONTEXT_SLOT,
    PINNED_THINKING_EFFORT_SLOT,
    PINNED_TOOL_DEFINITIONS_SLOT,
    PINNED_WORKING_PROJECT_CONTEXT_SLOT,
    pinned_memory_files,
    pinned_skill_catalog,
    pinned_soul_context,
)
from core.runs import COMPACTION_ABORTED_EVENT, Run, RunExecutionOwner
from core.skills.skills import SkillRegistry, project_skill_origin
from core.tools import ANALYZE_IMAGE_TOOL_NAME, ToolRegistry, tool_success
from core.tools.availability import ToolAccess
from core.tools.load_tools import register_load_tools_tool
from tests.core.chat.chat_loop_compaction_test_support import (
    auto_compact,
    compact_context,
    compaction_runtime,
    run_context,
    seed_tail,
)
from tests.core.chat.chat_loop_support import (
    ClosingStubAdapter,
    StubAgent,
    StubCompactionService,
    StubProject,
    StubProjects,
    StubSkill,
    StubSkills,
    build_chat_loop,
    persisted_roles,
    session_address,
)


def _grow_skills_after_pinning(runtime: Any, loop: Any, session: Any) -> None:
    """Pin a one-Skill catalog as the first build would, then grow the registry."""
    runtime.skills = StubSkills([StubSkill("one", "One.", Path("a"))])
    pinned_skill_catalog(
        loop._dependencies,
        "coder",
        session.id,
        runtime.agents.get("coder"),
        runtime.skills,
        None,
        skill_project_id=None,
    )
    runtime.skills = StubSkills(
        [StubSkill("one", "One.", Path("a")), StubSkill("two", "Two.", Path("b"))]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [False, True], ids=["automatic", "manual"])
async def test_compaction_rescans_skills_into_the_new_epoch(tmp_path: Path, manual: bool) -> None:
    # A registry that grew since the Session was pinned is rescanned; the checkpoint,
    # the new catalog and seen-Skill set commit together.
    runtime = compaction_runtime(tmp_path, adapter=ClosingStubAdapter([]))
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    service = StubCompactionService(should_auto=True, checkpoint=seed_tail(session))
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))
    _grow_skills_after_pinning(runtime, loop, session)
    renders_before = runtime.system_prompts.render_skill_catalog_calls

    if manual:
        assert await loop.compact_session("coder", session.id) == "Context compacted."
    else:
        await auto_compact(loop, runtime.agents.get("coder"), session, usage={"input_tokens": 90})

    catalog_pin = runtime.chat_sessions.prompt_pin(session.address, PINNED_SKILL_CATALOG_SLOT)
    assert persisted_roles(session.load())[-1] == "compaction_checkpoint"
    assert runtime.system_prompts.render_skill_catalog_calls == renders_before + 1
    assert runtime.refresh_skills_for_calls == [(None, "coder")]
    assert catalog_pin is not None and catalog_pin["catalog_text"] == "catalog:2"
    assert runtime.chat_sessions.seen_skills(session.address) == frozenset({"one", "two"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("manual", "image_limit", "stale"),
    [(False, None, False), (True, None, False), (False, 2, False), (False, 2, True)],
    ids=["automatic", "manual", "new-count-limit", "stale-keeps-old-budget"],
)
async def test_compaction_image_epoch_matches_its_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manual: bool,
    image_limit: int | None,
    stale: bool,
) -> None:
    class ImageResolver:
        async def resolve_messages(self, messages, **_kwargs):
            return [
                {
                    **message,
                    "content": [
                        {
                            "type": "media",
                            "media_type": "image/png",
                            "base64": "AAAA" + block["attachment_id"],
                        }
                        if block.get("type") == "media"
                        else block
                        for block in message["content"]
                    ],
                }
                if message.get("role") == "user" and isinstance(message.get("content"), list)
                else message
                for message in messages
            ]

    def image_count(messages):
        return sum(
            block.get("type") == "media"
            for message in messages
            if isinstance(message.get("content"), list)
            for block in message["content"]
        )

    runtime = compaction_runtime(tmp_path)
    session = runtime.chat_sessions.create("coder", session_id="images")
    session.append(
        ChatMessage.user(
            [
                MediaBlock(
                    type="media",
                    attachment_id=str(index),
                    filename="image.png",
                    media_type="image/png",
                )
                for index in range(3)
            ]
        )
    )
    service = StubCompactionService(
        should_auto=True,
        checkpoint=ChatMessage.compaction_checkpoint(
            summary="Kept the image task.", projection=session.load(), compacted_token_count=8000
        ),
    )
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))
    loop._requests.media._attachment_resolver = cast(Any, ImageResolver())
    context = await run_context(
        loop, Run(run_id="image-run", agent_id="coder", session_id=session.id), session
    )
    old_budget = context.image_budget
    original = context.request_state.messages
    old_budget.record_delivered(original)
    # A body-size rejection retires one old image, even without a count limit.
    limited = old_budget.shrink(original, max_bytes=1_000_000)
    assert image_count(limited) == 2
    context.request_state = replace(context.request_state, messages=limited)
    await loop._requests.persist_image_retirement(session, old_budget)
    context.primary_target = replace(context.primary_target, max_request_images=image_limit)
    projected = []
    project = loop._compaction_runs._host.project_post_compaction_request

    async def capture_projection(**kwargs):
        checkpoint, state = await project(**kwargs)
        projected.append(state)
        if stale:
            await session.append_async(ChatMessage.user("A concurrent input"))
        return checkpoint, state

    monkeypatch.setattr(
        loop._compaction_runs._host, "project_post_compaction_request", capture_projection
    )
    if manual:
        assert await loop.compact_session("coder", session.id) == "Context compacted."
    else:
        rebuilt = await compact_context(loop, context)
        assert context.image_budget is (old_budget if stale else projected[-1].image_budget)
        assert image_count(rebuilt.messages) == (2 if stale or image_limit else 3)
    expected = 2 if stale or image_limit else 3
    reloaded = await loop._requests.build_request_state(
        runtime.agents.get("coder"),
        session,
        inputs=RequestBuildInputs(max_request_images=image_limit),
    )
    assert image_count(reloaded.messages) == expected
    fork = await runtime.chat_sessions.fork(session.address)
    fork_request = await loop._requests.build_request_state(
        runtime.agents.get("coder"), fork, inputs=RequestBuildInputs(max_request_images=image_limit)
    )
    assert image_count(fork_request.messages) == expected
    assert image_count(old_budget.project(original)) == 2
    assert any(message.role == "compaction_checkpoint" for message in session.load()) is not stale
    if not stale:
        assert image_count(projected[-1].messages) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pause", "fixed_retention", "route_change", "context_window", "soft"),
    [
        (timedelta(hours=25), None, None, 100, True),
        (timedelta(hours=25), None, None, None, True),
        (timedelta(minutes=20), 600, None, 100, True),
        (timedelta(minutes=20), None, None, 100, False),
        (timedelta(minutes=1), None, "permanent", 100, True),
        (timedelta(minutes=1), None, "override", 100, False),
        (timedelta(minutes=1), None, "fallback", 100, False),
    ],
    ids=[
        "default-retention-passed",
        "window-unknown",
        "stated-retention-passed",
        "cache-warm",
        "route-changed",
        "run-override",
        "fallback",
    ],
)
async def test_cold_cache_soft_compaction_starts_a_cleaned_prompt_epoch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pause: timedelta,
    fixed_retention: int | None,
    route_change: str | None,
    context_window: int | None,
    soft: bool,
) -> None:
    class ImageResolver:
        async def resolve_messages(self, messages, **_kwargs):
            return [
                {
                    **message,
                    "content": [
                        {
                            "type": "media",
                            "media_type": "image/png",
                            "base64": "AAAA" + block["attachment_id"],
                        }
                        if block.get("type") == "media"
                        else block
                        for block in message["content"]
                    ],
                }
                if message.get("role") == "user" and isinstance(message.get("content"), list)
                else message
                for message in messages
            ]

    def image_count(messages):
        return sum(
            block.get("type") == "media"
            for message in messages
            if isinstance(message.get("content"), list)
            for block in message["content"]
        )

    runtime = compaction_runtime(tmp_path, context_window=context_window)
    session = runtime.chat_sessions.create("coder", session_id="soft")
    session.append(
        ChatMessage.user(
            [
                MediaBlock(
                    type="media",
                    attachment_id=str(index),
                    filename="image.png",
                    media_type="image/png",
                )
                for index in range(4)
            ]
        )
    )
    loop = build_chat_loop(
        runtime, compaction_service=cast(Any, StubCompactionService(should_auto=False))
    )
    loop._requests.media._attachment_resolver = cast(Any, ImageResolver())
    context = await run_context(
        loop, Run(run_id="run-1", agent_id="coder", session_id=session.id), session
    )
    target = context.primary_target
    session.append(
        ChatMessage.assistant(
            model="other/model" if route_change else target.public_model,
            content="Seen.",
            usage={"input_tokens": 50_000},
            timestamp=datetime.now(UTC) - pause,
        )
    )
    request = context.request
    if route_change == "override":
        request = replace(request, run_overrides=AgentOverrides(model=target.public_model))
    first = await run_context(
        loop, Run(run_id="run-2", agent_id="coder", session_id=session.id), session, request
    )
    target = first.primary_target
    if route_change == "fallback":
        first.primary_target = replace(target, public_model="other/model")
    first.image_budget.record_delivered(first.request_state.messages)
    tool_pin = runtime.chat_sessions.prompt_pin(session.address, PINNED_TOOL_DEFINITIONS_SLOT)
    roles = persisted_roles(session.load())

    @dataclass(frozen=True)
    class KeepTwoImages:
        name: str = "keep_two"

        def edits(self, messages, budget, facts):
            delivered = [key for item in budget.delivered_images(messages) for key in item.keys]
            return [RetireImages(tuple(delivered[:-2]))] if len(delivered) > 2 else []

    # The epoch mechanics hold for any rule; the image rule has its own test.
    monkeypatch.setattr(soft_compaction, "RULES", (KeepTwoImages(),))
    monkeypatch.setattr(
        type(target.adapter),
        "prompt_cache_retention_seconds",
        lambda _self, _model: fixed_retention,
    )

    state = await loop._compaction_runs.maybe_auto_compact_state(
        first,
        target,
        None,
        continuation_request_messages=first.request_state.messages,
        allow_soft=True,
    )

    # Canonical history never changes.
    assert persisted_roles(session.load()) == roles
    new_pin = runtime.chat_sessions.prompt_pin(session.address, PINNED_TOOL_DEFINITIONS_SLOT)
    if not soft:
        assert state is first.request_state
        assert new_pin == tool_pin
        assert image_count(state.messages) == 4
        if route_change:
            assert first.cache_probe is None
            return
        assert first.cache_probe is not None
        assert first.cache_probe.prefix_tokens == 50_000
        assert first.cache_probe.pause_seconds == pytest.approx(1_200, abs=60)
        return
    # The new prompt epoch shows the rule's edits and pins its own Tool list.
    assert first.cache_probe is None
    assert new_pin is not None and new_pin["epoch"] != tool_pin["epoch"]
    assert image_count(state.messages) == 2
    assert first.image_budget is state.image_budget
    reloaded = await loop._requests.build_request_state(
        runtime.agents.get("coder"), session, inputs=RequestBuildInputs()
    )
    assert image_count(reloaded.messages) == 2
    # The same context needs no second cleanup.
    again = await loop._compaction_runs.maybe_auto_compact_state(
        first, target, None, continuation_request_messages=state.messages, allow_soft=True
    )
    assert again is first.request_state


@pytest.mark.asyncio
async def test_compaction_refresh_failure_keeps_previous_prompt_snapshot(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    runtime = compaction_runtime(tmp_path)
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    service = StubCompactionService(should_auto=True, checkpoint=seed_tail(session))
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))
    _grow_skills_after_pinning(runtime, loop, session)

    def fail_refresh(_project_id: str | None, _agent_id: str | None) -> Any:
        raise RuntimeError("scan failed")

    runtime.refresh_skills_for = fail_refresh

    await auto_compact(loop, runtime.agents.get("coder"), session, usage={"input_tokens": 90})

    # The checkpoint still commits, with the previous epoch's pins.
    catalog_pin = runtime.chat_sessions.prompt_pin(session.address, PINNED_SKILL_CATALOG_SLOT)
    assert catalog_pin is not None and catalog_pin["catalog_text"] == "catalog:1"
    assert persisted_roles(session.load())[-1] == "compaction_checkpoint"
    assert any(
        "Prompt context refresh failed after automatic Compaction" in record.message
        for record in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [False, True], ids=["automatic", "manual"])
async def test_compaction_aborts_when_permissions_keep_changing_during_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manual: bool
) -> None:
    runtime = compaction_runtime(tmp_path, adapter=ClosingStubAdapter([]))
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    service = StubCompactionService(should_auto=True, checkpoint=seed_tail(session))
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))
    host = loop._compaction_runs._host
    assert isinstance(host, ChatCompactionHost)
    render = host._prepare_prompt_refresh_sync
    matches = PermissionInputs.matches
    renders = 0
    rendered = False

    def render_with_rules_changing(**kwargs: Any) -> Any:
        nonlocal renders, rendered
        renders += 1
        assert renders <= 3
        result = render(**kwargs)
        rendered = True
        return result

    def compare(previous: PermissionInputs, latest: PermissionInputs) -> bool:
        nonlocal rendered
        if rendered:
            rendered = False
            return False
        return matches(previous, latest)

    monkeypatch.setattr(host, "_prepare_prompt_refresh_sync", render_with_rules_changing)
    monkeypatch.setattr(PermissionInputs, "matches", compare)
    try:
        if manual:
            run = await loop.start_compaction_run("coder", session.id)
            with pytest.raises(CompactionPromptChangedError):
                await run.wait()
        else:
            probe = await auto_compact(loop, runtime.agents.get("coder"), session, usage=None)
            assert probe.rebuilt == probe.request
            assert probe.run.events[-1].type == COMPACTION_ABORTED_EVENT
            assert probe.run.events[-1].payload == {"reason": "stale_context"}
        assert renders == 3
        assert "compaction_checkpoint" not in persisted_roles(session.load())
    finally:
        await runtime.chat_runs.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refresh_fails", "on_fallback"),
    [(False, False), (True, False), (False, True)],
    ids=["refreshed", "refresh-failed", "on-fallback"],
)
async def test_compaction_pins_the_current_tools_for_the_new_epoch(
    tmp_path: Path, refresh_fails: bool, on_fallback: bool
) -> None:
    # The checkpoint drops the notes that announced Tool changes, so the new epoch's
    # Tool pin lists the Tools of now, even when the rest of the refresh failed. It
    # applies the route gates of the Run's primary route, also while a fallback serves
    # the Run: the text-only primary offers analyze_image, the image-viewing fallback
    # would not.
    tools = ToolRegistry()
    for name in ("kept", "dropped", ANALYZE_IMAGE_TOOL_NAME):
        tools.register(name, "Probe.", {"type": "object"}, lambda *_args: tool_success({}))

    def restart() -> Any:
        return compaction_runtime(
            tmp_path, tools=tools, available_task_models={TASK_IMAGE_UNDERSTANDING}
        )

    runtime = restart()
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    service = StubCompactionService(should_auto=True, checkpoint=seed_tail(session))
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))
    context = await run_context(
        loop, Run(run_id="run-1", agent_id="coder", session_id=session.id), session
    )
    if on_fallback:
        switch = ChatMessage.note(
            "fallback inputs sentinel",
            model_fallback=ModelFallback(from_model="primary", to_model="backup"),
        )
        context.session = session.start_run(context.run.id)
        context.session.append(switch)
        await context.session_snapshot.refresh(context.session)
    old_epoch = context.request_state.tool_epoch.pin.epoch
    retired = {"images": [["tool", "call-1", 0]]}
    runtime.chat_sessions.ensure_prompt_pin(
        session.address, PINNED_IMAGE_RETIREMENT_SLOT, retired, lambda current: current == retired
    )
    retained_user = next(message for message in session.load() if message.role == "user")
    delivered = {
        "images": [["user", retained_user.id, 0, "retained"], ["user", "removed", 0, "old"]]
    }
    runtime.chat_sessions.ensure_prompt_pin(
        session.address, PINNED_IMAGE_DELIVERY_SLOT, delivered, lambda current: current == delivered
    )
    tools.unregister("dropped")
    # Keys in the author's order, which is not alphabetical at any level.
    ordered = {
        "type": "object",
        "properties": {"zeta": {"type": "string", "description": "First."}, "alpha": {}},
        "required": ["zeta"],
        "additionalProperties": False,
    }
    tools.register("added", "Probe.", ordered, lambda *_args: tool_success({}))
    if refresh_fails:

        def fail_refresh(_project_id: str | None, _agent_id: str | None) -> Any:
            raise RuntimeError("scan failed")

        runtime.refresh_skills_for = fail_refresh
    fallback = replace(
        context.primary_target,
        input_modalities=frozenset({"text", "image"}),
        wire_media_types=frozenset({"image/png"}),
    )

    rebuilt = await compact_context(loop, context, fallback if on_fallback else None)

    pin = ToolEpochPin.from_payload(
        runtime.chat_sessions.prompt_pin(session.address, PINNED_TOOL_DEFINITIONS_SLOT)
    )
    assert persisted_roles(session.load())[-1] == "compaction_checkpoint"
    assert pin is not None and pin.epoch != old_epoch
    # Compacted history keeps every remaining image until a limit retires it anew.
    assert runtime.chat_sessions.prompt_pin(session.address, PINNED_IMAGE_RETIREMENT_SLOT) is None
    assert runtime.chat_sessions.prompt_pin(session.address, PINNED_IMAGE_DELIVERY_SLOT) == {
        "images": [["user", retained_user.id, 0, "retained"]]
    }
    assert pin.names == ("get_weather", "added", ANALYZE_IMAGE_TOOL_NAME, "kept")
    assert rebuilt.tool_epoch.pin == pin
    if on_fallback:
        assert "fallback inputs sentinel" in json.dumps(rebuilt.messages)
    # The new epoch's first request already sends the bytes a restarted runtime's next
    # Run reads back from the pin, with the author's key order.
    runtime.chat_sessions.close()
    runtime = restart()
    reopened = runtime.chat_sessions.get(session.address)
    next_run = await run_context(
        build_chat_loop(runtime),
        Run(run_id="run-2", agent_id="coder", session_id=session.id),
        reopened,
    )
    sent = json.dumps(rebuilt.tools)
    assert sent == json.dumps(list(pin.definitions)) == json.dumps(next_run.request_state.tools)
    assert json.dumps(rebuilt.tools[1]["parameters"]) == json.dumps(ordered)


@pytest.mark.asyncio
async def test_compaction_keeps_the_on_demand_tools_the_agent_called_in_its_tool_list(
    tmp_path: Path,
) -> None:
    # An On-demand Tool the Agent called in the ending epoch stays in the new epoch's
    # Tool list; one it only loaded is listed in the System Prompt again.
    tools = ToolRegistry()
    register_load_tools_tool(tools)
    for name in ("kept", "called", "loaded"):
        tools.register(
            name, f"{name.title()} Tool.", {"type": "object"}, lambda *_args: tool_success({})
        )
    agent = StubAgent(
        id="coder",
        model="openai/gpt-5.2",
        allowed_tools=["kept", "called", "loaded"],
        tool_loading={"on_demand": True, "always_loaded": ["kept"]},
    )
    runtime = compaction_runtime(tmp_path, agent=agent, tools=tools)
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    service = StubCompactionService(should_auto=True, checkpoint=seed_tail(session))
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))
    context = await run_context(
        loop, Run(run_id="run-1", agent_id="coder", session_id=session.id), session
    )
    state = context.request_state
    assert state.tool_epoch.pin.names == ("kept", "load_tools")
    await context.session_snapshot.append(
        session,
        [
            ChatMessage.note(state.tool_loads["loaded"].note_content()),
            ChatMessage.assistant(
                model="openai/gpt-5.2", content=None, tool_calls=[ToolCall(id="c1", name="called")]
            ),
            ChatMessage.tool(tool_call_id="c1", name="called", content="{}"),
        ],
    )

    rebuilt = await compact_context(loop, context)

    pin = ToolEpochPin.from_payload(
        runtime.chat_sessions.prompt_pin(session.address, PINNED_TOOL_DEFINITIONS_SLOT)
    )
    assert pin is not None and pin.names == ("called", "kept", "load_tools")
    assert pin.on_demand == (("loaded", "Loaded Tool."),)
    assert rebuilt.tool_epoch.loadable_names == ("loaded",)


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh_fails", [False, True], ids=["refreshed", "refresh-failed"])
async def test_compaction_pins_the_current_dynamic_blocks_and_retires_their_notes(
    tmp_path: Path, refresh_fails: bool
) -> None:
    # A dynamic block change announced in the ending epoch is part of the new epoch's
    # pin, even when the rest of the refresh failed, so no later Run repeats it.
    entries = [("a", "- a")]

    def render(_agent: Any, *, block_ids: Any = None, skip: Any = (), **_inputs: Any) -> Any:
        block = RenderedBlock(
            " ".join(line for _key, line in entries),
            BlockCatalog(title="Probe entries", entries=tuple(entries)),
        )
        return {} if "tool:probe" in skip else {"tool:probe": block}

    runtime = compaction_runtime(tmp_path)
    runtime.system_prompts.render_dynamic_blocks = render
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    service = StubCompactionService(should_auto=True, checkpoint=seed_tail(session))
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))
    context = await run_context(
        loop, Run(run_id="run-1", agent_id="coder", session_id=session.id), session
    )
    old_epoch = context.request_state.prompt_blocks.epoch
    entries.append(("b", "- b"))
    note = await loop._requests.plan_prompt_block_change(context)
    assert note is not None and "Probe entries changed" in note
    await context.session_snapshot.append(session, [ChatMessage.note(note)])
    if refresh_fails:

        def fail_refresh(_project_id: str | None, _agent_id: str | None) -> Any:
            raise RuntimeError("scan failed")

        runtime.refresh_skills_for = fail_refresh

    rebuilt = await compact_context(loop, context)

    pin = PromptBlockPin.from_payload(
        runtime.chat_sessions.prompt_pin(session.address, PINNED_DYNAMIC_BLOCKS_SLOT)
    )
    assert persisted_roles(session.load())[-1] == "compaction_checkpoint"
    assert pin is not None and pin.epoch != old_epoch
    assert pin.texts() == {"tool:probe": "- a - b"}
    assert rebuilt.prompt_blocks == pin
    next_run = await run_context(
        loop, Run(run_id="run-2", agent_id="coder", session_id=session.id), session
    )
    assert next_run.request_state.prompt_blocks == pin
    assert await loop._requests.plan_prompt_block_change(next_run) is None


@pytest.mark.asyncio
async def test_compaction_pins_the_effort_the_runs_requests_use_now(
    tmp_path: Path,
) -> None:
    # The new epoch's System Prompt shows the effort the Run's requests use now,
    # also after a change during the Run that the Run's Agent does not know.
    runtime = compaction_runtime(tmp_path)
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    service = StubCompactionService(should_auto=True, checkpoint=seed_tail(session))
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))
    context = await run_context(
        loop, Run(run_id="run-1", agent_id="coder", session_id=session.id), session
    )
    effort = context.request_state.effort
    change = effort.plan("low", within_run=True)
    assert change is not None
    await context.session_snapshot.append(session, [ChatMessage.note(change.note_content())])
    context.request_state = replace(context.request_state, effort=effort.adopt(change))

    rebuilt = await compact_context(loop, context)

    pin = EffortPin.from_payload(
        runtime.chat_sessions.prompt_pin(session.address, PINNED_THINKING_EFFORT_SLOT)
    )
    assert pin is not None and pin.epoch != effort.pin.epoch and pin.effort == "low"
    assert (rebuilt.effort.pin, rebuilt.effort.current) == (pin, "low")
    assert runtime.system_prompts.build_pin_calls[-1]["thinking_effort"] == "low"


@pytest.mark.asyncio
async def test_workspace_includes_follow_the_epoch_across_runs_forks_and_compaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from core.prompts.blocks import LayoutEntry
    from core.secrets.agent_secrets import AgentSecrets
    from core.tools.file_state import StaleReason
    from tests.core.prompts.prompts_test_support import StubBlockStore, _agent, _manager
    from tests.core.secrets.secrets_test_support import data_directory, open_store

    agent = _agent(tmp_path)
    included = tmp_path / "shared.md"
    api_key = "ghp_" + "Ab3Cd4Ef5Gh6Ij7Kl8" * 2
    included.write_text(f"first {{model}} {api_key}", encoding="utf-8")
    runtime = compaction_runtime(tmp_path, agent=cast(Any, agent))
    broker = AgentSecrets(
        open_store(tmp_path, data_directory(tmp_path)),
        clock=lambda: datetime(2026, 11, 30, tzinfo=UTC),
    )
    broker.reload()
    # The filename itself can contain a known value, not just the body.
    broker.create(
        name="PRIVATE",
        kind="token",
        values={"value": included.name},
        actor="user",
        agents=[agent.id],
    )
    runtime.agent_secrets = broker
    runtime.system_prompts = _manager(
        tmp_path,
        tools=runtime.tools,
        block_store=StubBlockStore(
            layouts={"default": [LayoutEntry(id="user:local", enabled=True)]},
            overrides={
                ("default", "core:runtime"): "{include:shared.md}",
                ("default", "user:local"): "{include:shared.md} {include:later.md}",
            },
        ),
    )
    session = runtime.chat_sessions.create(agent.id, session_id="source")
    service = StubCompactionService(should_auto=True, checkpoint=seed_tail(session))
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))

    async def build(target: Any, run_id: str) -> Any:
        return await run_context(
            loop, Run(run_id=run_id, agent_id=agent.id, session_id=target.id), target
        )

    initial = (await build(session, "first")).request_state.messages[0]["content"]
    assert initial.count("first {model}") == 2
    pin = runtime.chat_sessions.prompt_pin(session.address, PINNED_DYNAMIC_BLOCKS_SLOT)
    assert pin is not None
    persisted = json.dumps(pin["workspace_includes"])
    for output in (initial, persisted):
        assert included.name not in output and api_key not in output
        assert "{{secret:PRIVATE}}" in output and "[redacted API key]" in output
    assert len(broker.all()) == 1
    fork = await runtime.chat_sessions.fork(session.address)
    included.write_text("second {model}", encoding="utf-8")
    (tmp_path / "later.md").write_text("appeared", encoding="utf-8")
    context = await build(session, "reload")
    assert context.request_state.messages[0]["content"] == initial

    def fail_estimation(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("projection failed")

    check_stale = runtime.file_read_state.check_stale
    assert check_stale(session.generation_id, included.resolve()) is StaleReason.MODIFIED
    with monkeypatch.context() as patch:
        patch.setattr(context.context_usage, "estimate", fail_estimation)
        assert await compact_context(loop, context) is context.request_state
    assert check_stale(session.generation_id, included.resolve()) is StaleReason.MODIFIED

    refreshed = await compact_context(loop, context)
    assert check_stale(session.generation_id, included.resolve()) is None
    prompt = refreshed.messages[0]["content"]
    assert prompt.count("second {model}") == 2 and "appeared" in prompt
    assert (await build(session, "next")).request_state.messages[0]["content"] == prompt
    assert (await build(fork, "fork")).request_state.messages[0]["content"] == initial


@pytest.mark.asyncio
@pytest.mark.parametrize("custom", [True, False])
async def test_compaction_adopts_the_current_prompt_scope_and_display_name(
    tmp_path: Path, custom: bool
) -> None:
    from tests.core.prompts.prompts_test_support import StubStorage, _agent, _manager

    agent = _agent(tmp_path, custom_system_prompt_enabled=not custom, allowed_tools=[])
    storage = StubStorage({"runtime.md": "{agent_name} {include:default.md}"})
    storage.set_agent_prompt_fragment(agent.id, "runtime.md", "{agent_name} {include:private.md}")
    (tmp_path / "default.md").write_text("DEFAULT_FACT", encoding="utf-8")
    (tmp_path / "private.md").write_text("PRIVATE_FACT", encoding="utf-8")
    runtime = compaction_runtime(tmp_path, agent=cast(Any, agent))
    runtime.system_prompts = _manager(tmp_path, storage=storage, tools=runtime.tools)
    session = runtime.chat_sessions.create(agent.id, session_id="scope")
    service = StubCompactionService(should_auto=True, checkpoint=seed_tail(session))
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))

    async def build(run_id: str) -> Any:
        run = Run(run_id=run_id, agent_id=agent.id, session_id=session.id)
        return await run_context(loop, run, session)

    context = await build("before")
    runtime.agents._agent = replace(
        agent,
        name="NEW_NAME",
        custom_system_prompt_enabled=custom,
        tool_access=ToolAccess(mode="all"),
    )
    refreshed = await compact_context(loop, context)
    prompt = refreshed.messages[0]["content"]
    assert "NEW_NAME" in prompt
    assert ("PRIVATE_FACT" in prompt) == custom
    assert ("DEFAULT_FACT" in prompt) != custom
    assert context.agent.tool_access == agent.tool_access
    assert (await build("next")).request_state.messages[0]["content"] == prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_project", [False, True])
async def test_compaction_refreshes_pinned_soul_and_memory(
    tmp_path: Path, missing_project: bool
) -> None:
    # SOUL and pinned-memory snapshots re-render from the workspace so on-disk edits
    # reach the active Run and the persisted pins.
    agent = StubAgent(
        id="coder", model="openai/gpt-5.2", allowed_tools=["*"], workspace=tmp_path / "workspace"
    )
    runtime = compaction_runtime(tmp_path, agent=agent)
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    if missing_project:
        session.append(
            ChatMessage.assistant(
                model="test",
                content=None,
                tool_calls=[ToolCall(id="load", name="project", arguments={"project_id": "gone"})],
            )
        )
        session.append(
            ChatMessage.tool(
                tool_call_id="load",
                name="project",
                content=json.dumps(tool_success({"status": "loaded", "project_id": "gone"})),
            )
        )
        resolve_skills = runtime.skills_for

        def resolve(project_id: str | None, agent_id: str | None) -> Any:
            if project_id == "gone":
                raise ProjectNotFoundError(project_id)
            return resolve_skills(project_id, agent_id)

        runtime.skills_for = resolve
    service = StubCompactionService(should_auto=True, checkpoint=seed_tail(session))
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))
    pinned_soul_context(loop._dependencies, "coder", "session-one", agent, None)
    pinned_memory_files(loop._dependencies, "coder", "session-one", agent, None)
    context = await run_context(
        loop, Run(run_id="run-1", agent_id="coder", session_id=session.id), session
    )
    runtime.system_prompts.render_soul = lambda *_args, **_kwargs: "NEW_SOUL_SENTINEL"
    runtime.system_prompts.render_memory_files = lambda *_args, **_kwargs: "NEW_MEMORY_SENTINEL"

    await compact_context(loop, context)

    if missing_project:
        assert context.skill_project_id == "gone"
        assert context.skill_registry.list_all() == []
    assert context.soul_context == "NEW_SOUL_SENTINEL"
    assert context.memory_files_context == "NEW_MEMORY_SENTINEL"
    await loop._requests.build_request_state(
        agent, session, inputs=RequestBuildInputs.from_context(context, context.primary_target)
    )
    last_pin_build = runtime.system_prompts.build_pin_calls[-1]
    assert last_pin_build["soul_context"] == "NEW_SOUL_SENTINEL"
    assert last_pin_build["memory_files_context"] == "NEW_MEMORY_SENTINEL"
    assert (
        pinned_memory_files(loop._dependencies, "coder", "session-one", agent, None)
        == "NEW_MEMORY_SENTINEL"
    )
    assert runtime.chat_sessions.prompt_pin(session.address, PINNED_SOUL_CONTEXT_SLOT) == {
        "text": "NEW_SOUL_SENTINEL"
    }
    assert runtime.chat_sessions.prompt_pin(session.address, PINNED_MEMORY_FILES_SLOT) == {
        "text": "NEW_MEMORY_SENTINEL",
        "mode": "agent_user",
        "memory_project_id": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("before", "after"), [("off", "agent_user"), ("agent", "agent_user"), ("agent_user", "off")]
)
async def test_compaction_switches_personal_memory_and_its_tool_together(
    tmp_path: Path, before: MemoryPromptMode, after: MemoryPromptMode
) -> None:
    from core.tools import register_memory_tool
    from tests.core.chat.chat_loop_tools_test_support import final, tool_results, tool_turn
    from tests.core.prompts.prompts_test_support import StubStorage, _agent, _manager

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "USER.md").write_text("- USER_FACT", encoding="utf-8")
    agent = _agent(workspace, memory_prompt_mode=before, project_memory_enabled=False)
    responses = [final("done"), final("next")]
    if after != "off":
        responses.insert(0, tool_turn(("list", "memory", {"action": "list"})))
    adapter = ClosingStubAdapter(responses)
    runtime = compaction_runtime(tmp_path, agent=cast(Any, agent), adapter=adapter)
    register_memory_tool(runtime.tools, MemoryService())
    # The built-in block and a custom expansion must see the same Memory.
    storage = StubStorage({"runtime.md": "Custom {generated:memory_files}"})
    runtime.system_prompts = _manager(tmp_path, storage=storage, tools=runtime.tools)
    session = runtime.chat_sessions.create(agent.id, session_id="s1")

    class ChangeDuringSummary(StubCompactionService):
        @override
        async def compact(self, *args: Any, **kwargs: Any) -> ChatMessage:
            runtime.agents._agent = replace(agent, memory_prompt_mode=after)
            self._should_auto = False
            return await super().compact(*args, **kwargs)

    service = ChangeDuringSummary(should_auto=True, checkpoint=seed_tail(session))
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))
    await loop.send(agent.id, "List Memory", session_id=session.id)
    first = adapter.requests[0]
    prompt = first["messages"][0]["content"]
    tools = first["kwargs"]["tools"]
    assert prompt.count("USER_FACT") == (0 if after == "off" else 2)
    assert ("memory" in {tool["name"] for tool in tools}) == (after != "off")
    if after != "off":
        assert "USER_FACT" in json.dumps(tool_results(session.load()))
    pin = runtime.chat_sessions.prompt_pin(session.address, PINNED_MEMORY_FILES_SLOT)
    assert pin["mode"] == after

    await loop.send(agent.id, "Continue", session_id=session.id)
    for request in adapter.requests[1:]:
        assert request["messages"][0]["content"] == prompt
        assert request["kwargs"]["tools"] == tools


@pytest.mark.asyncio
async def test_project_team_skill_source_survives_compaction_and_steering(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    runtime = compaction_runtime(
        tmp_path,
        agent=StubAgent(id="coder", model="openai/gpt-5.2", allowed_skills=["deploy"]),
        projects=StubProjects({"proj": StubProject("proj", str(repo), [])}),
    )
    for root in ("project", "bundled"):
        package = tmp_path / root / "deploy"
        package.mkdir(parents=True)
        (package / "SKILL.md").write_text(
            f"---\nname: deploy\ndescription: Deploy.\n---\n\nUse {root}.", encoding="utf-8"
        )
    project = SkillRegistry.load(tmp_path / "project", origins=[project_skill_origin("proj")])
    bundled = SkillRegistry.load(tmp_path / "bundled", origins=["bundled"])
    runtime.skills = project
    session = runtime.chat_sessions.create("coder", session_id="s1", project_id="proj")
    service = StubCompactionService(should_auto=True, checkpoint=seed_tail(session))
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))
    run = Run(
        run_id="first",
        agent_id="coder",
        session_id=session.id,
        project_id="proj",
        working_project_id="proj",
    )
    context = await run_context(loop, run, session)
    assert context.skill_registry.get("deploy").origin == project_skill_origin("proj")

    # Disabling the Project package leaves the bundled namesake in the mixed pool.
    runtime.skills = bundled
    context.request_state = await compact_context(loop, context)
    assert context.skill_registry.list_all() == []
    assert runtime.chat_sessions.seen_skills(session.address) == frozenset()
    assert bundled.get("deploy").origin == "bundled"
    for registry, expected in ((bundled, False), (project, True)):
        runtime.skills = registry
        session.append(ChatMessage.user("Use $deploy"))
        await rebuild_after_steering(context, context.primary_target, loop._requests, runtime.tools)
        assert ("Use project." in str(session.load())) is expected
        assert "Use bundled." not in str(session.load())


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True], ids=["revoked", "granted"])
async def test_compaction_refreshes_the_agents_project_memory_access(
    tmp_path: Path,
    enabled: bool,
) -> None:
    from core.projects import ConfigAgent
    from core.tools import register_memory_tool
    from tests.core.prompts.prompts_test_support import _manager

    agent = ConfigAgent(
        id="coder",
        name="Coder",
        model="openai/gpt-5.2",
        temperature=None,
        tool_access=ToolAccess(mode="all"),
        project_memory_enabled=not enabled,
        allowed_skills=["*"],
        tools={},
        body="",
        source_path=tmp_path / "coder.md",
        source="opencode",
        project_id="proj",
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    projects = StubProjects({"proj": StubProject("proj", str(repo), [])})
    memory = projects.memory_workspace("proj") / "MEMORY.md"
    memory.parent.mkdir(parents=True)
    memory.write_text("- INITIAL_PROJECT_MEMORY", encoding="utf-8")
    runtime = compaction_runtime(
        tmp_path, projects=projects, project_agents={("proj", agent.id): agent}
    )
    register_memory_tool(runtime.tools, MemoryService())
    runtime.system_prompts = _manager(tmp_path, tools=runtime.tools)
    session = runtime.chat_sessions.create(agent.id, session_id="s1", project_id="proj")
    service = StubCompactionService(should_auto=True, checkpoint=seed_tail(session))
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))

    def project_run(run_id: str) -> Run:
        return Run(
            run_id=run_id,
            agent_id=agent.id,
            session_id=session.id,
            project_id="proj",
            working_project_id="proj",
        )

    context = await run_context(loop, project_run("first"), session)
    assert ("INITIAL_PROJECT_MEMORY" in context.request_state.messages[0]["content"]) != enabled

    runtime.agent_resolver._project_agents["proj", agent.id] = replace(
        agent, project_memory_enabled=enabled
    )
    memory.write_text("- UPDATED_PROJECT_MEMORY", encoding="utf-8")
    refreshed = await compact_context(loop, context)
    rebuilt = await loop._requests.build_request_state(
        context.agent,
        session,
        inputs=RequestBuildInputs.from_context(context, context.primary_target),
    )
    pin = runtime.chat_sessions.prompt_pin(session.address, PINNED_MEMORY_FILES_SLOT)
    next_run = await run_context(loop, project_run("second"), session)
    for state in (refreshed, rebuilt, next_run.request_state):
        prompt = state.messages[0]["content"]
        assert "INITIAL_PROJECT_MEMORY" not in prompt
        assert ("UPDATED_PROJECT_MEMORY" in prompt) == enabled
        assert ("memory" in state.allowed_tool_names) == enabled
        assert prompt == refreshed.messages[0]["content"]
        assert state.tools == refreshed.tools
    assert pin["mode"] == "off"
    assert pin["memory_project_id"] == ("proj" if enabled else None)
    if not enabled:
        assert pin["text"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [False, True], ids=["automatic", "manual"])
async def test_compaction_refreshes_rooted_working_project_files_and_auto_load(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manual: bool,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    agents_file = repo / "AGENTS.md"
    agents_file.write_text("Original rules", encoding="utf-8")
    project = StubProject("proj", str(repo), ["AGENTS.md"], display_name="Project")
    runtime = compaction_runtime(
        tmp_path,
        agent=StubAgent(
            id="coder", model="openai/gpt-5.2", allowed_tools=["*"], root_project_id="proj"
        ),
        projects=StubProjects({"proj": project}),
    )
    session = runtime.chat_sessions.create(
        "coder", session_id="session-one", working_project_id="proj"
    )
    service = StubCompactionService(should_auto=True, checkpoint=seed_tail(session))
    loop = build_chat_loop(runtime, compaction_service=cast(Any, service))
    private_file = repo / "private.md"
    compact = service.compact

    def deny_read(path: Path) -> None:
        runtime.chat_sessions.mutate_metadata(
            session.address,
            lambda metadata: metadata.update(
                agent_overrides={"permission_rules": {"deny": [f"Read({path.as_posix()})"]}}
            ),
        )

    async def revoke_read_during_compaction(*args: Any, **kwargs: Any) -> ChatMessage:
        checkpoint = await compact(*args, **kwargs)
        agents_file.write_text("Updated rules", encoding="utf-8")
        (repo / "CONTEXT.md").write_text("New context", encoding="utf-8")
        private_file.write_text("NEWLY_DENIED_CONTENT", encoding="utf-8")
        project.auto_load.extend(["CONTEXT.md", private_file.name])
        deny_read(private_file)
        return checkpoint

    monkeypatch.setattr(service, "compact", revoke_read_during_compaction)
    if manual:
        host = loop._compaction_runs._host
        materialize = host.materialize_manual_request

        async def revoke_after_admission(*args: Any, **kwargs: Any) -> Any:
            deny_read(agents_file)
            return await materialize(*args, **kwargs)

        monkeypatch.setattr(host, "materialize_manual_request", revoke_after_admission)
        assert await loop.compact_session("coder", session.id) == "Context compacted."
        assert "Original rules" not in str(service.compact_calls[0]["request_messages"])
    else:
        context = await run_context(
            loop,
            Run(run_id="run-1", agent_id="coder", session_id=session.id, working_project_id="proj"),
            session,
        )
        rebuilt = await compact_context(loop, context)
        system_prompt = str(rebuilt.messages[0]["content"])
        assert "Updated rules" in system_prompt and "New context" in system_prompt
        assert "Original rules" not in system_prompt and "NEWLY_DENIED_CONTENT" not in system_prompt
        assert context.permissions.check_path(private_file, "read") is not None
    project_pin = runtime.chat_sessions.prompt_pin(
        session.address, PINNED_WORKING_PROJECT_CONTEXT_SLOT
    )
    assert runtime.refresh_skills_for_calls == [("proj", "coder")]
    assert len(runtime.system_prompts.render_working_project_context_calls) == 2
    assert project_pin is not None
    assert "Updated rules" in project_pin["text"] and "New context" in project_pin["text"]
    assert "NEWLY_DENIED_CONTENT" not in project_pin["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("project_id", "child"),
    [(None, False), ("proj", False), ("proj", True)],
    ids=["own-session", "own-project-session", "child-project-session"],
)
async def test_temporary_compaction_refreshes_epoch_without_identity_lookup(
    tmp_path: Path, project_id: str | None, child: bool
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    rules = repo / "AGENTS.md"
    rules.write_text("OLD_RULES_SENTINEL", encoding="utf-8")
    runtime = compaction_runtime(
        tmp_path,
        agent=StubAgent(id="ordinary", model="openai/gpt-5.2"),
        projects=StubProjects({"proj": StubProject("proj", str(repo), ["AGENTS.md"])}),
    )
    declarations = ExtensionDeclarations()
    api = ExtensionAPI("test", declarations, config={}, logger=None)
    api.register_session_tool(
        "test_private",
        "TEST_TOOL_SENTINEL",
        {"type": "object", "properties": {}},
        lambda *_args, **_kwargs: tool_success({}),
    )
    api.register_session_runtime(
        before_request=lambda *_args, **_kwargs: None,
        run_finished=lambda *_args, **_kwargs: None,
        quiesce=lambda: None,
    )
    extensions = ExtensionRegistry()
    extensions._records.append(
        ExtensionRecord(
            "test", tmp_path, tmp_path / "extension.py", "loaded", declarations=declarations
        )
    )
    extensions.apply_tools(runtime.tools)
    runtime.extensions = extensions
    registry = TemporaryAgentRegistry(runtime.chat_sessions)
    runtime.agent_resolver.temporary_agents = registry
    binding = registry.create(
        owner_name="test",
        group_id="group",
        participant_id="participant",
        project_id=project_id,
        config=TemporaryAgentConfig(
            model="openai/gpt-5.2",
            cwd=repo,
            tool_access=ToolAccess(mode="none"),
            allowed_skills=["*"],
            tools={},
            name="Test",
            instructions="TEMP_BODY_SENTINEL",
        ),
    )
    session = (
        runtime.chat_sessions.create(
            binding.address.agent_id, session_id="child", project_id=project_id
        )
        if child
        else runtime.chat_sessions.get(binding.address)
    )
    session.append(ChatMessage.user("Tail user"))
    session.append(ChatMessage.assistant(model="openai/gpt-5.2", content="Tail answer"))
    checkpoint = ChatMessage.compaction_checkpoint(
        summary="SUMMARY_SENTINEL", projection=session.load(), compacted_token_count=42
    )
    loop = build_chat_loop(
        runtime,
        compaction_service=cast(
            Any, StubCompactionService(should_auto=True, checkpoint=checkpoint)
        ),
    )
    run = Run(
        run_id="run-test",
        agent_id=binding.address.agent_id,
        session_id=session.id,
        project_id=project_id,
        working_project_id=project_id,
        execution_owner=RunExecutionOwner(
            epoch="epoch",
            extension="test",
            group_id="group",
            participant_id="participant",
            generation_id=binding.generation_id,
        ),
    )
    request = (
        _RunRequest(content="test", temporary_parent_binding=binding)
        if child
        else _RunRequest(content="test", temporary_binding=binding)
    )
    context = await run_context(loop, run, session, request)
    old_project_context = context.working_project_context
    rules.write_text("NEW_RULES_SENTINEL", encoding="utf-8")
    runtime.skills = StubSkills([StubSkill("new", "NEW_SKILL_SENTINEL", Path("new"))])

    rebuilt = await compact_context(loop, context)

    address = session_address(run.agent_id, session.id, project_id)
    prompt_pin = runtime.chat_sessions.prompt_pin
    assert persisted_roles(session.load())[-1] == "compaction_checkpoint"
    assert prompt_pin(address, PINNED_SKILL_CATALOG_SLOT) == {
        "catalog_text": "catalog:1",
        "working_project_id": project_id,
    }
    assert runtime.chat_sessions.seen_skills(address) == frozenset({"new"})
    assert runtime.refresh_skills_for_calls == [(project_id, None)]
    assert runtime.agent_resolver.calls == []
    assert context.agent_body == "TEMP_BODY_SENTINEL"
    assert prompt_pin(address, PINNED_AGENT_BODY_SLOT) == {"text": "TEMP_BODY_SENTINEL"}
    assert context.soul_context is None
    assert (context.memory_files_context is not None) is bool(project_id)
    assert prompt_pin(address, PINNED_SOUL_CONTEXT_SLOT) is None
    memory_pin = prompt_pin(address, PINNED_MEMORY_FILES_SLOT)
    assert (memory_pin is not None) is bool(project_id)
    if memory_pin is not None:
        assert memory_pin["memory_project_id"] == project_id
    project_pin = prompt_pin(address, PINNED_WORKING_PROJECT_CONTEXT_SLOT)
    if project_id:
        assert project_pin is not None
        assert "OLD_RULES_SENTINEL" in old_project_context
        assert "NEW_RULES_SENTINEL" in project_pin["text"]
        assert project_pin["working_project_id"] == project_id
        assert "NEW_RULES_SENTINEL" in rebuilt.messages[0]["content"]
        assert runtime.file_read_state.check_stale(session.generation_id, rules.resolve()) is None
        assert context.working_project_context == project_pin["text"]
