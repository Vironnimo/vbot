"""Pinned memory service backed by agent workspace Markdown files."""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from core.memory._definitions import (
    _INTERNAL_WRITER,
    _MEMORY_BLOCK_TEMPLATE,
    _MEMORY_GUIDANCE,
    DEFAULT_MEMORY_PROMPT_MODE,
    MEMORY_BLOCK_ID,
    MEMORY_BLOCK_OWNER,
    MEMORY_FILES,
    MEMORY_FILES_PRODUCER_NAME,
    MEMORY_PROMPT_MODE_AGENT,
    MEMORY_PROMPT_MODE_AGENT_USER,
    MEMORY_PROMPT_MODE_OFF,
    MEMORY_PROMPT_MODE_SCOPES,
    MEMORY_PROMPT_MODES,
    MEMORY_SCOPE_LABELS,
    MEMORY_SCOPES,
    MemoryBudgetError,
    MemoryEntry,
    MemoryError,
    MemoryFileError,
    MemoryImportResult,
    MemoryInputError,
    MemoryMatchError,
    MemoryPromptMode,
    MemoryRevertError,
    MemoryRevertIncompleteError,
    MemoryRevertResult,
    MemoryScope,
    MemoryTextChange,
    MemoryWriter,
    validate_memory_prompt_mode,
    validate_memory_scope,
)
from core.memory._file_backend import (
    FilePinnedMemoryBackend,
    match_memory_entries,
)
from core.memory._history import MemoryChange, MemoryHistory, MemoryRevertConflict, MemoryRevision
from core.tools.file_state import FileRead

if TYPE_CHECKING:
    from core.external_history import ExternalMemory
    from core.prompts.blocks import BlockDefinition


