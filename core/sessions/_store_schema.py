"""The Session database declaration handed to the shared database kernel."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

from core.database import (
    ANCHOR_CAPTURE,
    CANONICAL,
    DatabaseHealth,
    DatabaseSpec,
    Migration,
    SnapshotFacts,
)
from core.sessions import (
    _store_archive_backfill,
    _store_attachments,
    _store_command_status,
    _store_fts,
    _store_notifications,
    _store_tool_invocations,
    _store_usage_totals,
    _store_visibility,
    _store_working_projects,
)
from core.sessions._search_events import reconcile_pending
from core.sessions._store_compression import (
    CompressionCursor,
    compress_legacy_batch,
    register_session_text,
)
from core.sessions._store_health import SessionHealth
from core.sessions.schema import APPLICATION_ID, DATABASE_NAME, FORMAT_GENERATION, SCHEMA_SQL

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from core.database.space import DatabaseCompaction

# Owner facts every data snapshot records for the Session member and
# re-verifies on its copy: row counts and revision watermarks.
_SNAPSHOT_FACTS = SnapshotFacts(
    {
        "session_count": "SELECT COUNT(*) FROM sessions",
        "entry_count": "SELECT COUNT(*) FROM entries",
        "latest_history_revision": "SELECT COALESCE(MAX(history_revision), 0) FROM sessions",
        "latest_state_revision": "SELECT COALESCE(MAX(state_revision), 0) FROM sessions",
    }
)


def session_database_spec(
    path: Path, *, health: SessionHealth | None = None, verify_search: bool = False
) -> DatabaseSpec:
    """Declare the canonical Session database at ``path`` (``<data-dir>/sessions.db``)."""
    data_dir = Path(path).parent
    index_health = health if health is not None else SessionHealth(Path(path))

    def report_health(connection: sqlite3.Connection) -> DatabaseHealth:
        return index_health.status(connection, verify_search=verify_search)

    def adopt_archives(connection: sqlite3.Connection) -> None:
        _store_archive_backfill.adopt_legacy_archives(connection, data_dir)

    def adopt_root_projects(connection: sqlite3.Connection) -> None:
        _store_working_projects.adopt_agent_root_projects(connection, data_dir)

    return DatabaseSpec(
        name=DATABASE_NAME,
        path=Path(path),
        profile=CANONICAL,
        application_id=APPLICATION_ID,
        format_generation=FORMAT_GENERATION,
        schema_sql=SCHEMA_SQL,
        migrations=(
            # Archives written before archive entries existed become entries: the
            # legacy trees under archive/ and the archived Sessions.
            Migration("sessions.0001_archive_entries", apply=adopt_archives),
            # Sessions created before Sessions stored a working Project keep
            # working in their Agent's root Project. An older vBot ignores the
            # column and keeps using the Agent's root Project.
            Migration("sessions.0002_session_working_projects", apply=adopt_root_projects),
            Migration("sessions.0003_subagent_reply_targets", apply=_adopt_subagent_reply_targets),
            # Older Session writes do not maintain ownership provenance. Refuse
            # their opens rather than letting a downgrade leave trusted stale links.
            Migration(
                "sessions.0004_restore_provenance",
                breaks_older=True,
                apply=_adopt_parent_generations,
            ),
            # Blob collection relies on every writer keeping canonical references.
            Migration(
                "sessions.0005_attachment_references",
                breaks_older=True,
                apply=_store_attachments.backfill,
            ),
            Migration(
                "sessions.0006_review_lineage",
                breaks_older=True,
                apply=_adopt_review_forks,
            ),
            # Older runtimes cannot recover accepted ordinary Accessor inputs.
            Migration("sessions.0007_accessor_inputs", breaks_older=True),
            Migration(
                "sessions.0008_run_notifications",
                breaks_older=True,
                apply=_store_notifications.backfill,
            ),
            # Older writers cannot maintain canonical dispatch admissions.
            Migration(
                "sessions.0009_tool_invocations",
                breaks_older=True,
                apply=_store_tool_invocations.backfill,
            ),
            # Older readers would send internal script activity to the Model.
            Migration("sessions.0010_programmatic_tool_activity", breaks_older=True),
            # Older request builders would attribute a peer's input to the user.
            Migration("sessions.0011_session_messages", breaks_older=True),
            # Older readers cannot open protected opaque Tool payloads/checkpoints.
            Migration("sessions.0012_protected_tool_data", breaks_older=True),
            Migration("sessions.0013_protected_tool_outcomes", breaks_older=True),
            # Older readers reject the Extension input origin on User entries.
            Migration(
                "sessions.0014_extension_input_origin",
                breaks_older=True,
                apply=_adopt_extension_input_origins,
            ),
            # Older runtimes would skip Takeover recovery and its lifecycle guards.
            Migration("sessions.0015_agent_takeovers", breaks_older=True),
            # Older writers could reuse an address or restore an entry while its
            # generation-specific Secret cleanup is still pending.
            Migration("sessions.0016_archive_secret_cleanup", breaks_older=True),
            # Older Bootstrap workers can replay work already admitted under this claim.
            Migration("sessions.0017_bootstrap_run_receipts", breaks_older=True),
            # The live Session generation decides whether a Secret path can be used.
            Migration("sessions.0018_session_secret_generations", breaks_older=True),
            # An older Run would execute an SSH Session in the local Workspace.
            Migration("sessions.0019_ssh_working_directory", breaks_older=True),
            # Older takeover workers retry every optional task with unrestricted SSH.
            Migration("sessions.0020_takeover_ssh_authority", breaks_older=True),
            Migration("sessions.0021_attachment_delivery_scopes", apply=_adopt_attachment_scopes),
            Migration("sessions.0029_zstd_payloads", breaks_older=True),
            Migration("sessions.0030_external_search_index", breaks_older=True),
            Migration("sessions.0031_search_pending_keys", apply=reconcile_pending),
            # Older readers expose self-delegated Sessions once the group is purged.
            Migration(
                "sessions.0032_temporary_session_origins",
                breaks_older=True,
                apply=_store_visibility.capture_temporary_origins,
            ),
            Migration("sessions.0033_usage_totals", apply=_store_usage_totals.backfill),
            Migration("sessions.0034_command_statuses", apply=_store_command_status.backfill),
        ),
        connection_setup=register_session_text,
        after_open=_store_command_status.reconcile_pending,
        snapshot_facts=_SNAPSHOT_FACTS,
        health=report_health,
        # Session writes, and so Runs, go on while a data snapshot is taken; the
        # snapshot stands for the instant this database is copied.
        snapshot_capture=ANCHOR_CAPTURE,
        incremental_vacuum=True,
    )


def compact_session_database(
    data_dir: Path,
    *,
    admit: Callable[[str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> DatabaseCompaction:
    """Prune derived search rows and compact the Session database while stopped."""
    from core.database.space import compact_database

    return compact_database(
        session_database_spec(data_dir / "sessions.db"),
        prepare=_prepare_compaction,
        admit=admit,
        cancelled=cancelled,
    )


def _prepare_compaction(connection: sqlite3.Connection) -> Iterator[int]:
    yield _store_fts.drop_legacy_search(connection)
    cursor: CompressionCursor | None = None
    while True:
        cursor, changed = compress_legacy_batch(connection, cursor)
        yield changed
        if cursor is None:
            return


def _adopt_attachment_scopes(connection: sqlite3.Connection) -> None:
    """Carry the root generation through intact, same-scope legacy fork chains."""
    connection.execute(
        "WITH RECURSIVE roots (session_key, project_id, agent_id, scope) AS ("
        " SELECT c.session_key, c.project_id, c.agent_id, c.generation_id FROM sessions AS c"
        " LEFT JOIN sessions AS p ON p.session_key = c.fork_parent_key"
        " WHERE p.session_key IS NULL OR p.project_id != c.project_id OR p.agent_id != c.agent_id"
        " UNION ALL"
        " SELECT c.session_key, c.project_id, c.agent_id, r.scope FROM roots AS r"
        " JOIN sessions AS c ON c.fork_parent_key = r.session_key"
        " AND c.project_id = r.project_id AND c.agent_id = r.agent_id"
        ") UPDATE sessions AS s SET full_access_attachment_scope = roots.scope FROM roots"
        " WHERE s.session_key = roots.session_key AND s.generation_id != roots.scope"
    )


def _adopt_extension_input_origins(connection: sqlite3.Connection) -> None:
    """Identify generated initial inputs from their exact owner delivery receipt."""
    connection.execute(
        "INSERT OR IGNORE INTO user_entry_origins (entry_key, input_origin) "
        "SELECT e.entry_key, 'extension' FROM session_delivery_receipts AS r "
        "JOIN sessions AS s ON s.session_key = r.session_key "
        "JOIN entries AS e ON e.session_key = r.session_key AND e.seq = r.carrier_sequence "
        "WHERE r.effect_kind = 'initial' AND r.carrier_kind = 'user' AND e.role = 'user' "
        "AND r.receipt_id = 'initial:' || s.generation_id"
    )


def _adopt_subagent_reply_targets(connection: sqlite3.Connection) -> None:
    """Preserve the answer destination of Sessions the user previously took over."""
    connection.execute(
        "UPDATE sessions SET metadata_json = json_set(metadata_json, "
        "'$.subagent_reply_target', 'user'), state_revision = state_revision + 1 "
        "WHERE subagent_parent_id IS NOT NULL "
        "AND json_type(metadata_json, '$.subagent_taken_over_at') = 'text' "
        "AND json_type(metadata_json, '$.subagent_reply_target') IS NULL"
    )


def _adopt_parent_generations(connection: sqlite3.Connection) -> None:
    """Identify legacy Parents only when their address has exactly one generation.

    Ambiguous addresses stay unproven: history creation times do not prove when
    a link or Working Project association was made. In particular, no migration
    guesses Working Project users for Projects that were already archived.
    """
    connection.execute(
        "WITH parents AS MATERIALIZED ("
        "SELECT project_id, agent_id, session_id, MIN(generation_id) AS generation_id "
        "FROM sessions GROUP BY project_id, agent_id, session_id HAVING COUNT(*) = 1) "
        "UPDATE sessions AS child SET subagent_parent_generation_id = parent.generation_id "
        "FROM parents AS parent "
        "WHERE child.subagent_parent_generation_id IS NULL "
        "AND child.subagent_parent_session_id IS NOT NULL "
        "AND parent.project_id = COALESCE(child.subagent_parent_project_id, '') "
        "AND parent.agent_id = child.subagent_parent_agent_id "
        "AND parent.session_id = child.subagent_parent_session_id"
    )


def _adopt_review_forks(connection: sqlite3.Connection) -> None:
    """Capture established same-scope reviews without guessing moved legacy owners."""
    connection.execute(
        "INSERT OR IGNORE INTO session_review_forks (session_key, source_key) "
        "SELECT s.session_key, p.session_key FROM sessions s "
        "JOIN sessions p ON p.session_key = s.fork_parent_key "
        "AND p.project_id = s.project_id AND p.agent_id = s.agent_id "
        "WHERE EXISTS (SELECT 1 FROM session_run_kinds k WHERE k.session_key = s.session_key "
        f"AND k.run_kind IN {_store_visibility._REFLECTION_RUN_KINDS_SQL})"
    )
