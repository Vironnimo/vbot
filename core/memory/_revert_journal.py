"""One pending Memory revert beside its owner's append-only history."""

from __future__ import annotations

import json
import stat
from base64 import b64decode, b64encode
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from core.memory._definitions import (
    _MAX_FILE_BYTES,
    MemoryError,
    MemoryScope,
    MemoryWriter,
    validate_memory_scope,
)
from core.utils.atomic import atomic_write_bytes, sync_directory
from core.utils.file_status import is_link_status, stat_or_none
from core.utils.ids import is_safe_id

_MAX_JOURNAL_BYTES = 2 * 1024 * 1024
MUTATION_PENDING = (
    "Nothing was changed. A Memory undo is pending. "
    "Ask the user to retry the undo before editing Memory."
)

type FileIdentity = tuple[int, int, int, int]
type WorkspaceIdentity = tuple[int, int]


@dataclass(frozen=True)
class RevertScope:
    scope: MemoryScope
    original: bytes | None
    identity: FileIdentity | None
    entries: tuple[str, ...]
    revisions: tuple[int, ...]


@dataclass(frozen=True)
class RevertIntent:
    transaction: str
    workspace: WorkspaceIdentity | None
    history_head: int
    revision_ids: tuple[int, ...]
    writer: MemoryWriter
    scopes: tuple[RevertScope, ...]
    # None means the scope writes may have started. A tuple is the set of
    # writes to record after the file update or its compensation has settled.
    recorded_scopes: tuple[MemoryScope, ...] | None = None
    history_length: int | None = None


def pending(path: Path) -> bool:
    """Probe a journal without reading its contents, refusing uncertain absence."""
    try:
        return stat_or_none(path, follow_symlinks=False) is not None
    except OSError as error:
        raise MemoryError(MUTATION_PENDING) from error


def read_intent(path: Path) -> RevertIntent | None:
    try:
        status = stat_or_none(path, follow_symlinks=False)
        if status is None:
            return None
        if is_link_status(status) or not stat.S_ISREG(status.st_mode):
            raise ValueError("expected a regular file")
        with path.open("rb") as handle:
            raw = handle.read(_MAX_JOURNAL_BYTES + 1)
        if len(raw) > _MAX_JOURNAL_BYTES:
            raise ValueError("intent exceeds its size limit")
        data = json.loads(raw)
        if type(data["format_version"]) is not int or data["format_version"] != 1:
            raise ValueError("unsupported format version")
        transaction = data["transaction"]
        if not is_safe_id(transaction) or not transaction.startswith("memrev_"):
            raise ValueError("invalid transaction")
        revision_ids = _revision_ids(data["revision_ids"])
        scopes = tuple(_read_scope(item) for item in _list(data["scopes"]))
        scope_names = tuple(item.scope for item in scopes)
        if not 1 <= len(scopes) <= 2 or len(set(scope_names)) != len(scopes):
            raise ValueError("invalid scopes")
        if any(not set(item.revisions) <= set(revision_ids) for item in scopes):
            raise ValueError("scope names an unknown revision")
        recorded = data["recorded_scopes"]
        if recorded is not None:
            recorded = tuple(validate_memory_scope(item) for item in _list(recorded))
            if tuple(scope for scope in scope_names if scope in recorded) != recorded:
                raise ValueError("invalid recorded scopes")
        return RevertIntent(
            transaction=transaction,
            workspace=_workspace_identity(data["workspace"]),
            history_head=_number(data["history_head"]),
            history_length=_number(data["history_length"])
            if data.get("history_length") is not None
            else None,
            revision_ids=revision_ids,
            writer=_read_writer(data["writer"]),
            scopes=scopes,
            recorded_scopes=recorded,
        )
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
        raise MemoryError(
            "The pending Memory undo could not be read. Inspect the Memory undo journal."
        ) from error


def write_intent(path: Path, intent: RevertIntent, *, new: bool = False) -> None:
    scopes = [
        {
            **asdict(item),
            "original": None if item.original is None else b64encode(item.original).decode("ascii"),
        }
        for item in intent.scopes
    ]
    data = {"format_version": 1, **asdict(intent), "scopes": scopes}
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    if len(raw) > _MAX_JOURNAL_BYTES:
        raise MemoryError("The Memory undo exceeds the journal size limit.")
    try:
        atomic_write_bytes(path, raw, owner_only=True, replace_existing=not new)
    except OSError as error:
        raise MemoryError("The Memory undo journal could not be written.") from error


def retire_intent(path: Path) -> None:
    try:
        path.unlink()
        sync_directory(path.parent)
    except OSError as error:
        raise MemoryError("The Memory undo journal could not be retired.") from error


def _read_scope(data: dict[str, Any]) -> RevertScope:
    original = None if data["original"] is None else b64decode(data["original"], validate=True)
    identity = data["identity"]
    if identity is not None:
        device, inode, size, modified = (_number(item) for item in _list(identity))
        identity = (device, inode, size, modified)
    if (original is None) != (identity is None):
        raise ValueError("missing file identity")
    if original is not None and len(original) > _MAX_FILE_BYTES:
        raise ValueError("original Memory exceeds its size limit")
    entries = tuple(_text(item) for item in _list(data["entries"]))
    return RevertScope(
        validate_memory_scope(data["scope"]),
        original,
        identity,
        entries,
        _revision_ids(data["revisions"]),
    )


def _read_writer(data: dict[str, Any]) -> MemoryWriter:
    if not isinstance(data, dict):
        raise ValueError("invalid writer")
    values = {key: _text(value) for key, value in data.items() if value is not None}
    return MemoryWriter(**values)


def _workspace_identity(value: Any) -> WorkspaceIdentity | None:
    if value is None:
        return None
    device, inode = (_number(item) for item in _list(value))
    return device, inode


def _revision_ids(value: Any) -> tuple[int, ...]:
    ids = tuple(_number(item) for item in _list(value))
    if not ids or min(ids) < 1 or len(ids) != len(set(ids)):
        raise ValueError("invalid revision ids")
    return ids


def _number(value: Any) -> int:
    if type(value) is not int:
        raise ValueError("expected an integer")
    return value


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("expected text")
    value.encode("utf-8")
    return value


def _list(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError("expected a list")
    return value
