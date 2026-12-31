"""Session history: appends, cursors, journals, stored Message shapes, Recall context."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sqlite3
from dataclasses import replace

import pytest

import core.sessions._store_codec as session_store_module
from core.chat import ChatMessage
from core.chat.content_blocks import FileMentionBlock, TextBlock
from core.chat.errors import ChatSessionError
from core.chat.messages import MessageSender, ToolCall, ToolCallRejection
from core.chat.output_files import AssistantFileReference
from core.prompts.pinned_context import PINNED_SKILL_CATALOG_SLOT
from core.sessions import (
    ChatSession,
    PromptEpoch,
    ToolResultFacts,
    ToolResultPayload,
    editable_session_message_index,
)
from core.sessions.errors import SessionNotFoundError
from core.sessions.history import skill_tool_activation
from core.skills.policy import SkillPackageRef
from tests.core.sessions.history_fixtures import complete_run
from tests.core.sessions.sessions_test_support import _address


def test_cursor_reads_only_messages_appended_after_the_snapshot(manager) -> None:
    session = manager.create("coder", session_id="session-one")
    session.append(ChatMessage.user("first"))
    initial = session.load_since()
    assert initial is not None
    assert len(initial.messages) == 1

    unchanged = session.load_since(initial.cursor)
    assert unchanged is not None
    assert unchanged.messages == () and unchanged.cursor == initial.cursor
    session.append(ChatMessage.assistant(model="test", content="second"))
    appended = session.load_since(initial.cursor)
    assert appended is not None
    assert [message.content for message in appended.messages] == ["second"]
    # A cursor whose anchor names another record belongs to a different history.
    assert session.load_since(replace(initial.cursor, last_message_id="other")) is None
    assert session.load_since(replace(appended.cursor, last_message_id="other")) is None
    assert session.load_since(replace(appended.cursor, next_seq=3)) is None


@pytest.mark.asyncio
async def test_append_returns_every_record_since_the_cursor(manager) -> None:
    session = manager.create("coder", session_id="session-one")
    manager.mutate_metadata(session.address, lambda metadata: metadata.update({"other": 1}))
    session.start_run("run-one")
    session.append(ChatMessage.user("first"))
    initial = session.load_since()
    assert initial is not None
    manager.get(session.address).append(ChatMessage.note("written by another accessor"))
    # Even an empty batch owes the caller the delta and its transaction checks.
    assert await session.append_many_async([], since=initial.cursor) == session.load_since(
        initial.cursor
    )
    with pytest.raises(SessionNotFoundError):
        await session.append_many_async([], expected_generation_id="retired")
    with pytest.raises(ChatSessionError):
        await session.append_many_async([], accessor_input_ids=("queued",))
    with pytest.raises(ChatSessionError):
        await session.append_many_async(
            [], tool_results={"call": ToolResultFacts("completed", True)}
        )

    delta = session.append_many(
        [ChatMessage.assistant(model="test", content="second")],
        since=initial.cursor,
        metadata_update={"context_commands_ran": {"note_id": "saved-note"}},
        expected_generation_id=session.generation_id,
    )

    assert delta is not None
    assert [message.role for message in delta.messages] == ["note", "assistant"]
    assert [message.role for message in delta.active_messages] == ["note", "assistant"]
    latest = session.load_since()
    assert latest is not None and delta.cursor == latest.cursor
    assert manager.metadata_value(session.address, "other") == 1
    assert manager.metadata_value(session.address, "context_commands_ran") == {
        "note_id": "saved-note"
    }
    # Invalid metadata rolls back the accompanying history and cursor too.
    with pytest.raises(ChatSessionError):
        session.append_many([ChatMessage.note("rejected")], metadata_update={"seen_skills": []})
    with pytest.raises(SessionNotFoundError):
        session.append_many(
            [ChatMessage.note("wrong generation")],
            metadata_update={"other": 2},
            expected_generation_id="retired",
        )
    assert manager.metadata_value(session.address, "other") == 1
    unchanged = session.load_since()
    assert unchanged is not None and unchanged.cursor == latest.cursor


def test_compaction_checkpoint_commits_only_while_its_cursor_is_current(manager) -> None:
    session = manager.create("coder", session_id="session-one")
    session.append(ChatMessage.user("first"))
    snapshot = session.load_since()
    assert snapshot is not None
    affinity = manager.prompt_cache_affinity_id(session.address)
    checkpoint = ChatMessage.compaction_checkpoint(
        summary="Summary.", projection=[], compacted_token_count=1
    )
    manager.get(session.address).append(ChatMessage.note("written by another accessor"))

    epoch = PromptEpoch(
        pins={PINNED_SKILL_CATALOG_SLOT: {"catalog": "new"}}, seen_skills=("alpha",)
    )
    stale = session.commit_compaction(checkpoint, since=snapshot.cursor, epoch=epoch)

    assert stale is None
    assert [message.role for message in session.load()] == ["user", "note"]
    assert manager.prompt_pin(session.address, PINNED_SKILL_CATALOG_SLOT) is None
    assert manager.seen_skills(session.address) is None
    assert manager.prompt_cache_affinity_id(session.address) == affinity

    current = session.load_since()
    assert current is not None
    committed = session.commit_compaction(checkpoint, since=current.cursor, epoch=epoch)

    assert committed is not None
    assert [message.id for message in committed.messages] == [checkpoint.id]
    latest = session.load_since()
    assert latest is not None and committed.cursor == latest.cursor
    # Older checkpoints carried raw Provider measurements both in the Compaction call
    # and in the projected tail. Keep its actual bill and the valid sibling in each.
    usage = {"input_tokens": 17, "output_tokens": 2**62, "reported_cost_usd": 0.2}
    tail = ChatMessage.assistant(model="test", content="done").to_dict()
    projection = [*(checkpoint.projection or []), {**tail, "usage": usage}]

    def older_usage(connection):
        connection.execute(
            "UPDATE checkpoint_entries SET usage_extra_json=?",
            (json.dumps({"model_call": {"model": "test", "usage": usage}}),),
        )
        connection.execute(
            "UPDATE checkpoint_projections SET projection_json=?", (json.dumps(projection),)
        )

    manager.database.write(older_usage)
    historical = session.load_since()
    assert historical is not None
    checkpoint_row = historical.messages[-1]
    measured = {"input_tokens": 17, "reported_cost_usd": 0.2}
    assert checkpoint_row.usage["model_call"]["usage"] == measured
    assert checkpoint_row.projection[-1]["usage"] == measured
    assert manager.usage_history()[-1]["usage"] == measured
    assert manager.prompt_pin(session.address, PINNED_SKILL_CATALOG_SLOT) == {"catalog": "new"}
    assert manager.seen_skills(session.address) == frozenset({"alpha"})
    assert manager.prompt_cache_affinity_id(session.address) == affinity


@pytest.mark.parametrize("resource_shape", ["none", "legacy", "directory"])
def test_skill_activation_cache_follows_checkpoints_and_history_edits(
    manager, monkeypatch, resource_shape: str
) -> None:
    session = manager.create("coder", session_id="skill-cache")
    session.append(ChatMessage.user("start"))
    session.activate_skill_context("alpha", {"activation_content": "ALPHA"})
    resources = (
        {}
        if resource_shape == "none"
        else {
            "resource_files": {
                "guidance": "RESOURCE-GUIDANCE",
                "files": ["C:/skills/gamma/scripts/run.py", "references/a.md"],
                **({"directory": "C:/skills/gamma"} if resource_shape == "directory" else {}),
            }
        }
    )
    skill_result = ChatMessage.tool(
        tool_call_id="skill-1",
        name="skill",
        content=json.dumps(
            {
                "ok": True,
                "data": {"status": "loaded", "name": "gamma", "content": "GAMMA", **resources},
            }
        ),
    )
    session.start_run("run-1").append_many(
        [
            ChatMessage.assistant(
                model="test",
                content=None,
                tool_calls=[ToolCall(id="skill-1", name="skill", arguments={"name": "gamma"})],
            ),
            skill_result,
        ]
    )
    gamma = skill_tool_activation(skill_result)
    assert gamma is not None
    if resource_shape == "directory":
        assert gamma[1].count("C:/skills/gamma") == 1
        assert "- scripts/run.py" in gamma[1]
    elif resource_shape == "legacy":
        assert "- C:/skills/gamma/scripts/run.py" in gamma[1]
    edited = ChatMessage.user("edited away")
    session.append(edited)
    checkpoint = ChatMessage.compaction_checkpoint(
        summary="checkpoint", projection=[], compacted_token_count=1
    )

    def no_full_load(_self):
        raise AssertionError("the Skill cache must not load the full history")

    monkeypatch.setattr(ChatSession, "load", no_full_load)
    session.append_many([checkpoint])
    assert session.activated_skill_contents() == {}
    session.activate_skill_context("beta", {"activation_content": "BETA"})
    assert session.activated_skill_contents() == {"beta": "BETA"}
    assert manager.get(session.address).activated_skill_contents() == {"beta": "BETA"}

    # The edit deactivates the checkpoint and the later activation; the
    # activations before the edited message become current again.
    session.apply_edit(edited.id, [ChatMessage.user("replacement")])

    expected = {"alpha": "ALPHA", gamma[0]: gamma[1]}
    assert session.activated_skill_contents() == expected
    assert manager.get(session.address).activated_skill_contents() == expected
    # The same instructions loaded from another package count as a fresh
    # activation, and both identity and deduplication survive a reload.
    package = SkillPackageRef("agent", "alpha", "owner")
    data = {"activation_content": "ALPHA"}
    # An unsuccessful write cannot activate a package or suppress its retry.
    missing = session.for_run("missing")
    append = missing.append

    def check_uncommitted(note):
        assert session.activated_skill_packages()["alpha"] is None
        append(note)

    monkeypatch.setattr(missing, "append", check_uncommitted)
    with pytest.raises(ChatSessionError):
        missing.activate_skill_context("alpha", data, package=package)
    assert session.activated_skill_contents() == expected
    assert session.activated_skill_packages()["alpha"] is None
    assert session.activate_skill_context("alpha", data, package=package)
    reloaded = manager.get(session.address)
    assert not reloaded.register_skill_activation("alpha", "ALPHA", package)
    assert reloaded.register_skill_activation("alpha", "ALPHA", replace(package, location="other"))


@pytest.mark.parametrize("checkpoint_after", [False, True])
def test_activation_racing_a_cache_refresh_follows_committed_order(
    manager, monkeypatch, checkpoint_after
) -> None:
    session = manager.create("coder")
    writer = session.start_run("activate")
    package = SkillPackageRef("agent", "alpha", "owner")
    append = writer.append

    def refresh_during_append(note):
        session.activated_skill_contents(session.load_active())
        session.register_skill_activation("manual", "active")
        append(note)
        if checkpoint_after:
            session.append(
                ChatMessage.compaction_checkpoint(
                    summary="checkpoint", projection=[], compacted_token_count=1
                )
            )

    monkeypatch.setattr(writer, "append", refresh_during_append)
    assert writer.activate_skill_context("alpha", {"activation_content": "A"}, package=package)
    assert session.activated_skill_contents() == (
        {} if checkpoint_after else {"alpha": "A", "manual": "active"}
    )
    assert session.activated_skill_packages() == (
        {} if checkpoint_after else {"alpha": package, "manual": None}
    )


def test_recent_tool_results_hold_what_the_model_received_newest_first(manager) -> None:
    session = manager.create("coder", session_id="results").start_run("run-1")

    def run_tool(call_id: str, second: int, content: str, **fields) -> None:
        at = f"2026-01-01T00:00:{second:02}+00:00"
        call = ToolCall(id=call_id, name="bash", arguments={"command": f"cat {call_id}.txt"})
        messages = [
            ChatMessage.assistant(model="test", content=None, tool_calls=[call]),
            ChatMessage.tool(
                tool_call_id=call_id,
                name="bash",
                content=content,
                timing={"started_at": at, "completed_at": at, "duration_ms": 0},
            ),
        ]
        session.append_many([replace(message, **fields) for message in messages])

    def contents(**bounds) -> list[str]:
        return [result.content for result in session.recent_tool_results(**bounds)]

    # Long enough to be stored compressed.
    run_tool("a", 1, "first " * 2000)
    session.append(
        ChatMessage.compaction_checkpoint(
            summary="Summary.", projection=[], compacted_token_count=1
        )
    )
    run_tool("b", 2, "second")
    run_tool("inner", 3, "intermediate", programmatic=True, parent_tool_call_id="b")
    edited = ChatMessage.user("edited away")
    session.append(edited)
    run_tool("c", 4, "withdrawn")
    session.apply_edit(edited.id, [ChatMessage.user("replacement")])

    # Neither a program's intermediate result nor an edited-away one was kept.
    assert contents() == ["second", "first " * 2000]
    newest = next(iter(session.recent_tool_results()))
    assert json.loads(newest.arguments_json) == {"command": "cat b.txt"}
    assert contents(started_after="2026-01-01T00:00:01.000000Z") == ["second"]
    assert contents(limit=1) == contents(max_characters=100) == ["second"]


@pytest.mark.asyncio
async def test_package_owner_rename_invalidates_audit_and_inherited_view_cursors(manager) -> None:
    session = manager.create("receiver", session_id="uses-shared-package")
    package = SkillPackageRef("agent", "debugging", "owner")
    session.activate_skill_context("debugging", {"activation_content": "DEBUG"}, package=package)
    other = replace(ChatMessage.note("unrelated"), skill_package=replace(package, location="other"))
    session.append(other)
    fork = await manager.fork(session.address)
    before = session.load_since()
    inherited_before = fork.load_since()
    assert before is not None and inherited_before is not None

    manager.retarget_identity_agent_sessions("owner", "renamed")

    assert session.load_since(before.cursor) is None
    assert fork.load_since(inherited_before.cursor) is None
    assert session.load()[0].skill_package == replace(package, location="renamed")
    assert fork.load_active()[0].skill_package == replace(package, location="renamed")
    assert session.load()[-1].skill_package == other.skill_package
    fresh = session.load_since()
    assert fresh is not None and session.load_since(fresh.cursor) is not None


def test_edit_targets_only_an_own_plain_text_user_message_after_the_latest_takeover() -> None:
    first = ChatMessage.user("first")
    replacement = ChatMessage.user("replacement")

    assert editable_session_message_index([first, replacement], replacement.id) == 1
    with pytest.raises(ChatSessionError, match="non-empty"):
        editable_session_message_index([first], "")
    with pytest.raises(ChatSessionError, match="not active"):
        editable_session_message_index([replacement], first.id)

    structured = ChatMessage.user([])
    with pytest.raises(ChatSessionError, match="plain-text"):
        editable_session_message_index([structured], structured.id)

    peer = ChatMessage.user(
        "message from a peer",
        sender=MessageSender(id="ses_peer", display_name="coder", kind="session"),
    )
    with pytest.raises(ChatSessionError):
        editable_session_message_index([peer], peer.id)

    takeover = ChatMessage.agent_takeover(from_address="alpha", to_address="beta")
    with pytest.raises(ChatSessionError, match="takeover"):
        editable_session_message_index([first, takeover], first.id)
    reused = replace(replacement, id=first.id)
    # Public ids do not identify a unique sequence. The newest current User
    # entry remains editable, matching the store even across a takeover.
    assert editable_session_message_index([first, takeover, reused], first.id) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("write", ["flush", "async-flush", "batch", "edit"])
async def test_deferred_notes_keep_their_existing_ordering(
    manager, monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    session = manager.create("coder", session_id="session-one")
    user = ChatMessage.user("original")
    if write == "edit":
        session.append(user)
    session.begin_defer_notes()
    session.add_note("first")
    session.add_note("second")

    async def persist() -> None:
        if write == "async-flush":
            await session.flush_deferred_notes_async()
        elif write == "flush":
            session.flush_deferred_notes()
        elif write == "batch":
            await session.append_many_async(session.take_deferred_notes())
        else:
            session.apply_edit(user.id, [*session.take_deferred_notes(), user])

    operation = "apply_edit" if write == "edit" else "append_messages"
    original = getattr(session._store, operation)

    def fail(*args, **kwargs):
        raise OSError("write failed")

    monkeypatch.setattr(session._store, operation, fail)
    with pytest.raises(OSError):
        await persist()

    def write_with_new_note(*args, **kwargs):
        # New deferred work must not be removed when the old batch commits.
        session.begin_defer_notes()
        session.add_note("third")
        return original(*args, **kwargs)

    monkeypatch.setattr(session._store, operation, write_with_new_note)
    await persist()
    monkeypatch.setattr(session._store, operation, original)
    await session.flush_deferred_notes_async()
    await session.flush_deferred_notes_async()

    assert [message.content for message in session.load_active() if message.role == "note"] == [
        "first",
        "second",
        "third",
    ]
    assert [message.content for message in session.drain_pending_notes()] == [
        "first",
        "second",
        "third",
    ]


def test_tool_result_persisted_needs_the_call_and_its_result_in_that_session(manager) -> None:
    session = manager.create("coder", session_id="handoff")
    other = manager.create("coder", session_id="other")
    run = session.start_run("run-one")
    assistant = ChatMessage.assistant(
        model="test",
        content=None,
        tool_calls=[ToolCall(id="call-one", name="bash", arguments={"command": "vbot update"})],
    )
    run.append_many([ChatMessage.user("update"), assistant])
    run.assistant_message_id = assistant.id

    def persisted(address, run_id="run-one") -> bool:
        return bool(asyncio.run(manager.tool_result_persisted_async(address, run_id, "call-one")))

    # Requested but not yet answered is not durable.
    assert persisted(session.address) is False
    run.append(ChatMessage.tool(tool_call_id="call-one", name="bash", content="ok"))
    assert persisted(session.address) is True
    assert persisted(session.address, "other-run") is False
    # A side conversation stores its own frozen copies of the in-progress Run.
    side = asyncio.run(manager.fork(session.address, side_chat_note="Context"))
    assert persisted(side.address) is False
    assert persisted(other.address) is False
    with pytest.raises(SessionNotFoundError):
        persisted(_address("coder", "missing"))


@pytest.mark.parametrize("thinking_effort", ["high", ""])
def test_role_specific_relational_message_storage_round_trips(
    indexed_manager, tmp_path, monkeypatch, thinking_effort
) -> None:
    session = indexed_manager.create("coder", session_id="normalized")
    user = ChatMessage.user(
        [
            TextBlock(type="text", text="inspect the normalized store"),
            FileMentionBlock(
                type="file_mention",
                path="core/example.py",
                status="inlined",
                text="VALUE = 1",
                size_bytes=9,
            ),
        ],
        sender=MessageSender(id="human-one", display_name="Ada", role="admin"),
    )
    assistant = ChatMessage.assistant(
        model="provider/model",
        thinking_effort=thinking_effort,
        content="file:C:\\tmp\\result.md#overview\nfile:source.py\nattach:missing.zip\nattach:report.zip",
        reasoning="reasoning text",
        reasoning_summary=["**First**\n\nReasoning", "**Second**\n\nMore reasoning"],
        reasoning_meta={"provider_state": {"opaque": True}},
        reasoning_scope="turn",
        reasoning_timing={
            "started_at": "2026-08-31T12:00:00.000000Z",
            "completed_at": "2026-08-31T12:00:01.000000Z",
            "duration_ms": 1000,
            "clock": "monotonic",
        },
        phase="analysis",
        usage={
            "input_tokens": 12,
            "output_tokens": 4,
            "cache_read_tokens": 2,
            "output_tokens_estimated": True,
            "estimated": True,
            "provider_detail": {"tier": "test"},
        },
        tool_calls=[
            ToolCall(
                id="call-one",
                name="read",
                arguments={"path": "README.md"},
                rejection=ToolCallRejection(
                    code="policy",
                    message="not dispatched",
                    fingerprint="fingerprint",
                ),
            ),
            ToolCall(
                id="call-two",
                name="bash",
                arguments={"command": "echo ok"},
                argument_sequence_index=0,
                argument_sequence_length=2,
            ),
        ],
        interrupted=True,
        interruption_cause="user",
        output_files=[
            AssistantFileReference(
                line_index=0,
                path="C:\\tmp\\result.md",
                start_index=0,
                end_index=len("file:C:\\tmp\\result.md#overview"),
                heading="overview",
            ),
            AssistantFileReference(
                1,
                "/work/source.py",
                0,
                len("file:source.py"),
                label="Source",
                line=4,
                ssh_directory={"host": "build", "path": "/work"},
            ),
            AssistantFileReference(
                2, "missing.zip", 0, len("attach:missing.zip"), error="unavailable"
            ),
            AssistantFileReference(
                3, "/work/report.zip", 0, len("attach:report.zip"), attachment_id="att_report"
            ),
        ],
    )
    tool = ChatMessage.tool(
        tool_call_id="call-one",
        name="read",
        content=(
            '{"ok":false,"error":{"code":"denied","message":"not available",'
            '"retryable":false,"attempts_made":2},"data":null,"artifacts":[]}'
        ),
        timing={
            "started_at": "2026-08-31T12:00:01.000000Z",
            "completed_at": "2026-08-31T12:00:02.000000Z",
            "duration_ms": 1000,
            "clock": "monotonic",
        },
        tool_display={"version": 1, "summary": "read README"},
    )
    run_summary = ChatMessage.run_summary(
        run_id="run-one",
        work_id="work-one",
        status="interrupted",
        timing={
            "started_at": "2026-08-31T12:00:00.000000Z",
            "completed_at": "2026-08-31T12:00:03.000000Z",
            "duration_ms": 3000,
            "clock": "monotonic",
        },
        iteration_count=2,
        change_stats={
            "files": 1,
            "added": 3,
            "removed": 1,
            "paths": ["core/example.py"],
            "file_stats": [{"path": "core/example.py", "added": 3, "removed": 1}],
            "source": "git",
        },
    )

    assert run_summary.timing is not None
    run_summary = dataclasses.replace(run_summary, timestamp=run_summary.timing["completed_at"])
    facts = ToolResultFacts(
        "failed", ok=False, error_code="denied", error_retryable=False, error_attempts=2
    )
    writer = session.start_run("run-one")
    writer.append_many([user, assistant, tool], tool_results={"call-one": facts})
    stored_summary = complete_run(writer, run_summary)

    assert stored_summary == dataclasses.replace(run_summary, id=stored_summary.id)
    assert session.load() == [
        *(dataclasses.replace(message, run_id="run-one") for message in [user, assistant, tool]),
        stored_summary,
    ]
    with sqlite3.connect(tmp_path / "sessions.db") as connection:
        # Older readers must never expose a remote, failed or saved link as a live local file.
        assert connection.execute(
            "SELECT path FROM assistant_output_files ORDER BY ordinal"
        ).fetchall() == [("C:\\tmp\\result.md",), ("/",), ("/",), ("/",)]
        # The Tool result's text lives once, in its own entry; the call keeps
        # the outcome Chat reported.
        assert connection.execute(
            """
            SELECT c.status, c.result_ok, c.error_code, c.error_retryable, c.error_attempts,
                   t.content
            FROM tool_calls AS c
            JOIN entries AS e ON e.entry_key = c.result_entry_key
            JOIN entry_text AS t ON t.entry_key = e.entry_key
            WHERE c.call_id = 'call-one'
            """
        ).fetchone() == ("failed", 0, "denied", 0, 2, tool.content)
        # A call left without a result ends with its interrupted Run.
        assert connection.execute(
            "SELECT status, result_entry_key FROM tool_calls WHERE call_id = 'call-two'"
        ).fetchone() == ("interrupted", None)
        # Usage provenance is stored per counter; the whole-turn summary is derived on read.
        assert connection.execute(
            "SELECT input_tokens_estimated, output_tokens_estimated, usage_extra_json "
            "FROM assistant_entries WHERE usage_present = 1"
        ).fetchone() == (None, 1, '{"provider_detail":{"tier":"test"}}')
        # Per-file line counts live on the changed path's own row.
        assert connection.execute(
            "SELECT path, lines_added, lines_removed FROM run_change_paths"
        ).fetchall() == [("core/example.py", 3, 1)]
        entries_before = connection.execute("SELECT COUNT(*) FROM entries").fetchone()[0]

    def fail_message_reconstruction(*_args, **_kwargs):
        raise AssertionError("A fork must not read or copy Messages")

    with monkeypatch.context() as patch:
        patch.setattr(session_store_module, "insert_entry", fail_message_reconstruction)
        forked = asyncio.run(indexed_manager.fork(session.address, target_agent_id="reviewer"))

    with sqlite3.connect(tmp_path / "sessions.db") as connection:
        assert connection.execute("SELECT COUNT(*) FROM entries").fetchone()[0] == entries_before
    assert forked.load_active() == session.load()
    fork_hits = indexed_manager.search_messages(
        "normalized",
        project_id=forked.address.project_id,
        agent_id=forked.address.agent_id,
        session_id=forked.address.session_id,
    ).hits
    assert [(hit.message_id, hit.address) for hit in fork_hits] == [(user.id, forked.address)]

    # Runs recorded before per-file counts existed report their paths without them.
    with sqlite3.connect(tmp_path / "sessions.db") as connection:
        connection.execute("UPDATE run_change_paths SET lines_added = NULL, lines_removed = NULL")
    assert session.load()[-1].change_stats == {
        "files": 1,
        "added": 3,
        "removed": 1,
        "paths": ["core/example.py"],
        "source": "git",
    }


@pytest.mark.asyncio
async def test_lone_surrogates_are_stored_as_replacement_characters(manager, tmp_path) -> None:
    # Half a character, or a byte that was not UTF-8, is a lone surrogate in a
    # str; UTF-8 cannot encode it, so no write may fail on one.
    lone = "\ud83d"
    session = manager.create("coder")
    writer = session.start_run("run")
    await writer.append_stream_draft_async(
        model="test",
        reasoning_delta=lone,
        content_delta=f"a{lone}",
        tool_calls=[{"id": "call-one", "name": "read", "arguments": {"path": lone}}],
    )
    with sqlite3.connect(tmp_path / "sessions.db") as connection:
        assert connection.execute(
            "SELECT reasoning_delta, content_delta, tool_calls_json FROM run_stream_drafts"
        ).fetchall() == [
            (
                "\ufffd",
                "a\ufffd",
                '[{"id": "call-one", "name": "read", "arguments": {"path": "\ufffd"}}]',
            )
        ]
    call_id = f"call-{lone}"
    assistant = ChatMessage.assistant(
        model="test",
        content=f"answer {lone}",
        tool_calls=[ToolCall(id=call_id, name="read", arguments={f"path{lone}": [lone]})],
    )
    assistant = replace(assistant, id=f"assistant-{lone}")
    question = ChatMessage.user(f"question {lone}", cron_approval_scope="a" * 64)
    writer.append_many([question, assistant])
    assert session.load_since().cursor.last_message_id == "assistant-\ufffd"
    page = manager.conversation_page(session.address, expected_generation_id=session.generation_id)
    assert page.latest_input.cron_approval_scope == question.cron_approval_scope
    writer.assistant_message_id = assistant.id
    key = await writer.start_tool_invocation_async(
        call_id=call_id, name="read", started_at=assistant.timestamp
    )
    payload = ToolResultPayload(payload_id="res_one", owner_name="mcp", payload_json=f'"{lone}"')
    writer.append_many(
        [
            ChatMessage.tool(
                tool_call_id=call_id,
                name="read",
                content=f"result {lone}",
                tool_display={"summary": f"read {lone}"},
            )
        ],
        tool_results={
            call_id: ToolResultFacts(
                "failed", False, error_code=f"error-{lone}", payloads=(payload,), invocation_key=key
            )
        },
    )

    assert await manager.tool_result_persisted_async(session.address, "run", call_id)
    (invocation,) = writer.tool_invocations_since().invocations
    assert invocation.invocation_key == key
    assert invocation.status == "failed" and invocation.error_code == "error-\ufffd"
    user, stored_assistant, tool = session.load()
    assert (user.content, stored_assistant.content, tool.content) == (
        "question \ufffd",
        "answer \ufffd",
        "result \ufffd",
    )
    assert stored_assistant.tool_calls is not None
    assert stored_assistant.tool_calls[0].arguments == {"path\ufffd": ["\ufffd"]}
    assert tool.tool_display == {"summary": "read \ufffd"}
    stored_payload = await manager.tool_result_payload_async(
        session.address, "res_one", owner_name="mcp"
    )
    assert stored_payload == "\ufffd"

    # Changed paths are file names, which can hold one too.
    path = f"/repo/{lone}.py"
    changes = {
        "files": 1,
        "added": 1,
        "removed": 0,
        "paths": [path],
        "file_stats": [{"path": path, "added": 1, "removed": 0}],
    }
    await writer.record_change_stats_async(changes)
    assert manager.change_stats(session.address)["file_stats"][0]["path"] == "/repo/\ufffd.py"
    summary = ChatMessage.run_summary(
        run_id="run",
        status="completed",
        iteration_count=1,
        change_stats=changes,
        timing={
            "started_at": "2026-09-19T10:00:00Z",
            "completed_at": "2026-09-19T10:00:01Z",
            "duration_ms": 1000,
        },
    )
    stored = complete_run(session, summary).change_stats
    assert stored is not None and stored["paths"] == ["/repo/\ufffd.py"]
    skill = {"activation_content": f"skill-{lone}"}
    assert session.activate_skill_context("alpha", skill)
    reloaded = manager.get(session.address)
    assert session.activated_skill_contents() == reloaded.activated_skill_contents()
    assert not reloaded.activate_skill_context("alpha", skill)


@pytest.mark.parametrize("programmatic", [False, True])
def test_recall_context_is_bounded_and_a_missing_anchor_has_none(manager, programmatic) -> None:
    session = manager.create("coder", session_id="long")
    question = ChatMessage.user("Q\x00" * 5000)
    answer = ChatMessage.assistant(model="test", content="\x00answer")
    session.append_many([question, answer])
    if programmatic:
        child = replace(
            ChatMessage.assistant(model="test", content="intermediate"),
            programmatic=True,
            parent_tool_call_id="call-code",
        )
        session.append(child)
        assert manager.recall_context(session.address, child.id) == []

    context = manager.recall_context(session.address, answer.id)

    assert len(context[0]["text"]) == 800
    assert context[0]["truncated"] is True
    assert [
        item["message_id"] for item in manager.recall_context(session.address, question.id)
    ] == [answer.id]
    # A missing anchor does not borrow a neighbouring block.
    assert manager.recall_context(session.address, "missing") == []


def test_recall_context_excludes_superseded_history(manager) -> None:
    session = manager.create("coder", session_id="edited")
    old_question = ChatMessage.user("Old question")
    obsolete = ChatMessage.assistant(model="test", content="Obsolete answer")
    question = ChatMessage.user("Question")
    replacement = ChatMessage.assistant(model="test", content="New answer")
    session.append_many([old_question, obsolete])
    session.apply_edit(old_question.id, [question, replacement])

    assert manager.recall_context(session.address, obsolete.id) == []
    context = manager.recall_context(session.address, question.id)
    assert [item["message_id"] for item in context] == [replacement.id]