class MemoryService:
    """Small facade for pinned memory operations.

    Every mutation that changes a file logs one INFO line naming the Agent, the
    scope, who caused it (the writer's ``actor``) and the resulting entry count
    and character change - never entry text. With a ``history_root`` (the agents
    directory), each Agent's changes are also kept in its Memory history.
    """

    def __init__(
        self,
        backend: FilePinnedMemoryBackend | None = None,
        *,
        history_root: Path | None = None,
        project_history_root: Path | None = None,
    ) -> None:
        history = MemoryHistory(history_root) if history_root is not None else None
        self._backend = backend or FilePinnedMemoryBackend(history)
        project_history = (
            MemoryHistory(project_history_root) if project_history_root is not None else None
        )
        self._project_backend = FilePinnedMemoryBackend(project_history, project=True)

    def _scope_backend(self, scope: MemoryScope) -> FilePinnedMemoryBackend:
        return self._project_backend if validate_memory_scope(scope) == "project" else self._backend

    def _history_owner(
        self, agent_id: str | None, project_id: str | None
    ) -> tuple[FilePinnedMemoryBackend, str]:
        if project_id is not None:
            if agent_id is not None:
                raise MemoryError("name either an Agent or a Project Memory owner, not both")
            return self._project_backend, project_id
        if agent_id is None:
            raise MemoryError("name an Agent or a Project Memory owner")
        return self._backend, agent_id

    def list_entries(self, workspace: Path, scope: MemoryScope) -> list[MemoryEntry]:
        return self._scope_backend(scope).list_entries(workspace, scope)

    def list_entries_with_version(
        self, workspace: Path, scope: MemoryScope, owner_id: str
    ) -> tuple[list[MemoryEntry], str]:
        return self._scope_backend(scope).list_entries_with_version(workspace, scope, owner_id)

    def add_entry(
        self,
        workspace: Path,
        scope: MemoryScope,
        content: str,
        *,
        writer: MemoryWriter = _INTERNAL_WRITER,
    ) -> MemoryEntry:
        return self._scope_backend(scope).add_entry(workspace, scope, content, writer=writer)

    def add_entries(
        self,
        workspace: Path,
        scope: MemoryScope,
        contents: Sequence[str],
        *,
        writer: MemoryWriter = _INTERNAL_WRITER,
        source_document: ExternalMemory | None = None,
    ) -> MemoryImportResult:
        """Import selected facts in one Memory revision and preserve the source."""
        return self._scope_backend(scope).add_entries(
            workspace, scope, contents, writer=writer, source_document=source_document
        )

    def replace_entry(
        self,
        workspace: Path,
        scope: MemoryScope,
        entry_id: int,
        content: str,
        *,
        writer: MemoryWriter = _INTERNAL_WRITER,
        expected_scope_version: str | None = None,
    ) -> MemoryEntry:
        return self._scope_backend(scope).replace_entry(
            workspace,
            scope,
            entry_id,
            content,
            writer=writer,
            expected_scope_version=expected_scope_version,
        )

    def remove_entry(
        self,
        workspace: Path,
        scope: MemoryScope,
        entry_id: int,
        *,
        writer: MemoryWriter = _INTERNAL_WRITER,
        expected_scope_version: str | None = None,
    ) -> MemoryEntry:
        return self._scope_backend(scope).remove_entry(
            workspace, scope, entry_id, writer=writer, expected_scope_version=expected_scope_version
        )

    def find_matches(self, workspace: Path, scope: MemoryScope, old_text: str) -> list[str]:
        return self._scope_backend(scope).find_matches(workspace, scope, old_text)

    def replace_matching(
        self,
        workspace: Path,
        scope: MemoryScope,
        old_text: str,
        content: str,
        *,
        writer: MemoryWriter = _INTERNAL_WRITER,
    ) -> MemoryTextChange:
        return self._scope_backend(scope).replace_matching(
            workspace, scope, old_text, content, writer=writer
        )

    def remove_matching(
        self,
        workspace: Path,
        scope: MemoryScope,
        old_text: str,
        *,
        writer: MemoryWriter = _INTERNAL_WRITER,
    ) -> MemoryTextChange:
        return self._scope_backend(scope).remove_matching(workspace, scope, old_text, writer=writer)

    def history(
        self,
        workspace: Path,
        agent_id: str | None = None,
        *,
        project_id: str | None = None,
        sync_scope: MemoryScope | None = None,
    ) -> list[MemoryRevision]:
        backend, owner_id = self._history_owner(agent_id, project_id)
        return backend.history(workspace, owner_id, sync_scope=sync_scope)

    def entries_at(
        self,
        workspace: Path,
        agent_id: str | None = None,
        revision_id: int | None = None,
        *,
        project_id: str | None = None,
    ) -> dict[MemoryScope, list[str]]:
        backend, owner_id = self._history_owner(agent_id, project_id)
        return backend.entries_at(workspace, owner_id, revision_id)

    def compare(
        self,
        workspace: Path,
        agent_id: str | None,
        from_id: int,
        to_id: int | None = None,
        *,
        project_id: str | None = None,
    ) -> dict[MemoryScope, tuple[MemoryChange, ...]]:
        backend, owner_id = self._history_owner(agent_id, project_id)
        return backend.compare(workspace, owner_id, from_id, to_id)

    def recorded_revisions(
        self, agent_id: str | None = None, *, project_id: str | None = None
    ) -> list[MemoryRevision]:
        backend, owner_id = self._history_owner(agent_id, project_id)
        return backend.recorded_revisions(owner_id)

    def check_revert(
        self,
        workspace: Path,
        revision_ids: Sequence[int],
        *,
        writer: MemoryWriter,
        strict: bool = False,
        related: Collection[int] = (),
    ) -> tuple[MemoryScope, ...]:
        backend = self._project_backend if writer.project_id is not None else self._backend
        return backend.check_revert(
            workspace, revision_ids, writer=writer, strict=strict, related=related
        )

    def revert(
        self,
        workspace: Path,
        revision_ids: Sequence[int],
        *,
        writer: MemoryWriter,
        strict: bool = False,
        related: Collection[int] = (),
    ) -> MemoryRevertResult:
        backend = self._project_backend if writer.project_id is not None else self._backend
        return backend.revert(
            workspace, revision_ids, writer=writer, strict=strict, related=related
        )

    def resume_compensation(
        self,
        workspace: Path,
        *,
        writer: MemoryWriter,
        related: Collection[int],
        check_only: bool = False,
    ) -> bool:
        """Finish a pending compensation whose original Run and lineage match."""
        backend = self._project_backend if writer.project_id is not None else self._backend
        return backend.resume_compensation(
            workspace, writer=writer, related=related, check_only=check_only
        )

    def scope_usage(self, workspace: Path, scope: MemoryScope) -> tuple[int, int]:
        return self._scope_backend(scope).scope_usage(workspace, scope)

    def render_scopes(self, workspace: Path, scopes: Sequence[MemoryScope]) -> str:
        return self.render_scopes_with_count(workspace, scopes)[0]

    def render_scopes_with_count(
        self, workspace: Path, scopes: Sequence[MemoryScope]
    ) -> tuple[str, int]:
        return self._backend.render_scopes_with_count(workspace, scopes)

    def read_prompt_files(
        self,
        workspace: Path,
        mode: MemoryPromptMode,
        *,
        memory_tool: str | None,
        on_read: Callable[[FileRead], None] | None = None,
    ) -> str:
        return self._backend.read_prompt_files(
            workspace, mode, memory_tool=memory_tool, on_read=on_read
        )

    def read_prompt_scopes(
        self,
        workspace: Path,
        scopes: Sequence[MemoryScope],
        *,
        memory_tool: str | None,
        on_read: Callable[[FileRead], None] | None = None,
        strict: bool = False,
    ) -> str:
        return self._backend.read_prompt_scopes(
            workspace, scopes, memory_tool=memory_tool, on_read=on_read, strict=strict
        )


