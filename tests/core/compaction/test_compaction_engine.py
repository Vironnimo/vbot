"""Compaction Engine contracts shared by every Strategy: triggers, usefulness, prompts, epochs."""

from __future__ import annotations

import json
import random
import threading
from collections.abc import AsyncIterator
from typing import Any, override

import pytest

from core.chat import ChatMessage, ReplySurface
from core.chat._message_history import effective_compaction_messages
from core.chat._tool_epoch import ToolChange
from core.chat.messages import COMPACTION_SKILL_NOTE_PREFIX
from core.chat.wire_shaping import _embed_notes_into_request
from core.compaction import (
    COMPACTION_TRIGGER_MANUAL,
    MIN_AUTO_COMPACTION_RECLAIM_TOKENS,
    CompactionError,
    CompactionInsufficientReclaimError,
    CompactionService,
    CompactionSettings,
    is_compacted_tool_result_content,
)
from core.compaction.compaction import (
    COMPACTION_TRIGGER_AUTO,
    CompactionPlan,
    carry_notes_into_checkpoint,
)
from core.sessions import (
    EFFORT_CHANGE_NOTE_PREFIX,
    PROMPT_BLOCK_CHANGE_NOTE_PREFIX,
    is_effort_change_note,
    is_prompt_block_change_note,
    is_tool_change_note,
)
from core.sessions.history import _skill_context_note_content
from core.tools import tool_success
from tests.core.compaction.compaction_test_support import (
    PROMPT_FRAGMENT,
    StubAdapter,
    StubStorage,
    _tail_token_span,
    assistant,
    checkpoint,
    compact,
    message,
    provider_request,
    tool_step,
    user,
)


class RetainContextStrategy:
    id = "retain-context"

    def plan(self, context: Any, settings: Any) -> CompactionPlan:
        del settings
        return CompactionPlan(
            model_messages=None,
            model_target="summary",
            summary_text="RETAINED",
            after_summary=tuple(context.messages),
            compacted_token_count=1,
        )


_RATIO = CompactionSettings(threshold=0.8)
_INPUT_TOKENS = CompactionSettings(trigger="input_tokens", trigger_tokens=100_000)
_CAPPED_RATIO = CompactionSettings(threshold=0.8, max_input_tokens=200_000)


@pytest.mark.parametrize(
    ("input_tokens", "context_window", "settings", "expected"),
    [
        (80, 100, _RATIO, True),
        (79, 100, _RATIO, False),
        (100_000, 1_000_000, _INPUT_TOKENS, True),
        (99_999, 1_000_000, _INPUT_TOKENS, False),
        (200_000, 1_000_000, _CAPPED_RATIO, True),
        (199_999, 1_000_000, _CAPPED_RATIO, False),
        (80_000, 100_000, _CAPPED_RATIO, True),
    ],
    ids=[
        "ratio-reached",
        "ratio-below",
        "tokens-reached",
        "tokens-below",
        "cap-reached-first",
        "cap-below",
        "ratio-reached-under-cap",
    ],
)
def test_auto_compaction_triggers_at_the_first_reached_limit(
    input_tokens: int, context_window: int, settings: CompactionSettings, expected: bool
) -> None:
    assert (
        CompactionService().should_auto_compact(
            input_tokens, context_window, settings.threshold, settings=settings
        )
        is expected
    )


_TURN_USER = user("u1", "One long-running user turn")
_RETAINED_USER = user("u1", "Previously retained turn " * 100)
_FIRST_STEP = tool_step("1", "result one")
_LARGE_HISTORY = [user("u1", "old request " * 2_000), assistant("a1", "old answer " * 2_000)]
_EMPTY_CHECKPOINT = checkpoint([])
_LATE_NOTE = ChatMessage.note("background result " * 3_000)
_FINISHED_RUN = ChatMessage.run_summary(
    run_id="previous",
    status="completed",
    timing={
        "started_at": _TURN_USER.timestamp,
        "completed_at": _TURN_USER.timestamp,
        "duration_ms": 0,
    },
    iteration_count=1,
)


