"""How archive entries read: labels, restorability, pages and details."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from core.agents import AGENT_FORMAT_VERSION
from core.archive import _purge, _retention
from core.archive._operations import private_agent_facts, stored_path
from core.archive._types import ArchiveEntryDetail, ArchiveListing, ArchivePage
from core.archive.errors import ArchiveRetentionUnknownError
from core.projects import PROJECT_FORMAT_VERSION, AgentOverrides
from core.projects.conversion import is_convertible_project_version
from core.sessions import (
    ARCHIVE_KIND_AGENT,
    ARCHIVE_KIND_PROJECT,
    ARCHIVE_KIND_SESSION,
    ARCHIVE_STATE_ARCHIVED,
    ARCHIVE_TREE_AGENT,
    ARCHIVE_TREE_PRIVATE_AGENT,
    ARCHIVE_TREE_PROJECT,
    ARCHIVE_TREE_WORKSPACE,
    ArchiveEntry,
    ArchiveEntryCursor,
    ArchiveEntryFilter,
    ArchiveEntryNotFoundError,
)
from core.utils.file_status import exists_strict, is_dir_strict

from . import _restore_plan

if TYPE_CHECKING:
    from core.archive.archive import ArchiveServices

_FORMAT_VERSIONS = {
    ARCHIVE_KIND_AGENT: AGENT_FORMAT_VERSION,
    ARCHIVE_KIND_PROJECT: PROJECT_FORMAT_VERSION,
}
_PAYLOAD_ROLES = {
    ARCHIVE_KIND_AGENT: ARCHIVE_TREE_AGENT,
    ARCHIVE_KIND_PROJECT: ARCHIVE_TREE_PROJECT,
}


def page(
    services: ArchiveServices,
    filters: ArchiveEntryFilter,
    cursor: ArchiveEntryCursor | None,
    limit: int,
) -> ArchivePage:
    entries = services.sessions.archive_ledger.page(filters, cursor=cursor, limit=limit)
    retention_days, unknown = _retention_days(services)
    return ArchivePage(
        tuple(listing(services, entry, retention_days) for entry in entries.entries),
        entries.next_cursor,
        retention_days,
        unknown,
    )


def _retention_days(services: ArchiveServices) -> tuple[int | None, bool]:
    """The retention period, and whether it is unknown (then no entry is due)."""
    try:
        return services.retention_days(), False
    except ArchiveRetentionUnknownError:
        return None, True


def show(
    services: ArchiveServices, entry_id: str, session_limit: int, session_offset: int = 0
) -> ArchiveEntryDetail:
    ledger = services.sessions.archive_ledger
    entry = ledger.entry(entry_id)
    if entry is None:
        raise ArchiveEntryNotFoundError(entry_id)
    if not entry.trees:
        files = "none"
    else:
        try:
            files = (
                "present"
                if all(exists_strict(stored_path(services, tree.path)) for tree in entry.trees)
                else "missing"
            )
        except OSError:
            files = "unavailable"
    workspace = entry.facts.get("workspace")
    external_workspace = (
        str(stored_path(services, workspace["path"]))
        if isinstance(workspace, dict)
        and workspace.get("external") is True
        and isinstance(workspace.get("path"), str)
        else None
    )
    retention_days, unknown = _retention_days(services)
    return ArchiveEntryDetail(
        listing=listing(services, entry, retention_days),
        retention_days=retention_days,
        retention_unknown=unknown,
        sessions=ledger.members(entry.entry_key, limit=session_limit, offset=session_offset),
        files=files,
        restore=_restore_plan.check(services, entry_id, None),
        user_folders=_purge.user_folder_trees(entry),
        external_workspace=external_workspace,
        restores_access=_restores_session_access(services, entry),
    )


def _restores_session_access(services: ArchiveServices, entry: ArchiveEntry) -> bool | None:
    if entry.kind != ARCHIVE_KIND_SESSION or entry.state != ARCHIVE_STATE_ARCHIVED:
        return None
    for stored in services.sessions.archive_ledger.member_agent_overrides(entry.entry_key):
        try:
            overrides = AgentOverrides.from_stored(stored)
        except ValueError, TypeError:
            # An older or invalid record cannot establish a restore without access changes.
            return None
        if (
            overrides.permission_rules
            or overrides.permission_profile is not None
            or overrides.permission_grants
            or overrides.permission_ceiling is not None
            or any(overrides.read_folders.values())
        ):
            return True
    return False


def listing(
    services: ArchiveServices, entry: ArchiveEntry, retention_days: int | None
) -> ArchiveListing:
    members = private_agent_facts(entry)
    reason = _not_restorable_reason(services, entry, members)
    return ArchiveListing(
        entry,
        _label(entry),
        reason is None,
        reason,
        _retention.purge_at(entry, retention_days),
        _purge.may_hold_user_folders(entry),
        _restore_plan.accepts_target_id(entry),
        tuple(members or ()),
    )


def _label(entry: ArchiveEntry) -> str:
    name = entry.facts.get("name")
    if entry.kind in (ARCHIVE_KIND_AGENT, ARCHIVE_KIND_PROJECT) and isinstance(name, str) and name:
        return name
    return entry.subject_title or entry.subject_id


def _not_restorable_reason(
    services: ArchiveServices, entry: ArchiveEntry, members: list[dict[str, Any]] | None
) -> str | None:
    """Why a list already knows an entry cannot be restored, from cheap facts only."""
    if entry.kind not in _restore_plan.RESTORABLE_KINDS:
        return "kind_not_restorable"
    if entry.state != ARCHIVE_STATE_ARCHIVED:
        return "entry_busy"
    if entry.kind not in _FORMAT_VERSIONS:
        return None
    version = _FORMAT_VERSIONS[entry.kind]
    if members is None:
        return "payload_invalid"
    for record in (entry.facts, *members):
        recorded = record.get("payload_format")
        if entry.kind == ARCHIVE_KIND_PROJECT and is_convertible_project_version(recorded):
            continue
        if recorded == "older" or (
            isinstance(recorded, int) and not isinstance(recorded, bool) and recorded < version
        ):
            return "older_format"
        if recorded == "newer" or (isinstance(recorded, int) and recorded > version):
            return "newer_format"
        if recorded != version:
            return "payload_invalid"
    role = _PAYLOAD_ROLES[entry.kind]
    trees = [
        tree
        for tree in entry.trees
        if tree.role in (role, ARCHIVE_TREE_PRIVATE_AGENT, ARCHIVE_TREE_WORKSPACE)
    ]
    try:
        if not any(tree.role == role for tree in trees) or not all(
            is_dir_strict(stored_path(services, tree.path)) for tree in trees
        ):
            return "payload_missing"
    except OSError:
        return "payload_unavailable"
    return None
