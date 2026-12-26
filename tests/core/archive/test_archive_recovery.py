"""Startup recovery: interrupted archive operations end consistent; orphan payloads are adopted."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from core.agents import Agent, AgentError, AgentPlacement
from core.archive import (
    AgentArchiveOutcome,
    ArchiveNotRestorableError,
    ArchiveService,
    ProjectArchiveOutcome,
    _operations,
    _restore,
)
from core.database import DatabaseUnavailableError
from core.secrets._agent_secret_model import agent_address
from core.secrets.agent_secrets import AgentSecrets, SecretRecordError
from core.sessions import (
    ARCHIVE_KIND_AGENT,
    ARCHIVE_KIND_FILES,
    ARCHIVE_KIND_PROJECT,
    ARCHIVE_ORIGIN_RECOVERED,
    ARCHIVE_TREE_AGENT,
    ARCHIVE_TREE_PRIVATE_AGENT,
    ARCHIVE_TREE_PROJECT,
    ArchiveEntryBusyError,
    ArchiveEntryFilter,
    ArchiveTree,
    ChatSessionError,
    SessionAddress,
)
from tests.core.archive.archive_test_support import (
    ArchiveWorld,
    agent_with_session,
    legacy_agent_entry,
)
from tests.core.archive.archive_test_support import world as world
from tests.core.secrets.secrets_test_support import open_store
from tests.core.sessions.history_fixtures import settle_run
from tests.directory_links import link_directory


def _fail(*_args: Any, **_kwargs: Any) -> Any:
    raise OSError("stopped here")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,retry", [("session", "restore"), ("agent", "startup"), ("project", "purge")]
)
async def test_failed_session_secret_cleanup_survives_the_archive_commit(
    world: ArchiveWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, retry: str
) -> None:
    owner = agent_with_session(world, "coder")
    project_id = "work" if kind == "project" else None
    if project_id is not None:
        world.projects.create(project_id, "Work", tmp_path / "repo")
        world.sessions.create(owner.id, project_id=project_id, session_id=owner.current_session_id)
    address = SessionAddress(project_id, owner.id, owner.current_session_id)
    survivor = agent_with_session(world, "survivor")
    recipient = SessionAddress(None, survivor.id, survivor.current_session_id)
    local = world.secrets.create(
        name="LOCAL_TOKEN",
        kind="token",
        values={"value": "local-fixture"},
        actor="user",
        lifetime="session",
        agents=(agent_address(address),),
        session_id=address.session_id,
    )
    shared = world.secrets.create(
        name="SHARED_TOKEN",
        kind="token",
        values={"value": "shared-fixture"},
        actor="user",
        agents=(agent_address(address),),
    )
    world.secrets.pass_to_session(address, [shared.name], recipient)
    granted = world.secrets.lookup(recipient, shared.name, passed_only=True)
    assert granted is not None and granted.id == shared.id
    with monkeypatch.context() as outage:
        outage.setattr(world.secrets._store, "update", _fail)
        if kind == "agent":
            entry_id = (await world.service.archive_agent(owner.id)).entry_id
        elif project_id is not None:
            entry_id = (await world.service.archive_project(project_id)).entry_id
        else:
            entry_id = (await world.service.archive_session(address)).entry_id
        entry = world.entry(entry_id)
        assert (entry.state, entry.cleanup_pending, entry.facts.get("session_secrets_pending")) == (
            "archived",
            True,
            True,
        )
        assert not world.sessions.exists(address)
        assert world.secrets.lookup(recipient, shared.name, passed_only=True) is None
        with pytest.raises(ChatSessionError):
            world.sessions.create(
                address.agent_id, project_id=address.project_id, session_id=address.session_id
            )
        with pytest.raises(SecretRecordError):
            world.secrets.create(
                name="NEW_TOKEN",
                kind="token",
                values={"value": "fresh-fixture"},
                actor="user",
                lifetime="once",
                agents=(agent_address(address),),
                session_id=address.session_id,
            )
        if retry == "restore":
            preview = await world.service.restore_check(entry_id)
            assert preview.possible
            assert [warning.code for warning in preview.warnings] == ["session_secrets_pending"]
            with pytest.raises(ArchiveNotRestorableError) as failure:
                await world.service.restore(entry_id)
            assert [blocker.code for blocker in failure.value.blockers] == [
                "session_secrets_pending"
            ]
        elif retry == "purge":
            rejected = await world.service.purge([entry_id])
            assert [item.reason for item in rejected.skipped] == ["session_secrets_pending"]
        else:
            world.service.recover()
        assert world.entry(entry_id).facts.get("session_secrets_pending") is True

    secrets = world.secrets
    if retry == "restore":
        restored = await world.service.restore(entry_id)
        assert restored.addresses == (address,)
        assert "session_secrets_pending" not in [warning.code for warning in restored.warnings]
    elif retry == "purge":
        purged = await world.service.purge([entry_id])
        assert [item.entry_id for item in purged.purged] == [entry_id]
        assert not world.sessions.exists(address)
    else:
        secrets = AgentSecrets(
            open_store(tmp_path, world.data_dir),
            clock=lambda: datetime.now(UTC),
            session_secrets_reserved=world.sessions.archive_ledger.session_secrets_reserved,
        )
        secrets.reload()
        reopened = ArchiveService(
            replace(world.services, remove_session_secrets=secrets.remove_archived_sessions)
        )
        reopened.recover()
        assert not world.entry(entry_id).cleanup_pending
        # Cleanup no longer reserves the old address, even though the entry is still archived.
        world.sessions.create(address.agent_id, session_id=address.session_id)
        reopened.recover()
        assert world.sessions.exists(address)
    assert secrets.get(local.id) is None
    assert secrets.lookup(recipient, shared.name, passed_only=True) is None
    assert secrets.get(shared.id) == shared


@pytest.mark.asyncio
async def test_pending_archive_cleanup_preserves_a_live_replacement(
    world: ArchiveWorld,
) -> None:
    owner = agent_with_session(world, "coder")
    address = SessionAddress(None, owner.id, owner.current_session_id)
    outcome = await world.service.archive_session(address)
    replacement = world.sessions.create(owner.id, session_id=address.session_id)
    secret = world.secrets.create(
        name="REPLACEMENT_TOKEN",
        kind="token",
        values={"value": "replacement-fixture"},
        actor="user",
        lifetime="session",
        agents=(owner.id,),
        session_id=address.session_id,
    )
    # Simulate a live namesake created by a writer that did not enforce the reservation.
    entry = world.entry(outcome.entry_id)
    world.sessions.archive_ledger.update_facts(entry.entry_key, {"session_secrets_pending": True})

    check = await world.service.restore_check(outcome.entry_id, target_id="another-session")
    assert [blocker.code for blocker in check.blockers] == ["session_secrets_pending"]
    with pytest.raises(ArchiveNotRestorableError):
        await world.service.restore(outcome.entry_id, target_id="another-session")
    result = await world.service.purge([outcome.entry_id])
    assert [item.reason for item in result.skipped] == ["session_secrets_pending"]
    assert world.entry(outcome.entry_id).state == "archived"
    assert world.sessions.get(address).generation_id == replacement.generation_id
    assert world.secrets.get(secret.id) == secret


@pytest.mark.asyncio
async def test_pending_archive_from_a_data_snapshot_preserves_new_secret_bindings(
    world: ArchiveWorld, tmp_path: Path
) -> None:
    owner = agent_with_session(world, "coder")
    address = SessionAddress(None, owner.id, owner.current_session_id)
    first_generation = world.sessions.get(address).generation_id
    outcome = await world.service.archive_session(address)
    # The first cleanup had no Session Secrets, but must leave a receipt.
    world.sessions.create(owner.id, session_id=address.session_id)
    secret = world.secrets.create(
        name="NEW_TOKEN",
        kind="token",
        values={"value": "new-fixture"},
        actor="user",
        lifetime="session",
        agents=(owner.id,),
        session_id=address.session_id,
    )
    # Model a data snapshot taken with cleanup pending. Restoring it rolls
    # Sessions back to that point, leaving the Secret Store as it is now.
    world.sessions.delete(address)
    entry = world.entry(outcome.entry_id)
    world.sessions.archive_ledger.update_facts(entry.entry_key, {"session_secrets_pending": True})
    secrets = AgentSecrets(open_store(tmp_path, world.data_dir), clock=lambda: datetime.now(UTC))
    secrets.reload()
    reopened = ArchiveService(
        replace(world.services, remove_session_secrets=secrets.remove_archived_sessions)
    )
    with pytest.raises(ArchiveNotRestorableError) as rejected:
        await reopened.restore(entry.entry_id)
    assert [blocker.code for blocker in rejected.value.blockers] == ["session_secrets_pending"]
    assert not world.sessions.exists(address)
    assert secrets.get(secret.id) == secret
    secrets.delete(secret.id, actor="user")
    await reopened.restore(entry.entry_id)
    assert world.sessions.get(address).generation_id == first_generation
    assert secrets.lookup(address, "NEW_TOKEN") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("first_live", ["owner", "worker"])
async def test_a_partly_restored_private_group_finishes_forward(
    world: ArchiveWorld, first_live: str
) -> None:
    owner = agent_with_session(world, "owner")
    worker = agent_with_session(world, "worker", placement=AgentPlacement("private", "owner"))
    archived = await world.service.archive_agent("owner")
    ledger = world.sessions.archive_ledger
    ledger.begin_restore(
        archived.entry_id,
        {
            "target_id": "renamed",
            "strip_channel_keys": True,
            "source_created_at": owner.created_at,
            "workspace": None,
            "root_project_id": None,
            "private_agents": [
                {
                    "agent_id": "worker",
                    "source_created_at": worker.created_at,
                    "workspace": None,
                    "root_project_id": None,
                }
            ],
        },
    )
    source = world.payload(
        archived.entry_id, "agent" if first_live == "owner" else "private/worker"
    )
    live = world.data_dir / "agents" / ("renamed" if first_live == "owner" else "worker")
    os.replace(source, live)
    (live / "workspace" / "after-crash.txt").write_text("keep", encoding="utf-8")

    # A different worker identity must stop recovery before either tree
    # changes, whether the worker is live or still in the payload.
    remaining = world.payload(
        archived.entry_id, "private/worker" if first_live == "owner" else "agent"
    )
    worker_config = (remaining if first_live == "owner" else live) / "agent.json"
    original = worker_config.read_bytes()
    worker_config.write_text(
        json.dumps({**json.loads(original), "created_at": "2000-01-01T00:00:00.000000Z"}),
        encoding="utf-8",
    )
    live_config = (live / "agent.json").read_bytes()
    world.service.recover()
    assert world.entry(archived.entry_id).state == "restoring"
    assert (live / "agent.json").read_bytes() == live_config
    assert remaining.is_dir()
    assert not world.sessions.exists(SessionAddress(None, "worker", worker.current_session_id))
    worker_config.write_bytes(original)

    world.service.recover()
    world.service.recover()

    assert ledger.entry(archived.entry_id) is None
    assert (live / "workspace" / "after-crash.txt").read_text(encoding="utf-8") == "keep"
    assert world.agents.get("worker").placement == AgentPlacement(
        "private", "renamed", owner.created_at
    )
    assert world.sessions.exists(SessionAddress(None, "renamed", owner.current_session_id))
    assert world.sessions.exists(SessionAddress(None, "worker", worker.current_session_id))


def test_an_interrupted_private_group_archive_returns_every_tree(world: ArchiveWorld) -> None:
    owner = agent_with_session(world, "owner")
    worker = agent_with_session(world, "worker", placement=AgentPlacement("private", "owner"))
    ledger = world.sessions.archive_ledger
    entry = ledger.begin(
        ARCHIVE_KIND_AGENT,
        subject_id="owner",
        agent_id="owner",
        trees=lambda entry_id: (
            ArchiveTree(f"archive/entries/{entry_id}/agent", ARCHIVE_TREE_AGENT, "agents/owner"),
            ArchiveTree(
                f"archive/entries/{entry_id}/private/worker",
                ARCHIVE_TREE_PRIVATE_AGENT,
                "agents/worker",
            ),
        ),
    )
    for agent_id, name in (("owner", "agent"), ("worker", "private/worker")):
        payload = world.payload(entry.entry_id, name)
        payload.parent.mkdir(parents=True, exist_ok=True)
        os.replace(world.data_dir / "agents" / agent_id, payload)

    world.service.recover()

    assert ledger.entry(entry.entry_id) is None
    assert world.agents.get("worker").placement == worker.placement
    assert world.sessions.exists(SessionAddress(None, "owner", owner.current_session_id))
    assert world.sessions.exists(SessionAddress(None, "worker", worker.current_session_id))


@pytest.mark.asyncio
async def test_an_orphan_group_payload_is_adopted_with_private_members(world: ArchiveWorld) -> None:
    owner = world.agents.create("owner", workspace=world.data_dir / "shared")
    world.agents.create("worker", placement=AgentPlacement("private", "owner"))
    for agent_id, name in (("owner", "agent"), ("worker", "private/worker")):
        payload = world.payload("arc_orphan", name)
        payload.parent.mkdir(parents=True, exist_ok=True)
        os.replace(world.data_dir / "agents" / agent_id, payload)

    world.service.recover()

    [listing] = (await world.service.list(ArchiveEntryFilter())).entries
    assert listing.restorable
    assert {tree.role for tree in listing.entry.trees} == {"agent", "private_agent"}
    assert listing.entry.facts["private_agents"][0]["agent_id"] == "worker"
    assert listing.entry.facts["workspace"]["path"] == "shared"
    assert (await world.service.show(listing.entry.entry_id)).external_workspace == owner.workspace
    await world.service.restore(listing.entry.entry_id, target_id="renamed")
    assert world.agents.get("renamed").workspace == owner.workspace
    assert world.agents.resolved_placement(world.agents.get("worker"))["owner_id"] == "renamed"


@pytest.mark.parametrize("case", ["original", "original-unstamped", "replacement"])
def test_interrupted_archives_are_rolled_back(
    world: ArchiveWorld,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    deny_access: Callable[[Path], None],
) -> None:
    replacement = case == "replacement"
    agents, ledger = world.agents, world.sessions.archive_ledger
    coder = agent_with_session(world, "coder")
    repo = tmp_path / "repo"
    repo.mkdir()
    original = world.projects.create("vbot", "vBot", repo)
    workspace = agents.create("rooted", workspace=tmp_path / "home").workspace
    agents.update("rooted", root_project_id="vbot")
    # The process stopped after the files moved and before the Sessions were committed.
    agent_ref = ledger.begin(
        ARCHIVE_KIND_AGENT,
        subject_id="coder",
        agent_id="coder",
        trees=lambda entry_id: (
            ArchiveTree(f"archive/entries/{entry_id}/agent", ARCHIVE_TREE_AGENT, "agents/coder"),
        ),
    )
    project_ref = ledger.begin(
        ARCHIVE_KIND_PROJECT,
        subject_id="vbot",
        project_id="vbot",
        facts={
            **({"source_created_at": original.created_at} if replacement else {}),
            "unrooted_agents": [
                {"agent_id": "rooted", "workspace_before": workspace, "workspace_reset": True}
            ],
        },
        trees=lambda entry_id: (
            ArchiveTree(
                f"archive/entries/{entry_id}/project", ARCHIVE_TREE_PROJECT, "projects/vbot"
            ),
        ),
    )
    agents.update("rooted", root_project_id=None, workspace=agents.default_workspace("rooted"))
    for ref, name, source in (
        (agent_ref, "agent", world.data_dir / "agents" / "coder"),
        (project_ref, "project", world.data_dir / "projects" / "vbot"),
    ):
        world.payload(ref.entry_id, name).parent.mkdir(parents=True)
        os.replace(source, world.payload(ref.entry_id, name))

    if case == "original-unstamped":
        anchor = world.payload(project_ref.entry_id, "project") / "project.json"
        raw = json.loads(anchor.read_bytes())
        del raw["created_at"]
        anchor.write_text(json.dumps(raw), encoding="utf-8")

    if replacement:
        other = tmp_path / "other"
        other.mkdir()
        world.projects.create("vbot", "Replacement", other)

    def unavailable() -> None:
        raise DatabaseUnavailableError("ledger busy")

    with monkeypatch.context() as outage:
        outage.setattr(ledger, "unsettled", unavailable)
        world.service.recover()
    assert world.payload(agent_ref.entry_id, "agent").is_dir()
    assert world.payload(project_ref.entry_id, "project").is_dir()
    if not replacement:
        # The earlier ledger has no Project identity. Recovery must retain
        # the proof after moving the Anchor, even if a Workspace is unavailable.
        deny_access(Path(workspace))
        world.service.recover()
        assert not world.payload(project_ref.entry_id, "project").exists()
        assert world.entry(project_ref.entry_id).state == "archiving"
        monkeypatch.undo()
    world.service.recover()

    assert agents.get("coder").current_session_id == coder.current_session_id
    assert world.sessions.exists(SessionAddress(None, "coder", coder.current_session_id))
    rooted = agents.get("rooted")
    if replacement:
        assert world.projects.get("vbot").display_name == "Replacement"
        assert (rooted.root_project_id, rooted.workspace) == (
            None,
            agents.default_workspace("rooted"),
        )
        assert world.entry(project_ref.entry_id).origin == ARCHIVE_ORIGIN_RECOVERED
        return
    assert world.projects.get("vbot").display_name == "vBot"
    assert (rooted.root_project_id, rooted.workspace) == ("vbot", workspace)
    assert not ledger.page(ArchiveEntryFilter()).entries
    entries = world.data_dir / "archive" / "entries"
    assert not entries.exists() or not any(entries.iterdir())
    assert world.changes


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["original", "replacement", "identical-replacement"])
async def test_unstamped_project_rollback_before_the_anchor_move(
    world: ArchiveWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    replacement = case != "original"
    repo = tmp_path / "repo"
    repo.mkdir()
    world.projects.create("project", "Project", repo)
    anchor = world.data_dir / "projects" / "project" / "project.json"
    raw = json.loads(anchor.read_bytes())
    raw["created_at"] = ""
    anchor.write_text(json.dumps(raw), encoding="utf-8")
    world.agents.create("rooted")
    world.agents.update("rooted", root_project_id="project")
    with monkeypatch.context() as outage:

        def stop_archive(project_id: str, tree: Path) -> None:
            if case == "identical-replacement":
                tree.parent.mkdir(parents=True)
                os.replace(anchor.parent, tree)
            _fail()

        outage.setattr(world.projects, "archive_files", stop_archive)
        outage.setattr(_operations, "_undo_unroots", lambda *_: False)
        with pytest.raises(OSError):
            await world.service.archive_project("project")
    assert world.agents.get("rooted").root_project_id is None
    if case == "identical-replacement":
        world.projects.create("project", "Project", repo)
        anchor.write_text(json.dumps(raw), encoding="utf-8")
    elif replacement:
        raw["display_name"] = "Replacement"
        other = anchor.with_suffix(".new")
        other.write_text(json.dumps(raw), encoding="utf-8")
        os.replace(other, anchor)
    world.service.recover()
    assert world.agents.get("rooted").root_project_id == (None if replacement else "project")
    assert not world.sessions.archive_ledger.unsettled()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["agent", "project"])
@pytest.mark.parametrize("replacement", [False, True])
async def test_replayed_restore_only_changes_the_restored_incarnation(
    world: ArchiveWorld,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    replacement: bool,
) -> None:
    world.agents.create("unrelated")
    archive: Callable[[str], Awaitable[AgentArchiveOutcome | ProjectArchiveOutcome]]
    if kind == "agent":
        world.agents.create("source")
        world.agents.update("unrelated", tools={"subagent": {"allowed_agents": ["source"]}})
        world.agents.reorder(
            ["source", "unrelated"], expected_revision=world.agents.list_with_order().order_revision
        )
        archive = world.service.archive_agent
    else:
        repo = tmp_path / "original"
        repo.mkdir()
        world.projects.create("source", "Original", repo)
        world.agents.update("unrelated", root_project_id="source")
        archive = world.service.archive_project
    archived = await archive("source")
    config = world.data_dir / "agents" / "unrelated" / "agent.json"
    legacy = json.loads(config.read_bytes())
    del legacy["updated_at"]
    config.write_text(json.dumps(legacy), encoding="utf-8")

    with monkeypatch.context() as outage:
        outage.setattr(_restore, "follow_up", _fail)
        with pytest.raises(OSError):
            await world.service.restore(archived.entry_id, target_id="target")
    assert world.entry(archived.entry_id).state == "restored"
    if replacement:
        await archive("target")
        if kind == "agent":
            world.agents.create("target")
        else:
            repo = tmp_path / "new"
            repo.mkdir()
            world.projects.create("target", "Replacement", repo)

    world.service.recover()
    world.service.recover()
    assert world.sessions.archive_ledger.entry(archived.entry_id) is None
    if kind == "agent":
        assert world.agents.get("unrelated").tools["subagent"]["allowed_agents"] == (
            [] if replacement else ["target"]
        )
        ids = [agent.id for agent in world.agents.list_with_order().agents]
        assert ids == (["unrelated", "target"] if replacement else ["target", "unrelated"])
    else:
        assert world.agents.get("unrelated").root_project_id == (None if replacement else "target")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["agent", "project"])
@pytest.mark.parametrize("outage_at", ["before", "progress", "finish"])
async def test_recovery_keeps_operator_changes_after_restore_follow_up(
    world: ArchiveWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, outage_at: str
) -> None:
    agents, ledger = world.agents, world.sessions.archive_ledger
    archived: AgentArchiveOutcome | ProjectArchiveOutcome
    if kind == "agent":
        agents.create("source")
        agents.create("holder", tools={"subagent": {"allowed_agents": ["source"]}})
        agents.create("third")
        agents.reorder(
            ["source", "holder", "third"], expected_revision=agents.list_with_order().order_revision
        )
        archived = await world.service.archive_agent("source")
    else:
        repo = tmp_path / "repo"
        repo.mkdir()
        world.projects.create("source", "Project", repo)
        agents.create("holder")
        agents.update("holder", root_project_id="source")
        archived = await world.service.archive_project("source")
    with monkeypatch.context() as outage:
        if outage_at == "before":
            outage.setattr(_restore, "follow_up", _fail)
        elif outage_at == "finish":
            outage.setattr(ledger, "finish_restore", _fail)
        else:
            update = ledger.update_facts

            def fail_checkpoint(entry_key: int, patch: Mapping[str, Any]) -> None:
                if patch.get("follow_up_complete"):
                    raise OSError("checkpoint interrupted")
                update(entry_key, patch)

            outage.setattr(ledger, "update_facts", fail_checkpoint)
        with pytest.raises(OSError):
            await world.service.restore(archived.entry_id, target_id="restored")
    if kind == "agent":
        if outage_at == "before":
            agents.update("holder", tools={"subagent": {"allowed_agents": ["restored"]}})
        assert agents.get("holder").tools["subagent"]["allowed_agents"] == ["restored"]
        agents.update("holder", tools={"subagent": {"allowed_agents": []}})
        agents.reorder(
            ["third", "holder", "restored"],
            expected_revision=agents.list_with_order().order_revision,
        )
    else:
        if outage_at == "before":
            agents.update("holder", root_project_id="restored")
        assert agents.get("holder").root_project_id == "restored"
        agents.update("holder", root_project_id=None)
    world.service.recover()
    assert ledger.entry(archived.entry_id) is None
    if kind == "agent":
        assert agents.get("holder").tools["subagent"]["allowed_agents"] == []
        assert [agent.id for agent in agents.list_with_order().agents] == [
            "third",
            "holder",
            "restored",
        ]
    else:
        assert agents.get("holder").root_project_id is None


@pytest.mark.asyncio
async def test_project_restore_retries_an_unavailable_previous_workspace(
    world: ArchiveWorld,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deny_access: Callable[[Path], None],
) -> None:
    repo, workspace = tmp_path / "repo", tmp_path / "identity"
    repo.mkdir()
    world.projects.create("project", "Project", repo)
    world.agents.create("coder", workspace=workspace)
    world.agents.update("coder", root_project_id="project")
    archived = await world.service.archive_project("project")

    deny_access(workspace)
    with pytest.raises(PermissionError):
        await world.service.restore(archived.entry_id)
    assert world.entry(archived.entry_id).state == "restored"
    monkeypatch.undo()
    world.service.recover()
    agent = world.agents.get("coder")
    assert (agent.root_project_id, agent.workspace) == ("project", str(workspace))


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", ["partial-copy", "only-copy", "config-only", "changed-file"])
async def test_an_interrupted_archive_beside_an_intact_source_never_loses_either(
    world: ArchiveWorld, payload: str
) -> None:
    agents, ledger = world.agents, world.sessions.archive_ledger
    agents.create("coder", "Coder")
    home = world.data_dir / "agents" / "coder"
    (home / "workspace" / "only.txt").write_text("irreplaceable", encoding="utf-8")
    ref = ledger.begin(
        ARCHIVE_KIND_AGENT,
        subject_id="coder",
        agent_id="coder",
        trees=lambda entry_id: (
            ArchiveTree(f"archive/entries/{entry_id}/agent", ARCHIVE_TREE_AGENT, "agents/coder"),
        ),
    )
    copy = world.payload(ref.entry_id, "agent")
    if payload == "partial-copy":
        # A move between volumes stopped while it copied; the source is whole.
        shutil.copytree(home, copy)
        shutil.rmtree(copy / "workspace")
    else:
        # The archive failed and its files could not go back; a new Agent then took the id.
        copy.parent.mkdir(parents=True)
        os.replace(home, copy)
        if payload == "only-copy":
            agents.create("coder", "Newcomer")
        else:
            home.mkdir()
            shutil.copyfile(copy / "agent.json", home / "agent.json")
            if payload == "changed-file":
                shutil.copytree(copy / "workspace", home / "workspace")
                (home / "workspace" / "only.txt").write_text("new contents", encoding="utf-8")

    world.service.recover()

    listings = (await world.service.list(ArchiveEntryFilter())).entries
    if payload == "partial-copy":
        assert agents.get("coder").name == "Coder"
        assert (listings, copy.exists()) == ((), False)
    else:
        # The old Agent's only copy stays, as a recovered entry under the same id.
        assert agents.get("coder").name == ("Newcomer" if payload == "only-copy" else "Coder")
        [listing] = listings
        assert (listing.entry.entry_id, listing.entry.origin, listing.label) == (
            ref.entry_id,
            ARCHIVE_ORIGIN_RECOVERED,
            "Coder",
        )
        assert (copy / "agent.json").is_file()
        assert (copy / "workspace" / "only.txt").read_text(encoding="utf-8") == "irreplaceable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "planned", "missing_review_owner", "identity"),
    [
        ("agent", False, False, "original"),
        ("agent", True, False, "original"),
        ("project", False, False, "original"),
        ("agent", True, True, "original"),
        ("project", False, True, "original"),
        ("agent", True, False, "replacement"),
        ("project", False, False, "replacement"),
        ("agent", True, False, "unproven"),
        ("project", False, False, "unproven"),
        ("agent", True, False, "unstamped"),
        ("project", False, False, "unstamped"),
    ],
)
async def test_restore_recovery_rewrites_a_moved_tree_under_its_new_id(
    world: ArchiveWorld,
    tmp_path: Path,
    kind: str,
    planned: bool,
    missing_review_owner: bool,
    identity: str,
) -> None:
    sessions, ledger = world.sessions, world.sessions.archive_ledger
    if kind == "agent":
        agent = agent_with_session(world, "original")
        created_at = agent.created_at
        session_id = agent.current_session_id
    else:
        created_at = world.projects.create("original", "Original", tmp_path / "repo").created_at
        session_id = sessions.create("coder", project_id="original").id
    review = None
    if missing_review_owner:
        from core.runs import RunKind

        owner = agent_with_session(world, "review-owner")
        source = SessionAddress(None, owner.id, owner.current_session_id)
        review = (await sessions.fork(source, run_kind=RunKind.MEMORY_REFLECTION)).address
        await sessions.move(
            source,
            SessionAddress(
                None if kind == "agent" else "original",
                "original" if kind == "agent" else "coder",
                source.session_id,
            ),
        )
    entry_id = (
        (await world.service.archive_agent("original")).entry_id
        if kind == "agent"
        else (await world.service.archive_project("original")).entry_id
    )
    owner_entry = (
        await world.service.archive_agent("review-owner") if missing_review_owner else None
    )
    plan: dict[str, Any] = {"target_id": "restored", "strip_channel_keys": True}
    if identity != "unproven":
        plan["source_created_at"] = created_at
    if planned and kind == "agent":
        plan.update(workspace=None, root_project_id=None)
    ledger.begin_restore(entry_id, plan)
    payload = world.payload(entry_id, kind)
    target = world.data_dir / f"{kind}s" / "restored"
    os.replace(payload, target)
    config = target / f"{kind}.json"
    if kind == "project" and identity == "original" and not missing_review_owner:
        # The process stopped after moving a still-unconverted Project Anchor.
        raw = json.loads(config.read_text(encoding="utf-8"))
        raw.update(format_version=2, allowed_tools=["read"])
        config.write_text(json.dumps(raw), encoding="utf-8")
    if identity == "replacement":
        os.replace(target, tmp_path / "rescued")
        if kind == "agent":
            world.agents.create("restored", workspace=tmp_path / "replacement-workspace")
        else:
            world.projects.create("restored", "Replacement", tmp_path / "replacement-repo")
    elif identity == "unstamped":
        raw = json.loads(config.read_text(encoding="utf-8"))
        raw.pop("created_at")
        config.write_text(json.dumps(raw), encoding="utf-8")
    before = config.read_bytes()
    world.service.recover()
    if identity != "original":
        assert config.read_bytes() == before
        assert world.entry(entry_id).state == "restoring"
        assert not sessions.exists(
            SessionAddress(
                None if kind == "agent" else "restored",
                "restored" if kind == "agent" else "coder",
                session_id,
            )
        )
        [blocker] = (await world.service.show(entry_id)).restore.blockers
        assert blocker.code == "entry_busy" and "cannot be verified" in blocker.message
        world.service.recover()
        assert config.read_bytes() == before
        assert world.entry(entry_id).state == "restoring"
        return
    if owner_entry is not None:
        assert world.entry(entry_id).state == "restoring"
        assert review is not None and not sessions.exists(review)
        assert target.exists() and not payload.exists()
        await world.service.restore(owner_entry.entry_id)
    world.service.recover()
    assert ledger.entry(entry_id) is None
    if kind == "agent":
        restored = world.agents.get("restored")
        assert restored.current_session_id == session_id
        assert restored.workspace == str(target / "workspace")
        assert sessions.exists(SessionAddress(None, "restored", session_id))
    else:
        assert world.projects.get("restored").project_id == "restored"
        assert sessions.exists(SessionAddress("restored", "coder", session_id))
    if review is not None:
        assert sessions.exists(review)


@pytest.mark.asyncio
@pytest.mark.parametrize("id_reused", [False, True], ids=["id-free", "id-reused"])
async def test_a_failed_agent_cleanup_keeps_the_archive_and_completes_at_the_next_start(
    world: ArchiveWorld, monkeypatch: pytest.MonkeyPatch, id_reused: bool
) -> None:
    coder = world.agents.create("coder")
    world.agents.create("manager", tools={"subagent": {"allowed_agents": ["coder"]}})
    monkeypatch.setattr(world.agents, "remove_delegation_grants", _fail)

    archived = await world.service.archive_agent("coder")

    monkeypatch.undo()
    entry = world.entry(archived.entry_id)
    assert (entry.state, entry.cleanup_pending) == ("archived", True)
    assert not world.agents.exists("coder")
    assert (world.skill_invalidations, world.recall_removals) == (
        ["coder"],
        [(None, "coder", None)],
    )
    assert world.changes
    if id_reused:
        # A new Agent took the free id; the delegation lists naming it are now its grants.
        world.agents.create("coder")

    world.service.recover()

    entry = world.entry(archived.entry_id)
    assert (entry.state, entry.cleanup_pending) == ("archived", False)
    allowed = world.agents.get("manager").tools["subagent"]["allowed_agents"]
    if id_reused:
        assert (allowed, entry.facts.get("grants")) == (["coder"], None)
    else:
        assert (allowed, entry.facts["grants"]) == (
            [],
            [
                {
                    "agent_id": "manager",
                    "agent_created_at": world.agents.get("manager").created_at,
                    "target_created_at": coder.created_at,
                    "index": 0,
                }
            ],
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,intervening",
    [("session", "none"), ("project", "list"), ("session", "get"), ("session", "choose")],
)
async def test_failed_current_repair_keeps_committed_archive_pending_until_recovery(
    world: ArchiveWorld,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    intervening: str,
) -> None:
    from core.runs import RunKind

    owner = agent_with_session(world, "review-owner")
    source = SessionAddress(None, owner.id, owner.current_session_id)
    world.sessions.create(owner.id, session_id="landing")
    if kind == "session":
        removed = source
    else:
        world.projects.create("original", "Original", tmp_path / "repo")
        removed = (await world.sessions.fork(source, run_kind=RunKind.MEMORY_REFLECTION)).address
        settle_run(world.sessions, removed, "manual", user_input="My follow-up")
        world.agents.update(owner.id, current_session_id=removed.session_id)
        await world.sessions.move(source, SessionAddress("original", "worker", source.session_id))

    monkeypatch.setattr(world.agents, "reset_current_after_session_removed", _fail)
    outcome = (
        await world.service.archive_session(removed)
        if kind == "session"
        else await world.service.archive_project("original")
    )
    assert not world.sessions.exists(removed)
    assert world.entry(outcome.entry_id).cleanup_pending
    assert world.agents.get_raw(owner.id).current_session_id == removed.session_id
    assert removed in world.closed_transports

    world.service.recover()
    assert world.entry(outcome.entry_id).cleanup_pending
    monkeypatch.undo()
    expected = "landing"
    if intervening == "get":
        assert world.agents.get(owner.id).current_session_id == expected
    elif intervening == "list":
        agents = {agent.id: agent for agent in world.agents.list()}
        assert agents[owner.id].current_session_id == expected
    elif intervening == "choose":
        expected = ""
        world.agents.update(owner.id, current_session_id=expected)
    world.service.recover()
    assert not world.entry(outcome.entry_id).cleanup_pending
    assert world.agents.get_raw(owner.id).current_session_id == expected
    world.service.recover()
    assert world.agents.get_raw(owner.id).current_session_id == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,action",
    [("session", "restore"), ("session", "purge"), ("agent", "restore"), ("project", "restore")],
)
async def test_pending_current_repair_finishes_before_entry_is_removed(
    world: ArchiveWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, action: str
) -> None:
    from core.runs import RunKind

    owner = agent_with_session(world, "coder")
    source = SessionAddress(None, owner.id, owner.current_session_id)
    world.sessions.create(owner.id, session_id="landing")
    monkeypatch.setattr(world.agents, "reset_current_after_session_removed", _fail)
    if kind == "session":
        entry_id = (await world.service.archive_session(source)).entry_id
    else:
        removed = (await world.sessions.fork(source, run_kind=RunKind.MEMORY_REFLECTION)).address
        settle_run(world.sessions, removed, "manual", user_input="My follow-up")
        if kind == "agent":
            world.agents.create("original")
            world.agents.update(owner.id, tools={"subagent": {"allowed_agents": ["original"]}})
            target = SessionAddress(None, "original", source.session_id)
        else:
            world.projects.create("original", "Original", tmp_path / "repo")
            world.agents.update(owner.id, root_project_id="original")
            target = SessionAddress("original", "worker", source.session_id)
        world.agents.update(owner.id, current_session_id=removed.session_id)
        await world.sessions.move(source, target)
        archive = world.service.archive_agent if kind == "agent" else world.service.archive_project
        entry_id = (await archive("original")).entry_id
    assert world.entry(entry_id).cleanup_pending
    if action == "restore":
        with pytest.raises(OSError):
            await world.service.restore(entry_id)
        assert world.entry(entry_id).state == "archived"
    else:
        result = await world.service.purge([entry_id])
        assert result.pending
    assert world.entry(entry_id).cleanup_pending
    monkeypatch.undo()

    if action == "restore":
        await world.service.restore(entry_id, target_id="restored" if kind != "session" else None)
        if kind == "agent":
            assert world.agents.get_raw(owner.id).tools["subagent"]["allowed_agents"] == [
                "restored"
            ]
        elif kind == "project":
            assert world.agents.get_raw(owner.id).root_project_id == "restored"
    else:
        result = await world.service.purge([entry_id])
        assert result.purged
    assert world.agents.get_raw(owner.id).current_session_id == "landing"
    assert world.sessions.archive_ledger.entry(entry_id) is None


@pytest.mark.asyncio
async def test_current_repair_waits_for_a_valid_agent_document(
    world: ArchiveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = agent_with_session(world, "coder")
    removed = SessionAddress(None, owner.id, owner.current_session_id)
    world.sessions.create(owner.id, session_id="landing")
    monkeypatch.setattr(world.agents, "reset_current_after_session_removed", _fail)
    outcome = await world.service.archive_session(removed)
    monkeypatch.undo()
    config = world.data_dir / "agents" / owner.id / "agent.json"
    original = config.read_bytes()
    config.write_text("invalid json", encoding="utf-8")

    world.service.recover()
    assert world.entry(outcome.entry_id).cleanup_pending
    assert config.read_text(encoding="utf-8") == "invalid json"
    config.write_bytes(original)
    world.service.recover()
    assert not world.entry(outcome.entry_id).cleanup_pending
    assert world.agents.get_raw(owner.id).current_session_id == "landing"


@pytest.mark.asyncio
async def test_pending_current_repair_does_not_change_a_reused_live_session_address(
    world: ArchiveWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = agent_with_session(world, "coder")
    removed = SessionAddress(None, owner.id, owner.current_session_id)
    monkeypatch.setattr(world.agents, "reset_current_after_session_removed", _fail)
    outcome = await world.service.archive_session(removed)
    monkeypatch.undo()
    world.sessions.create(owner.id, session_id=removed.session_id)

    world.service.recover()

    assert not world.entry(outcome.entry_id).cleanup_pending
    assert world.agents.get_raw(owner.id).current_session_id == removed.session_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "left",
    [
        "payload",
        "live-files",
        "invalid-live-files",
        "invalid-planned-files",
        "committed",
        "unreadable-live-files",
        "unreadable-payload",
    ],
)
async def test_an_interrupted_restore_finishes_from_live_files_and_never_moves_them_back(
    world: ArchiveWorld,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    left: str,
    deny_access: Callable[[Path], None],
) -> None:
    agents, ledger = world.agents, world.sessions.archive_ledger
    coder = agent_with_session(world, "coder")
    agents.create("manager", tools={"subagent": {"allowed_agents": ["coder"]}})
    entry_id = (await world.service.archive_agent("coder")).entry_id
    payload, home = world.payload(entry_id, "agent"), world.data_dir / "agents" / "coder"
    if left == "committed":
        # Stopped after the commit, before the follow-up re-added the grants.
        write_agent = agents._write_agent

        def write_policy(agent: Agent) -> None:
            if agent.id == "manager":
                _fail()
            write_agent(agent)

        monkeypatch.setattr(agents, "_write_agent", write_policy)
        with pytest.raises(OSError, match="stopped here"):
            await world.service.restore(entry_id)
        monkeypatch.undo()
        assert world.entry(entry_id).state == "restored"
    elif left == "unreadable-live-files":
        # The actual restore moved the files; its commit and compensation stop.
        monkeypatch.setattr(ledger, "commit_restore", _fail)
        from core.agents import _archive

        move = _archive.move_tree

        def interrupted_move(source: Path, destination: Path) -> None:
            if source == home:
                _fail()
            move(source, destination)

        monkeypatch.setattr(_archive, "move_tree", interrupted_move)
        with pytest.raises(AgentError):
            await world.service.restore(entry_id)
        monkeypatch.undo()
    else:
        # Stopped before the files moved, or after they did and before the commit.
        restore_plan = {
            "target_id": None,
            "strip_channel_keys": False,
            "source_created_at": coder.created_at,
        }
        if left == "invalid-planned-files":
            restore_plan.update(workspace=None, root_project_id=None)
        ledger.begin_restore(entry_id, restore_plan)
        if left not in {"payload", "unreadable-payload"}:
            os.replace(payload, home)
        if left in {"invalid-live-files", "invalid-planned-files"}:
            (home / "agent.json").write_text("{ not json", encoding="utf-8")

    plan = world.entry(entry_id).facts.get("restore_plan")
    assert isinstance(plan, dict)
    assert plan["source_created_at"] == coder.created_at
    if left == "unreadable-live-files":
        deny_access(home.parent)
    elif left == "unreadable-payload":
        deny_access(payload.parent)

    world.service.recover()

    if left.startswith("unreadable-"):
        assert world.entry(entry_id).state == "restoring"
        assert world.entry(entry_id).facts["restore_plan"] == plan
        with pytest.raises(ArchiveEntryBusyError):
            await world.service.purge([entry_id])
        assert world.session_rows("coder") == [(coder.current_session_id, "archived")]
        monkeypatch.undo()
        world.service.recover()
    if left in {"payload", "unreadable-payload"}:
        assert world.entry(entry_id).state == "archived"
        assert not agents.exists("coder")
        assert (payload / "agent.json").is_file()
        return
    if left in {"invalid-live-files", "invalid-planned-files"}:
        # The files may hold new data: they stay live, and the entry says why it is stuck.
        assert world.entry(entry_id).state == "restoring"
        assert (home / "agent.json").is_file() and not payload.exists()
        [busy] = (await world.service.show(entry_id)).restore.blockers
        assert (busy.code, busy.details["path"]) == ("entry_busy", str(home))
        # A restore or purge refused meanwhile says the same, not "retry".
        for refused_call in (
            lambda: world.service.restore(entry_id),
            lambda: world.service.purge([entry_id]),
        ):
            with pytest.raises(ArchiveEntryBusyError) as refused:
                await refused_call()
            assert (refused.value.reason, refused.value.details["path"]) == (
                busy.message,
                str(home),
            )
        # Once the folder is moved away, the next start undoes the restore.
        shutil.move(home, tmp_path / "rescued")
        world.service.recover()
        assert world.entry(entry_id).state == "archived"
        assert [item.entry_id for item in (await world.service.purge([entry_id])).purged] == [
            entry_id
        ]
        return
    assert ledger.entry(entry_id) is None
    assert agents.get("coder").current_session_id == coder.current_session_id
    assert world.session_rows("coder") == [(coder.current_session_id, "live")]
    assert agents.get("manager").tools["subagent"]["allowed_agents"] == ["coder"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop",
    [
        "commit-fails",
        "workspace-rollback-fails",
        "crash-in-its-folder",
        "crash-in-the-archive",
        "crash-after-agent-move",
    ],
)
async def test_a_moved_legacy_workspace_survives_a_failed_or_interrupted_restore(
    world: ArchiveWorld, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stop: str
) -> None:
    folder = (tmp_path / "repo").resolve()
    entry_id = legacy_agent_entry(world, folder)
    container = world.data_dir / "archive" / "coder"
    moved = container / "workspace"
    if stop == "workspace-rollback-fails":
        from core.archive import _restore

        folder.mkdir()
        (folder / "occupied.txt").write_text("keep", encoding="utf-8")
        move = _restore.move_tree

        def refuse_workspace_rollback(source: Path, destination: Path) -> None:
            if destination == moved:
                _fail()
            move(source, destination)

        with monkeypatch.context() as patched:
            patched.setattr(world.sessions.archive_ledger, "commit_restore", _fail)
            patched.setattr(_restore, "move_tree", refuse_workspace_rollback)
            with pytest.raises(OSError):
                await world.service.restore(entry_id)

        entry = world.entry(entry_id)
        assert entry.state == "restoring"
        planned = container / "agent" / "workspace"
        assert entry.facts["restore_plan"]["workspace_destination"] == str(planned)
        assert (planned / "notes.md").is_file()
        world.service.recover()
        assert world.entry(entry_id).state == "archived"
        assert (moved / "notes.md").is_file()
        await world.service.restore(entry_id)
        workspace = Path(world.agents.get("coder").workspace)
        assert (workspace / "notes.md").read_text(encoding="utf-8") == "mine"
        assert (folder / "occupied.txt").read_text(encoding="utf-8") == "keep"
        return
    if stop == "crash-after-agent-move":
        from core.agents import _archive

        folder.mkdir()
        (folder / "occupied.txt").write_text("keep", encoding="utf-8")
        home = world.data_dir / "agents" / "coder"
        move = _archive.move_tree

        def interrupted_move(source: Path, destination: Path) -> None:
            if source == home:
                _fail()
            move(source, destination)

        monkeypatch.setattr(_archive, "write_json_document", _fail)
        monkeypatch.setattr(_archive, "move_tree", interrupted_move)
        with pytest.raises(AgentError):
            await world.service.restore(entry_id)
        monkeypatch.undo()
        assert world.entry(entry_id).state == "restoring"
        assert (home / "workspace" / "notes.md").read_text(encoding="utf-8") == "mine"
        world.service.recover()
        world.service.recover()
        assert world.sessions.archive_ledger.entry(entry_id) is None
        assert world.agents.get("coder").workspace == world.agents.default_workspace("coder")
        assert (folder / "occupied.txt").read_text(encoding="utf-8") == "keep"
        return
    if stop == "commit-fails":
        monkeypatch.setattr(world.sessions.archive_ledger, "commit_restore", _fail)
        with pytest.raises(OSError, match="stopped here"):
            await world.service.restore(entry_id)
        monkeypatch.undo()
        # The failed restore returned the Workspace to the archive.
        assert (moved / "notes.md").is_file() and not folder.exists()
    else:
        # Stopped after the Workspace moved and before the Agent's files did.
        destination = folder if stop == "crash-in-its-folder" else container / "agent" / "workspace"
        world.sessions.archive_ledger.begin_restore(
            entry_id,
            {
                "target_id": None,
                "strip_channel_keys": False,
                "workspace_destination": str(destination),
            },
        )
        os.replace(moved, destination)

        world.service.recover()

        assert world.entry(entry_id).state == "archived"
        # The user's own folder stays where it is; a copy inside the archive goes back.
        kept = folder if stop == "crash-in-its-folder" else moved
        assert (kept / "notes.md").is_file()
        detail = await world.service.show(entry_id)
        assert detail.files == "present"
        assert detail.listing.restorable and detail.restore.possible
        assert bool(detail.user_folders) == (stop != "crash-in-its-folder")

    await world.service.restore(entry_id)

    assert world.agents.get("coder").workspace == str(folder)
    assert (folder / "notes.md").read_text(encoding="utf-8") == "mine"


@pytest.mark.asyncio
async def test_a_purging_entry_waits_for_the_next_purge(world: ArchiveWorld) -> None:
    world.agents.create("coder")
    entry_id = (await world.service.archive_agent("coder")).entry_id
    world.sessions.archive_ledger.begin_purge(entry_id)

    world.service.recover()

    assert world.entry(entry_id).state == "purging"
    outcome = await world.service.purge([entry_id])
    assert [item.entry_id for item in outcome.purged] == [entry_id]
    assert world.session_rows("coder") == []


@pytest.mark.asyncio
async def test_orphan_entry_payloads_are_adopted_and_nothing_else_under_archive(
    world: ArchiveWorld,
    monkeypatch: pytest.MonkeyPatch,
    deny_access: Callable[[Path], None],
    tmp_path: Path,
) -> None:
    world.agents.create("coder", "Coder Agent")
    world.agents.create("locked", "Locked Agent")
    archive = world.data_dir / "archive"
    archive.mkdir(exist_ok=True)
    redirected = tmp_path / "redirected"
    (redirected / "arc_empty").mkdir(parents=True)
    link_directory(archive / "entries", redirected)
    world.service.recover()
    assert (redirected / "arc_empty").is_dir()
    (archive / "entries").unlink()
    # A data snapshot restore can bring back a payload whose entry row it predates.
    with world.agents.archive_files("coder", archive / "entries" / "arc_orphan" / "agent"):
        pass
    with world.agents.archive_files("locked", archive / "entries" / "arc_locked" / "agent"):
        pass
    # An unreadable payload never stops the start; it is adopted once it can be read.
    deny_access(archive / "entries" / "arc_locked")
    bad_time = archive / "entries" / "arc_bad_time"
    bad_time.mkdir()
    (bad_time / "notes").write_text("mine", encoding="utf-8")
    read_stat = Path.stat

    def stat_with_invalid_time(path: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        status = read_stat(path, *args, **kwargs)
        if path == bad_time:
            return os.stat_result((*status[:8], 10**12, status[9]))
        return status

    monkeypatch.setattr(Path, "stat", stat_with_invalid_time)
    (archive / "entries" / "arc_empty").mkdir()
    broken_configs = set()
    for role in ("agent", "project"):
        config = archive / "entries" / f"arc_broken_{role}" / role / f"{role}.json"
        config.parent.mkdir(parents=True)
        config.write_text("{}", encoding="utf-8")
        broken_configs.add(config)
    read_text = Path.read_text

    def read_config(path, *args, **kwargs):
        if path in broken_configs:
            raise RecursionError("configuration exceeds parser depth")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_config)
    user_files = [archive / "entries" / "notes" / "keep.txt", archive / "mine" / "keep.txt"]
    for path in user_files:
        path.parent.mkdir(parents=True)
        path.write_text("mine", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "keep.txt"
    outside_file.write_text("mine", encoding="utf-8")
    shutil.copytree(archive / "entries" / "arc_orphan" / "agent", outside / "agent")
    linked = archive / "entries" / "arc_linked"
    links = [linked]
    for role in ("agent", "project"):
        payload_link = archive / "entries" / f"arc_{role}_link" / role
        payload_link.parent.mkdir()
        links.append(payload_link)
    for link in links:
        target = outside if link == linked else outside / "agent"
        link_directory(link, target)

    world.service.recover()

    listings = {
        listing.entry.entry_id: listing
        for listing in (await world.service.list(ArchiveEntryFilter())).entries
    }
    assert set(listings) == {
        "arc_orphan",
        "arc_agent_link",
        "arc_project_link",
        "arc_broken_agent",
        "arc_broken_project",
    }
    for role in ("agent", "project"):
        assert listings[f"arc_broken_{role}"].not_restorable_reason == "payload_invalid"
    for entry_id in ("arc_agent_link", "arc_project_link"):
        assert listings[entry_id].entry.kind == ARCHIVE_KIND_FILES
        assert not listings[entry_id].restorable
    listing = listings["arc_orphan"]
    assert (listing.entry.entry_id, listing.entry.kind, listing.entry.subject_id) == (
        "arc_orphan",
        ARCHIVE_KIND_AGENT,
        "coder",
    )
    assert (listing.entry.origin, listing.label, listing.restorable) == (
        ARCHIVE_ORIGIN_RECOVERED,
        "Coder Agent",
        True,
    )
    assert not (archive / "entries" / "arc_empty").exists()
    assert all(path.read_text(encoding="utf-8") == "mine" for path in user_files)
    assert outside_file.read_text(encoding="utf-8") == "mine"
    assert all(link.is_symlink() or link.is_junction() for link in links)
    await world.service.restore("arc_orphan")
    assert world.agents.get("coder").name == "Coder Agent"
    monkeypatch.undo()

    world.service.recover()

    assert world.entry("arc_locked").subject_id == "locked"
    assert world.entry("arc_bad_time").kind == ARCHIVE_KIND_FILES
    assert world.sessions.archive_ledger.entry("arc_linked") is None