@pytest.mark.parametrize(
    ("strategy", "messages", "minimum_reclaim", "expected"),
    [
        (
            "summary_tail",
            [
                _TURN_USER,
                *_FIRST_STEP,
                checkpoint([_TURN_USER, *_FIRST_STEP]),
                *tool_step("2", "result two", name="edit"),
            ],
            0,
            True,
        ),
        ("summary_tail", [_RETAINED_USER, checkpoint([_RETAINED_USER])], 0, False),
        (
            "summary_tail",
            [
                _TURN_USER,
                assistant("a1", "visible turn"),
                ChatMessage.assistant(model="test/model", content="", reasoning="thinking"),
            ],
            0,
            True,
        ),
        ("summary_tail", [_EMPTY_CHECKPOINT, _FINISHED_RUN, _TURN_USER], 0, False),
        ("summary_tail", [_EMPTY_CHECKPOINT, _LATE_NOTE, _TURN_USER], 0, False),
        ("summary_tail", [_EMPTY_CHECKPOINT, *_FIRST_STEP, _TURN_USER], 0, False),
        (
            "continuation",
            [_EMPTY_CHECKPOINT, _TURN_USER, _LATE_NOTE],
            MIN_AUTO_COMPACTION_RECLAIM_TOKENS,
            False,
        ),
        ("continuation", _LARGE_HISTORY, 0, True),
        (
            "continuation",
            [user("u1", "Inspect"), *tool_step("large", "observation " * 10_000)],
            MIN_AUTO_COMPACTION_RECLAIM_TOKENS,
            False,
        ),
        ("continuation", [*_LARGE_HISTORY, _EMPTY_CHECKPOINT], 0, False),
        ("continuation", [_EMPTY_CHECKPOINT, assistant("a2", "small step")], 0, True),
        (
            "continuation",
            [_EMPTY_CHECKPOINT, assistant("a2", "small step")],
            MIN_AUTO_COMPACTION_RECLAIM_TOKENS,
            False,
        ),
        (
            "continuation",
            [_EMPTY_CHECKPOINT, assistant("a2", "large step " * 5_000)],
            MIN_AUTO_COMPACTION_RECLAIM_TOKENS,
            True,
        ),
        (
            "summary_tail",
            [
                _EMPTY_CHECKPOINT,
                *tool_step("child", "intermediate " * 5_000, parent_tool_call_id="call-code"),
            ],
            0,
            False,
        ),
        (
            "continuation",
            [
                _EMPTY_CHECKPOINT,
                *tool_step("child", "intermediate " * 5_000, parent_tool_call_id="call-code"),
            ],
            0,
            False,
        ),
    ],
    ids=[
        "summary-tail-advances-inside-a-retained-user-turn",
        "summary-tail-waits-with-only-the-prior-summary-in-head",
        "summary-tail-skips-empty-assistant-omitted-from-request",
        "summary-tail-ignores-completed-run-metadata",
        "summary-tail-carries-undelivered-note",
        "summary-tail-must-keep-the-unconsumed-tool-result-before-a-new-user",
        "continuation-cannot-reclaim-undelivered-note",
        "continuation-without-checkpoint",
        "continuation-must-keep-the-unconsumed-tool-result",
        "continuation-nothing-after-checkpoint",
        "continuation-small-step",
        "continuation-small-step-below-reclaim-floor",
        "continuation-large-step-above-reclaim-floor",
        "summary-tail-ignores-programmatic-activity",
        "continuation-ignores-programmatic-activity",
    ],
)
def test_new_compactable_context_decides_whether_a_model_call_is_worth_it(
    strategy: str, messages: list[ChatMessage], minimum_reclaim: int, expected: bool
) -> None:
    request = _embed_notes_into_request(
        [item for item in effective_compaction_messages(messages) if item is not _LATE_NOTE]
    )
    assert (
        CompactionService().has_new_compactable_context(
            messages,
            CompactionSettings(strategy=strategy, tail_tokens=1),
            request_messages=request,
            minimum_reclaim_tokens=minimum_reclaim,
        )
        is expected
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("strategy", "trigger", "fragment"),
    [
        ("summary_tail", COMPACTION_TRIGGER_AUTO, "compaction.md"),
        ("summary_tail", COMPACTION_TRIGGER_MANUAL, "compaction.md"),
        ("continuation", COMPACTION_TRIGGER_AUTO, "compaction-continuation.md"),
        ("continuation", COMPACTION_TRIGGER_MANUAL, "compaction-continuation-manual.md"),
    ],
)
async def test_compaction_instruction_is_one_reminder_from_the_strategy_and_trigger_prompt(
    strategy: str, trigger: str, fragment: str
) -> None:
    adapter = StubAdapter("NEW SUMMARY")
    storage = StubStorage()
    messages = [user("u1", "old request"), assistant("a1", "recent response")]

    await compact(
        messages,
        summary_adapter=adapter,
        active_adapter=adapter,
        active_model_id="openai/summary",
        storage=storage,
        settings=CompactionSettings(strategy=strategy, tail_tokens=1),
        request_messages=provider_request(messages),
        trigger=trigger,
    )

    reminder = str(adapter.requests[0]["messages"][-1]["content"])
    assert storage.read_names == [fragment]
    assert reminder.startswith("<system-reminder>\n")
    assert reminder.endswith("\n</system-reminder>")
    assert reminder.count(PROMPT_FRAGMENT) == 1
    assert "<retained_tail>" not in reminder


