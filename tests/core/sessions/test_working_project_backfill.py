"""Working Projects for Sessions an earlier vBot created without one."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from core.database import DatabaseFormatError
from core.runs import RunKind
from core.sessions import (
    ARCHIVE_KIND_AGENT,
    ArchiveScope,
    ArchiveTree,
    ChatSessionManager,
    SessionAddress,
)

_MIGRATION = "sessions.0002_session_working_projects"


def _write(path: Path, content: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(content), encoding="utf-8")


def _rerun_migration(data_dir: Path) -> dict[str, str | None]:
    """Run the migration again on the next open; return each Session's stored Project."""
    with sqlite3.connect(data_dir / "sessions.db") as connection:
        connection.execute("DELETE FROM kernel_migrations WHERE name = ?", (_MIGRATION,))
    ChatSessionManager(data_dir).close()
    with sqlite3.connect(data_dir / "sessions.db") as connection:
        rows = connection.execute("SELECT session_id, working_project_id FROM sessions")
        return dict(rows.fetchall())


def test_sessions_of_rooted_agents_keep_working_in_their_root_project(
    tmp_path: Path, current_session_store_template: Path, caplog: pytest.LogCaptureFixture
) -> None:
    for name in ("data-store.json", "sessions.db"):
        shutil.copy2(current_session_store_template / name, tmp_path)
    manager = ChatSessionManager(tmp_path)
    for agent_id, session_id in (
        ("coder", "coder-live"),
        ("coder", "coder-archived"),
        ("gone", "gone-1"),
        ("plain", "plain-1"),
        ("absent", "absent-1"),
        ("librarian", "builtin-1"),
        ("retired", "retired-1"),
        ("unrooted", "unrooted-1"),
        ("member", "member-1"),
    ):
        manager.create(agent_id, session_id=session_id, working_project_id=None)
    manager.create("coder", session_id="coder-own", working_project_id="beta")
    manager.create("fixed", session_id="fixed-own", working_project_id="beta")
    manager.create("builder", session_id="team-1", project_id="alpha")
    asyncio.run(manager.archive(SessionAddress(None, "coder", "coder-archived")))
    # A moved source's review remains owned by the reviewing Agent.
    source = manager.create("reviewer", session_id="review-source", working_project_id=None)
    review = asyncio.run(manager.fork(source.address, run_kind=RunKind.MEMORY_REFLECTION))
    asyncio.run(manager.move(source.address, SessionAddress(None, "retired", "review-source")))
    # An archived Agent's Sessions count with the root Project its entry records.
    ledger = manager.archive_ledger
    entry = ledger.begin(
        ARCHIVE_KIND_AGENT,
        subject_id="retired",
        agent_id="retired",
        facts={
            "root_project_id": "alpha",
            "private_agents": [{"agent_id": "member", "root_project_id": "gamma"}],
        },
        trees=lambda entry_id: (
            ArchiveTree(
                f"archive/entries/{entry_id}/private/member", "private_agent", "agents/member"
            ),
        ),
    )
    ledger.commit_scope(
        entry.entry_key, ArchiveScope(agent_id="retired", private_agent_ids=("member",))
    )
    unrooted_entry = ledger.begin(
        ARCHIVE_KIND_AGENT,
        subject_id="unrooted",
        agent_id="unrooted",
        facts={"root_project_id": None},
    )
    ledger.commit_scope(unrooted_entry.entry_key, ArchiveScope(agent_id="unrooted"))
    # Replacement Agents can reuse archived ids but own neither archived conversation.
    manager.create("retired", session_id="replacement-1", working_project_id=None)
    manager.create("unrooted", session_id="replacement-2", working_project_id=None)
    manager.create("member", session_id="replacement-3", working_project_id=None)
    manager.close()
    _write(tmp_path / "agents/coder/agent.json", {"root_project_id": "alpha"})
    _write(tmp_path / "agents/fixed/agent.json", [])  # No default needed for this Agent.
    _write(tmp_path / "agents/gone/agent.json", {"root_project_id": "missing"})
    _write(tmp_path / "agents/plain/agent.json", {"root_project_id": None})
    (tmp_path / "agents/absent").mkdir()
    _write(
        tmp_path / "agents/librarian/agent.json",
        {"format_version": 1, "id": "librarian", "builtin": "librarian", "root_project_id": "beta"},
    )
    _write(tmp_path / "agents/retired/agent.json", {"root_project_id": "beta"})
    _write(tmp_path / "agents/unrooted/agent.json", {"root_project_id": "beta"})
    _write(tmp_path / "agents/member/agent.json", {"root_project_id": "beta"})
    _write(tmp_path / "agents/reviewer/agent.json", {"id": "reviewer", "root_project_id": "gamma"})
    _write(tmp_path / "projects/alpha/project.json", {"cwd": str(tmp_path)})
    _write(tmp_path / "projects/beta/project.json", {"cwd": str(tmp_path)})
    _write(tmp_path / "projects/gamma/project.json", {"cwd": str(tmp_path)})

    with caplog.at_level(logging.INFO, logger="vbot.sessions"):
        stored = _rerun_migration(tmp_path)

    assert stored == {
        "coder-live": "alpha",
        "coder-archived": "alpha",
        # A Session that already works somewhere keeps it.
        "coder-own": "beta",
        "fixed-own": "beta",
        # A Project Session works in its address Project and stores none.
        "team-1": None,
        # Without its root Project, a Session keeps working in the Workspace.
        "gone-1": None,
        "plain-1": None,
        "absent-1": None,
        "builtin-1": None,
        "retired-1": "alpha",
        "unrooted-1": None,
        "replacement-1": "beta",
        "replacement-2": "beta",
        "replacement-3": "beta",
        "member-1": "gamma",
        "review-source": "alpha",
        review.address.session_id: "gamma",
    }
    warnings = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    assert warnings == [
        "Sessions of Agents whose root Project no longer exists keep working in the "
        "Agent's Workspace (agents=gone:missing)"
    ]

    # A repeated run changes nothing, even after the Agent's root Project changed.
    _write(tmp_path / "agents/coder/agent.json", {"root_project_id": "beta"})
    _write(tmp_path / "projects/beta/project.json", {"cwd": str(tmp_path)})
    assert _rerun_migration(tmp_path) == stored

    # Once the migration is recorded, new defaults cannot claim Workspace Sessions.
    _write(
        tmp_path / "agents/absent/agent.json",
        {"format_version": 1, "id": "absent", "root_project_id": "alpha"},
    )
    manager = ChatSessionManager(tmp_path, maintain_search=False)
    try:
        assert (
            manager.working_project(SessionAddress(None, "absent", "absent-1")).project_id is None
        )
    finally:
        manager.close()


