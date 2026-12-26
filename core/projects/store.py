"""Project anchor lifecycle: data-dir layout, CRUD, and archive-on-remove.

The anchor is the runtime home of a project in the **data-dir** — never in the
repo (see add-projects.md → Speicherort & Datenmodell). Layout::

    <data_dir>/projects/<project-id>/
        project.json                 ← cwd, default agent/model, instruction settings
    <data_dir>/projects/order.json   ← the user's Project order (``_order.py``)

The anchor holds **no run config** — only Project configuration; config comes live
from the scan/repo. This module owns creation, read, list, cwd-mutation, and
moving the Anchor into an archive payload and back (``archive_files`` and
``restore_files``); the archive domain (``core.archive``) decides where payloads
live and records them. The repo is never touched.

The duplicate-cwd guard lives here: two projects may not point at the same repo
(compared via :func:`core.projects.paths.cwd_identity_key`).
"""

from __future__ import annotations

import asyncio
import builtins
import os
import shutil
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    contextmanager,
    nullcontext,
)
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock, RLock
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

from core.computers.ssh import SshDirectory
from core.config_validation import (
    JsonConfigValidationError,
    JsonObject,
    JsonValidationReport,
    ValidatedConfigFiles,
    decode_json_document_for_update,
    format_report_diagnostics,
)
from core.database import SnapshotBarrier
from core.json_documents import (
    JsonDocumentWriteError,
    document_change,
    document_version_state,
    preserve_unknown_fields,
    write_json_document,
)
from core.projects._memory_access import ProjectMemoryAccess
from core.projects._order import (
    PROJECT_ORDER_FILENAME,
    InvalidProjectOrderError,
    ProjectListResult,
    ProjectOrder,
    ProjectOrderConflictError,
    load_project_order,
    write_project_order,
)
from core.projects._ssh_repository import SshProjectSources, require_source_access
from core.projects.conversion import converted_project_document, is_convertible_project_version
from core.projects.paths import cwd_identity_key
from core.projects.projects import (
    PROJECT_FORMAT_VERSION,
    InvalidProjectIdError,
    Project,
    ProjectAlreadyExistsError,
    ProjectError,
    ProjectNotFoundError,
    build_project,
    load_raw_project_json,
    project_config_fields,
    project_format,
    project_from_dict,
    validate_project_data,
)
from core.settings import (
    is_valid_project_id,
)
from core.storage.layout import DataDirectoryLayout
from core.utils.atomic import atomic_write_bytes
from core.utils.file_status import is_dir_strict, is_file_strict
from core.utils.ids import has_id_entry, is_reserved_name, reserved_name_message
from core.utils.logging import get_logger
from core.utils.ssh_authority import matches_working_directory, ssh_work_authority
from core.utils.timestamps import parse_timestamp, utc_now_timestamp
from core.utils.tree_move import move_tree
from core.utils.user_order import apply_order, reorder_state, validated_reorder_request
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools

if TYPE_CHECKING:
    from core.sessions import ChatSessionManager
    from core.skills.skills import SkillScan

_LOGGER = get_logger("projects")

_PROJECT_CONFIG_FILENAME = "project.json"
_PROJECTS_DIRNAME = "projects"


def _validate_project_id(project_id: str) -> str:
    """Reject any project id that is not a bare slug before it becomes a path segment.

    The id is a path segment under ``<data_dir>/projects/`` and
    :meth:`ProjectStore.archive_files` moves that directory with ``move_tree``. A
    separator or ``..`` component (``../agents``, ``/etc``) would let an operation
    escape the projects subtree and move an arbitrary directory.
    Every legitimately created id is a :func:`slugify_project_id` slug, so this only ever
    rejects crafted input — and it does so at the path-building choke point every store
    and session-path call funnels through, not only at config validation.
    """
    if not is_valid_project_id(project_id):
        raise InvalidProjectIdError(f"Invalid project id: {project_id!r}")
    return project_id


def _reject_reserved_project_id(project_id: str) -> None:
    """Refuse a new Anchor directory name that Windows reserves, on every platform.

    Applies where a user picks the id (create, restore under another id); existing
    Anchors keep theirs.
    """
    if is_reserved_name(project_id):
        raise InvalidProjectIdError(reserved_name_message("Project id", project_id))


@dataclass(frozen=True)
class ArchivedProjectPayload:
    """An archived Anchor as read from its payload: the Project, or why it cannot return.

    ``problem`` is ``payload_missing``, ``payload_invalid``, ``older_format`` or
    ``newer_format``.
    """

    project: Project | None
    problem: str | None = None
    format_version: int | None = None


def _read_restore_config(path: Path, raw: Any) -> tuple[Project, JsonObject | None]:
    """Validate a configuration, using the converter for an older archive."""
    converted = converted_project_document(raw)
    data = raw if converted is None else converted
    report = JsonValidationReport(path, True, tuple(validate_project_data(data)))
    if not report.ok:
        details = "; ".join(format_report_diagnostics(report))
        raise ProjectError(f"{path}: {details}")
    return project_from_dict(project_config_fields(data)), converted


def _write_restore_config(path: Path, project: Project, converted: JsonObject | None) -> None:
    fmt = project_format()
    body = project.to_dict()
    if converted is not None:
        # Its source was validated in memory. Preserve converted data from that
        # document, since the normal writer cannot merge from an older format.
        body = preserve_unknown_fields(converted, body, fmt.shape)
    try:
        write_json_document(path, body, fmt, reset=converted is not None)
    except JsonDocumentWriteError as error:
        raise ProjectError(str(error)) from error


@dataclass
class _CatalogSnapshot:
    order: ProjectOrder | None
    documents: list[tuple[Path, JsonObject]]
    unavailable: OSError | ProjectError | None = None
    revision: int = 0