@pytest.mark.asyncio
@pytest.mark.parametrize("instruction", [None, "Focus on auth."], ids=["none", "with-focus"])
async def test_compaction_instruction_adds_user_focus_intro_only_when_present(
    instruction: str | None,
) -> None:
    from core.compaction.compaction import _USER_INSTRUCTION_INTRO

    adapter = StubAdapter("SUMMARY")
    messages = [user("u1", "old request"), assistant("a1", "recent response")]

    await compact(
        messages,
        summary_adapter=adapter,
        active_adapter=adapter,
        active_model_id="openai/summary",
        storage=StubStorage(),
        settings=CompactionSettings(strategy="summary_tail", tail_tokens=1),
        request_messages=provider_request(messages),
        instruction=instruction,
    )

    reminder = str(adapter.requests[0]["messages"][-1]["content"])
    assert (_USER_INSTRUCTION_INTRO in reminder) is (instruction is not None)
    assert ("<user_instruction>" in reminder) is (instruction is not None)


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["summary_tail", "continuation"])
async def test_model_backed_strategies_require_the_active_request(strategy: str) -> None:
    adapter = StubAdapter()

    with pytest.raises(CompactionError):
        await compact(
            [user("u1", "old"), assistant("a1", "tail")],
            summary_adapter=adapter,
            settings=CompactionSettings(strategy=strategy, tail_tokens=1),
        )

    assert adapter.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [False, True], ids=["large-summary", "retained-tool-result"])
async def test_automatic_compaction_rejects_projection_below_minimum_reclaim(pending: bool) -> None:
    adapter = StubAdapter(
        "brief"
        if pending
        else "".join(random.Random(0).choices("abcdefghijklmnopqrstuvwxyz", k=22_000))
    )
    messages = [user("u1", "old"), assistant("a1", "short"), user("u2", "tail")]
    if pending:
        messages[1:2] = tool_step("large", "observation " * 10_000)

    with pytest.raises(CompactionInsufficientReclaimError):
        await compact(
            messages,
            summary_adapter=adapter,
            request_messages=provider_request(messages),
            minimum_reclaim_tokens=MIN_AUTO_COMPACTION_RECLAIM_TOKENS,
        )

    assert len(adapter.requests) == 1


@pytest.mark.asyncio
async def test_compaction_keeps_sync_transforms_off_loop_and_model_io_on_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.compaction import compaction

    loop_thread = threading.get_ident()
    strategy_threads: list[int] = []
    stream_threads: list[int] = []
    finalization_threads: list[int] = []
    original_extract = compaction._extract_summary_text

    def recording_extract(response: dict[str, Any]) -> str:
        finalization_threads.append(threading.get_ident())
        return original_extract(response)

    monkeypatch.setattr(compaction, "_extract_summary_text", recording_extract)

    class RecordingStrategy:
        id = "recording"

        def plan(self, context: Any, settings: Any) -> CompactionPlan:
            strategy_threads.append(threading.get_ident())
            return CompactionPlan(
                model_messages=({"role": "user", "content": "compact"},),
                model_target="summary",
                compacted_token_count=1,
            )

    class RecordingAdapter(StubAdapter):
        @override
        async def stream(
            self, messages: list[dict], **kwargs: Any
        ) -> AsyncIterator[dict[str, Any]]:
            stream_threads.append(threading.get_ident())
            yield {"type": "content_delta", "text": "summary"}
            yield {"type": "finish", "reason": "stop"}

    await compact(
        [user("u1", "old context")],
        service=CompactionService(RecordingStrategy()),
        summary_adapter=RecordingAdapter(),
        settings=CompactionSettings(strategy="recording"),
    )

    assert strategy_threads and strategy_threads != [loop_thread]
    assert stream_threads == [loop_thread]
    assert finalization_threads and finalization_threads != [loop_thread]


def _skill_note(name: str) -> ChatMessage:
    content = f'<skill_content name="{name}">{name} instructions</skill_content>'
    return ChatMessage.note(_skill_context_note_content(name, content))


