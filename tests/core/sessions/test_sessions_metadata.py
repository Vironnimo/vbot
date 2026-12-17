"""Session metadata, prompt state, titles and identity-reference updates."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3

import pytest

from core.chat import ChatMessage
from core.chat.errors import ChatSessionError
from core.runs import RunKind
from core.sessions import (
    SESSION_RUN_KINDS_META_KEY,
    SUBAGENT_PARENT_META_KEY,
    SUBAGENT_REPLY_TARGET_META_KEY,
    SUBAGENT_SESSION_META_KEY,
    PromptPinCandidate,
    SeenSkillsUpdate,
    SessionAddress,
)
from core.sessions.errors import SessionNotFoundError
from tests.core.sessions.history_fixtures import admit_run, history_revision, settle_run
from tests.core.sessions.sessions_test_support import _address


def _count_writes(manager, monkeypatch) -> list[object]:
    database = manager._store.database
    original = database.write
    writes: list[object] = []

    def counted(fn, **kwargs):
        writes.append(fn)
        return original(fn, **kwargs)

    monkeypatch.setattr(database, "write", counted)
    return writes


def _state_revision(manager, address: SessionAddress) -> int:
    return int(
        manager._store._read(
            lambda connection: connection.execute(
                "SELECT state_revision FROM sessions WHERE project_id = ? AND agent_id = ? "
                "AND session_id = ? AND state = 'live'",
                (address.project_id or "", address.agent_id, address.session_id),
            ).fetchone()[0]
        )
    )


def test_metadata_value_reads_one_projected_or_residual_value(manager, monkeypatch) -> None:
    address = _address("coder", "narrow")
    manager.create(address.agent_id, session_id=address.session_id)
    policy = {"enabled": False}
    manager.set_metadata(address, {"compaction_policy": policy, "title": "Named", "flag": None})

    def no_metadata_decode(_address):
        raise AssertionError("a single value must not decode the complete metadata")

    with monkeypatch.context() as patch:
        patch.setattr(manager._store, "metadata", no_metadata_decode)
        assert manager.metadata_value(address, "compaction_policy") == policy
        assert manager.metadata_value(address, "title") == "Named"
        assert manager.metadata_value(address, "flag") is None
        assert manager.metadata_value(address, "missing") is None
    # A projected value must fit its column; a failed write changes nothing.
    with pytest.raises(ChatSessionError, match="compaction_policy must be an object"):
        manager.set_metadata(address, {"compaction_policy": "not-an-object"})
    assert manager.metadata_value(address, "compaction_policy") == policy
    manager.set_metadata(address, {"flag": True})
    assert manager.metadata_value(address, "flag") is True
    assert manager.metadata_value(address, "title") is None
    with pytest.raises(SessionNotFoundError):
        manager.metadata_value(_address("coder", "missing"), "title")


def test_listable_metadata_is_normalized_out_of_open_ended_metadata(manager) -> None:
    address = _address("coder", "normalized-metadata")
    manager.create(address.agent_id, session_id=address.session_id)
    metadata = {
        "title": "Release planning",
        "auto_title": "Automatic title",
        "source_channel_id": "tg-main",
        "platform": "telegram",
        "platform_conv_id": "chat-42",
        "is_subagent_session": True,
        "subagent_parent": {
            "id": "work",
            "agent_id": "parent",
            "session_id": "root",
            "run_id": "parent-run",
            "tool_call_id": "call",
            "tool_call_index": 1,
            "project_id": None,
        },
        "compaction_policy": {"enabled": False},
        "agent_overrides": {"model": "openai/gpt-mini", "thinking_effort": "high"},
        "extension_state": "x" * 100_000,
    }

    manager.set_metadata(address, metadata)
    asyncio.run(admit_run(manager, address, RunKind.SUBAGENT))

    assert manager.get_metadata(address) == {**metadata, "run_kinds": ["subagent"]}
    with sqlite3.connect(manager._store.path) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT session_key, metadata_json, title, subagent_parent_session_id, "
            "subagent_parent_tool_call_index, compaction_policy_json, agent_overrides_json "
            "FROM sessions "
            "WHERE agent_id = ? AND session_id = ?",
            (address.agent_id, address.session_id),
        ).fetchone()
        assert row is not None
        run_kinds = connection.execute(
            "SELECT run_kind FROM session_run_kinds WHERE session_key = ?",
            (row["session_key"],),
        ).fetchall()
    assert json.loads(row["metadata_json"]) == {"extension_state": "x" * 100_000}
    assert row["title"] == "Release planning"
    assert row["subagent_parent_session_id"] == "root"
    assert row["subagent_parent_tool_call_index"] == 1
    assert json.loads(row["compaction_policy_json"]) == {"enabled": False}
    assert json.loads(row["agent_overrides_json"]) == {
        "model": "openai/gpt-mini",
        "thinking_effort": "high",
    }
    assert [tuple(kind) for kind in run_kinds] == [("subagent",)]


def test_prompt_cache_affinity_id_is_prompt_state_not_metadata(manager, monkeypatch) -> None:
    address = _address("coder", "affinity")
    session = manager.create(address.agent_id, session_id=address.session_id)
    default = manager.prompt_cache_affinity_id(address)
    assert manager.prompt_cache_affinity_id(address) == default
    user = ChatMessage.user("first")
    session.append(user)
    session.apply_edit(user.id, [ChatMessage.user("second")])

    def no_metadata_decode(_address):
        raise AssertionError("the affinity id must not decode the complete metadata")

    with monkeypatch.context() as patch:
        patch.setattr(manager._store, "metadata", no_metadata_decode)
        # An edit keeps the affinity: the history before the edit stays cached.
        assert manager.prompt_cache_affinity_id(address) == default
    assert "prompt_cache_affinity_id" not in manager.get_metadata(address)
    with pytest.raises(ChatSessionError, match="dedicated APIs"):
        manager.set_metadata(address, {"prompt_cache_affinity_id": "chosen"})
    with pytest.raises(ChatSessionError, match="dedicated APIs"):
        manager.set_metadata(address, {"pinned_skill_catalog": {"catalog_text": "x"}})
    with pytest.raises(SessionNotFoundError):
        manager.prompt_cache_affinity_id(_address("coder", "missing"))

    # A repointed SSH Project gets fresh target-dependent pins, on the first Run after the edit.
    location = {"host": "devbox", "path": "/srv/project", "platform": "linux"}
    manager.ensure_prompt_pin(address, "pinned_dynamic_blocks", {"blocks": {}}, bool)
    assert manager.bind_prompt_directory(address, None) == default
    remote_affinity = manager.bind_prompt_directory(address, location)
    assert remote_affinity != default
    assert manager.prompt_pin(address, "pinned_dynamic_blocks") is None
    manager.ensure_prompt_pin(address, "pinned_working_project_context", {"text": "remote"}, bool)
    assert manager.bind_prompt_directory(address, location) == remote_affinity
    assert manager.prompt_pin(address, "pinned_working_project_context") == {"text": "remote"}
    assert manager.bind_prompt_directory(address, None) != remote_affinity
    assert manager.prompt_pin(address, "pinned_working_project_context") is None


def test_prompt_pin_batch_preserves_concurrent_winners_and_rolls_back_together(manager) -> None:
    address = _address("coder", "pin-batch")
    session = manager.create(address.agent_id, session_id=address.session_id)
    snapshot = manager.prompt_state_snapshot(address)
    assert snapshot.seen_skills is None and snapshot.pins == {}
    assert snapshot.affinity_id == manager.prompt_cache_affinity_id(address)

    manager.ensure_prompt_pin(address, "pinned_first", {"text": "already won"}, bool)
    candidates = {
        "pinned_first": PromptPinCandidate({"text": "late"}, bool),
        "pinned_second": PromptPinCandidate({"text": "new"}, bool),
    }
    with pytest.raises(ChatSessionError, match="invalid prompt pin slot"):
        manager.ensure_prompt_pins(
            address,
            {**candidates, "invalid": candidates["pinned_first"]},
            generation_id=session.generation_id,
        )
    assert manager.prompt_pin(address, "pinned_second") is None
    winners = manager.ensure_prompt_pins(address, candidates, generation_id=session.generation_id)
    manager.record_seen_skills(address, SeenSkillsUpdate(("one",)))
    updated = manager.prompt_state_snapshot(address)
    assert (
        updated.pins
        == winners
        == {"pinned_first": {"text": "already won"}, "pinned_second": {"text": "new"}}
    )
    assert updated.seen_skills == {"one"} and snapshot.pins == {}
    with pytest.raises(ChatSessionError, match="generation"):
        manager.ensure_prompt_pins(address, candidates, generation_id="other")


def test_metadata_activity_and_stream_drafts_change_state_not_history(manager) -> None:
    address = _address("coder", "session-one")
    session = manager.create("coder", session_id=address.session_id)
    session.append(ChatMessage.user("hello"))
    settle_run(manager, address, "run-1")
    settled_revision = history_revision(manager, address)
    assert manager.mark_terminal_run_read(address, "wrong")["marked_read"] is False
    assert manager.mark_terminal_run_read(address, "run-1")["marked_read"] is True
    assert history_revision(manager, address) == settled_revision
    streaming = session.start_run("run-one")
    revision = history_revision(manager, address)

    manager.set_metadata(address, {"project": "vbot"})
    asyncio.run(
        streaming.append_stream_draft_async(model="test", reasoning_delta="", content_delta="half")
    )

    assert history_revision(manager, address) == revision
    assert manager.get_metadata(address)["project"] == "vbot"
    assert manager.get_metadata(address)[SESSION_RUN_KINDS_META_KEY] == [RunKind.USER.value]
    assert history_revision(manager, address) == revision


def test_unchanged_metadata_and_activity_mutations_write_nothing(manager) -> None:
    address = _address("coder", "unchanged-mutations")
    manager.create(address.agent_id, session_id=address.session_id)
    manager.set_metadata(address, {"title": "Kept"})
    manager.record_seen_skills(address, SeenSkillsUpdate(baseline=("alpha",)))
    settle_run(manager, address, "run-1")
    assert manager.mark_terminal_run_read(address, "run-1")["marked_read"] is True
    writer = manager._store._writer
    revision = _state_revision(manager, address)
    metadata_revision = manager.metadata_revision
    changes = writer.total_changes

    previous, updated = manager.mutate_metadata_with_previous(
        address, lambda metadata: metadata.update(title="Kept")
    )
    manager.record_seen_skills(address, SeenSkillsUpdate(baseline=(), added=("alpha",)))
    assert manager.mark_terminal_run_read(address, "run-1")["marked_read"] is False

    assert previous == updated
    assert writer.total_changes == changes
    assert _state_revision(manager, address) == revision
    # The process-local metadata revision changes only with a metadata write.
    assert manager.metadata_revision == metadata_revision
    manager.mutate_metadata(address, lambda metadata: metadata.update(title="Changed"))
    assert manager.metadata_revision != metadata_revision

    asyncio.run(admit_run(manager, address, RunKind.CRON))
    assert _state_revision(manager, address) > revision
    # Run kinds form a set, reported in name order.
    assert manager.get_metadata(address)[SESSION_RUN_KINDS_META_KEY] == [
        RunKind.CRON.value,
        RunKind.USER.value,
    ]


def test_ensure_metadata_writes_only_a_real_change(manager, monkeypatch) -> None:
    address = _address("coder", "channel")
    writes = _count_writes(manager, monkeypatch)

    def route(metadata):
        metadata["platform"] = "telegram"

    with pytest.raises(SessionNotFoundError):
        manager.ensure_metadata(address, route)
    assert writes == []

    previous, updated = manager.ensure_metadata(address, route, create_missing=True)
    # A missing Session and its metadata commit together.
    assert len(writes) == 1
    assert previous == {}
    assert updated == {"platform": "telegram"}
    assert manager.get_metadata(address)["platform"] == "telegram"

    revision = _state_revision(manager, address)
    previous, updated = manager.ensure_metadata(address, route, create_missing=True)
    assert len(writes) == 1
    assert previous == updated == manager.get_metadata(address)
    assert _state_revision(manager, address) == revision

    manager.set_title(address, "Concurrent title")
    writes.clear()
    previous, updated = manager.ensure_metadata(
        address, lambda metadata: metadata.__setitem__("platform", "discord")
    )
    # The writer reapplies the mutation to the latest row, keeping other edits.
    assert len(writes) == 1
    assert previous["platform"] == "telegram"
    assert manager.get_metadata(address)["platform"] == "discord"
    assert manager.get_metadata(address)["title"] == "Concurrent title"

    # Concurrent archival makes this a fresh Session with today's Default Project.
    manager.set_agent_default_project(lambda _agent_id: "new-project")
    database = manager.database
    write = database.write

    def archive_before_write(fn, **kwargs):
        monkeypatch.setattr(database, "write", write)
        manager._store.archive(address)
        return write(fn, **kwargs)

    monkeypatch.setattr(database, "write", archive_before_write)
    manager.ensure_metadata(address, route, create_missing=True)
    assert manager.get_metadata(address) == {
        "platform": "telegram",
        "working_project_id": "new-project",
    }


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
def test_callback_failure_does_not_turn_a_committed_title_into_an_error(
    manager, caplog: pytest.LogCaptureFixture, failure
) -> None:
    address = _address("coder", "session-one")
    manager.create("coder", session_id=address.session_id)

    def fail(_address: SessionAddress) -> None:
        raise failure("observer failed")

    manager.add_title_changed_callback(fail)
    caplog.set_level(logging.ERROR)

    assert manager.set_title(address, "Persisted") == "Persisted"
    assert manager.get_metadata(address)["title"] == "Persisted"
    # The failure reaches the daily log: a vbot logger, with traceback and Session.
    [record] = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert record.name.startswith("vbot.")
    assert record.exc_info is not None
    assert "session-one" in record.getMessage()


@pytest.mark.asyncio
async def test_subagent_reply_destination_commits_with_input_and_is_snapshotted_per_entry(
    manager,
) -> None:
    linked = manager.create("child", session_id="linked").address
    plain = manager.create("child", session_id="plain").address
    manager.set_metadata(
        linked,
        {
            SUBAGENT_SESSION_META_KEY: True,
            SUBAGENT_PARENT_META_KEY: {"id": "sa_1", "agent_id": "parent", "session_id": "root"},
        },
    )

    session = manager.get(linked)
    first = ChatMessage.user("first")
    session.append(first)
    assert SUBAGENT_REPLY_TARGET_META_KEY not in manager.get_metadata(linked)

    # Editing input changes the destination atomically, as a normal append does.
    session.apply_edit(first.id, [ChatMessage.user("second")], subagent_reply_target="user")
    user_answer = ChatMessage.assistant(model="fixture", content="For the user")
    session.append(user_answer)
    session.append_many([ChatMessage.user("parent")], subagent_reply_target="parent")
    parent_answer = ChatMessage.assistant(model="fixture", content="For the parent")
    session.append(parent_answer)
    assert manager.get_metadata(linked)[SUBAGENT_REPLY_TARGET_META_KEY] == "parent"
    assert [
        (m.content, m.subagent_reply_target) for m in session.load() if m.role == "assistant"
    ] == [("For the user", "user"), ("For the parent", "parent")]
    with pytest.raises(ChatSessionError):
        session.append_many([ChatMessage.user("bad")], subagent_reply_target="other")
    assert manager.get_metadata(linked)[SUBAGENT_REPLY_TARGET_META_KEY] == "parent"
    assert not any(m.content == "bad" for m in session.load())
    fork = await manager.fork(linked)
    assert SUBAGENT_REPLY_TARGET_META_KEY not in manager.get_metadata(fork.address)
    manager.get(plain).append_many([ChatMessage.user("hi")], subagent_reply_target="user")
    assert SUBAGENT_REPLY_TARGET_META_KEY not in manager.get_metadata(plain)


def test_identity_reference_changes_roll_back_together(manager, monkeypatch) -> None:
    from core.sessions import _store_values

    # The parent Session already moved to the new id.
    manager.create("new", session_id="parent")
    children = [manager.create("child", session_id=f"child-{index}") for index in range(2)]
    for child in children:
        manager.set_metadata(
            child.address,
            {"subagent_parent": {"agent_id": "old", "project_id": None, "session_id": "parent"}},
        )
    before = [manager.get_metadata(child.address) for child in children]
    original = _store_values._subagent_parent_columns
    calls = 0

    def fail_second_write(parent):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("injected metadata write failure")
        return original(parent)

    monkeypatch.setattr(_store_values, "_subagent_parent_columns", fail_second_write)
    with pytest.raises(OSError):
        manager.retarget_identity_agent_references("old", "new")

    assert [manager.get_metadata(child.address) for child in children] == before


def test_identity_reference_retarget_skips_unrelated_sessions(manager) -> None:
    # The rename moved ``parent``; ``archived`` stayed at the old id, and ``gone`` never existed.
    manager.create("new", session_id="parent")
    archived = manager.create("old", session_id="archived")
    asyncio.run(manager.archive(archived.address))
    changed = manager.create("child", session_id="changed")
    unrelated = manager.create("child", session_id="unrelated")
    qualified = manager.create("child", session_id="qualified")
    stayed = manager.create("child", session_id="stayed")
    dangling = manager.create("child", session_id="dangling")
    manager.set_metadata(
        changed.address, {"subagent_parent": {"agent_id": "old", "session_id": "parent"}}
    )
    manager.set_metadata(
        qualified.address,
        {"subagent_parent": {"agent_id": "old", "session_id": "parent", "project_id": "project"}},
    )
    manager.set_metadata(
        stayed.address, {"subagent_parent": {"agent_id": "old", "session_id": "archived"}}
    )
    manager.set_metadata(
        dangling.address, {"subagent_parent": {"agent_id": "old", "session_id": "gone"}}
    )

    def state(session):
        return manager._store._read(
            lambda connection: tuple(
                connection.execute(
                    "SELECT state_revision, subagent_parent_agent_id, subagent_parent_project_id "
                    "FROM sessions WHERE session_id = ? AND state = 'live'",
                    (session.id,),
                ).fetchone()
            )
        )

    skipped = (unrelated, qualified, stayed, dangling)
    before = [state(session) for session in skipped]

    updates = manager.retarget_identity_agent_references("old", "new")

    assert [update.address for update in updates] == [changed.address]
    assert manager.get_metadata(changed.address)["subagent_parent"]["agent_id"] == "new"
    assert [state(session) for session in skipped] == before
