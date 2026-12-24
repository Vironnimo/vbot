"""The working Project of Sessions an earlier vBot created without one.

An earlier vBot stored no working Project: a Session of an Identity Agent
worked in whatever Project the Agent was rooted in (``root_project_id`` in its
``agent.json``) at each Run. The Session database migration
``sessions.0002_session_working_projects`` keeps that once: each Session of a
rooted Agent, live or archived, gets the Agent's current root Project as its
working Project. An Agent in the archive counts with the root Project its
archive entry records, so its Sessions work there again after a restore.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from core.config_validation import JsonDiagnostic, load_validated_json_file
from core.sessions._archive_types import ARCHIVE_KIND_AGENT, ARCHIVE_STATE_ARCHIVED
from core.utils.file_status import is_dir_strict, is_file_strict
from core.utils.ids import has_id_entry
from core.utils.logging import get_logger

_LOGGER = get_logger("sessions")
_UNBOUND = "project_id = '' AND working_project_id IS NULL AND ssh_directory_json IS NULL"

# A reused id belongs to a different live Agent. Its default must not claim
# the Sessions an archived Agent still owns, including its Private Agents.
_LIVE_OWNER = (
    "agent_id = ? AND NOT EXISTS ("
    "SELECT 1 FROM archive_entry_sessions AS member "
    "JOIN archive_entries AS owner ON owner.entry_key = member.entry_key "
    "WHERE member.session_key = sessions.session_key AND owner.kind = ? "
    "AND (owner.subject_id = sessions.agent_id OR EXISTS ("
    "SELECT 1 FROM archive_entry_trees AS tree "
    "WHERE tree.entry_key = owner.entry_key AND tree.role = 'private_agent' "
    "AND tree.source_path = 'agents/' || sessions.agent_id)))"
)


def adopt_agent_root_projects(connection: sqlite3.Connection, data_dir: Path) -> None:
    """Give the Sessions of rooted Identity Agents their Agent's root Project.

    Only Sessions without a working Project change, so a repeated run changes
    nothing more. A root Project that no longer exists is skipped with one
    warning: those Sessions keep working in their Agent's Workspace, as they did.
    """
    sessions = 0
    agents: list[str] = []
    missing: list[str] = []
    for agent_id, project_id, where, parameters in _rooted_agents(connection, data_dir):
        if not _project_exists(data_dir, project_id):
            missing.append(f"{agent_id}:{project_id}")
            continue
        cursor = connection.execute(
            f"UPDATE sessions SET working_project_id = ? WHERE {_UNBOUND} AND {where}",
            (project_id, *parameters),
        )
        if cursor.rowcount:
            sessions += int(cursor.rowcount)
            agents.append(agent_id)
    if missing:
        _LOGGER.warning(
            "Sessions of Agents whose root Project no longer exists keep working in the "
            "Agent's Workspace (agents=%s)",
            ",".join(missing),
        )
    if sessions:
        _LOGGER.info(
            "Set the working Project of Sessions to their Agent's root Project "
            "(agents=%s sessions=%d)",
            ",".join(agents),
            sessions,
        )


def _rooted_agents(
    connection: sqlite3.Connection, data_dir: Path
) -> list[tuple[str, str, str, tuple[Any, ...]]]:
    """Each rooted Agent with its root Project and the predicate of its Sessions.

    Live Agents own their Identity Sessions by Agent id; an archived Agent owns
    the members of its archive entry.
    """
    rooted: list[tuple[str, str, str, tuple[Any, ...]]] = []
    agents_dir = data_dir / "agents"
    if is_dir_strict(agents_dir):
        for agent_dir in sorted(agents_dir.iterdir(), key=lambda entry: entry.name):
            if not is_dir_strict(agent_dir):
                continue
            # An unrelated broken config must not block opening the entire store.
            parameters = (agent_dir.name, ARCHIVE_KIND_AGENT)
            if (
                connection.execute(
                    f"SELECT 1 FROM sessions WHERE {_UNBOUND} AND {_LIVE_OWNER} LIMIT 1", parameters
                ).fetchone()
                is None
            ):
                continue
            project_id = _agent_root_project(agent_dir / "agent.json")
            if project_id is not None:
                rooted.append((agent_dir.name, project_id, _LIVE_OWNER, parameters))
    for row in connection.execute(
        "SELECT entry_key, subject_id, facts_json FROM archive_entries "
        "WHERE kind = ? AND state = ? ORDER BY entry_key",
        (ARCHIVE_KIND_AGENT, ARCHIVE_STATE_ARCHIVED),
    ):
        facts = _facts(str(row["facts_json"])) or {}
        owners = [(str(row["subject_id"]), facts)]
        private = facts.get("private_agents")
        if isinstance(private, list):
            owners.extend(
                (member["agent_id"], member)
                for member in private
                if isinstance(member, dict) and isinstance(member.get("agent_id"), str)
            )
        for agent_id, owner_facts in owners:
            project_id = _root_project(owner_facts)
            if project_id is not None:
                rooted.append(
                    (
                        agent_id,
                        project_id,
                        "agent_id = ? AND session_key IN ("
                        "SELECT session_key FROM archive_entry_sessions WHERE entry_key = ?)",
                        (agent_id, int(row["entry_key"])),
                    )
                )
    return rooted


def _root_project(document: dict[str, Any]) -> str | None:
    value = document.get("root_project_id")
    return value if isinstance(value, str) and value else None


def _project_exists(data_dir: Path, project_id: str) -> bool:
    """Whether a Project is stored under exactly ``project_id``, as the Project store reads it."""
    projects_dir = data_dir / "projects"
    return has_id_entry(projects_dir, project_id) and is_file_strict(
        projects_dir / project_id / "project.json"
    )


def _agent_root_project(path: Path) -> str | None:
    """Validate the live owner's default without loading a roster or repairing Agent files."""
    from core.agents import AGENT_FORMAT_VERSION, validate_agent_data

    agent_id = path.parent.name

    def validate(data: Any) -> list[JsonDiagnostic]:
        # Only the minimal unversioned migration input may omit the directory id.
        # Never supply a missing id for a versioned Agent document.
        if isinstance(data, dict) and data.keys() <= {"id", "root_project_id"}:
            data = {"format_version": AGENT_FORMAT_VERSION, "id": agent_id, **data}
        return validate_agent_data(data)

    value = load_validated_json_file(path, validate, missing_ok=True)
    if value is None:
        return None
    if value.get("id", agent_id) != agent_id:
        raise ValueError(
            f"Agent id in {path} does not match its directory. "
            "Repair the Agent configuration and retry"
        )
    # Built-in Agents have no Default Project, regardless of the stored field.
    return None if value.get("builtin") is not None else _root_project(value)


def _facts(payload: str) -> dict[str, Any] | None:
    try:
        value = json.loads(payload)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None