def _reported_skill_epochs(effective: list[ChatMessage]) -> list[list[str]]:
    """The Skill names of each `[compaction-skills]` reminder in an effective Context."""
    notes = [
        str(item.content).removeprefix(COMPACTION_SKILL_NOTE_PREFIX)
        for item in effective
        if item.role == "note" and str(item.content).startswith(COMPACTION_SKILL_NOTE_PREFIX)
    ]
    return [json.loads(note[note.index("[") : note.index("]") + 1]) for note in notes]


@pytest.mark.asyncio
@pytest.mark.parametrize("carrier", ["note", "tool"])
async def test_compaction_reports_only_the_immediately_completed_skill_epoch(carrier: str) -> None:
    service = CompactionService(RetainContextStrategy())
    settings = CompactionSettings(strategy="retain-context")
    history: list[ChatMessage] = [user("u1", "First task")]
    digests: dict[str, str] = {}

    for step, skill in enumerate(["alpha", "beta", None], start=1):
        if skill is not None:
            if carrier == "note":
                history.append(_skill_note(skill))
            else:
                history.extend(
                    tool_step(
                        skill,
                        json.dumps(
                            {
                                "ok": True,
                                "data": {
                                    "name": skill,
                                    "status": "loaded",
                                    "content": f"{skill} instructions",
                                },
                            }
                        ),
                        name="skill",
                    )
                )
        history.append(assistant(f"a{step}", f"Result {step}"))
        history.append(await compact(history, service=service, settings=settings))
        effective = effective_compaction_messages(history)

        assert _reported_skill_epochs(effective) == ([] if skill is None else [[skill]])
        assert all(" instructions</skill_content>" not in str(item.content) for item in effective)
        assert COMPACTION_SKILL_NOTE_PREFIX not in json.dumps(_embed_notes_into_request(effective))
        for item in effective:
            if item.role == "tool":
                assert isinstance(item.content, str)
                assert json.loads(item.content)["outcome"]["compacted"] is True
                # A later checkpoint retains the same digest and original size,
                # rather than digesting the previous digest again.
                assert digests.setdefault(item.id, item.content) == item.content


@pytest.mark.asyncio
async def test_compaction_drops_the_change_notes_of_the_ending_epoch() -> None:
    # The next prompt epoch pins every Tool, prompt block and effort these notes announced.
    note = ChatMessage.note(ToolChange("removed", "probe", "epoch-1").note_content())
    block_note = ChatMessage.note(PROMPT_BLOCK_CHANGE_NOTE_PREFIX + "{}")
    effort_note = ChatMessage.note(EFFORT_CHANGE_NOTE_PREFIX + "{}")
    history = [user("u1", "First task"), note, block_note, effort_note, assistant("a1", "Done")]

    history.append(
        await compact(
            history,
            service=CompactionService(RetainContextStrategy()),
            settings=CompactionSettings(strategy="retain-context"),
        )
    )

    effective = effective_compaction_messages(history)
    assert [item.id for item in effective if item.role != "note"] == ["u1", "a1"]
    assert not any(
        is_tool_change_note(item)
        or is_prompt_block_change_note(item)
        or is_effort_change_note(item)
        for item in effective
    )


