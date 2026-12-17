"""Durable operator-surface state for interactive Terminal Sessions.

Owns the two persisted files under the data directory — user groups
(``groups.json``) and the manual launch history (``launch-history.json``) —
including their document parsing, the live in-memory group collection, and the
newest-first launch-history bookkeeping. An invalid entry is skipped, kept
verbatim on disk, and reported by ``doctor config``; only a document root that
cannot be read makes the whole file unusable. Process/PTY lifecycle and session
state stay in :mod:`core.tools.terminal_manager`; this module never touches
adapters, renderers, or sessions.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from core.config_validation import (
    JsonDiagnostic,
    JsonValidationReport,
    add_error,
    load_validated_json_file,
    validate_json_file,
)
from core.json_documents import (
    JsonDocumentFormat,
    JsonDocumentWriteError,
    JsonShape,
    has_retained_id,
    json_document,
    json_list,
    json_object,
    strip_unknown_fields,
    validate_collection_root,
    validate_unique_ids,
    warn_unknown_fields,
    write_json_document,
)
from core.utils.logging import get_logger
from core.utils.workers import OrderedWorker

_LOGGER = get_logger("tools.terminal_store")
_OPERATOR_WRITER = OrderedWorker(name="terminal_operator")

TERMINAL_LAUNCH_HISTORY_FORMAT_VERSION = 1
TERMINAL_LAUNCH_HISTORY_MAX_ENTRIES = 50
TERMINAL_GROUPS_FORMAT_VERSION = 1
TERMINAL_GROUP_NAME_MAX_CHARS = 80
# The operator's own terminals: started by the operator and held by no Agent.
TERMINAL_MANUAL_GROUP_ID = "auto:manual"

_LAUNCH_HISTORY_ENTRY_FIELDS = frozenset(
    ("id", "command", "args", "workdir", "used_at", "computer_id")
)
_GROUP_FIELDS = frozenset(("id", "name", "order", "created_at"))
LAUNCH_HISTORY_ENTRY_SHAPE = json_object(_LAUNCH_HISTORY_ENTRY_FIELDS)
GROUP_SHAPE = json_object(_GROUP_FIELDS)
LAUNCH_HISTORY_SHAPE = json_document(
    {"entries"}, {"entries": json_list(LAUNCH_HISTORY_ENTRY_SHAPE, key="id", retains_rejected=True)}
)
GROUPS_SHAPE = json_document(
    {"groups"}, {"groups": json_list(GROUP_SHAPE, key="id", retains_rejected=True)}
)


@dataclass(frozen=True, slots=True)
class ParsedEntries[Entry]:
    """The entries of one Terminal document: parsed ones, and invalid ones verbatim."""

    valid: list[Entry] = field(default_factory=list)
    invalid: list[Any] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class TerminalLaunchHistoryEntry:
    """One durable, most-recently-used manual Terminal launch."""

    id: str
    command: str | None
    arguments: tuple[str, ...]
    workdir: str | None
    used_at: datetime
    computer_id: str = "server"


@dataclass(slots=True)
class TerminalGroup:
    """One durable user view: a named place the operator pins Terminals to.

    It persists and stays when empty; the catalog synthesizes the other views.
    """

    group_id: str
    name: str
    order: list[str]
    created_at: datetime


def validate_group_name(name: str) -> str:
    """Return the trimmed group name or raise ``ValueError`` on invalid input."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Terminal group name must not be empty")
    if len(name.strip()) > TERMINAL_GROUP_NAME_MAX_CHARS:
        raise ValueError(
            f"Terminal group name must be at most {TERMINAL_GROUP_NAME_MAX_CHARS} characters"
        )
    return name.strip()


def launch_history_document(entries: Sequence[TerminalLaunchHistoryEntry]) -> list[dict[str, Any]]:
    """Serialize entries into the one shape shared by the file document and RPC."""
    return [
        {
            "id": entry.id,
            "command": entry.command,
            "args": list(entry.arguments),
            "workdir": entry.workdir,
            "used_at": entry.used_at.isoformat(),
            **({"computer_id": entry.computer_id} if entry.computer_id != "server" else {}),
        }
        for entry in entries
    ]


