"""An archive service over real Session, Agent and Project stores, for archive tests.

Only the surroundings the archive composes but does not own are doubles: the
Project Team resolution, Terminals, commands, Recall and the usage import.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from core.agents import AGENT_FORMAT_VERSION, Agent, AgentStore
from core.archive import ArchiveService, ArchiveServices
from core.automation import AutomationReferences
from core.database import SnapshotBarrier
from core.projects import ProjectStore
from core.runs import ChatRunManager
from core.secrets.agent_secrets import AgentSecrets
from core.sessions import (
    ARCHIVE_KIND_AGENT,
    ARCHIVE_TREE_AGENT,
    ARCHIVE_TREE_WORKSPACE,
    ArchiveEntry,
    ArchiveTree,
    ChatSessionManager,
    SessionAddress,
    SessionNotFoundError,
)
from core.subagents.links import ancestors
from core.tools.scratch_areas import ScratchAreas
from core.utils.timestamps import utc_now_timestamp
from tests.core.secrets.secrets_test_support import open_store


class _Team:
    """Project Team resolution: only the listed ``(project_id, agent_id)`` pairs exist."""

    def __init__(self) -> None:
        self.members: set[tuple[str, str]] = set()

    def resolve_agent(self, project_id: str | None, agent_id: str) -> Any:
        if (project_id or "", agent_id) not in self.members:
            raise LookupError(f"{agent_id} is not in the Team of {project_id}")
        return SimpleNamespace(id=agent_id)


class _Terminals:
    def __init__(self) -> None:
        self.closed: list[object] = []

    async def close_scope(self, owner: object) -> None:
        self.closed.append(owner)

    async def close_agent_scope(self, agent_id: str, project_id: str | None) -> None:
        self.closed.append((project_id, agent_id))

    async def close_project_scope(self, project_id: str) -> None:
        self.closed.append(project_id)


class _Commands:
    """The command manager's scope closes, recorded in ``closed``."""

    def __init__(self) -> None:
        self.closed: list[tuple[Any, ...]] = []

    async def close_scope(self, owner: SessionAddress) -> int:
        self.closed.append(("session", owner))
        return 0

    async def close_agent_scope(self, agent_id: str, project_id: str | None) -> int:
        self.closed.append(("agent", agent_id, project_id))
        return 0

    async def close_project_scope(self, project_id: str) -> int:
        self.closed.append(("project", project_id))
        return 0


@dataclass
class ArchiveWorld:
    data_dir: Path
    sessions: ChatSessionManager
    agents: AgentStore
    projects: ProjectStore
    runs: ChatRunManager
    team: _Team
    scratch_areas: ScratchAreas
    secrets: AgentSecrets
    commands: _Commands = field(default_factory=_Commands)
    usage_imports: list[None] = field(default_factory=list)
    recall_removals: list[tuple[str | None, str, str | None]] = field(default_factory=list)
    closed_transports: list[SessionAddress] = field(default_factory=list)
    skill_invalidations: list[str] = field(default_factory=list)
    changes: list[None] = field(default_factory=list)
    services: ArchiveServices = field(init=False)
    service: ArchiveService = field(init=False)

    def entry(self, entry_id: str) -> ArchiveEntry:
        entry = self.sessions.archive_ledger.entry(entry_id)
        assert entry is not None
        return entry

    def payload(self, entry_id: str, name: str) -> Path:
        return self.data_dir / "archive" / "entries" / entry_id / name

    def session_rows(self, agent_id: str) -> list[tuple[str, str]]:
        """``(session_id, state)`` of every stored generation of an Agent's Sessions."""
        with sqlite3.connect(self.data_dir / "sessions.db") as connection:
            return sorted(
                connection.execute(
                    "SELECT session_id, state FROM sessions WHERE agent_id = ?", (agent_id,)
                )
            )


def agent_with_session(
    world: ArchiveWorld, agent_id: str, name: str | None = None, **settings: Any
) -> Agent:
    """Create an Agent with one Session, its current one, as its first message would.

    Agent creation itself creates no Session.
    """
    session_id = f"{agent_id}-first"
    world.agents.create(agent_id, name, **settings)
    world.sessions.create(agent_id, session_id=session_id)
    return world.agents.update(agent_id, current_session_id=session_id)