def _plain_note(note_id: str) -> ChatMessage:
    return message(note_id, "note", f"Background result {note_id}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("appended", "carried_ids"),
    [
        pytest.param([], [], id="nothing-appended"),
        pytest.param([_plain_note("n1")], ["n1"], id="one-note"),
        pytest.param([_plain_note("n1"), _plain_note("n2")], ["n1", "n2"], id="notes-in-order"),
        pytest.param([user("u2", "Late input")], None, id="user-message"),
        pytest.param([assistant("a2", "Late answer")], None, id="assistant-message"),
        pytest.param(tool_step("late", "output"), None, id="tool-cycle"),
        pytest.param([checkpoint([user("u9", "Elsewhere")])], None, id="checkpoint"),
        pytest.param([_skill_note("alpha")], None, id="skill-context-note"),
        pytest.param(
            [ChatMessage.note(ToolChange("removed", "probe", "epoch-1").note_content())],
            None,
            id="tool-change-note",
        ),
        pytest.param(
            [ChatMessage.note(PROMPT_BLOCK_CHANGE_NOTE_PREFIX + "{}")],
            None,
            id="prompt-block-change-note",
        ),
        pytest.param(
            [ChatMessage.note(EFFORT_CHANGE_NOTE_PREFIX + "{}")],
            None,
            id="effort-change-note",
        ),
        pytest.param(
            [message("n3", "note", f"{COMPACTION_SKILL_NOTE_PREFIX}[]")],
            None,
            id="compaction-skills-note",
        ),
        pytest.param([_plain_note("n1"), user("u2", "Late input")], None, id="note-then-user"),
    ],
)
async def test_checkpoint_carries_only_plain_notes_appended_after_its_snapshot(
    appended: list[ChatMessage], carried_ids: list[str] | None
) -> None:
    # The Summary Model call runs outside the Session lock: a plain note appended
    # meanwhile follows the Tail in the checkpoint; anything else makes it stale.
    history = [user("u1", "First task"), assistant("a1", "Done")]
    prepared = await compact(
        history,
        service=CompactionService(RetainContextStrategy()),
        settings=CompactionSettings(strategy="retain-context"),
    )

    carried = carry_notes_into_checkpoint(prepared, appended)

    if carried_ids is None:
        assert carried is None
        return
    assert carried is not None
    uncarried_context = effective_compaction_messages([*history, prepared])
    context = effective_compaction_messages([*history, *appended, carried])
    assert context[: len(uncarried_context)] == uncarried_context
    assert [item.id for item in context[len(uncarried_context) :]] == carried_ids


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("strategy", "kept_ids"),
    [
        # Summary+Tail keeps the late note before its native Tail.
        ("summary_tail", ["n-late", "u2", "a2"]),
        # Continuation summarizes the whole request; the late note follows it.
        ("continuation", ["n-late"]),
    ],
)
@pytest.mark.parametrize(
    ("reused_id", "server_files"),
    [(False, True), (True, True), (False, False)],
    ids=["unique-ids", "reused-id", "ssh-reply-surface"],
)
async def test_checkpoint_keeps_notes_its_summarized_request_never_showed(
    strategy: str, kept_ids: list[str], reused_id: bool, server_files: bool
) -> None:
    # Another writer appended n-late after the live request was built: the
    # summary cannot cover it, so only the rendered note leaves active Context.
    head = [
        user("u1", "old request " * 100),
        message("n-shown", "note", ReplySurface.webui().to_note_content())
        if not server_files
        else _plain_note("n-shown"),
        assistant("a2" if reused_id else "a1", "old"),
    ]
    late = _plain_note("n-late")
    tail = [user("u2", "recent request"), assistant("a2", "recent response")]
    request = [
        {"id": "system-1", "role": "system", "content": "system"},
        *_embed_notes_into_request([*head, *tail], server_files=server_files),
    ]
    model = StubAdapter("SUMMARY")
    history = [*head, late, *tail]

    result = await compact(
        history,
        summary_adapter=model,
        settings=CompactionSettings(strategy=strategy, tail_tokens=_tail_token_span(tail)),
        request_messages=request,
        server_files=server_files,
        active_adapter=model,
        active_model_id="openai/summary",
    )

    effective = effective_compaction_messages([*history, result])
    assert [item.id for item in effective[1:]] == kept_ids
    assert "Background result n-late" not in str(model.requests[0]["messages"])


@pytest.mark.asyncio
async def test_compaction_compacts_skill_tool_carrier_without_breaking_its_cycle() -> None:
    skill_result_content = json.dumps(
        tool_success(
            {
                "name": "docx",
                "status": "loaded",
                "content": "Full document instructions",
                "environment_access": "Use DOCX_KEY through bash env_keys.",
            }
        ),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    messages = [
        user("t-skill", "Create a document"),
        *tool_step("skill", skill_result_content, name="skill", arguments={"name": "docx"}),
        assistant("a2", "Used the Skill"),
    ]

    result = await compact(
        messages,
        service=CompactionService(RetainContextStrategy()),
        settings=CompactionSettings(strategy="retain-context"),
    )
    effective = effective_compaction_messages([*messages, result])
    projected_result = next(item for item in effective if item.role == "tool")
    assert [item.content for item in effective if item.role == "user"] == ["Create a document"]

    assert [item.id for item in effective if item.role in {"assistant", "tool"}] == [
        "a-skill",
        "t-skill",
        "a2",
    ]
    assert is_compacted_tool_result_content(projected_result.content)
    assert json.loads(str(projected_result.content))["outcome"] == {
        "name": "docx",
        "status": "loaded",
        "compacted": True,
    }
    assert "Full document instructions" not in str(projected_result.content)
    assert "DOCX_KEY" not in str(projected_result.content)
