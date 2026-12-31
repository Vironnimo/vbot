"""Tests for the live activity file of one Sub-Agent Session."""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.chat import ChatMessage
from core.runs import (
    ASSISTANT_OUTPUT_DELTA_EVENT,
    ASSISTANT_OUTPUT_EVENT,
    REASONING_EVENT,
    TOOL_CALL_OUTPUT_EVENT,
    TOOL_CALL_RESULT_EVENT,
    TOOL_CALL_STARTED_EVENT,
    USER_MESSAGE_EVENT,
    Run,
    RunInterruptedError,
)
from core.sessions import SessionAddress
from core.storage import TemporaryFileManager
from core.subagents import activity as activity_module
from core.subagents.activity import SubAgentActivity
from core.subagents.forwarding import SubAgentActivities
from tests.core.subagents.subagents_test_support import SubAgentHarness
from tests.core.subagents.subagents_test_support import harness as harness

# The note that marks activity which never reached the file.
MISSING_NOTE = activity_module._MISSING_ACTIVITY_NOTE.strip()


async def _create(tmp_path: Path) -> SubAgentActivity:
    files = TemporaryFileManager(tmp_path)
    activity = await SubAgentActivity.create(
        files,
        path=files.root / "subagents/child.md",
        agent_id="worker",
        session_id="child-session",
    )
    assert activity is not None
    return activity


def _child_run(**options: Any) -> Run:
    return Run(run_id="child-run", agent_id="worker", session_id="child-session", **options)


async def _written(activity: SubAgentActivity) -> str:
    """Return the file once the ended Run's outcome and all earlier text are on disk."""
    await activity.drain()
    return activity.path.read_text(encoding="utf-8")


async def _turns() -> None:
    """Let the watcher handle what was emitted and a due flush hand it off."""
    for _ in range(5):
        await asyncio.sleep(0)


@contextmanager
def _busy_writer() -> Iterator[None]:
    """Keep the activity writer thread on one pending chunk until the block ends."""
    release = threading.Event()

    def hold() -> None:
        release.wait(timeout=10)

    assert activity_module._WRITER.hand_off(hold, limit=sys.maxsize)
    try:
        yield
    finally:
        release.set()


@pytest.mark.asyncio
async def test_activity_streams_assistant_and_safe_tool_summary_without_duplicates(
    tmp_path: Path,
) -> None:
    activity = await _create(tmp_path)
    run = _child_run()
    activity.follow(run)
    # The follower subscribes on its first step, while the child Run still works.
    await asyncio.sleep(0)

    run.emit(
        USER_MESSAGE_EVENT,
        {"message": ChatMessage.user(content="private user prompt").to_dict()},
    )
    run.emit(
        REASONING_EVENT,
        {
            "message": ChatMessage.assistant(
                model="test", content="", reasoning="hidden chain"
            ).to_dict()
        },
    )
    run.emit(ASSISTANT_OUTPUT_DELTA_EVENT, {"content_delta": "Hello"})
    run.emit(ASSISTANT_OUTPUT_DELTA_EVENT, {"content_delta": " world"})
    run.emit(
        ASSISTANT_OUTPUT_EVENT,
        {"message": ChatMessage.assistant(model="test", content="Hello world").to_dict()},
    )
    run.emit(
        TOOL_CALL_STARTED_EVENT,
        {
            "tool_call": {
                "id": "call-one",
                "name": "read",
                "arguments": {"path": "secret-argument.txt"},
            },
            "display": {"summary": "notes.md", "hidden_argument_keys": ["path"]},
        },
    )
    run.emit(TOOL_CALL_OUTPUT_EVENT, {"content_delta": "secret tool stdout"})
    run.emit(
        TOOL_CALL_RESULT_EVENT,
        {
            "tool_call": {"id": "call-one", "name": "read"},
            "result": {"ok": True, "data": {"content": "secret tool result"}},
        },
    )
    run.mark_completed(ChatMessage.assistant(model="test", content="Hello world"))

    text = await _written(activity)

    assert text.rstrip().endswith("completed (`child-run`)")
    assert MISSING_NOTE not in text
    assert text.count("Hello world") == 1
    assert "`read` started — notes.md" in text
    assert "`read` completed" in text
    assert "private user prompt" not in text
    assert "hidden chain" not in text
    assert "secret-argument.txt" not in text
    assert "secret tool stdout" not in text
    assert "secret tool result" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "cancelled", "settled-before-subscription"])
