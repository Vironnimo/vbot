"""Session lifecycle: create, reopen, move, fork, archive and restore.

Each Session works in the Project it was created with; move and fork carry it.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from typing import Any, cast

import pytest

from core.chat import ChatMessage, ChatSessionError
from core.computers.ssh import SshDirectory
from core.prompts.pinned_context import (
    PINNED_MEMORY_FILES_SLOT,
    PINNED_SKILL_CATALOG_SLOT,
    PINNED_SOUL_CONTEXT_SLOT,
    PINNED_TOOL_DEFINITIONS_SLOT,
    PINNED_WORKING_PROJECT_CONTEXT_SLOT,
)
from core.runs import RunKind
from core.sessions import (
    ARCHIVE_KIND_PROJECT,
    FORK_SOURCE_META_KEY,
    SESSION_WORKING_PROJECT_META_KEY,
    ArchiveScope,
    ChatSessionManager,
    PromptEpoch,
    SessionAddress,
    SessionNotFoundError,
    SessionTakeover,
)
from tests.core.sessions.history_fixtures import admit_run, settle_run
from tests.core.sessions.sessions_test_support import _address


def test_committed_message_survives_a_fresh_runtime_open(manager: ChatSessionManager) -> None:
    address = _address("agent", "restart")
    manager.create("agent", session_id=address.session_id).append(ChatMessage.user("hello"))
    manager.close()
    with closing(ChatSessionManager(manager.data_dir, maintain_search=False)) as reopened:
        assert [message.content for message in reopened.get(address).load()] == ["hello"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
async def test_takeover_journal_and_divider_commit_with_the_current_generation(tmp_path) -> None:
    address = _address("coder", "takeover")
    target = _address("writer", "takeover")
    authority = SshDirectory("build", "/srv/app")
    takeover = SessionTakeover(
        "tko", address, target, None, (None, None, ""), "task", "webui", authority
    )
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    source = sessions.create(address.agent_id, session_id=address.session_id)
    moves: list[tuple[SessionAddress, SessionAddress]] = []
    sessions.add_moved_callback(lambda old, new: moves.append((old, new)))
    generation = source.generation_id
    divider = ChatMessage.agent_takeover(from_address="coder", to_address="writer")

    def reject_commit(_: dict[str, Any]) -> ChatMessage | None:
        raise OSError("injected history write failure")

    try:
        with pytest.raises(OSError):
            await sessions.move_for_takeover(takeover, [divider], finalize_metadata=reject_commit)
        assert sessions.exists(address)
        assert not sessions.exists(target)
        assert await sessions.pending_takeovers() == ()
        assert not moves
        moved = await sessions.move_for_takeover(takeover, [divider])
        assert moved.generation_id == generation
        assert moves == [(address, target)]
        with pytest.raises(ChatSessionError):
            await sessions.move(target, address)
        await sessions.run_async(sessions.retarget_identity_agent_sessions, "writer", "editor")
    finally:
        sessions.close()

    renamed = _address("editor", "takeover")
    reopened = ChatSessionManager(tmp_path, maintain_search=False)
    try:
        [pending] = await reopened.pending_takeovers()
        assert pending.at_destination
        assert pending.generation_id == generation
        assert pending.takeover.target == renamed
        assert pending.sealed_task is not None
        assert pending.takeover.task is None
        assert pending.takeover.ssh_authority == authority
        assert await reopened.read_takeover_task(pending) == "task"
        assert (await reopened.get_async(renamed)).load() == [divider]
        archive = await reopened.archive(renamed)
        reopened.archive_ledger.begin_restore(archive.entry_id, {"target_id": None})
        reopened.archive_ledger.commit_restore(archive.entry_key)
        assert (await reopened.get_async(renamed)).generation_id == generation
        assert await reopened.pending_takeovers() == ()
    finally:
        reopened.close()


def test_get_or_create_reads_an_existing_session_without_a_write(manager, monkeypatch) -> None:
    address = _address("coder", "existing")
    writes: list[object] = []
    original = manager._store.database.write

    def counted(fn, **kwargs):
        writes.append(fn)
        return original(fn, **kwargs)

    monkeypatch.setattr(manager._store.database, "write", counted)

    created = manager.get_or_create(address)
    assert len(writes) == 1
    assert manager.get_or_create(address).address == created.address
    assert len(writes) == 1


@pytest.mark.parametrize("project_id", [None, "project-b"])
@pytest.mark.parametrize("child_state", ["live", "archived", "previous-parent"])
def test_move_updates_the_composite_address_without_losing_history(
    manager, project_id, child_state
) -> None:
    source = manager.create("coder", session_id="session-one", project_id=project_id)
    message = ChatMessage.user("hello")
    source.append(message)
    target = _address("reviewer", "moved-session", "project-a")
    child = manager.create("worker", session_id="child")
    parent = {
        "id": "sub_child",
        "agent_id": source.address.agent_id,
        "session_id": source.id,
        "project_id": project_id,
        "run_id": "run_parent",
        "tool_call_id": "call_one",
        "tool_call_index": 0,
    }
    manager.set_metadata(child.address, {"subagent_parent": parent})
    unrelated = manager.create("worker", session_id="unrelated")
    other_parent = {**parent, "project_id": "other-project"}
    manager.set_metadata(unrelated.address, {"subagent_parent": other_parent})
    archived_child = None
    if child_state == "archived":
        archived_child = asyncio.run(manager.archive(child.address))
    elif child_state == "previous-parent":
        asyncio.run(manager.archive(source.address))
        source = manager.get_or_create(source.address)
        source.append(message)
        assert manager.subagent_children(source.address) == []

    moved = asyncio.run(manager.move(source.address, target))

    if archived_child is not None:
        manager.archive_ledger.begin_restore(archived_child.entry_id, {"target_id": None})
        manager.archive_ledger.commit_restore(archived_child.entry_key)

    assert not manager.exists(source.address)
    assert manager.exists(target)
    assert moved.address == target
    assert moved.load() == [message]
    assert manager.subagent_children(source.address) == []
    if child_state == "previous-parent":
        assert manager.subagent_children(target) == []
        assert manager.metadata_value(child.address, "subagent_parent") == parent
    else:
        assert manager.subagent_children(target) == [child.address]
        assert manager.metadata_value(child.address, "subagent_parent") == {
            **parent,
            "agent_id": target.agent_id,
            "project_id": target.project_id,
            "session_id": target.session_id,
        }
    assert manager.metadata_value(unrelated.address, "subagent_parent") == other_parent


def _working_project(manager: ChatSessionManager, address: SessionAddress) -> str | None:
    return cast("str | None", manager.metadata_value(address, SESSION_WORKING_PROJECT_META_KEY))


def test_a_session_works_in_the_project_it_was_created_with(manager) -> None:
    defaults = {"coder": "alpha"}
    manager.set_agent_default_project(defaults.get)

    created = [
        manager.create("coder", session_id="by-default"),
        manager.create("coder", session_id="explicit", working_project_id="beta"),
        manager.create("coder", session_id="workspace", working_project_id=None),
        manager.get_or_create(_address("coder", "implicit")),
        manager.create("builder", session_id="team", project_id="team"),
    ]
    # A later change of the default moves no Session.
    defaults["coder"] = "beta"

    assert [_working_project(manager, session.address) for session in created] == [
        "alpha",
        "beta",
        None,
        "alpha",
        "team",
    ]
    summaries = {summary["id"]: summary for summary in manager.list_summaries("coder")}
    assert summaries["by-default"]["working_project_id"] == "alpha"
    assert summaries["workspace"]["working_project_id"] is None
    with pytest.raises(ChatSessionError, match="own Project"):
        manager.create("builder", session_id="other", project_id="team", working_project_id="beta")
    # The working Project is fixed: a metadata write may repeat it but not change it.
    manager.mutate_metadata(created[0].address, lambda metadata: metadata.update(title="Kept"))
    with pytest.raises(ChatSessionError, match="managed by Sessions"):
        manager.mutate_metadata(
            created[0].address, lambda metadata: metadata.update(working_project_id="beta")
        )
    assert _working_project(manager, created[0].address) == "alpha"

    remote = SshDirectory("devbox", "/srv/shop")
    standalone = manager.create("coder", ssh_directory=remote).address
    assert manager.working_project(standalone).project_id is None
    assert manager.working_project(standalone).ssh_directory == remote
    assert manager.summary(standalone)["ssh_directory"] == remote.to_dict()
    assert (
        manager.working_project(asyncio.run(manager.fork(standalone)).address).ssh_directory
        == remote
    )
    for source in (standalone, created[0].address):
        with pytest.raises(ChatSessionError):
            manager.mutate_metadata(
                source, lambda m: m.update(ssh_directory={"host": "other", "path": "/"})
            )
    with pytest.raises(ChatSessionError):
        manager.create("coder", working_project_id="alpha", ssh_directory=remote)


@pytest.mark.parametrize("source_kind", ["standalone", "archived-project", "same-project"])
def test_ssh_grants_and_context_follow_only_the_same_working_project(manager, source_kind) -> None:
    remote = SshDirectory("devbox", "/srv/shop")
    parent_session = manager.create("coder")
    if source_kind == "standalone":
        source = manager.create("coder", ssh_directory=remote).address
    else:
        source = manager.create("coder", working_project_id="team").address
    target = _address("builder", source.session_id, "team")
    grant = {
        "computer_id": remote.computer_id,
        "allowed_computer_ids": [remote.computer_id],
        "ssh_directory": remote.to_dict(),
    }
    parent = {
        "id": "sub_bound",
        "agent_id": "coder",
        "session_id": parent_session.id,
        "project_id": None,
    }
    manager.mutate_metadata(
        source, lambda value: value.update(execution=grant, subagent_parent=parent)
    )
    pin = {"text": "original instructions", "working_project_id": "team"}
    if source_kind != "standalone":
        manager.ensure_prompt_pin(source, PINNED_WORKING_PROJECT_CONTEXT_SLOT, pin, bool)
    if source_kind == "archived-project":
        ledger = manager.archive_ledger
        entry = ledger.begin(ARCHIVE_KIND_PROJECT, subject_id="team", project_id="team")
        ledger.commit_scope(entry.entry_key, ArchiveScope(project_id="team"))
    fork = asyncio.run(manager.fork(source, target_agent_id="builder", target_project_id="team"))
    assert manager.working_project(fork.address).project_id == "team"
    assert manager.metadata_value(fork.address, "execution") is None
    same_project = source_kind == "same-project"
    expected_pin = pin if same_project else None
    assert manager.prompt_pin(fork.address, PINNED_WORKING_PROJECT_CONTEXT_SLOT) == expected_pin
    if not same_project:
        with pytest.raises(ChatSessionError, match="linked Sub-Agent"):
            asyncio.run(manager.move(source, target))
        assert manager.metadata_value(source, "execution") == grant
        manager.mutate_metadata(source, lambda value: value.pop("subagent_parent"))
    asyncio.run(manager.move(source, target))
    assert manager.metadata_value(target, "execution") == (grant if same_project else None)
    assert manager.prompt_pin(target, PINNED_WORKING_PROJECT_CONTEXT_SLOT) == expected_pin
    assert manager.working_project(target).ssh_directory is None


@pytest.mark.parametrize(
    ("source_project", "source_working", "target_project", "expected"),
    [
        pytest.param(None, "alpha", None, "alpha", id="identity-keeps-its-project"),
        pytest.param(None, None, None, None, id="identity-keeps-the-workspace"),
        pytest.param("team", None, None, "team", id="project-session-to-identity"),
        pytest.param(None, "alpha", "team", "team", id="into-a-team-the-address-governs"),
    ],
)
@pytest.mark.parametrize("operation", ["move", "fork"])
def test_move_and_fork_keep_working_where_the_source_worked(
    manager,
    operation: str,
    source_project: str | None,
    source_working: str | None,
    target_project: str | None,
    expected: str,
) -> None:
    source = manager.create(
        "coder",
        session_id="source",
        project_id=source_project,
        **({} if source_project else {"working_project_id": source_working}),
    )
    source.append(ChatMessage.user("hello"))

    if operation == "move":
        target = _address("reviewer", "source", target_project)
        result = asyncio.run(manager.move(source.address, target))
    else:
        result = asyncio.run(
            manager.fork(
                source.address, target_agent_id="reviewer", target_project_id=target_project
            )
        )

    assert _working_project(manager, result.address) == expected


@pytest.mark.parametrize("operation", ["move", "fork"])
def test_a_project_restored_under_a_new_id_takes_only_its_own_sessions(
    manager: ChatSessionManager, operation: str
) -> None:
    live = manager.create("coder", session_id="live", working_project_id="alpha")
    archived = manager.create("coder", session_id="archived", working_project_id="alpha")
    manager.create("coder", session_id="other", working_project_id="beta")
    old = manager.create("coder", session_id="old", working_project_id="alpha")
    workspace = manager.create("coder", session_id="workspace", working_project_id=None)
    ledger = manager.archive_ledger
    entry = ledger.begin(ARCHIVE_KIND_PROJECT, subject_id="alpha", project_id="alpha")
    ledger.commit_scope(entry.entry_key, ArchiveScope(project_id="alpha"))
    # Forking the original association keeps it, even after the archive.
    original_fork = asyncio.run(manager.fork(live.address))
    manager.create("coder", session_id="later", working_project_id="alpha")
    # Both a new fork with old inherited history and an old Session deliberately
    # entering the replacement Project must keep that replacement association.
    replacements = []
    for source in (workspace, old):
        if operation == "fork":
            project = asyncio.run(manager.fork(source.address, target_project_id="alpha"))
            result = asyncio.run(manager.fork(project.address, target_project_id=None))
        else:
            project = asyncio.run(
                manager.move(source.address, _address("coder", source.id, "alpha"))
            )
            result = asyncio.run(manager.move(project.address, _address("coder", source.id)))
        replacements.append(result.address)
    asyncio.run(manager.archive(archived.address))
    # A second archive of the same public Project id cannot steal the first
    # archive's associations, and restores remain independent in either order.
    replacement = ledger.begin(ARCHIVE_KIND_PROJECT, subject_id="alpha", project_id="alpha")
    ledger.commit_scope(replacement.entry_key, ArchiveScope(project_id="alpha"))
    assert manager.working_project(original_fork.address).archived
    assert all(manager.working_project(address).archived for address in replacements)
    ledger.begin_restore(entry.entry_id, {"target_id": "alpha-2"})
    ledger.commit_restore(entry.entry_key, project_id="alpha-2")

    with sqlite3.connect(manager._store.path) as connection:
        stored = dict(connection.execute("SELECT session_id, working_project_id FROM sessions"))
    assert {name: stored[name] for name in ("live", "archived", "other", "later")} == {
        "live": "alpha-2",
        "archived": "alpha-2",
        "other": "beta",
        "later": "alpha",
    }
    assert _working_project(manager, original_fork.address) == "alpha-2"
    assert not manager.working_project(original_fork.address).archived
    assert all(manager.working_project(address).archived for address in replacements)
    assert [_working_project(manager, address) for address in replacements] == ["alpha", "alpha"]
    ledger.begin_restore(replacement.entry_id, {"target_id": "alpha-3"})
    ledger.commit_restore(replacement.entry_key, project_id="alpha-3")
    assert _working_project(manager, original_fork.address) == "alpha-2"
    assert [_working_project(manager, address) for address in replacements] == [
        "alpha-3",
        "alpha-3",
    ]
    assert all(not manager.working_project(address).archived for address in replacements)


_AGENT_RENDERED_PINS = {
    PINNED_SKILL_CATALOG_SLOT: {"catalog_text": "coder Skills"},
    PINNED_SOUL_CONTEXT_SLOT: {"text": "coder SOUL"},
    PINNED_MEMORY_FILES_SLOT: {"text": "coder memory", "mode": "full"},
    PINNED_TOOL_DEFINITIONS_SLOT: {"v": 2, "epoch": "coder", "definitions": "[]", "sources": {}},
}


@pytest.mark.parametrize("operation", ["same-agent fork", "cross-agent fork", "cross-agent move"])
def test_agent_rendered_pins_never_reach_another_agent(manager, operation) -> None:
    source = manager.create("coder", session_id="pinned")
    source.append(ChatMessage.user("hello"))
    project_pin = {"text": "Project context", "working_project_id": None}
    pins = {**_AGENT_RENDERED_PINS, PINNED_WORKING_PROJECT_CONTEXT_SLOT: project_pin}
    for slot, value in pins.items():
        manager.ensure_prompt_pin(source.address, slot, value, lambda _pin: True)

    if operation == "same-agent fork":
        target = asyncio.run(manager.fork(source.address)).address
    elif operation == "cross-agent fork":
        target = asyncio.run(manager.fork(source.address, target_agent_id="reviewer")).address
    else:
        target = asyncio.run(manager.move(source.address, _address("reviewer", source.id))).address

    carried = {slot: manager.prompt_pin(target, slot) for slot in pins}
    if operation == "same-agent fork":
        assert carried == pins
    else:
        # The reviewer renders its own Skill catalog, SOUL, memory and Tools; only
        # Project-qualified state, which re-renders on its own, may carry over.
        assert carried == {
            **dict.fromkeys(_AGENT_RENDERED_PINS),
            PINNED_WORKING_PROJECT_CONTEXT_SLOT: project_pin,
        }


@pytest.mark.parametrize("operation", ["move", "fork"])
def test_move_and_fork_read_metadata_inside_their_writer_transaction(
    manager, monkeypatch, operation
) -> None:
    source = manager.create("coder", session_id="session-one")
    source.append(ChatMessage.user("hello"))
    operations: dict[str, Callable[[], Any]] = {
        "move": lambda: asyncio.run(
            manager.move(source.address, _address("reviewer", source.id, "project-a"))
        ),
        "fork": lambda: asyncio.run(manager.fork(source.address)),
    }
    entered_store = threading.Event()
    original = getattr(manager._store, operation)

    def observed(*args, **kwargs):
        entered_store.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(manager._store, operation, observed)
    writer = sqlite3.connect(manager._store.path, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "UPDATE sessions SET title = ?, state_revision = state_revision + 1 "
            "WHERE agent_id = ? AND session_id = ? AND state = 'live'",
            ("latest title", source.address.agent_id, source.id),
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(operations[operation])
            assert entered_store.wait(timeout=5)
            writer.commit()
            result = future.result(timeout=5)
    finally:
        writer.close()

    assert manager.get_metadata(result.address)["title"] == "latest title"


def test_fork_inherits_history_but_not_activity_or_a_stream_draft(manager) -> None:
    # A fork keeps an Ephemeral Session's conversation as a normal Session.
    source = manager.create(
        "coder",
        session_id="source",
        metadata={
            "ephemeral": True,
            "fast_mode": True,
            "input_source_id": "in_source",
            "app_chat_launch_id": "popup",
            "agent_overrides": {"read_folders": {"server": ["/library"]}, "model": "test"},
        },
    )
    source.append_many(
        [ChatMessage.user("hello"), ChatMessage.assistant(model="test", content="hi")]
    )
    source_address = _address("coder", "source")
    settle_run(manager, source_address, "run-1")
    assert manager.summary(source_address)["unread_run_id"] == "run-1"
    streaming = source.start_run("run-one")
    asyncio.run(
        streaming.append_stream_draft_async(model="test", reasoning_delta="", content_delta="half")
    )

    forked = asyncio.run(manager.fork(source_address, target_agent_id="reviewer"))

    # The fork's current view shows the inherited history; its own audit is empty.
    assert forked.load_active() == source.load_active()
    assert forked.load() == []
    # The latest completion is the source's own; the fork completed no Run, and
    # an inherited Run's id marks nothing read there.
    assert manager.list_completion_activity([(None, "reviewer")]) == {(None, "reviewer"): []}
    assert manager.mark_terminal_run_read(forked.address, "run-1")["marked_read"] is False
    # The Ephemeral source is excluded from the attention list; its own history is readable.
    assert manager.summary(source_address)["unread_run_id"] is None
    metadata = manager.get_metadata(forked.address)
    assert metadata[FORK_SOURCE_META_KEY] == {
        "agent_id": "coder",
        "session_id": "source",
        "project_id": None,
        "forked_at": metadata[FORK_SOURCE_META_KEY]["forked_at"],
    }
    assert "ephemeral" not in metadata
    assert "fast_mode" not in metadata
    assert "input_source_id" not in metadata
    assert "app_chat_launch_id" not in metadata
    assert metadata["agent_overrides"] == {"model": "test"}
    # A fork into another Agent's scope starts its own prompt-cache lineage.
    assert manager.prompt_cache_affinity_id(forked.address) != manager.prompt_cache_affinity_id(
        source_address
    )


def test_fork_titles_and_classifies_the_copy_in_its_one_write(manager, monkeypatch) -> None:
    # The independent indexer acknowledges pending search changes in its own transaction.
    manager._store._index.close()
    source = manager.create("coder", session_id="session-one")
    source.append(ChatMessage.user("hello"))
    manager.set_title(source.address, "Source title")
    asyncio.run(admit_run(manager, source.address))
    notified: list[object] = []
    manager.add_title_changed_callback(notified.append)
    writes: list[object] = []
    original = manager._store.database.write

    def counted(fn, **kwargs):
        writes.append(fn)
        return original(fn, **kwargs)

    monkeypatch.setattr(manager._store.database, "write", counted)

    forked = asyncio.run(
        manager.fork(
            source.address,
            title="  Reviewer:   Source title ",
            run_kind=RunKind.MEMORY_REFLECTION,
        )
    )

    assert len(writes) == 1
    metadata = manager.get_metadata(forked.address)
    assert metadata["title"] == "Reviewer: Source title"
    assert metadata["run_kinds"] == ["memory_reflection"]
    assert notified == [forked.address]
    assert manager.get_metadata(source.address)["title"] == "Source title"
    # The classification reaches the list projection in the same commit.
    summary = next(item for item in manager.list_summaries("coder") if item["id"] == forked.id)
    assert summary["run_kinds"] == ["memory_reflection"]

    inherited = asyncio.run(manager.fork(source.address))
    assert manager.get_metadata(inherited.address)["title"] == "Source title"
    assert notified == [forked.address]
    with pytest.raises(ChatSessionError, match="run kind"):
        asyncio.run(manager.fork(source.address, run_kind="reflection"))


@pytest.mark.parametrize("target_id", [None, "session-two"])
def test_archive_hides_session_until_its_entry_is_restored(manager, target_id: str | None) -> None:
    address = _address("coder", "session-one")
    manager.create("coder", session_id=address.session_id)
    affinity = manager.prompt_cache_affinity_id(address)

    ref = asyncio.run(manager.archive(address))

    assert manager.exists(address) is False
    assert manager.list("coder") == []
    with pytest.raises(ChatSessionError, match="does not exist"):
        manager.get(address)
    ledger = manager.archive_ledger
    ledger.begin_restore(ref.entry_id, {"target_id": target_id})
    restored = _address("coder", target_id or address.session_id)
    assert ledger.commit_restore(ref.entry_key, session_id=target_id) == (restored,)
    assert manager.exists(restored) is True
    assert manager.prompt_cache_affinity_id(restored) == affinity


@pytest.mark.parametrize("pending", [False, True], ids=["available", "secret-cleanup-pending"])
def test_archived_address_can_start_a_fresh_generation(manager, pending: bool) -> None:
    address = _address("coder", "session-one")
    original = manager.create("coder", session_id=address.session_id)
    original.append(ChatMessage.user("old"))
    original_cursor = original.load_since().cursor
    fork = asyncio.run(manager.fork(address))
    ref = asyncio.run(
        manager.archive(
            address, facts={"session_secrets_pending": pending}, cleanup_pending=pending
        )
    )
    assert manager.archive_ledger.session_secrets_reserved(address) is pending
    if pending:
        with pytest.raises(ChatSessionError, match="Secret cleanup is pending"):
            manager.get_or_create(address)
        source = manager.create("other")
        with pytest.raises(ChatSessionError, match="Secret cleanup is pending"):
            asyncio.run(manager.move(source.address, address))
        assert manager.exists(source.address)
        manager.archive_ledger.update_facts(ref.entry_key, {"session_secrets_pending": False})

    replacement = manager.get_or_create(address)
    new = ChatMessage.user("new")
    replacement.append(new)

    # The old handle cannot alter a replacement at its former address.
    with pytest.raises(SessionNotFoundError):
        original.append(ChatMessage.user("late"))
    with pytest.raises(SessionNotFoundError):
        asyncio.run(original.append_many_async([]))
    with pytest.raises(SessionNotFoundError):
        original.activated_skill_contents()
    with pytest.raises(SessionNotFoundError):
        original.apply_edit(new.id, [ChatMessage.user("late edit")])
    with pytest.raises(SessionNotFoundError):
        asyncio.run(original.start_prompt_epoch_async(PromptEpoch(pins={}, seen_skills=("late",))))
    with pytest.raises(SessionNotFoundError):
        original.delete()

    assert [message.content for message in replacement.load()] == ["new"]
    assert replacement.load_since(original_cursor) is None
    summary = manager.summary(fork.address)
    assert summary is not None and summary[FORK_SOURCE_META_KEY]["archived"] is True


def test_import_creates_history_atomically_and_reuses_the_same_snapshot(manager) -> None:
    from core.external_history.history import import_metadata
    from core.external_history.records import ExternalEntry, ExternalSession

    source = ExternalSession(
        "codex",
        "source",
        "/source.jsonl",
        "Imported",
        "2026-11-01T00:00:00Z",
        entries=[
            ExternalEntry(
                "tool", "old result", "2026-11-01T00:00:00Z", {"name": "old_shell"}, "tool_activity"
            )
        ],
    )
    metadata = {"external_import": import_metadata(source)}
    first = manager.create("coder", initial_messages=source.messages(), metadata=metadata)
    again = manager.create("coder", initial_messages=source.messages(), metadata=metadata)
    assert first.id == again.id
    saved = first.load()
    assert len(saved) == 1
    assert saved[0].external_history["raw"] == {"name": "old_shell"}
    assert saved[0].tool_calls is None
    assert saved[0].role == "assistant"

    project_import = partial(
        manager.create,
        "coder",
        working_project_id="alpha",
        initial_messages=source.messages(),
        metadata=metadata,
    )
    original = project_import().address
    ledger = manager.archive_ledger
    entry = ledger.begin(ARCHIVE_KIND_PROJECT, subject_id="alpha", project_id="alpha")
    ledger.commit_scope(entry.entry_key, ArchiveScope(project_id="alpha"))
    replacement = project_import().address
    assert replacement != original
    assert project_import().address == replacement

    other_owner = asyncio.run(manager.fork(first.address, target_agent_id="other"))
    other_owner.append(ChatMessage.user("independent work"))
    other_import = manager.create("other", initial_messages=source.messages(), metadata=metadata)
    assert other_import.address != other_owner.address
    assert len(other_import.load_active()) == len(saved)
    assert (
        manager.create("other", initial_messages=source.messages(), metadata=metadata).address
        == other_import.address
    )

    from core.chat.imported_history import import_transition_note
    from core.sessions import PromptEpoch

    before = asyncio.run(manager.fork(first.address))
    assert before.load_active()[0].external_history == saved[0].external_history
    assert import_transition_note(before.load_active()) is not None
    note = import_transition_note(first.load())
    assert note is not None
    first.append(ChatMessage.note(note))
    snapshot = first.load_since()
    first.commit_compaction(
        ChatMessage.compaction_checkpoint(
            summary="Imported work", projection=[], compacted_token_count=1
        ),
        since=snapshot.cursor,
        epoch=PromptEpoch(pins={}, seen_skills=()),
    )
    after = asyncio.run(manager.fork(first.address))
    assert after.load_active()[0].external_history == saved[0].external_history
    assert import_transition_note(after.load_active()) is None
    from core.chat.errors import ChatMessageValidationError

    with pytest.raises(ChatMessageValidationError):
        manager.create(
            "coder",
            session_id="broken-import",
            initial_messages=[
                ChatMessage(
                    id="invalid",
                    timestamp="2026-11-01T00:00:00Z",
                    role="tool",
                    content="missing call id",
                )
            ],
        )
    assert not manager.exists(SessionAddress(None, "coder", "broken-import"))