def _read_current[Result](
    revision: Callable[[], int], read: Callable[[], Result]
) -> tuple[Result, int]:
    """Retry a document read, including transient errors, if its owner published meanwhile."""
    while True:
        before = revision()
        try:
            result = read()
        except OSError, ProjectError:
            if revision() == before:
                raise
        else:
            if revision() == before:
                return result, before


type RepositoryBinding = tuple[str, SshDirectory | None]


class ProjectRepositoryChangedError(Exception):
    """The submitted operation needs admission on a different repository."""


_CATALOG_READS = BoundedWorkerPool(name="project-catalog", max_workers=2, daemon=True)
_LEGACY_SOURCES = OwnerWorkerPools[str](name="project-legacy-sources", max_workers=1)


def _repository_binding(document: JsonObject) -> RepositoryBinding:
    remote = document.get("ssh_directory")
    return document["cwd"], SshDirectory.from_dict(remote) if remote is not None else None


class ProjectStore:
    """CRUD store for project anchors rooted at a data directory."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        sessions: ChatSessionManager | None = None,
        snapshot_barrier: SnapshotBarrier | None = None,
    ) -> None:
        self._data_dir = Path(data_dir).expanduser()
        self._sessions = sessions
        self._owns_sessions = sessions is None
        self.ssh_sources = SshProjectSources(DataDirectoryLayout(self._data_dir).temporary)
        # Commands and RPC workers share this store. Serialize complete config
        # transactions, including duplicate-cwd checks and failure compensation.
        # Catalog readers sample the revision under this lock. Mutations enter
        # snapshot admission before taking it (``_change``).
        self._write_lock = RLock()
        self._catalog_revision = 0
        self._documents = ValidatedConfigFiles()
        self._owners: WeakValueDictionary[str, ProjectMemoryAccess] = WeakValueDictionary()
        self._owners_guard = Lock()
        # Deletion archives the anchor and its Sessions together; a data snapshot
        # of the Runtime's barrier never copies between the two.
        self._snapshot_barrier = (
            snapshot_barrier if snapshot_barrier is not None else SnapshotBarrier()
        )
        # The last invalid-order message, so a broken ``order.json`` warns once.
        self._reported_order_error: str | None = None

    def close(self) -> None:
        self.ssh_sources.close()
        with self._write_lock:
            if self._owns_sessions and self._sessions is not None:
                self._sessions.close()
                self._sessions = None
                self._owns_sessions = False

    @property
    def data_dir(self) -> Path:
        """Root directory containing project anchors and archives."""
        return self._data_dir

    def create(
        self,
        project_id: str,
        display_name: str,
        cwd: str | os.PathLike[str],
        *,
        ssh_directory: SshDirectory | None = None,
        default_agent: str = "",
        default_model: str = "",
        default_temperature: float | None = None,
        default_thinking_effort: str | None = None,
        sources: list[dict[str, Any]] | None = None,
        model_mappings: dict[str, str] | None = None,
        auto_load: list[str] | None = None,
        default_top_p: float | None = None,
        auto_instructions: bool = True,
        folder_instructions: bool = True,
        memory_enabled: bool = True,
        context_commands: list[str] | None = None,
        skills_project_disabled: list[str] | None = None,
    ) -> Project:
        """Create and persist a project anchor.

        Rejects a duplicate id and a cwd already claimed by another project
        (same folder twice is not a valid case). The cwd folder itself does not
        have to exist yet — a bare/missing repo is detected at open time, not
        here — but it is normalized (symlinks, ``.``/``..``) before storage.
        """
        if ssh_directory is not None:
            require_source_access(ssh_directory)
        project = build_project(
            project_id,
            display_name,
            cwd,
            ssh_directory=ssh_directory,
            source_cache=self.ssh_sources,
            default_agent=default_agent,
            default_model=default_model,
            default_temperature=default_temperature,
            default_thinking_effort=default_thinking_effort,
            default_top_p=default_top_p,
            sources=sources,
            model_mappings=model_mappings,
            auto_load=auto_load,
            auto_instructions=auto_instructions,
            folder_instructions=folder_instructions,
            memory_enabled=memory_enabled,
            context_commands=context_commands,
            skills_project_disabled=skills_project_disabled,
        )
        _reject_reserved_project_id(project.project_id)
        with (
            self._location_change(project, exclude_project_id=project.project_id),
            self._publication(project.project_id),
        ):
            project_dir = self._project_dir(project.project_id)
            if project_dir.exists():
                raise ProjectAlreadyExistsError(f"Project already exists: {project.project_id}")

            project_dir.mkdir(parents=True)
            try:
                self._write_project(project)
            except Exception:
                with document_change(project_dir):
                    shutil.rmtree(project_dir)
                raise
            return project

    def get(self, project_id: str) -> Project:
        """Load one project anchor by its exact id."""
        project = self._project_from_document(self._get_document(project_id))
        if project.ssh_directory is not None:
            require_source_access(project.ssh_directory)
        return project

    def repository_binding(self, project_id: str) -> RepositoryBinding:
        """Read the exact Anchor's repository selection without consulting that repository."""
        binding = _repository_binding(self._get_document(project_id))
        require_source_access(binding[1])
        return binding

    def creation_timestamp(self, project_id: str) -> str | None:
        """Read the Anchor's persisted identity without synthesizing a timestamp for old files."""
        return self._get_document(project_id).get("created_at")

    def read_projection[Result](
        self,
        project_id: str,
        render: Callable[[Project], Result],
        *,
        binding: RepositoryBinding | None = None,
    ) -> Result:
        """Render outside the Store lock and discard a view whose Anchor changed during I/O."""
        while True:
            before = self._get_document(project_id)
            if binding is not None and _repository_binding(before) != binding:
                raise ProjectRepositoryChangedError
            project = self._project_from_document(before)
            if project.ssh_directory is not None:
                require_source_access(project.ssh_directory)
            result = render(project)
            if self._get_document(project_id) == before:
                return result

    def memory_workspace(self, project_id: str) -> Path:
        """Return the Memory home of an existing Project, independent of its repository."""
        document = self._get_document(project_id)
        self._check_memory_access(document)
        return self._project_dir(project_id)

    @staticmethod
    def _check_memory_access(document: JsonObject) -> None:
        directory = (
            SshDirectory.from_dict(document["ssh_directory"])
            if "ssh_directory" in document
            else None
        )
        require_source_access(directory)

    def _memory_access(self, project_id: str) -> ProjectMemoryAccess:
        _validate_project_id(project_id)
        with self._owners_guard:
            owner = self._owners.get(project_id)
            if owner is None:
                owner = self._owners[project_id] = ProjectMemoryAccess()
            return owner

    def move_guard(self, project_id: str) -> AbstractAsyncContextManager[None]:
        """Drain this owner's Memory before acquiring shared lifecycle guards or workers."""
        return self._memory_access(project_id).change_async()

    @contextmanager
    def memory_guard(self, project_id: str) -> Iterator[tuple[Path, bool]]:
        """Pin this Anchor and its Memory setting through one dependent file operation."""
        with self._memory_access(project_id).memory():
            path = self._stored_config_path(project_id)
            if path is None:
                raise ProjectNotFoundError(f"Project not found: {project_id}")
            document = self._read_document(path)
            self._check_memory_access(document)
            with document_change(path.parent):
                yield path.parent, document.get("memory_enabled", True)

    def refresh_sources(
        self,
        project_id: str,
        *,
        skill_scan: SkillScan | None = None,
        binding: RepositoryBinding | None = None,
    ) -> Project:
        """Scan the repository independently and publish against the Anchor that selected it."""
        from core.projects.sources import detect_sources, refresh_sources

        while True:
            before = self._get_document(project_id)
            if binding is not None and _repository_binding(before) != binding:
                raise ProjectRepositoryChangedError
            project = self._project_from_document(before)
            root = project.repository_root(refresh=True)
            detected = detect_sources(root, skill_scan=skill_scan, selections=project.sources)
            selections = refresh_sources(project.sources, detected, root=root)
            with self._change():
                if self._get_document(project_id) != before:
                    continue
                if selections != project.sources:
                    project = replace(project, sources=selections, updated_at=utc_now_timestamp())
                    self._write_project(project)
                elif "sources" not in before:
                    self._write_project(project)
                if project.ssh_directory is not None:
                    return replace(project, source_snapshot=root)
                return project

    def exists(self, project_id: str) -> bool:
        """Return whether a valid Project with exactly this id can be loaded."""
        try:
            self._project_from_document(self._get_document(project_id))
        except ProjectError, OSError:
            return False
        return True

    def list(self, *, allow_partial: bool = False) -> list[Project]:
        """Return all persisted projects in the user's order (:meth:`list_with_order`)."""
        return builtins.list(self.list_with_order(allow_partial=allow_partial).projects)

    def local_project_cwds(self) -> builtins.list[str]:
        """Local repository roots from the Anchors alone, including legacy Projects."""
        snapshot = self._catalog_snapshot(allow_partial=True, include_order=False)
        return [data["cwd"] for _, data in snapshot.documents if "ssh_directory" not in data]

    def list_with_order(self, *, allow_partial: bool = False) -> ProjectListResult:
        """Return all persisted projects in the user's order, with that order's revision.

        Projects the stored order does not name follow in id order; without an
        order, or with an invalid one (reported by ``doctor config``), the whole
        list is in id order. A single corrupt ``project.json`` is skipped with a
        logged warning rather than aborting the whole listing. Storage failures
        propagate unless a read-only caller accepts a partial list and another
        Anchor can be read. An unavailable catalog still fails as such.
        """
        snapshot = self._catalog_snapshot(allow_partial=allow_partial)
        return self._catalog_projects(snapshot, allow_partial=allow_partial)

    async def read_catalog_projection[Result](
        self,
        render: Callable[[ProjectListResult], Awaitable[Result]],
        *,
        allow_partial: bool = False,
    ) -> Result:
        """Render visible Anchors and discard stale rows after a concurrent edit or rebind."""
        snapshot = await _CATALOG_READS.run(self._catalog_snapshot, allow_partial=allow_partial)
        while True:
            listing = await self._visible_catalog(snapshot, allow_partial=allow_partial)
            result = await render(listing)
            current = await _CATALOG_READS.run(self._catalog_snapshot, allow_partial=allow_partial)
            if (
                snapshot.order == current.order
                and snapshot.documents == current.documents
                and (snapshot.unavailable is None) == (current.unavailable is None)
            ):
                return result
            snapshot = current

    async def _visible_catalog(
        self, snapshot: _CatalogSnapshot, *, allow_partial: bool
    ) -> ProjectListResult:
        """Only legacy local Sources need repository I/O during Anchor materialization."""
        authority = ssh_work_authority()
        documents = [
            (path, data)
            for path, data in snapshot.documents
            if matches_working_directory(authority, _repository_binding(data)[1])
        ]
        legacy = [
            (index, path, data)
            for index, (path, data) in enumerate(documents)
            if "sources" not in data and "ssh_directory" not in data
        ]
        results = await asyncio.gather(
            *(
                _LEGACY_SOURCES.for_owner(os.path.normcase(data["cwd"])).run(
                    project_config_fields, data
                )
                for _, _, data in legacy
            ),
            return_exceptions=True,
        )
        invalid: set[Path] = set()
        unavailable = snapshot.unavailable
        for (index, path, _), result in zip(legacy, results, strict=True):
            if isinstance(result, (OSError, ProjectError)):
                if self._skip_catalog_error(path, result, allow_partial):
                    unavailable = result
                invalid.add(path)
            elif isinstance(result, BaseException):
                raise result
            else:
                documents[index] = (path, result)
        prepared = replace(
            snapshot,
            documents=[item for item in documents if item[0] not in invalid],
            unavailable=unavailable,
        )
        return await _CATALOG_READS.run(
            self._catalog_projects, prepared, allow_partial=allow_partial
        )

    def reorder(
        self, project_ids: builtins.list[str], *, expected_revision: int
    ) -> ProjectListResult:
        """Store a new complete Project order when list and revision are current.

        ``project_ids`` must name exactly the registered Projects. Repeating the
        current order changes nothing and needs no current revision.
        """
        try:
            project_ids = validated_reorder_request(
                project_ids, expected_revision, ids_field="project_ids"
            )
        except ValueError as error:
            raise InvalidProjectOrderError(str(error)) from error
        with self._catalog_change(for_reorder=True) as current:
            current_ids = [project.project_id for project in current.projects]
            state = reorder_state(
                project_ids,
                current_ids,
                expected_revision=expected_revision,
                current_revision=current.order_revision,
            )
            if state == "membership_conflict":
                raise ProjectOrderConflictError(
                    "The Project list changed; reload it before reordering",
                    current_revision=current.order_revision,
                )
            if state == "unchanged":
                return current
            if state == "revision_conflict":
                raise ProjectOrderConflictError(
                    "The Project order changed; reload it before reordering",
                    current_revision=current.order_revision,
                )
            order = ProjectOrder(
                project_ids=tuple(project_ids), revision=current.order_revision + 1
            )
            try:
                with self._publication():
                    write_project_order(self._order_path(), order)
            except JsonDocumentWriteError as error:
                raise ProjectError(str(error)) from error
            self._reported_order_error = None
            by_id = {project.project_id: project for project in current.projects}
            return ProjectListResult(
                projects=tuple(by_id[project_id] for project_id in project_ids),
                order_revision=order.revision,
                order_changed=True,
            )

    def _catalog_snapshot(
        self, *, allow_partial: bool = False, include_order: bool = True, for_reorder: bool = False
    ) -> _CatalogSnapshot:
        """Read a consistent catalog without holding the writer lock during file I/O."""

        def read() -> _CatalogSnapshot:
            order = self._load_order(for_reorder=for_reorder) if include_order else None
            result = _CatalogSnapshot(order, [])
            projects_dir = self._data_dir / _PROJECTS_DIRNAME
            if not is_dir_strict(projects_dir):
                return result
            for project_dir in sorted(projects_dir.iterdir()):
                config_path = project_dir / _PROJECT_CONFIG_FILENAME
                try:
                    if is_dir_strict(project_dir) and is_file_strict(config_path):
                        result.documents.append((config_path, self._read_document(config_path)))
                except (OSError, ProjectError) as error:
                    if self._skip_catalog_error(config_path, error, allow_partial):
                        result.unavailable = error
            return result

        def revision() -> int:
            with self._write_lock:
                return self._catalog_revision

        snapshot, captured = _read_current(revision, read)
        snapshot.revision = captured
        return snapshot

    @staticmethod
    def _skip_catalog_error(path: Path, error: OSError | ProjectError, allow_partial: bool) -> bool:
        unavailable = isinstance(error, OSError) or (
            isinstance(error.__cause__, JsonConfigValidationError)
            and isinstance(error.__cause__.__cause__, OSError)
        )
        if unavailable and not allow_partial:
            raise error
        _LOGGER.warning("Skipping invalid project config %s: %s", path, error)
        return unavailable

    def _catalog_projects(
        self, snapshot: _CatalogSnapshot, *, allow_partial: bool = False
    ) -> ProjectListResult:
        projects: list[Project] = []
        unavailable = snapshot.unavailable
        for path, data in snapshot.documents:
            try:
                projects.append(self._project_from_document(data))
            except (OSError, ProjectError) as error:
                if self._skip_catalog_error(path, error, allow_partial):
                    unavailable = error
        if unavailable is not None and not projects:
            raise unavailable
        order = snapshot.order
        return ProjectListResult(
            projects=apply_order(
                projects,
                order.project_ids if order is not None else (),
                item_id=lambda project: project.project_id,
            ),
            order_revision=order.revision if order is not None else 0,
            incomplete=unavailable is not None,
        )

    @contextmanager
    def _catalog_change(
        self,
        check: Callable[[ProjectListResult], None] | None = None,
        *,
        moving_project: str | None = None,
        for_reorder: bool = False,
    ) -> Iterator[ProjectListResult]:
        """Resolve repository-dependent fields before admitting the catalog transaction."""
        while True:
            snapshot = self._catalog_snapshot(for_reorder=for_reorder)
            current = self._catalog_projects(snapshot)
            if check is not None:
                check(current)
            owner = (
                self._memory_access(moving_project).change()
                if moving_project is not None
                else nullcontext()
            )
            with owner:
                # Direct file edits can change an Anchor without a Store publication.
                # Check the documents after draining the moving Project's active Memory.
                if self._catalog_snapshot(for_reorder=for_reorder) != snapshot:
                    continue
                with self._change():
                    if self._catalog_revision == snapshot.revision:
                        yield current
                        return

    def _location_change(
        self, project: Project, *, exclude_project_id: str | None = None
    ) -> AbstractContextManager[ProjectListResult]:
        def check(catalog: ProjectListResult) -> None:
            self._reject_duplicate_cwd(
                project, exclude_project_id=exclude_project_id, projects=catalog.projects
            )

        return self._catalog_change(check, moving_project=project.project_id)

    def find_by_cwd(
        self, cwd: str | os.PathLike[str], *, ssh_directory: SshDirectory | None = None
    ) -> Project | None:
        """Return the project whose repo cwd is ``cwd``, or ``None`` if none match.

        Equality is decided by :func:`core.projects.paths.cwd_identity_key` — the
        same realpath + Windows-only case-fold rule the duplicate-cwd guard uses —
        so a path that resolves to a registered project's repo matches it
        regardless of symlinks or path-case differences. cwd is unique across
        projects (the duplicate-cwd guard), so at most one project matches. Used to
        discover which registered Project owns an arbitrary repository path; an
        empty or unresolvable path yields ``None`` rather than raising.
        """
        try:
            target_key = _location_key(cwd, ssh_directory)
        except ValueError:
            return None
        for project in self.list():
            if _location_key(project.cwd, project.ssh_directory) == target_key:
                return project
        return None

    def update(self, project_id: str, **changes: Any) -> Project:
        """Update mutable project fields. ``project_id`` is immutable.

        Changing ``cwd`` re-normalizes the path and re-checks the duplicate-cwd
        guard against every other project. ``project_id`` is immutable: it is not
        an updatable field, so passing it (the anchor directory name) is rejected
        as an unknown field rather than silently moving the anchor.
        """
        new_directory = changes.get("ssh_directory")
        if new_directory is not None:
            require_source_access(new_directory)

        def edit(project: Project) -> Project:
            if not changes:
                return project

            allowed_fields = {
                "display_name",
                "cwd",
                "ssh_directory",
                "default_agent",
                "default_model",
                "default_temperature",
                "default_thinking_effort",
                "default_top_p",
                "sources",
                "model_mappings",
                "auto_load",
                "auto_instructions",
                "folder_instructions",
                "memory_enabled",
                "context_commands",
                "skills_project_disabled",
            }
            unknown_fields = sorted(set(changes) - allowed_fields)
            if unknown_fields:
                raise ProjectError(f"Unknown project fields: {', '.join(unknown_fields)}")

            # Re-run the field validation by rebuilding through ``build_project``,
            # carrying immutable identity/timestamps; this keeps one validation path.
            rebuilt = build_project(
                project.project_id,
                changes.get("display_name", project.display_name),
                changes.get("cwd", project.cwd),
                _stored_cwd="cwd" not in changes and "ssh_directory" not in changes,
                ssh_directory=changes.get(
                    "ssh_directory", None if "cwd" in changes else project.ssh_directory
                ),
                source_cache=self.ssh_sources,
                default_agent=changes.get("default_agent", project.default_agent),
                default_model=changes.get("default_model", project.default_model),
                default_temperature=changes.get("default_temperature", project.default_temperature),
                default_thinking_effort=changes.get(
                    "default_thinking_effort", project.default_thinking_effort
                ),
                default_top_p=changes.get("default_top_p", project.default_top_p),
                sources=changes.get("sources", [item.to_dict() for item in project.sources]),
                model_mappings=changes.get("model_mappings", project.model_mappings),
                auto_load=changes.get("auto_load", list(project.auto_load)),
                auto_instructions=changes.get("auto_instructions", project.auto_instructions),
                folder_instructions=changes.get("folder_instructions", project.folder_instructions),
                memory_enabled=changes.get("memory_enabled", project.memory_enabled),
                context_commands=changes.get("context_commands", list(project.context_commands)),
                skills_project_disabled=changes.get(
                    "skills_project_disabled", list(project.skills_project_disabled)
                ),
                # overrides is not a generic update field (it has its own atomic per-field
                # set/clear seam below); always carry the current map through so an
                # unrelated edit never drops an override.
                overrides=_copy_overrides(project.overrides),
                created_at=project.created_at,
                updated_at=project.updated_at,
            )

            if rebuilt == project and (
                new_directory is None
                or (
                    project.ssh_directory is not None
                    and new_directory.to_dict() == project.ssh_directory.to_dict()
                )
            ):
                return project
            return rebuilt

        return self._edit_project(project_id, edit)

    def _edit_project(self, project_id: str, edit: Callable[[Project], Project]) -> Project:
        """Prepare a change without blocking foreign Anchors, then publish its exact input."""
        while True:
            document = self._get_document(project_id)
            project = self._project_from_document(document)
            if project.ssh_directory is not None:
                require_source_access(project.ssh_directory)
            rebuilt = edit(project)
            moved = (rebuilt.cwd, rebuilt.ssh_directory) != (project.cwd, project.ssh_directory)
            guard = (
                self._location_change(rebuilt, exclude_project_id=project_id)
                if moved
                else self._change()
            )
            affects_memory = (project.memory_enabled, project.ssh_directory) != (
                rebuilt.memory_enabled,
                rebuilt.ssh_directory,
            )
            owner = (
                self._memory_access(project_id).change()
                if affects_memory and not moved
                else nullcontext()
            )
            with owner, guard:
                if self._get_document(project_id) != document:
                    continue
                if rebuilt is project:
                    return project
                self._write_project(replace(rebuilt, updated_at=utc_now_timestamp()))
                # Empty override entries survive only when they carry fields vBot does not model.
                return self._read_project(self._config_path(project_id))

    def set_override(
        self,
        project_id: str,
        agent_id: str,
        field: str,
        value: Any,
        *,
        require_no_permission_profile: bool = False,
    ) -> Project:
        """Override one field (``model`` / ``temperature`` / ``top_p`` / …) for an agent.

        Atomic read-modify-write over ``project.json``: load the project, copy its
        override map, set ``agent_id`` → ``{…, field: value}`` (merging into any
        existing override for that agent), and rewrite — leaving every other agent and
        every other field intact. The field/value shape is validated through
        ``build_project`` (ranges/levels reuse the canonical agent validators); whether
        an overridden model is *configured in this instance* is the caller's gate (the
        ``/model`` command path), not enforced here. Returns the updated project.
        """

        def edit(project: Project) -> Project:
            overrides = _copy_overrides(project.overrides)
            agent_override = dict(overrides.get(agent_id, {}))
            if require_no_permission_profile and "permission_profile" in agent_override:
                raise ProjectError(
                    "A permission profile is selected. Switch to inline rules before editing them."
                )
            if field == "permission_profile":
                agent_override.pop("permission_rules", None)
            elif field == "permission_rules":
                agent_override.pop("permission_profile", None)
            agent_override[field] = value
            overrides[agent_id] = agent_override
            return self._project_with_overrides(project, overrides)

        return self._edit_project(project_id, edit)

    def clear_override(self, project_id: str, agent_id: str, field: str) -> Project:
        """Remove one overridden field for an agent; clearing an absent field is a no-op success.

        The config agent's matching chain then falls back to its repo-declared value
        (or the project/global default). Clearing the agent's **last** overridden field
        removes the agent's entry from ``project.json`` unless it still holds fields this
        vBot does not model, which stay on disk. When the agent has no such overridden
        field, the project is returned unchanged without a write; otherwise exactly that
        one field is dropped and every other override and field is preserved.
        """

        def edit(project: Project) -> Project:
            agent_override = project.overrides.get(agent_id)
            if agent_override is None or field not in agent_override:
                return project
            overrides = _copy_overrides(project.overrides)
            updated_override = dict(overrides[agent_id])
            del updated_override[field]
            # An empty entry keeps its unknown fields on write, or is left out.
            overrides[agent_id] = updated_override
            return self._project_with_overrides(project, overrides)

        return self._edit_project(project_id, edit)

    def set_start_settings(
        self, project_id: str, agent_id: str, changes: Mapping[str, Any]
    ) -> Project:
        """Publish the Model and effort of one composer choice in one Anchor write."""
        if set(changes) - {"model", "thinking_effort"}:
            raise ProjectError("Only Model and thinking effort are start settings")

        def edit(project: Project) -> Project:
            current = project.overrides.get(agent_id, {})
            updated = dict(current)
            for field, value in changes.items():
                if value is None:
                    updated.pop(field, None)
                else:
                    updated[field] = value
            if updated == current:
                return project
            return self._project_with_overrides(project, {**project.overrides, agent_id: updated})

        return self._edit_project(project_id, edit)

    def _project_with_overrides(
        self, project: Project, overrides: dict[str, dict[str, Any]]
    ) -> Project:
        """Validate the current Project and its edited overrides together.

        Carries every other field unchanged through ``build_project`` (the single
        validation path), keeping the stored repository location verbatim.
        """
        rebuilt = build_project(
            project.project_id,
            project.display_name,
            project.cwd,
            _stored_cwd=True,
            ssh_directory=project.ssh_directory,
            source_cache=self.ssh_sources,
            default_agent=project.default_agent,
            default_model=project.default_model,
            default_temperature=project.default_temperature,
            default_thinking_effort=project.default_thinking_effort,
            default_top_p=project.default_top_p,
            sources=[item.to_dict() for item in project.sources],
            model_mappings=project.model_mappings,
            auto_load=list(project.auto_load),
            auto_instructions=project.auto_instructions,
            folder_instructions=project.folder_instructions,
            memory_enabled=project.memory_enabled,
            context_commands=list(project.context_commands),
            skills_project_disabled=list(project.skills_project_disabled),
            overrides=overrides,
            created_at=project.created_at,
            updated_at=project.updated_at,
        )
        if rebuilt == project:
            return project
        return rebuilt

    @contextmanager
    def archive_files(self, project_id: str, tree: Path) -> Iterator[Project | None]:
        """Move the Project Anchor to the payload ``tree`` for the caller's commit.

        Use as ``with store.archive_files(project_id, tree) as project:`` and
        commit the Sessions inside the body; a failing body moves the Anchor
        back. The store lock and a compound mutation of the snapshot barrier are
        held across the body. Yields the Project, or ``None`` when its config
        cannot be read (the Anchor is archived all the same). The repo (cwd) is
        never touched. Product-level reference and Run admission guards belong
        to the caller.
        """
        with (
            self._memory_access(project_id).change(),
            self._snapshot_barrier.compound_mutation(),
            self._change(),
            self._publication(project_id),
        ):
            project_dir = self._stored_project_dir(project_id)
            if project_dir is None:
                raise ProjectNotFoundError(f"Project not found: {project_id}")
            try:
                project: Project | None = self._read_project(project_dir / _PROJECT_CONFIG_FILENAME)
            except ProjectError, OSError:
                project = None
            try:
                tree.parent.mkdir(parents=True, exist_ok=True)
                move_tree(project_dir, tree)
            except OSError as exc:
                raise ProjectError(f"Project archival failed: {exc}") from exc
            try:
                yield project
            except BaseException as exc:
                _move_back(tree, project_dir, exc, "Project archival failed")
                raise

    @staticmethod
    def inspect_archived(source: Path) -> ArchivedProjectPayload:
        """Read an archived Anchor directory without changing it; report why it cannot return."""
        path = source / _PROJECT_CONFIG_FILENAME
        try:
            raw = decode_json_document_for_update(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return ArchivedProjectPayload(None, "payload_missing")
        except OSError, ValueError, RecursionError:
            return ArchivedProjectPayload(None, "payload_invalid")
        version = document_version_state(raw, PROJECT_FORMAT_VERSION)
        recorded = raw.get("format_version") if isinstance(raw, dict) else None
        if version != "current" and not is_convertible_project_version(recorded):
            return ArchivedProjectPayload(None, f"{version}_format")
        try:
            project, _converted = _read_restore_config(path, raw)
            return ArchivedProjectPayload(project, format_version=recorded)
        except ProjectError, OSError, ValueError:
            return ArchivedProjectPayload(None, "payload_invalid")

    def restore_target_problem(self, project_id: str) -> str | None:
        """Why an archived Anchor cannot return as ``project_id``: ``invalid_target_id``,
        ``project_id_taken``, or ``None`` when it can."""
        if not is_valid_project_id(project_id):
            return "invalid_target_id"
        projects_dir = self._data_dir / _PROJECTS_DIRNAME
        if has_id_entry(projects_dir, project_id) or os.path.lexists(projects_dir / project_id):
            return "project_id_taken"
        return None

    @contextmanager
    def restore_files(self, source: Path, target_id: str) -> Iterator[Project]:
        """Move an archived Anchor back as ``target_id`` for the caller's commit.

        Refuses a taken id and a repo another Project claims before anything
        changes. Once moved, its ``project.json`` is rewritten to the target id;
        unknown fields stay. If the rewrite or the body raises, ``project.json``
        gets its archived bytes back and the Anchor moves back into ``source``,
        so a failed restore leaves the payload as it was.
        """
        with (
            self._memory_access(target_id).change(),
            self._snapshot_barrier.compound_mutation(),
            self._change(),
            self._publication(target_id),
        ):
            _validate_project_id(target_id)
            source_config = source / _PROJECT_CONFIG_FILENAME
            try:
                archived_document = source_config.read_bytes()
                raw = decode_json_document_for_update(archived_document.decode("utf-8"))
            except (OSError, ValueError, RecursionError) as error:
                raise ProjectError(f"Project restore failed: {error}") from error
            project, converted = _read_restore_config(source_config, raw)
            if project.ssh_directory is not None:
                require_source_access(project.ssh_directory)
            # Checked first: Windows reports a device name such as ``nul`` as taken.
            if target_id != project.project_id:
                _reject_reserved_project_id(target_id)
            if self.restore_target_problem(target_id) is not None:
                raise ProjectAlreadyExistsError(f"Project already exists: {target_id}")
            self._reject_duplicate_cwd(project, exclude_project_id=None)
            restored = replace(project, project_id=target_id, updated_at=utc_now_timestamp())
            project_dir = self._project_dir(target_id)
            config = project_dir / _PROJECT_CONFIG_FILENAME
            try:
                project_dir.parent.mkdir(parents=True, exist_ok=True)
                move_tree(source, project_dir)
            except OSError as exc:
                raise ProjectError(f"Project restore failed: {exc}") from exc
            try:
                _write_restore_config(config, restored, converted)
                yield self._read_project(config)
            except BaseException as exc:
                try:
                    atomic_write_bytes(config, archived_document)
                except OSError as error:
                    # The payload keeps the rewritten document, which restores all the same.
                    _LOGGER.warning(
                        "Could not return %s to its archived content: %s", config, error
                    )
                _move_back(project_dir, source, exc, "Project restore failed")
                raise

    def complete_restore_files(
        self, target_id: str, *, source_id: str, expected_created_at: str | None
    ) -> None:
        """Finish the configuration rewrite of an Anchor already moved by restore."""
        with (
            self._memory_access(target_id).change(),
            self._snapshot_barrier.compound_mutation(),
            self._change(),
            self._publication(target_id),
        ):
            _validate_project_id(target_id)
            config = self._project_dir(target_id) / _PROJECT_CONFIG_FILENAME
            try:
                raw = decode_json_document_for_update(config.read_text(encoding="utf-8"))
            except (OSError, ValueError, RecursionError) as error:
                raise ProjectError(f"Project restore failed: {error}") from error
            project, converted = _read_restore_config(config, raw)
            if project.project_id not in (source_id, target_id):
                raise ProjectError(
                    f"Project restore target belongs to another Project: {target_id}"
                )
            try:
                if not isinstance(expected_created_at, str):
                    raise ValueError
                parse_timestamp(expected_created_at)
                if raw.get("created_at") != expected_created_at:
                    raise ValueError
            except ValueError as error:
                raise ProjectError(
                    f"The restore target cannot be verified as the archived Project: {target_id}"
                ) from error
            self._reject_duplicate_cwd(project, exclude_project_id=target_id)
            restored = replace(project, project_id=target_id, updated_at=utc_now_timestamp())
            _write_restore_config(config, restored, converted)

    def session_owning_agents(self, project_id: str) -> builtins.list[str]:
        """Return the agent ids that own at least one session under this anchor.

        Queries canonical live Session addresses and keeps each distinct Agent.
        Team orphan findings use these
        canonical owners. Extension-owned participant Sessions
        carry synthetic Agent ids outside the Team and are excluded; their owners
        report them separately. Returns ids sorted for determinism; an unknown
        Project yields an empty list rather than raising.
        """
        if self._stored_project_dir(project_id) is None:
            return []
        return self._session_manager().list_agent_ids(project_id, exclude_owner_managed=True)

    def _session_manager(self) -> ChatSessionManager:
        with self._write_lock:
            if self._sessions is None:
                from contextlib import suppress

                from core.sessions import ChatSessionManager
                from core.storage.layout import initialize_data_directory

                marker = self._data_dir / "data-store.json"
                if not marker.exists():
                    with suppress(Exception):
                        initialize_data_directory(self._data_dir)
                self._sessions = ChatSessionManager(self._data_dir)
                self._owns_sessions = True
            return self._sessions

    @contextmanager
    def configuration_guard(self, *, moving_project: str | None = None) -> Iterator[None]:
        """Keep scoped capability checks with their synchronous dependent write.

        Skill merges use this to keep Project Context grants and source choices
        stable through deletion. Like a Project mutation, admit the document
        change before taking the store lock; never hold it across an await.
        """
        # A compound restore acquires the target before the shared guard, so
        # waiting for its active Memory operation leaves foreign Anchors available.
        owner = (
            self._memory_access(moving_project).change()
            if moving_project is not None
            else nullcontext()
        )
        with owner, self._change():
            yield

    @contextmanager
    def _change(self) -> Iterator[None]:
        """Admit a change of the Project documents, then hold the store lock.

        In this order a change that waits for a data snapshot waits without the
        lock, which Event Loop readers take.
        """
        with document_change(self._data_dir / _PROJECTS_DIRNAME), self._write_lock:
            yield

    def _project_dir(self, project_id: str) -> Path:
        return self._data_dir / _PROJECTS_DIRNAME / _validate_project_id(project_id)

    def _order_path(self) -> Path:
        return self._data_dir / _PROJECTS_DIRNAME / PROJECT_ORDER_FILENAME

    def _load_order(self, *, for_reorder: bool) -> ProjectOrder | None:
        """An invalid or unreadable order permits display in id order, never a revision reset."""
        try:
            order = load_project_order(self._order_path())
        except JsonConfigValidationError as error:
            if for_reorder:
                raise ProjectError(str(error)) from error
            message = str(error)
            with self._write_lock:
                report = message != self._reported_order_error
                self._reported_order_error = message
            if report:
                _LOGGER.warning("Ignoring invalid Project order: %s", message)
            return None
        with self._write_lock:
            self._reported_order_error = None
        return order

    def _config_path(self, project_id: str) -> Path:
        return self._project_dir(project_id) / _PROJECT_CONFIG_FILENAME

    def _stored_project_dir(self, project_id: str) -> Path | None:
        """Return the Project Anchor stored under exactly ``project_id``, or ``None``.

        Ids are exact on every platform. A case-insensitive filesystem would open
        the stored ``vbot`` Anchor for ``VBOT``; that different id names no Project.
        """
        project_dir = self._project_dir(project_id)
        if not has_id_entry(project_dir.parent, project_id) or not is_dir_strict(project_dir):
            return None
        return project_dir

    def _stored_config_path(self, project_id: str) -> Path | None:
        """Return ``project.json`` of the Project stored under exactly ``project_id``."""
        project_dir = self._stored_project_dir(project_id)
        if project_dir is None:
            return None
        config_path = project_dir / _PROJECT_CONFIG_FILENAME
        return config_path if is_file_strict(config_path) else None

    def _reject_duplicate_cwd(
        self,
        project: Project,
        *,
        exclude_project_id: str | None,
        projects: tuple[Project, ...] | None = None,
    ) -> None:
        target_key = _location_key(project.cwd, project.ssh_directory)
        for existing in self.list() if projects is None else projects:
            if existing.project_id == exclude_project_id:
                continue
            if _location_key(existing.cwd, existing.ssh_directory) == target_key:
                raise ProjectAlreadyExistsError(
                    f"A project already points at this folder: {existing.project_id}"
                )

    def _write_project(self, project: Project) -> None:
        """Write one Anchor config inside an admitted change (``_change``); it never waits."""
        config_path = self._config_path(project.project_id)
        try:
            with self._publication(project.project_id), document_change(config_path, wait=False):
                write_json_document(config_path, project.to_dict(), project_format())
        except JsonDocumentWriteError as error:
            raise ProjectError(str(error)) from error

    @contextmanager
    def _publication(self, project_id: str | None = None) -> Iterator[None]:
        """Under the Store writer lock, keep intermediate and compensated changes private."""
        anchor = self._memory_access(project_id).publish_anchor() if project_id else nullcontext()
        with anchor:
            try:
                yield
            finally:
                self._catalog_revision += 1

    def _get_document(self, project_id: str) -> JsonObject:
        def read() -> JsonObject:
            config_path = self._stored_config_path(project_id)
            if config_path is None:
                raise ProjectNotFoundError(f"Project not found: {project_id}")
            return self._read_document(config_path)

        owner = self._memory_access(project_id)
        document, _ = _read_current(owner.anchor_revision, read)
        return document

    def _read_document(self, config_path: Path) -> JsonObject:
        """Read-only snapshot. Project materialization owns the copies it exposes."""
        return self._documents.read(config_path, self._load_document)

    @staticmethod
    def _load_document(config_path: Path) -> JsonObject:
        data = load_raw_project_json(config_path)
        if data["project_id"] != config_path.parent.name:
            raise ProjectError(
                f"Project id mismatch for {config_path}: "
                f"expected {config_path.parent.name}, got {data['project_id']}"
            )
        return data

    def _project_from_document(self, data: JsonObject) -> Project:
        return replace(
            project_from_dict(project_config_fields(data)), source_cache=self.ssh_sources
        )

    def _read_project(self, config_path: Path) -> Project:
        return self._project_from_document(self._read_document(config_path))


def _location_key(
    cwd: str | os.PathLike[str], ssh_directory: SshDirectory | None
) -> tuple[str | None, str]:
    if ssh_directory is not None:
        path = ssh_directory.path
        return ssh_directory.host, path.casefold() if ssh_directory.platform == "windows" else path
    return None, cwd_identity_key(cwd)


def _move_back(source: Path, destination: Path, error: BaseException, failure: str) -> None:
    """Return a moved Anchor; when that fails too, say where the files are."""
    try:
        move_tree(source, destination)
    except OSError as move_error:
        raise ProjectError(
            f"{failure} ({error}); Project files retained at {source}"
        ) from move_error


def _copy_overrides(overrides: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Return a deep-enough copy of an override map (each agent's override object copied)."""
    return {agent_id: dict(override) for agent_id, override in overrides.items()}