async def test_late_watcher_uses_the_complete_message_instead_of_a_replayed_suffix(
    tmp_path: Path, outcome: str
) -> None:
    activity = await _create(tmp_path)
    run = _child_run(event_retention_limit=3)
    run.emit(TOOL_CALL_STARTED_EVENT, {"tool_call": {"id": "call", "name": "read"}})
    for part in ("First ", "then ", "the ", "rest"):
        run.emit(ASSISTANT_OUTPUT_DELTA_EVENT, {"content_delta": part})
    activity.follow(run)
    if outcome != "settled-before-subscription":
        await _turns()
    finalized = outcome != "cancelled"
    if finalized:
        message = ChatMessage.assistant(model="test", content="First then the rest")
        run.emit(ASSISTANT_OUTPUT_EVENT, {"message": message.to_dict()})
        run.mark_completed(message)
    else:
        run.mark_cancelled()

    text = await _written(activity)
    assert text.count("then the rest") == 1
    assert ("First then the rest" in text) is finalized
    assert text.count(MISSING_NOTE) == 1
    assert text.index(MISSING_NOTE) < text.index("then the rest")


@pytest.mark.asyncio
async def test_activity_copies_non_streaming_assistant_output_and_failed_tool_state(
    tmp_path: Path,
) -> None:
    activity = await _create(tmp_path)
    run = _child_run()
    activity.follow(run)
    await asyncio.sleep(0)
    run.emit(
        ASSISTANT_OUTPUT_EVENT,
        {"message": ChatMessage.assistant(model="test", content="One-shot answer").to_dict()},
    )
    run.emit(
        TOOL_CALL_RESULT_EVENT,
        {
            "tool_call": {"id": "call-two", "name": "bash"},
            "result": {"ok": False, "error": {"message": "private failure body"}},
        },
    )
    run.mark_failed(RuntimeError("provider internals"))

    text = await _written(activity)

    assert text.rstrip().endswith("failed (`child-run`)")
    assert text.count("One-shot answer") == 1
    assert "`bash` failed" in text
    assert "private failure body" not in text
    assert "provider internals" not in text


@pytest.mark.asyncio
async def test_activity_records_interrupted_terminal_status(tmp_path: Path) -> None:
    activity = await _create(tmp_path)
    run = _child_run()
    activity.follow(run)

    run.mark_interrupted(RunInterruptedError("network"))

    text = await _written(activity)
    assert "Run status" in text
    assert text.rstrip().endswith("interrupted (`child-run`)")


@pytest.mark.asyncio
async def test_activity_writes_in_order_without_waiting_for_the_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(activity_module, "_FLUSH_INTERVAL_SECONDS", 0.0)
    activity = await _create(tmp_path)
    run = _child_run()

    with _busy_writer():
        activity.follow(run)
        await _turns()
        # Each step is handed to the writer as its own chunk.
        for word in ("alpha", "beta", "gamma"):
            run.emit(ASSISTANT_OUTPUT_DELTA_EVENT, {"content_delta": f"{word} "})
            await _turns()
        run.emit(TOOL_CALL_STARTED_EVENT, {"tool_call": {"id": "call-one", "name": "read"}})
        await _turns()
        run.emit(
            TOOL_CALL_RESULT_EVENT,
            {"tool_call": {"id": "call-one", "name": "read"}, "result": {"ok": True}},
        )
        await _turns()
        run.emit(
            ASSISTANT_OUTPUT_EVENT,
            {"message": ChatMessage.assistant(model="test", content="final answer").to_dict()},
        )
        run.mark_completed(ChatMessage.assistant(model="test", content="final answer"))
        await _turns()
        # The Run ran to its end while the writer had not written anything.
        assert "Run status" not in activity.path.read_text(encoding="utf-8")

    text = await _written(activity)

    in_file_order = [
        "running (`child-run`)",
        "alpha beta gamma",
        "`read` started",
        "`read` completed",
        "final answer",
        "completed (`child-run`)",
    ]
    positions = [text.find(part) for part in in_file_order]
    assert -1 not in positions, text
    assert positions == sorted(positions), text