class _MemoryFileReader(Protocol):
    """The one method :func:`read_memory_files` needs from a memory provider."""

    def read_prompt_files(
        self,
        workspace: Path,
        mode: MemoryPromptMode,
        *,
        memory_tool: str | None,
        on_read: Callable[[FileRead], None] | None = None,
    ) -> str:
        """Return the rendered pinned-memory entries for a mode."""
        ...


def read_memory_files(
    workspace: Path,
    mode: MemoryPromptMode,
    *,
    provider: _MemoryFileReader,
    memory_tool: str | None,
    on_read: Callable[[FileRead], None] | None = None,
) -> str:
    """Render the embedded ``{generated:memory_files}`` text for one agent/mode.

    The single entry point the ``memory_files`` producer wraps: only the rendered
    pinned-memory entries (each scope's heading label plus its ``- `` bullets, no
    guidance, no ``<memory>`` wrapper), ``""`` only when the mode is ``off`` — a mode
    that selects scopes always renders them, an empty scope via its placeholder. Kept
    in the memory domain so the producer the manager registers stays a thin closure;
    *provider* is the manager's memory provider (a :class:`MemoryService` or any stub
    exposing ``read_prompt_files``). *memory_tool* is the name under which the Agent
    can call the memory Tool, or ``None``; see
    :meth:`FilePinnedMemoryBackend.read_prompt_files`.
    """
    return provider.read_prompt_files(
        Path(workspace), mode, memory_tool=memory_tool, on_read=on_read
    )


def memory_block_definition() -> BlockDefinition:
    """Return the ``memory:guidance`` block declaration (D6).

    The memory domain ships its own block: a static, editable ``text`` block whose
    default text is the guidance prose wrapped in ``<memory>`` with an embedded
    ``{generated:memory_files}`` marker (one sortable unit, D2). Owner ``memory``
    drives gate 2, so the block — guidance included — renders whenever the memory
    tool is enabled, even with empty/absent files (the D5 empty-memory fix). The
    file contents are supplied by the ``memory_files`` producer (see
    :func:`read_memory_files`), which the runtime registers on the manager.

    Imported lazily so the memory domain carries no import-time dependency on the
    prompts package (which depends back on memory through the tool-availability
    seam); the factory runs only at block collection, never at module import.
    """
    from core.prompts.blocks import BLOCK_KIND_TEXT, BlockDefinition

    default_text = _MEMORY_BLOCK_TEMPLATE.format(
        guidance=_MEMORY_GUIDANCE,
        producer=MEMORY_FILES_PRODUCER_NAME,
    )
    return BlockDefinition(
        id=MEMORY_BLOCK_ID,
        owner=MEMORY_BLOCK_OWNER,
        kind=BLOCK_KIND_TEXT,
        default_text=default_text,
    )


__all__ = [
    "DEFAULT_MEMORY_PROMPT_MODE",
    "FilePinnedMemoryBackend",
    "MEMORY_BLOCK_ID",
    "MEMORY_BLOCK_OWNER",
    "MEMORY_FILES",
    "MEMORY_FILES_PRODUCER_NAME",
    "MEMORY_PROMPT_MODES",
    "MEMORY_PROMPT_MODE_AGENT",
    "MEMORY_PROMPT_MODE_AGENT_USER",
    "MEMORY_PROMPT_MODE_OFF",
    "MEMORY_PROMPT_MODE_SCOPES",
    "MEMORY_SCOPES",
    "MEMORY_SCOPE_LABELS",
    "MemoryBudgetError",
    "MemoryEntry",
    "MemoryError",
    "MemoryFileError",
    "MemoryImportResult",
    "MemoryInputError",
    "MemoryMatchError",
    "MemoryPromptMode",
    "MemoryRevertConflict",
    "MemoryRevertError",
    "MemoryRevertIncompleteError",
    "MemoryRevertResult",
    "MemoryScope",
    "MemoryTextChange",
    "MemoryWriter",
    "match_memory_entries",
    "validate_memory_prompt_mode",
    "validate_memory_scope",
]