def launch_history_id(
    command: str | None,
    arguments: Sequence[str],
    workdir: str | None,
    computer_id: str = "server",
) -> str:
    """Return the stable content id that deduplicates identical launches."""
    encoded = json.dumps(
        {
            "command": command,
            "args": list(arguments),
            "workdir": workdir,
            **({"computer_id": computer_id} if computer_id != "server" else {}),
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def parse_launch_history(document: Any) -> ParsedEntries[TerminalLaunchHistoryEntry]:
    """Parse a launch-history document entry by entry.

    Unknown fields are ignored. An invalid or duplicated entry is returned
    verbatim in ``invalid``; a document root that cannot be read raises
    ``ValueError``.
    """
    entries = _document_entries(
        document,
        TERMINAL_LAUNCH_HISTORY_FORMAT_VERSION,
        LAUNCH_HISTORY_SHAPE,
        "entries",
        "launch history",
    )
    return _parse_entries(entries, _parse_launch_history_entry)


def parse_groups(document: Any) -> ParsedEntries[TerminalGroup]:
    """Parse a user-groups document entry by entry.

    Unknown fields are ignored. An invalid or duplicated group is returned
    verbatim in ``invalid``; a document root that cannot be read raises
    ``ValueError``.
    """
    entries = _document_entries(
        document, TERMINAL_GROUPS_FORMAT_VERSION, GROUPS_SHAPE, "groups", "groups"
    )
    return _parse_entries(entries, _parse_group)


def _parse_entries[Entry](
    entries: list[Any], parse: Callable[[Any], Entry]
) -> ParsedEntries[Entry]:
    parsed: ParsedEntries[Entry] = ParsedEntries()
    seen_ids: set[str] = set()
    for raw_entry in entries:
        try:
            entry = parse(raw_entry)
        except ValueError:
            parsed.invalid.append(raw_entry)
            continue
        entry_id = _entry_id(entry)
        if entry_id in seen_ids:
            parsed.invalid.append(raw_entry)
            continue
        seen_ids.add(entry_id)
        parsed.valid.append(entry)
    return parsed


def _entry_id(entry: object) -> str:
    if isinstance(entry, TerminalGroup):
        return entry.group_id
    assert isinstance(entry, TerminalLaunchHistoryEntry)
    return entry.id


def _parse_launch_history_entry(raw_entry: Any) -> TerminalLaunchHistoryEntry:
    """Parse the modeled fields of one launch-history entry or raise ``ValueError``."""
    if not isinstance(raw_entry, dict):
        raise ValueError("Terminal launch history entry must be an object")
    modeled = strip_unknown_fields(raw_entry, LAUNCH_HISTORY_ENTRY_SHAPE)
    if set(modeled) - {"computer_id"} != _LAUNCH_HISTORY_ENTRY_FIELDS - {"computer_id"}:
        raise ValueError("Terminal launch history entry shape is invalid")
    entry_id = modeled["id"]
    command = modeled["command"]
    arguments = modeled["args"]
    workdir = modeled["workdir"]
    computer_id = modeled.get("computer_id", "server")
    if not isinstance(computer_id, str) or not computer_id:
        raise ValueError("Terminal launch history computer is invalid")
    if not isinstance(entry_id, str) or not entry_id:
        raise ValueError("Terminal launch history id is invalid")
    if command is not None and (not isinstance(command, str) or not command):
        raise ValueError("Terminal launch history command is invalid")
    if not isinstance(arguments, list) or any(not isinstance(item, str) for item in arguments):
        raise ValueError("Terminal launch history arguments are invalid")
    if workdir is not None and (not isinstance(workdir, str) or not workdir):
        raise ValueError("Terminal launch history workdir is invalid")
    if entry_id != launch_history_id(command, arguments, workdir, computer_id):
        raise ValueError("Terminal launch history id does not match its configuration")
    return TerminalLaunchHistoryEntry(
        id=entry_id,
        command=command,
        arguments=tuple(arguments),
        workdir=workdir,
        used_at=_parse_utc_timestamp(modeled["used_at"], what="launch history"),
        computer_id=computer_id,
    )


def _parse_group(raw_group: Any) -> TerminalGroup:
    """Parse the modeled fields of one user group or raise ``ValueError``."""
    if not isinstance(raw_group, dict):
        raise ValueError("Terminal group must be an object")
    modeled = strip_unknown_fields(raw_group, GROUP_SHAPE)
    if set(modeled) != _GROUP_FIELDS:
        raise ValueError("Terminal group shape is invalid")
    group_id = modeled["id"]
    name = modeled["name"]
    order = modeled["order"]
    if not isinstance(group_id, str) or not group_id:
        raise ValueError("Terminal group id is invalid")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Terminal group name is invalid")
    if not isinstance(order, list) or any(not isinstance(item, str) or not item for item in order):
        raise ValueError("Terminal group order is invalid")
    return TerminalGroup(
        group_id=group_id,
        name=name.strip(),
        order=list(order),
        created_at=_parse_utc_timestamp(modeled["created_at"], what="group"),
    )


def validate_terminal_launch_history_file(path: str | Path) -> JsonValidationReport:
    """Validate the optional persisted Terminal launch history without consuming it."""
    return validate_json_file(path, _validate_launch_history_document, missing_ok=True)


def validate_terminal_groups_file(path: str | Path) -> JsonValidationReport:
    """Validate the optional persisted Terminal groups without consuming it."""
    return validate_json_file(path, _validate_groups_document, missing_ok=True)


def _document_entries(
    document: Any, version: int, shape: JsonShape, collection: str, what: str
) -> list[Any]:
    """Return the raw entries of a readable document root or raise ``ValueError``."""
    diagnostics: list[JsonDiagnostic] = []
    entries = validate_collection_root(
        diagnostics, document, version=version, shape=shape, collection=collection
    )
    if entries is None:
        details = "; ".join(
            f"{diagnostic.path} {diagnostic.message}"
            for diagnostic in diagnostics
            if diagnostic.severity == "error"
        )
        raise ValueError(f"Terminal {what} document is unreadable: {details}")
    return entries


def _document_diagnostics(
    data: Any,
    *,
    version: int,
    shape: JsonShape,
    collection: str,
    parse_entry: Callable[[Any], object],
) -> list[JsonDiagnostic]:
    """Report the document root and every invalid or duplicated entry."""
    diagnostics: list[JsonDiagnostic] = []
    entries = validate_collection_root(
        diagnostics, data, version=version, shape=shape, collection=collection
    )
    entry_shape = shape.nested[collection].items
    assert entry_shape is not None
    for index, raw_entry in enumerate(entries or []):
        path = f"$.{collection}[{index}]"
        warn_unknown_fields(diagnostics, path, raw_entry, entry_shape)
        try:
            parse_entry(raw_entry)
        except ValueError as error:
            add_error(diagnostics, path, str(error))
    validate_unique_ids(diagnostics, entries or [], f"$.{collection}")
    return diagnostics


def _validate_launch_history_document(data: Any) -> list[JsonDiagnostic]:
    return _document_diagnostics(
        data,
        version=TERMINAL_LAUNCH_HISTORY_FORMAT_VERSION,
        shape=LAUNCH_HISTORY_SHAPE,
        collection="entries",
        parse_entry=_parse_launch_history_entry,
    )


def _validate_groups_document(data: Any) -> list[JsonDiagnostic]:
    return _document_diagnostics(
        data,
        version=TERMINAL_GROUPS_FORMAT_VERSION,
        shape=GROUPS_SHAPE,
        collection="groups",
        parse_entry=_parse_group,
    )


def _validate_launch_history_root(data: Any) -> list[JsonDiagnostic]:
    diagnostics: list[JsonDiagnostic] = []
    validate_collection_root(
        diagnostics,
        data,
        version=TERMINAL_LAUNCH_HISTORY_FORMAT_VERSION,
        shape=LAUNCH_HISTORY_SHAPE,
        collection="entries",
    )
    return diagnostics


def _validate_groups_root(data: Any) -> list[JsonDiagnostic]:
    diagnostics: list[JsonDiagnostic] = []
    validate_collection_root(
        diagnostics,
        data,
        version=TERMINAL_GROUPS_FORMAT_VERSION,
        shape=GROUPS_SHAPE,
        collection="groups",
    )
    return diagnostics


# Invalid entries are kept verbatim, so only a document root that cannot be read
# refuses a write.
LAUNCH_HISTORY_FORMAT = JsonDocumentFormat(
    name="Terminal launch history",
    version=TERMINAL_LAUNCH_HISTORY_FORMAT_VERSION,
    shape=LAUNCH_HISTORY_SHAPE,
    validate=_validate_launch_history_root,
)
GROUPS_FORMAT = JsonDocumentFormat(
    name="Terminal groups",
    version=TERMINAL_GROUPS_FORMAT_VERSION,
    shape=GROUPS_SHAPE,
    validate=_validate_groups_root,
)


def _parse_utc_timestamp(value: Any, *, what: str) -> datetime:
    """Parse a strict UTC ISO timestamp; ``what`` names the document in errors."""
    if not isinstance(value, str):
        raise ValueError(f"Terminal {what} timestamp is invalid")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"Terminal {what} timestamp is invalid") from error
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ValueError(f"Terminal {what} timestamp must be UTC")
    return parsed.astimezone(UTC)


class TerminalOperatorStore:
    """Own durable operator state: the group collection and the launch history.

    Both files load once at construction; a missing or unreadable file degrades
    to an empty collection with a warning instead of failing startup, and an
    invalid entry is skipped with a warning. Writes are atomic, keep invalid
    entries and the unknown fields of the file on disk, and never overwrite a
    file whose document root fails to load: until it is repaired or removed,
    changes stay in memory and each write logs a warning.
    """

    def __init__(
        self,
        *,
        launch_history_path: Path | None,
        groups_path: Path | None,
        data_dir: Path | None = None,
    ) -> None:
        self._launch_history_path = launch_history_path
        self._groups_path = groups_path
        self._writes_pending = 0
        self._data_dir = data_dir
        self.launch_history: list[TerminalLaunchHistoryEntry] = []
        self.groups: dict[str, TerminalGroup] = {}
        self._invalid_launch_entries: list[Any] = []
        self._displaced_launch_entries: list[TerminalLaunchHistoryEntry] = []
        self._invalid_groups: list[Any] = []
        self._load_launch_history()
        self._load_groups()

    async def remember_launch(
        self,
        *,
        command: str | None,
        arguments: Sequence[str],
        workdir: str | None,
        computer_id: str = "server",
    ) -> None:
        """Record one manual launch at the front, deduplicated and capped."""
        entry = TerminalLaunchHistoryEntry(
            id=launch_history_id(command, arguments, workdir, computer_id),
            command=command,
            arguments=tuple(arguments),
            workdir=workdir,
            computer_id=computer_id,
            used_at=datetime.now(UTC),
        )
        previous = [*self.launch_history, *self._displaced_launch_entries]
        self._set_launch_history([entry, *(item for item in previous if item.id != entry.id)])
        path = self._launch_history_path
        if path is None:
            return
        document = {
            "entries": [
                *launch_history_document([*self.launch_history, *self._displaced_launch_entries]),
                *self._invalid_launch_entries,
            ]
        }
        await self._save(path, document, LAUNCH_HISTORY_FORMAT, "launch history")

    async def persist_groups(self) -> None:
        """Snapshot on the Event Loop and settle the write in mutation order."""
        path = self._groups_path
        if path is None:
            return
        document = {
            "groups": [
                {
                    "id": group.group_id,
                    "name": group.name,
                    "order": list(group.order),
                    "created_at": group.created_at.isoformat(),
                }
                for group in self.groups.values()
            ]
            + self._invalid_groups,
        }
        await self._save(path, document, GROUPS_FORMAT, "groups")

    async def _save(
        self, path: Path, document: dict[str, Any], document_format: JsonDocumentFormat, kind: str
    ) -> None:
        def write() -> None:
            try:
                write_json_document(path, document, document_format, data_dir=self._data_dir)
            except (JsonDocumentWriteError, OSError) as error:
                _LOGGER.warning("Could not persist Terminal %s to '%s': %s", kind, path, error)

        self._writes_pending += 1
        try:
            await _OPERATOR_WRITER.call_async(write)
        finally:
            self._writes_pending -= 1

    async def drain_writes(self) -> None:
        """Finish admitted group and history saves before the manager shuts down."""
        while self._writes_pending:
            await _OPERATOR_WRITER.drain()

    def group_id_available(self, candidate: str) -> bool:
        """Whether no live group and no kept invalid group entry uses this id."""
        return candidate not in self.groups and not self.has_retained_group_id(candidate)

    def has_retained_group_id(self, group_id: str) -> bool:
        """A rejected sibling can become effective after the live group is removed."""
        return has_retained_id(self._invalid_groups, group_id)

    def group_name_taken(self, name: str, *, exclude: str | None = None) -> bool:
        lowered = name.casefold()
        return any(
            group.group_id != exclude and group.name.casefold() == lowered
            for group in self.groups.values()
        )

    def _load_launch_history(self) -> None:
        path = self._launch_history_path
        if path is None:
            return
        try:
            document = load_validated_json_file(
                path, LAUNCH_HISTORY_FORMAT.validate, missing_ok=True
            )
            if document is None:
                return
            parsed = parse_launch_history(document)
        except ValueError as error:
            _LOGGER.warning("Could not load Terminal launch history from '%s': %s", path, error)
            return
        _warn_invalid_entries(parsed.invalid, "launch history", path)
        self._invalid_launch_entries = parsed.invalid
        self._set_launch_history(parsed.valid)

    def _set_launch_history(self, entries: list[TerminalLaunchHistoryEntry]) -> None:
        self.launch_history = entries[:TERMINAL_LAUNCH_HISTORY_MAX_ENTRIES]
        # Keep a disputed row ahead of its rejects even after it leaves the
        # visible history. Otherwise a restart promotes a reject and a later
        # launch inherits that reject's fields.
        disputed = {
            raw["id"]
            for raw in self._invalid_launch_entries
            if isinstance(raw, dict) and isinstance(raw.get("id"), str)
        }
        self._displaced_launch_entries = [
            item for item in entries[TERMINAL_LAUNCH_HISTORY_MAX_ENTRIES:] if item.id in disputed
        ]

    def _load_groups(self) -> None:
        path = self._groups_path
        if path is None:
            return
        try:
            document = load_validated_json_file(path, GROUPS_FORMAT.validate, missing_ok=True)
            if document is None:
                return
            parsed = parse_groups(document)
        except ValueError as error:
            _LOGGER.warning("Could not load Terminal groups from '%s': %s", path, error)
            return
        _warn_invalid_entries(parsed.invalid, "groups", path)
        self.groups = {group.group_id: group for group in parsed.valid}
        self._invalid_groups = parsed.invalid


def _warn_invalid_entries(invalid: list[Any], what: str, path: Path) -> None:
    if invalid:
        _LOGGER.warning(
            "Skipping %d invalid Terminal %s entries in '%s'; they are kept in the file",
            len(invalid),
            what,
            path,
        )