@pytest.mark.asyncio
async def test_writer_backlog_drops_assistant_text_but_keeps_headings_tools_and_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(activity_module, "_FLUSH_INTERVAL_SECONDS", 0.0)
    # The busy writer's pending chunk alone fills the backlog.
    monkeypatch.setattr(activity_module, "_PENDING_WRITE_LIMIT", 1)
    activity = await _create(tmp_path)
    run = _child_run()

    with _busy_writer():
        activity.follow(run)
        await _turns()
        # A section's first chunk carries its heading and is written in full.
        run.emit(ASSISTANT_OUTPUT_DELTA_EVENT, {"content_delta": "Streaming"})
        await _turns()
        run.emit(ASSISTANT_OUTPUT_DELTA_EVENT, {"content_delta": " dropped text"})
        await _turns()
        run.emit(TOOL_CALL_STARTED_EVENT, {"tool_call": {"id": "call-one", "name": "read"}})
        await _turns()
        run.mark_completed(ChatMessage.assistant(model="test", content="Streaming"))

    text = await _written(activity)

    assert "dropped text" not in text
    in_file_order = [
        "running (`child-run`)",
        "— Assistant",
        "Streaming",
        MISSING_NOTE,
        "— Tool",
        "`read` started",
        "completed (`child-run`)",
    ]
    positions = [text.find(part) for part in in_file_order]
    assert -1 not in positions, text
    assert positions == sorted(positions), text
    assert text.rstrip().endswith("completed (`child-run`)")


