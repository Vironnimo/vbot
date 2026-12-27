"""Block-model System Prompt persistence: ``layout.json`` + per-block overrides.

A :class:`PromptBlockStore` owns the β-persistence half of the block model
(D3/D4/T1 in ``stuff/HANDOFF-system-prompt-architecture.md``): per scope it
persists an ordered ``layout.json`` plus thin per-block text overrides under
``blocks/<namespace>/<slug>.md``. It sits beside
:class:`core.storage.prompt_fragments.PromptFragmentStore` and shares its
data-dir / agent-scope / atomic-write idioms; ``StorageManager`` owns one
instance and delegates its block methods here.

Scope vocabulary: ``None`` is the default scope (rooted at ``<data_dir>/prompts``);
a non-empty agent-id string is that agent's scope (rooted at
``<data_dir>/agents/<agent-id>/prompts``). The block id ``<namespace>:<slug>``
maps to ``blocks/<namespace>/<slug>.md`` — the colon never reaches the disk
(Windows-safe), the namespace is a fixed closed set, and the slug is validated
with the canonical agent-id rule. This module is the single id-to-path writer;
unsafe ids, slugs, and namespaces are rejected with :class:`StorageError`, never
sanitized into a path. An override file belongs to the id whose slug spells its name
exactly: on a case-insensitive filesystem a case variant such as ``notes`` for a
stored ``Notes.md`` reads as absent, is refused on write, and never removes the file.

This store carries **no** owner default text: a missing override file reads as
``None`` and the definition layer (Phase 1/3) supplies the default. A dynamic
block has no override path at all — the store never invents one.

``layout.json`` is a versioned JSON document ``{"format_version": 1, "entries":
[...]}``. A layout that fails to load reads as empty and is never overwritten by
an edit; only an explicit layout reset replaces it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from functools import lru_cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from core.config_validation import (
    JsonConfigValidationError,
    JsonDiagnostic,
    JsonValidationReport,
    add_error,
    child_path,
    decode_json_document,
    validate_json_file,
    validate_non_empty_string,
)
from core.json_documents import (
    JsonDocumentFormat,
    JsonDocumentWriteError,
    json_document,
    json_list,
    json_object,
    strip_unknown_fields,
    validate_collection_root,
    warn_unknown_fields,
    write_json_document,
)
from core.prompts import LayoutEntry, load_bundled_default_layout
from core.settings import is_valid_agent_id
from core.storage.errors import StorageError
from core.storage.prompt_reads import missing_prompt_file, read_prompt_text
from core.utils.atomic import atomic_write_text, read_replaced_text
from core.utils.file_status import exists_strict
from core.utils.ids import has_id_entry

# The block-id source prefixes that may appear on disk as a ``blocks/<namespace>``
# subfolder. A fixed closed set (D3): an unknown namespace is invalid storage
# data, not something to coerce into a path. ``memory`` ships as a core block
# under the ``memory:`` source (see ``core/prompts/blocks.py`` ``parse_block_source``).
BLOCK_NAMESPACES = frozenset({"core", "tool", "extension", "user", "memory"})

# Subfolder under a scope root that holds the per-block override files.
BLOCKS_DIRNAME = "blocks"
# The ordered layout file name, written per scope beside ``blocks/``.
LAYOUT_FILENAME = "layout.json"
# Override files are plain Markdown text bodies.
OVERRIDE_SUFFIX = ".md"

LAYOUT_FORMAT_VERSION = 1
LAYOUT_ENTRY_SHAPE = json_object({"id", "enabled", "source"})
LAYOUT_SHAPE = json_document({"entries"}, {"entries": json_list(LAYOUT_ENTRY_SHAPE, key="id")})
_LAYOUT_RESET_HINT = "Reset the layout of this prompt scope to replace it."

_LOGGER = logging.getLogger("vbot.storage")


def validate_prompt_layout_file(layout_path: str | Path) -> JsonValidationReport:
    """Validate one optional persisted prompt ``layout.json`` without consuming it."""
    return validate_json_file(layout_path, validate_prompt_layout_data, missing_ok=True)


def validate_prompt_layout_data(data: Any) -> list[JsonDiagnostic]:
    """Validate a decoded raw prompt layout document.

    ``enabled`` defaults to ``True`` and ``source`` to none, so an entry needs only
    its block ``id``.
    """
    diagnostics: list[JsonDiagnostic] = []
    entries = validate_collection_root(
        diagnostics,
        data,
        version=LAYOUT_FORMAT_VERSION,
        shape=LAYOUT_SHAPE,
        collection="entries",
        label="layout field",
    )
    for index, entry in enumerate(entries or []):
        entry_path = f"$.entries[{index}]"
        if not isinstance(entry, dict):
            add_error(diagnostics, entry_path, "must be an object")
            continue
        warn_unknown_fields(
            diagnostics, entry_path, entry, LAYOUT_ENTRY_SHAPE, label="layout entry field"
        )
        block_id = entry.get("id")
        id_path = child_path(entry_path, "id")
        validate_non_empty_string(diagnostics, id_path, block_id, required=True)
        # A user: entry declares a block with its own override path. Unknown
        # contributor ids can stay inert until their owner is present.
        if (
            isinstance(block_id, str)
            and block_id.startswith("user:")
            and not is_valid_agent_id(block_id.removeprefix("user:"))
        ):
            add_error(diagnostics, id_path, "invalid custom block slug")
        if "enabled" in entry and not isinstance(entry["enabled"], bool):
            add_error(diagnostics, child_path(entry_path, "enabled"), "must be a boolean")
        source = entry.get("source")
        if source is not None and not isinstance(source, str):
            add_error(diagnostics, child_path(entry_path, "source"), "must be a string or null")
    return diagnostics


LAYOUT_FORMAT = JsonDocumentFormat(
    name="Prompt layout",
    version=LAYOUT_FORMAT_VERSION,
    shape=LAYOUT_SHAPE,
    validate=validate_prompt_layout_data,
    sort_keys=True,
)


@lru_cache(maxsize=128)
def _parse_layout(text: str) -> tuple[LayoutEntry, ...]:
    data = decode_json_document(text)
    errors = [issue for issue in validate_prompt_layout_data(data) if issue.severity == "error"]
    if errors:
        raise JsonConfigValidationError(
            "; ".join(f"{issue.path}: {issue.message}" for issue in errors),
            diagnostics=tuple(errors),
        )
    modeled = strip_unknown_fields(data, LAYOUT_SHAPE)
    return tuple(
        LayoutEntry(id=entry["id"], enabled=entry.get("enabled", True), source=entry.get("source"))
        for entry in modeled["entries"]
    )


class PromptBlockStore:
    """Owns ``layout.json`` and per-block override I/O for the data directory.

    Every write is atomic (staged under ``<data_dir>/artifacts/temp/atomic`` then
    replaced with ``os.replace``); every id is validated before a path is built.
    The store is the only place that turns a block id into a filesystem path.
    """

    def __init__(
        self,
        *,
        data_dir: Path,
        ensure_directories: Callable[[], None],
    ) -> None:
        self._data_dir = data_dir
        self._ensure_directories = ensure_directories

    # -- Scope roots --------------------------------------------------------

    @property
    def prompts_dir(self) -> Path:
        """Default-scope prompts directory (``<data_dir>/prompts``)."""

        return self._data_dir / "prompts"

    def agent_prompts_dir(self, agent_id: str) -> Path:
        """Agent-scope prompts directory (``<data_dir>/agents/<id>/prompts``)."""

        safe_agent_id = self._validate_agent_id(agent_id)
        return self._data_dir / "agents" / safe_agent_id / "prompts"

    def scope_root(self, scope: str | None) -> Path:
        """Resolve a scope token to its prompts directory.

        ``None`` is the default scope; a non-empty string is an agent id and
        resolves to that agent's scope. The agent id is validated here, so an
        unsafe id is rejected before any path is built.
        """

        if scope is None:
            return self.prompts_dir
        return self.agent_prompts_dir(scope)

    def layout_path(self, scope: str | None) -> Path:
        """Return the ``layout.json`` path for a scope."""

        return self.scope_root(scope) / LAYOUT_FILENAME

    def block_override_path(self, scope: str | None, block_id: str) -> Path:
        """Map a block id to its override ``.md`` path under a scope.

        The single id-to-path mapping: validates the namespace and slug, then
        joins ``blocks/<namespace>/<slug>.md`` under the scope root. The colon
        in the id never reaches the path.
        """

        namespace, slug = self._split_block_id(block_id)
        return self.scope_root(scope) / BLOCKS_DIRNAME / namespace / f"{slug}{OVERRIDE_SUFFIX}"

    # -- Layout I/O ---------------------------------------------------------

    def read_layout(self, scope: str | None) -> list[LayoutEntry]:
        """Read a scope's ordered layout, or ``[]`` when none is written yet.

        A missing ``layout.json``, or one that fails to load, reads as empty — the
        scope owns no order, so Phase 1 defaults every block in at its definition
        rank. Each entry becomes a :class:`LayoutEntry`; ``enabled`` defaults to
        ``True`` and a missing ``source`` is left ``None`` (Phase 1 re-derives it
        from the definition). Unknown fields are left out.
        """

        layout_path = self.layout_path(scope)
        try:
            if missing_prompt_file(layout_path):
                return []
            return list(_parse_layout(read_replaced_text(layout_path)))
        except FileNotFoundError, NotADirectoryError:
            return []
        except (ValueError, RecursionError, OSError) as exc:
            _LOGGER.warning("Ignoring prompt layout that failed to load (%s): %s", layout_path, exc)
            return []

    def write_layout(
        self,
        scope: str | None,
        entries: Sequence[LayoutEntry],
        *,
        reset: bool = False,
    ) -> Path:
        """Atomically write a scope's ordered layout to ``layout.json``.

        Writes the entries verbatim, in order — pruning is a separate caller
        decision (see :meth:`prune_layout`). Each entry is ``{"id", "enabled",
        "source"}``; ``source`` is omitted when the entry does not carry one.
        Unknown fields of the file on disk are kept. A layout that fails to load
        is never overwritten (:class:`StorageError`) unless ``reset`` replaces it.
        """

        target_path = self.layout_path(scope)
        self._persist_layout(target_path, entries, reset=reset)
        return target_path

    def _persist_layout(
        self,
        target_path: Path,
        entries: Sequence[LayoutEntry] | None,
        *,
        reset: bool = False,
        replace_existing: bool = True,
    ) -> bool:
        """Return False when another entry already owns a layout being seeded."""
        try:
            if not replace_existing and exists_strict(target_path, follow_symlinks=False):
                return False
            if entries is None:
                entries = self._default_layout_for_seed()
            self._ensure_directories()
            body = {"entries": [self._serialize_layout_entry(entry) for entry in entries]}
            write_json_document(
                target_path,
                body,
                LAYOUT_FORMAT,
                data_dir=self._data_dir,
                reset=reset,
                replace_existing=replace_existing,
            )
        except JsonDocumentWriteError as exc:
            raise StorageError(f"{exc} {_LAYOUT_RESET_HINT}") from exc
        except OSError as exc:
            if (
                not replace_existing
                and isinstance(exc, FileExistsError)
                and exc.filename2 == str(target_path)
            ):
                return False
            raise StorageError(f"Cannot write layout {target_path}: {exc}") from exc
        return True

    def _default_layout_for_seed(self) -> Sequence[LayoutEntry]:
        # Unlike rendering, this fallback would persist even after a read failure ends.
        path = self.layout_path(None)
        try:
            if exists_strict(path, follow_symlinks=False):
                saved = _parse_layout(read_replaced_text(path))
                if saved:
                    return saved
        except (OSError, ValueError, RecursionError) as exc:
            raise StorageError(f"Cannot seed Agent prompt layout from {path}: {exc}") from exc
        return load_bundled_default_layout()

    def prune_layout(
        self,
        scope: str | None,
        entries: Sequence[LayoutEntry],
        known_ids: frozenset[str] | set[str],
    ) -> Path:
        """Write a scope's layout keeping only entries with a live definition.

        Inert pruning (D4): an entry whose id is not in *known_ids* (its
        contributor is gone) is omitted on this next write, never an error. The
        surviving entries keep their order and flags. The caller supplies the
        current definition id set; new entries it wants to add must already be in
        *entries*.
        """

        live_entries = [entry for entry in entries if entry.id in known_ids]
        return self.write_layout(scope, live_entries)

    def seed_agent_layout(
        self,
        agent_id: str,
        default_layout: Sequence[LayoutEntry] | None = None,
        *,
        overwrite: bool = False,
    ) -> Path | None:
        """Seed an agent scope's ``layout.json`` from the default layout (D4).

        On ``custom_system_prompt_enabled`` activation the agent's scope owns its
        own order + on/off, seeded once from the current effective default layout
        and independent afterwards. Mirrors ``copy_agent_prompt_fragments``: an
        existing agent ``layout.json`` is preserved unless ``overwrite`` is true
        (returns ``None`` when it preserves an existing file). Text overrides are
        **not** copied — the agent inherits block text until it overrides it.
        """

        target_path = self.layout_path(agent_id)
        if not self._persist_layout(target_path, default_layout, replace_existing=overwrite):
            return None
        return target_path

    # -- Per-block override I/O ---------------------------------------------

    def read_block_override(self, scope: str | None, block_id: str) -> str | None:
        """Read a block's text override in a scope, or ``None`` when absent.

        ``None`` means the scope does not override this block, so the cascade
        falls back to the next layer (default scope, then the owner default from
        the definition). A dynamic block has no override file by design.
        """

        override_path = self.block_override_path(scope, block_id)
        if missing_prompt_file(override_path.parent.parent) or missing_prompt_file(override_path):
            return None
        if not self._is_stored_exactly(override_path):
            return None

        try:
            return read_prompt_text(override_path)
        except (OSError, UnicodeError) as exc:
            raise StorageError(f"Cannot read block override {override_path}: {exc}") from exc

    def write_block_override(self, scope: str | None, block_id: str, content: str) -> Path:
        """Atomically write a block's text override in a scope.

        Creates the ``blocks/<namespace>/`` subfolder on demand and writes the
        body (UTF-8). For a ``user:<slug>`` custom block this is the file half of
        its existence (T1); the layout entry half is a separate call.
        """

        target_path = self.block_override_path(scope, block_id)
        if self._exists(target_path) and not self._is_stored_exactly(target_path):
            raise StorageError(
                f"Block override {target_path.name} would replace the file of a block whose "
                "id differs only by case"
            )
        self._ensure_directories()
        try:
            atomic_write_text(target_path, content, data_dir=self._data_dir)
        except OSError as exc:
            raise StorageError(f"Cannot write block override {target_path}: {exc}") from exc

        return target_path

    def remove_block_override(self, scope: str | None, block_id: str) -> bool:
        """Remove a block's text override in a scope.

        Returns whether a file existed. Removing a missing override is a no-op
        (returns ``False``) — resetting an inherited block or removing a custom
        block twice must not error.
        """

        override_path = self.block_override_path(scope, block_id)
        if not self._is_stored_exactly(override_path):
            return False
        try:
            override_path.unlink()
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise StorageError(f"Cannot remove block override {override_path}: {exc}") from exc
        return True

    # -- Validation & id-to-path mapping ------------------------------------

    @staticmethod
    def _exists(path: Path) -> bool:
        """Whether an override file exists; one that cannot be checked is an error."""

        try:
            return exists_strict(path, follow_symlinks=False)
        except OSError as exc:
            raise StorageError(f"Cannot inspect block override {path}: {exc}") from exc

    @staticmethod
    def _is_stored_exactly(path: Path) -> bool:
        """Whether a file is stored under exactly ``path``'s spelling.

        A case-insensitive filesystem opens ``Notes.md`` for ``notes.md``; that file
        belongs to the block spelled ``Notes``, so a case variant finds nothing.
        """

        if not PromptBlockStore._exists(path):
            return False
        try:
            return has_id_entry(path.parent, path.name)
        except OSError as exc:
            raise StorageError(f"Cannot inspect block override {path}: {exc}") from exc

    @staticmethod
    def _split_block_id(block_id: str) -> tuple[str, str]:
        """Split a block id into ``(namespace, slug)`` with full validation.

        The single id parser: the namespace is the text before the first ``:``
        and must be in the closed :data:`BLOCK_NAMESPACES` set; the slug is the
        remainder and must pass the canonical agent-id rule. Path traversal,
        absolute paths, and separators of either POSIX or Windows flavor all fail
        the agent-id rule and are rejected with :class:`StorageError`.
        """

        if not isinstance(block_id, str):
            raise StorageError(f"Block id must be a string: {block_id!r}")

        namespace, separator, slug = block_id.partition(":")
        if not separator:
            raise StorageError(f"Block id is missing a source prefix: {block_id}")
        if namespace not in BLOCK_NAMESPACES:
            raise StorageError(f"Unknown block namespace: {block_id}")
        if not is_valid_agent_id(slug):
            raise StorageError(f"Unsafe block slug: {block_id}")

        # Defense in depth on top of the slug rule: the slug must be a bare path
        # component under both path flavors, so a separator/drive that somehow
        # slipped the agent-id rule still cannot escape the namespace folder.
        if (
            PurePosixPath(slug).name != slug
            or PurePosixPath(slug).is_absolute()
            or PureWindowsPath(slug).name != slug
            or PureWindowsPath(slug).is_absolute()
        ):
            raise StorageError(f"Unsafe block slug: {block_id}")

        return namespace, slug

    @staticmethod
    def _validate_agent_id(agent_id: str) -> str:
        if not is_valid_agent_id(agent_id):
            raise StorageError(f"Unsafe agent id: {agent_id}")
        return agent_id

    @staticmethod
    def _serialize_layout_entry(entry: LayoutEntry) -> dict[str, object]:
        record: dict[str, object] = {"id": entry.id, "enabled": entry.enabled}
        if entry.source is not None:
            record["source"] = entry.source
        return record
