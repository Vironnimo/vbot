"""Consistent Project listings, visible projections and order changes."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Iterator
from contextlib import (
    contextmanager,
    nullcontext,
)
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from core.computers.ssh import SshDirectory
from core.config_validation import (
    JsonConfigValidationError,
    JsonObject,
)
from core.json_documents import (
    JsonDocumentWriteError,
)
from core.projects._order import (
    PROJECT_ORDER_FILENAME,
    InvalidProjectOrderError,
    ProjectListResult,
    ProjectOrder,
    ProjectOrderConflictError,
    load_project_order,
    write_project_order,
)
from core.projects.projects import (
    Project,
    ProjectError,
    project_config_fields,
)
from core.utils.file_status import is_dir_strict, is_file_strict
from core.utils.logging import get_logger
from core.utils.ssh_authority import matches_working_directory, ssh_work_authority
from core.utils.user_order import apply_order, reorder_state, validated_reorder_request
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools

if TYPE_CHECKING:
    from .store import ProjectStore

_LOGGER = get_logger("projects")

_PROJECT_CONFIG_FILENAME = "project.json"
_PROJECTS_DIRNAME = "projects"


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


_CATALOG_READS = BoundedWorkerPool(name="project-catalog", max_workers=2, daemon=True)
_LEGACY_SOURCES = OwnerWorkerPools[str](name="project-legacy-sources", max_workers=1)


def _repository_binding(document: JsonObject) -> RepositoryBinding:
    remote = document.get("ssh_directory")
    return document["cwd"], SshDirectory.from_dict(remote) if remote is not None else None


class ProjectCatalog:
    def __init__(self, store: ProjectStore) -> None:
        self._store = store
        # The last invalid-order message, so a broken ``order.json`` warns once.
        self._reported_order_error: str | None = None

    def local_project_cwds(self) -> list[str]:
        """Local repository roots from the Anchors alone, including legacy Projects."""
        snapshot = self._snapshot(allow_partial=True, include_order=False)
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
        snapshot = self._snapshot(allow_partial=allow_partial)
        return self._projects(snapshot, allow_partial=allow_partial)

    async def read_catalog_projection[Result](
        self,
        render: Callable[[ProjectListResult], Awaitable[Result]],
        *,
        allow_partial: bool = False,
    ) -> Result:
        """Render visible Anchors and discard stale rows after a concurrent edit or rebind."""
        snapshot = await _CATALOG_READS.run(self._snapshot, allow_partial=allow_partial)
        while True:
            listing = await self._visible(snapshot, allow_partial=allow_partial)
            result = await render(listing)
            current = await _CATALOG_READS.run(self._snapshot, allow_partial=allow_partial)
            if (
                snapshot.order == current.order
                and snapshot.documents == current.documents
                and (snapshot.unavailable is None) == (current.unavailable is None)
            ):
                return result
            snapshot = current

    async def _visible(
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
        return await _CATALOG_READS.run(self._projects, prepared, allow_partial=allow_partial)

    def reorder(self, project_ids: list[str], *, expected_revision: int) -> ProjectListResult:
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
        with self.change(for_reorder=True) as current:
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
                with self._store._publication():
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

    def _snapshot(
        self, *, allow_partial: bool = False, include_order: bool = True, for_reorder: bool = False
    ) -> _CatalogSnapshot:
        """Read a consistent catalog without holding the writer lock during file I/O."""

        def read() -> _CatalogSnapshot:
            order = self._load_order(for_reorder=for_reorder) if include_order else None
            result = _CatalogSnapshot(order, [])
            projects_dir = self._store._data_dir / _PROJECTS_DIRNAME
            if not is_dir_strict(projects_dir):
                return result
            for project_dir in sorted(projects_dir.iterdir()):
                config_path = project_dir / _PROJECT_CONFIG_FILENAME
                try:
                    if is_dir_strict(project_dir) and is_file_strict(config_path):
                        result.documents.append(
                            (config_path, self._store._read_document(config_path))
                        )
                except (OSError, ProjectError) as error:
                    if self._skip_catalog_error(config_path, error, allow_partial):
                        result.unavailable = error
            return result

        def revision() -> int:
            with self._store._write_lock:
                return self._store._catalog_revision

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

    def _projects(
        self, snapshot: _CatalogSnapshot, *, allow_partial: bool = False
    ) -> ProjectListResult:
        projects: list[Project] = []
        unavailable = snapshot.unavailable
        for path, data in snapshot.documents:
            try:
                projects.append(self._store._project_from_document(data))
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
    def change(
        self,
        check: Callable[[ProjectListResult], None] | None = None,
        *,
        moving_project: str | None = None,
        for_reorder: bool = False,
    ) -> Iterator[ProjectListResult]:
        """Resolve repository-dependent fields before admitting the catalog transaction."""
        while True:
            snapshot = self._snapshot(for_reorder=for_reorder)
            current = self._projects(snapshot)
            if check is not None:
                check(current)
            owner = (
                self._store._memory_access(moving_project).change()
                if moving_project is not None
                else nullcontext()
            )
            with owner:
                # Direct file edits can change an Anchor without a Store publication.
                # Check the documents after draining the moving Project's active Memory.
                if self._snapshot(for_reorder=for_reorder) != snapshot:
                    continue
                with self._store._change():
                    if self._store._catalog_revision == snapshot.revision:
                        yield current
                        return

    def _order_path(self) -> Path:
        return self._store._data_dir / _PROJECTS_DIRNAME / PROJECT_ORDER_FILENAME

    def _load_order(self, *, for_reorder: bool) -> ProjectOrder | None:
        """An invalid or unreadable order permits display in id order, never a revision reset."""
        try:
            order = load_project_order(self._order_path())
        except JsonConfigValidationError as error:
            if for_reorder:
                raise ProjectError(str(error)) from error
            message = str(error)
            with self._store._write_lock:
                report = message != self._reported_order_error
                self._reported_order_error = message
            if report:
                _LOGGER.warning("Ignoring invalid Project order: %s", message)
            return None
        with self._store._write_lock:
            self._reported_order_error = None
        return order