@pytest.mark.asyncio
async def test_activity_records_the_outcome_after_the_run_evicted_its_watcher(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="vbot.subagents.activity")
    activity = await _create(tmp_path)
    run = _child_run(subscriber_queue_limit=1)
    activity.follow(run)
    await asyncio.sleep(0)

    # Two events before the watcher's next step overflow its queue: the Run
    # evicts it and its event stream ends while the Run keeps working.
    run.emit(ASSISTANT_OUTPUT_DELTA_EVENT, {"content_delta": "early"})
    run.emit(ASSISTANT_OUTPUT_DELTA_EVENT, {"content_delta": "lost"})
    await _turns()
    run.mark_cancelled()

    text = await _written(activity)

    assert "lost" not in text
    assert MISSING_NOTE in text
    assert text.rstrip().endswith("cancelled (`child-run`)")
    assert [
        record.levelno for record in caplog.records if record.name == "vbot.subagents.activity"
    ] == [logging.WARNING]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expired"), [("append", False), ("append", True), ("reopen", False)]
)
async def test_activity_write_failure_keeps_the_run_result_and_marks_the_retained_transcript(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
    expired: bool,
) -> None:
    files = TemporaryFileManager(tmp_path)
    runtime: Any = SimpleNamespace(storage=SimpleNamespace(temporary_files=files))
    activities = SubAgentActivities(runtime)
    child = SessionAddress(None, "worker", "child-session")
    parent = SessionAddress(None, "parent", "parent-session")
    activity = await activities.ensure(child, "generation", parent=parent)
    assert activity is not None
    transcript = activity.path
    before = transcript.read_bytes()
    original_open = Path.open

    def fail_reopen(path: Path) -> None:
        raise PermissionError("Lease unavailable")

    def fail_activity_append(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == transcript and args and args[0] == "a":
            raise OSError("disk unavailable")
        return original_open(path, *args, **kwargs)

    # A captured LogRecord would retain the injected OSError's traceback and watcher.
    with (
        monkeypatch.context() as patch,
        caplog.at_level(logging.ERROR, logger="vbot.subagents.activity"),
    ):
        if failure == "reopen":
            patch.setattr(files, "reopen", fail_reopen)
        else:
            patch.setattr(Path, "open", fail_activity_append)
        run = _child_run()
        activities.follow(activity, run)
        expected = ChatMessage.assistant(model="test", content="canonical result")
        run.mark_completed(expected)
        assert await run.wait() is expected
        await activities.drain()
    assert transcript.read_bytes() == before

    old = weakref.ref(activity)
    del activity
    await _turns()
    assert old() is None
    if expired:
        transcript.unlink()
    resumed = await activities.ensure(child, "generation", parent=parent)
    assert resumed is not None
    for run_id in ("second", "third"):
        run = Run(run_id=run_id, agent_id="worker", session_id="child-session")
        activities.follow(resumed, run)
        run.mark_completed(expected)
        await activities.drain()
    text = transcript.read_text(encoding="utf-8")
    assert text.count(MISSING_NOTE) == (0 if expired else 1)
    assert text.index("completed (`second`)") < text.index("completed (`third`)")


@pytest.mark.asyncio
async def test_activity_allocation_retries_after_a_temporary_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = TemporaryFileManager(tmp_path)
    runtime: Any = SimpleNamespace(storage=SimpleNamespace(temporary_files=files))
    activities = SubAgentActivities(runtime)
    child = SessionAddress(None, "worker", "child-session")
    parent = SessionAddress(None, "coder", "parent-session")

    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise PermissionError("temporary sharing conflict")

    with monkeypatch.context() as patch:
        patch.setattr(files, "reopen", unavailable)
        assert await activities.ensure(child, "generation", parent=parent) is None

    activity = await activities.ensure(child, "generation", parent=parent)
    assert activity is not None
    try:
        assert await activities.ensure(child, "generation", parent=parent) is activity
        assert activity.path.is_file()
    finally:
        activity.release()
        await activities.drain()
    path = activity.path
    old_activity = weakref.ref(activity)
    del activity
    await _turns()
    assert old_activity() is None
    resumed = await activities.ensure(child, "generation", parent=parent)
    assert resumed is not None and resumed.path == path
    await activities.drain()


@pytest.mark.asyncio
async def test_delayed_activity_allocation_leaves_other_starts_and_answers_available(
    harness: SubAgentHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("core.subagents._activity_files._ACTIVITY_CREATE_TIMEOUT_SECONDS", 0)
    abandoned = asyncio.get_running_loop().create_future()
    release = SubAgentActivity.release

    def record_release(activity: SubAgentActivity) -> None:
        release(activity)
        abandoned.set_result(activity.path)

    monkeypatch.setattr(SubAgentActivity, "release", record_release)
    with _busy_writer():
        first = await harness.spawn("first")
        second = await harness.spawn("second")
        assert all("activity_note" not in child for child in (first, second))
        for turn in harness.loop.turns:
            await harness.answer_for(turn)
        assert len(harness.triggers.notices) == 2
        assert all(notice.target == harness.parent for notice in harness.triggers.notices)
    path = await asyncio.wait_for(abandoned, 3)
    await activity_module._WRITER.drain()  # noqa: SLF001
    assert path not in harness.storage.temporary_files._active  # noqa: SLF001


@pytest.mark.asyncio
async def test_one_file_records_each_followed_run_in_start_order(tmp_path: Path) -> None:
    temporary_files = TemporaryFileManager(tmp_path)
    activity = await SubAgentActivity.create(
        temporary_files,
        path=temporary_files.root / "subagents/child.md",
        agent_id="worker",
        session_id="child-session",
    )
    assert activity is not None
    first = Run(run_id="first-run", agent_id="worker", session_id="child-session")
    second = Run(run_id="second-run", agent_id="worker", session_id="child-session")
    activity.follow(first)
    activity.follow(second)
    second.mark_completed(ChatMessage.assistant(model="test", content="second answer"))
    first.mark_completed(ChatMessage.assistant(model="test", content="first answer"))
    await activity.drain()

    text = activity.path.read_text(encoding="utf-8")
    assert text.index("completed (`first-run`)") < text.index("running (`second-run`)")
    assert text.rstrip().endswith("completed (`second-run`)")
    # Between Runs the file is no longer protected, so retention can collect it;
    # the next Run protects it again.
    assert activity.path not in temporary_files._active  # noqa: SLF001
    third = Run(run_id="third-run", agent_id="worker", session_id="child-session")
    activity.follow(third)
    await _turns()
    await activity_module._WRITER.drain()  # noqa: SLF001
    assert activity.path in {path.resolve() for path in temporary_files._active}  # noqa: SLF001
    third.mark_completed(ChatMessage.assistant(model="test", content="third"))
    await activity.drain()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["delivered", "failed", "cancelled"])
async def test_delivery_receipts_outlive_the_run_and_protect_the_activity_file(
    tmp_path: Path, outcome: str
) -> None:
    files = TemporaryFileManager(tmp_path)
    activity = await SubAgentActivity.create(
        files, path=files.root / "subagents/child.md", agent_id="worker", session_id="child"
    )
    assert activity is not None
    run = _child_run()
    activity.follow(run)
    delivery: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    activity.track_delivery(
        delivery,
        delivery_id="delivery-one",
        run_id=run.id,
        parent=SessionAddress(None, "parent", "parent-session"),
        answer_ids=("main-report", "addendum"),
    )
    run.mark_completed(ChatMessage.assistant(model="test", content="done"))
    text = await _written(activity)
    assert "Pending:" in text
    assert "Delivered:" not in text
    assert activity.path in {path.resolve() for path in files._active}  # noqa: SLF001
    if outcome == "delivered":
        delivery.set_result(None)
    elif outcome == "failed":
        delivery.set_exception(RuntimeError("Parent persistence failed"))
    else:
        delivery.cancel()
    await asyncio.sleep(0)  # Future callbacks, without waiting on wall-clock time.
    text = await _written(activity)
    expected = {
        "delivered": "Delivered: stored in the Parent Session.",
        "failed": "Delivery failed: Parent persistence failed",
        "cancelled": "Cancelled before delivery was confirmed.",
    }[outcome]
    assert expected in text
    assert text.count("delivery-one") == text.count("main-report") == text.count("addendum") == 2
    assert activity.path not in {path.resolve() for path in files._active}  # noqa: SLF001