def legacy_agent_entry(
    world: ArchiveWorld, folder: Path, *, record_workspace_origin: bool = True
) -> str:
    """An Agent an older vBot archived with its Workspace moved into ``archive/coder/``.

    ``folder``, the Workspace, held ``notes.md`` and is gone afterwards. Returns the entry id.
    """
    folder.mkdir(parents=True)
    (folder / "notes.md").write_text("mine", encoding="utf-8")
    world.agents.create("coder", "Coder", workspace=folder)
    container = world.data_dir / "archive" / "coder"
    with world.agents.archive_files("coder", container / "agent"):
        pass
    os.replace(folder, container / "workspace")
    facts: dict[str, Any] = {"name": "Coder", "payload_format": AGENT_FORMAT_VERSION}
    if record_workspace_origin:
        facts["workspace"] = {"path": str(folder), "external": True, "moved": True}
        facts["user_folders"] = ["archive/coder/workspace"]
    return world.sessions.archive_ledger.adopt_payload(
        "arc_legacy",
        ARCHIVE_KIND_AGENT,
        subject_id="coder",
        archived_at=utc_now_timestamp(),
        trees=(
            ArchiveTree("archive/coder/agent", ARCHIVE_TREE_AGENT, "agents/coder"),
            ArchiveTree(
                "archive/coder/workspace",
                ARCHIVE_TREE_WORKSPACE,
                str(folder) if record_workspace_origin else None,
            ),
        ),
        facts=facts,
    ).entry_id


@pytest.fixture
def world(tmp_path: Path, current_session_store_template: Path) -> Iterator[ArchiveWorld]:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    for name in ("data-store.json", "sessions.db"):
        shutil.copy2(current_session_store_template / name, data_dir)
    sessions = ChatSessionManager(data_dir)
    barrier = SnapshotBarrier()
    secrets = AgentSecrets(
        open_store(tmp_path, data_dir),
        clock=lambda: datetime.now(UTC),
        session_secrets_reserved=sessions.archive_ledger.session_secrets_reserved,
    )
    agents = AgentStore(
        data_dir,
        sessions=sessions,
        snapshot_barrier=barrier,
        id_references=lambda agent_id: tuple(
            f"secret:{secret.name}" for secret in secrets.naming_identity_agent(agent_id)
        ),
    )
    projects = ProjectStore(data_dir, sessions=sessions, snapshot_barrier=barrier)

    def scratch_identity(address: SessionAddress) -> str | None:
        try:
            return sessions.get(address).generation_id
        except SessionNotFoundError:
            return None

    world = ArchiveWorld(
        data_dir=data_dir,
        sessions=sessions,
        agents=agents,
        projects=projects,
        runs=ChatRunManager(persistence=sessions),
        team=_Team(),
        scratch_areas=ScratchAreas(
            data_dir,
            identity=scratch_identity,
            ancestors=lambda address: ancestors(sessions, address),
            busy_sessions=lambda: (),
        ),
        secrets=secrets,
    )
    nothing = SimpleNamespace(list_jobs=lambda: [])

    async def no_references(_agent_id: str) -> tuple[str, ...]:
        return ()

    async def forget_agent(agent_id: str) -> None:
        world.recall_removals.append((None, agent_id, None))

    async def forget_session(agent_id: str, session_id: str, project_id: str | None) -> None:
        world.recall_removals.append((project_id, agent_id, session_id))

    async def close_session_transports(addresses: Sequence[SessionAddress]) -> None:
        world.closed_transports.extend(addresses)

    world.services = ArchiveServices(
        data_dir=data_dir,
        sessions=sessions,
        agents=agents,
        projects=projects,
        agent_resolver=cast(Any, world.team),
        runs=world.runs,
        automation=AutomationReferences(bootstrap=cast(Any, nothing), cron=cast(Any, nothing)),
        terminals=cast(Any, _Terminals()),
        commands=cast(Any, world.commands),
        scratch_areas=world.scratch_areas,
        snapshot_barrier=barrier,
        agent_references=no_references,
        import_usage=lambda: world.usage_imports.append(None),
        remove_agent_from_recall=forget_agent,
        remove_session_from_recall=forget_session,
        invalidate_agent_skills=world.skill_invalidations.append,
        invalidate_project=lambda _project_id: None,
        close_session_transports=close_session_transports,
        remove_session_secrets=secrets.remove_archived_sessions,
        move_agent_secrets=lambda agent_id, new_id: secrets.retarget_agent(agent_id, new_id),
        release_agent_secrets=secrets.remove_identity_agent,
    )
    world.service = ArchiveService(world.services)
    world.service.add_changed_callback(lambda: world.changes.append(None))
    yield world
    agents.close()
    projects.close()
    sessions.close()