@pytest.mark.parametrize(
    "unavailable",
    [
        "agents/coder/agent.json",
        "projects/alpha/project.json",
        b"{",
        b"[]",
        b"\xff",
        b'{"root_project_id": 5}',
        b'{"format_version": 1, "id": "someone-else", "root_project_id": "beta"}',
        b'{"id": "Coder", "root_project_id": "beta"}',
        b'{"format_version": 1, "root_project_id": "beta"}',
        b'{"format_version": 2, "id": "coder", "root_project_id": "beta"}',
        b'{"format_version": 1, "id": "coder", "temperature": "bad", "root_project_id": "beta"}',
    ],
)
def test_working_project_migration_retries_after_a_configuration_read_failure(
    tmp_path: Path,
    current_session_store_template: Path,
    deny_access: Callable[[Path], None],
    monkeypatch: pytest.MonkeyPatch,
    unavailable: str | bytes,
) -> None:
    for name in ("data-store.json", "sessions.db"):
        shutil.copy2(current_session_store_template / name, tmp_path)
    manager = ChatSessionManager(tmp_path, maintain_search=False)
    address = manager.create("coder", session_id="existing", working_project_id=None).address
    # The control sorts first so a later Project read failure must roll its update back.
    control = manager.create("alice", session_id="other", working_project_id=None).address
    manager.close()
    _write(tmp_path / "agents/alice/agent.json", {"root_project_id": "beta"})
    _write(tmp_path / "projects/beta/project.json", {"cwd": str(tmp_path)})
    valid = {"format_version": 1, "id": "coder", "root_project_id": "alpha", "future_field": True}
    _write(tmp_path / "agents/coder/agent.json", valid)
    _write(tmp_path / "projects/alpha/project.json", {"cwd": str(tmp_path)})
    with sqlite3.connect(tmp_path / "sessions.db") as connection:
        connection.execute("DELETE FROM kernel_migrations WHERE name = ?", (_MIGRATION,))

    config = tmp_path / "agents/coder/agent.json"
    if isinstance(unavailable, bytes):
        config.write_bytes(unavailable)
    else:
        deny_access(tmp_path / unavailable)
    with pytest.raises(DatabaseFormatError) as exc:
        ChatSessionManager(tmp_path, maintain_search=False).close()
    with sqlite3.connect(tmp_path / "sessions.db") as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM kernel_migrations WHERE name = ?", (_MIGRATION,)
            ).fetchone()
            is None
        )
        assert not connection.execute(
            "SELECT 1 FROM sessions WHERE working_project_id IS NOT NULL"
        ).fetchall()

    monkeypatch.undo()
    if isinstance(unavailable, bytes):
        assert "coder" in str(exc.value)
        _write(config, valid)
    manager = ChatSessionManager(tmp_path, maintain_search=False)
    try:
        assert manager.working_project(address).project_id == "alpha"
        assert manager.working_project(control).project_id == "beta"
    finally:
        manager.close()
