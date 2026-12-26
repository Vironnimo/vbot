"""The Generation 1 contract shared by durable JSON documents in the data directory.

Every in-scope document is a JSON object with a top-level ``format_version``. Its
owner describes the object levels it models with a :class:`JsonShape` and keeps
validating the content itself (see :mod:`core.config_validation`). This module
owns the list of in-scope documents (:data:`DURABLE_DOCUMENTS`), the part of it
data snapshots capture (:data:`SNAPSHOT_DOCUMENTS`), and only the contract
mechanics every owner shares:

- :func:`validate_format_version` refuses a missing, malformed, older, or newer
  version. A newer version comes from a newer vBot and is never overwritten.
- :func:`strip_unknown_fields` hands an owner only the fields it models, so its
  normalizers and in-memory records never see fields a newer vBot added.
- :func:`write_json_document` refuses to overwrite a file that fails to load, then
  writes the owner's payload with every unknown field of the file on disk merged
  back unchanged at each modeled level.
- :func:`document_change` admits every change of a snapshot document through the
  data snapshot freeze (``core.database.snapshot_barrier``);
  :func:`write_json_document` enters it itself, and owners wrap their removals
  and moves of documents or of directories holding them in it.

Removing, renaming, or changing the meaning of a field is not an additive change:
it needs a ``format_version`` bump and a converter.
"""

from __future__ import annotations

import copy
import fnmatch
import json
import os
import stat
from collections import Counter, defaultdict
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from types import MappingProxyType
from typing import Any, Literal

from core.config_validation import FORMAT_VERSION_FIELD as FORMAT_VERSION_FIELD
from core.config_validation import (
    JsonConfigValidationError,
    JsonDiagnostic,
    JsonValidationReport,
    add_error,
    child_path,
    error_diagnostic,
    format_report_diagnostics,
    read_json_file,
    warn_unknown_keys,
)
from core.database.snapshot_barrier import member_change
from core.utils.atomic import atomic_write_bytes, atomic_write_text
from core.utils.file_status import is_link_status

#: Every durable JSON document under this contract: a stable kind name and the
#: document's data-dir relative location, where ``*`` matches within one path
#: segment. ``vbot doctor config`` validates each kind through its owner. A new
#: document joins here, and with it the data snapshot set unless it is listed in
#: :data:`DOCUMENTS_OUTSIDE_SNAPSHOTS`.
DURABLE_DOCUMENTS: Mapping[str, str] = MappingProxyType(
    {
        "settings": "settings.json",
        "setup": "setup.json",
        "statistics_period": "statistics/period.json",
        "agent": "agents/*/agent.json",
        "agent_order": "agents/order.json",
        "agent_rename": "agents/rename-pending.json",
        "agent_retirements": "agents/retirements.json",
        "agent_prompt_layout": "agents/*/prompts/layout.json",
        "librarian_state": "agents/*/librarian.json",
        "prompt_layout": "prompts/layout.json",
        "channel": "channels/*/channel.json",
        "project": "projects/*/project.json",
        "project_order": "projects/order.json",
        "cron_jobs": "cron/jobs.json",
        "calendar_events": "calendar/events.json",
        "known_tools": "known_tools.json",
        "skill_policy": "skills/policy.json",
        "terminal_launch_history": "terminals/launch-history.json",
        "terminal_groups": "terminals/groups.json",
        "secrets": "secrets.json",
        "mcp_connections": "extension-data/mcp/connections.json",
        "homeassistant_wakeword_commands": "extension-data/homeassistant/wakeword-commands.json",
        "attachment_metadata": "artifacts/attachments/*.json",
        "speech_artifact_metadata": "artifacts/speech/*.json",
        "access_devices": "access/devices.json",
        "computers": "access/computers.json",
        "access_server": "access/server.json",
    }
)

#: Kinds that data snapshots, and with them configuration backups, leave out. The
#: metadata kinds are the sidecar of a blob stored beside it: a snapshot holds no
#: blobs, and restoring its document set would delete every sidecar created after
#: the snapshot while its blob stays. The device store and the server's recorded
#: access configuration must never return through a restore: that would revive
#: revoked devices or a weaker access mode the host replaced.
#: Setup completion is historical; restoring an earlier configuration must not
#: reopen a guide the operator completed or explicitly skipped.
DOCUMENTS_OUTSIDE_SNAPSHOTS: frozenset[str] = frozenset(
    {
        "attachment_metadata",
        "speech_artifact_metadata",
        "access_devices",
        "access_server",
        "computers",
        "setup",
    }
)

#: The JSON document set of a data snapshot: every other durable document.
SNAPSHOT_DOCUMENTS: Mapping[str, str] = MappingProxyType(
    {
        **{
            kind: pattern
            for kind, pattern in DURABLE_DOCUMENTS.items()
            if kind not in DOCUMENTS_OUTSIDE_SNAPSHOTS
        },
        # Earlier snapshots and the converter's pre-change snapshot include both source files.
        "direct_inputs": "automation/inputs.json",
        "bootstrap_jobs": "bootstrap/jobs.json",
    }
)
_SNAPSHOT_PATTERNS: tuple[tuple[str, ...], ...] = tuple(
    tuple(pattern.split("/")) for pattern in SNAPSHOT_DOCUMENTS.values()
)

#: Snapshot kinds that data snapshots and configuration backups copy but that
#: restoring a document set, or every file of a configuration backup, keeps as
#: they are: neither replaced nor removed. The Secret Store holds credentials and
#: OAuth tokens set, rotated or converted from plaintext files after the copy was
#: taken, and those plaintext files are gone; an older copy, or none, would lose
#: them. A configuration backup restores it only when it is named.
DOCUMENTS_KEPT_BY_RESTORES: frozenset[str] = frozenset({"secrets"})


def is_kept_by_restores(path: str) -> bool:
    """Whether relative POSIX ``path`` is a document that whole-set restores keep."""

    return path_matches_patterns(
        path, (SNAPSHOT_DOCUMENTS[kind] for kind in DOCUMENTS_KEPT_BY_RESTORES)
    )


ShapeKind = Literal["object", "map", "list", "opaque"]
DocumentValidator = Callable[[Any], list[JsonDiagnostic]]
ListKey = str | Callable[[Mapping[str, Any]], Hashable | None]


@dataclass(frozen=True, eq=False)
class JsonShape:
    """The object levels of a JSON value that its owner models.

    - ``object``: ``fields`` are the declared keys; every other key is unknown.
      ``nested`` gives the shape of declared keys whose values are modeled too.
      Explicitly ``retired`` keys are neither loaded nor preserved on writes.
    - ``map``: every key is data. ``values`` is the shape of each value;
      ``known`` overrides it for specific keys. With ``drop_empty`` an entry
      whose value is an empty object once the unknown fields are merged back is
      not written: the owner keeps such an entry (``{}``) when this vBot models
      none of its fields, and it disappears only when it holds no field at all.
    - ``list``: an array of ``items``; entries are matched across versions by
      their ``key`` field or owner-supplied identity. With ``retains_rejected``
      the owner writes effective rows first and appends every rejected
      sibling verbatim.
    - ``opaque``: the owner writes the whole value; nothing inside is preserved.
    """

    kind: ShapeKind
    fields: frozenset[str] = frozenset()
    nested: Mapping[str, JsonShape] = field(default_factory=dict)
    values: JsonShape | None = None
    known: Mapping[str, JsonShape] = field(default_factory=dict)
    items: JsonShape | None = None
    key: ListKey | None = None
    drop_empty: bool = False
    retired: frozenset[str] = frozenset()
    retains_rejected: bool = False


OPAQUE = JsonShape("opaque")


def json_object(
    fields: Iterable[str],
    nested: Mapping[str, JsonShape] | None = None,
    *,
    retired: Iterable[str] = (),
) -> JsonShape:
    """Return the shape of an object with declared ``fields``."""

    declared = frozenset(fields)
    retired_fields = frozenset(retired)
    if declared & retired_fields:
        raise ValueError("retired fields cannot also be declared")
    nested_shapes = dict(nested or {})
    undeclared = sorted(set(nested_shapes) - declared)
    if undeclared:
        raise ValueError(f"nested shapes for undeclared fields: {', '.join(undeclared)}")
    return JsonShape("object", fields=declared, nested=nested_shapes, retired=retired_fields)


def json_map(
    values: JsonShape = OPAQUE,
    *,
    known: Mapping[str, JsonShape] | None = None,
    drop_empty: bool = False,
) -> JsonShape:
    """Return the shape of an object whose keys are data rather than fields.

    ``drop_empty`` leaves out entries that are empty objects after the merge.
    """

    return JsonShape("map", values=values, known=dict(known or {}), drop_empty=drop_empty)


def json_list(items: JsonShape, *, key: ListKey, retains_rejected: bool = False) -> JsonShape:
    """Match rows by a field name or an identity function returning None for invalid rows."""

    return JsonShape("list", items=items, key=key, retains_rejected=retains_rejected)


def has_retained_id(rejected: Iterable[Any], record_id: str) -> bool:
    """Whether a raw record retained by a catalog also claims this ID."""
    return any(isinstance(row, dict) and row.get("id") == record_id for row in rejected)


def validate_unique_ids(
    diagnostics: list[JsonDiagnostic], entries: Iterable[Any], path: str
) -> None:
    """Report repeated string IDs at their item paths, independently of record validation."""
    seen: set[str] = set()
    for index, row in enumerate(entries):
        record_id = row.get("id") if isinstance(row, dict) else None
        if isinstance(record_id, str):
            if record_id in seen:
                add_error(diagnostics, f"{path}[{index}].id", "Duplicate record ID")
            seen.add(record_id)


def json_document(
    fields: Iterable[str],
    nested: Mapping[str, JsonShape] | None = None,
) -> JsonShape:
    """Return a document root shape: an object that also declares ``format_version``."""

    return json_object({*fields, FORMAT_VERSION_FIELD}, nested)


class JsonDocumentWriteError(JsonConfigValidationError):
    """Raised when a document cannot be loaded or rewritten safely."""


@dataclass(frozen=True, eq=False)
class JsonDocumentFormat:
    """How one kind of durable JSON document is versioned, preserved, and guarded.

    ``validate`` decides whether the file on disk may be overwritten: any error
    refuses the write. Single-record documents pass their full validator;
    collections that keep invalid entries verbatim pass a document-level one.
    """

    name: str
    version: int
    shape: JsonShape
    validate: DocumentValidator
    sort_keys: bool = False


def validate_format_version(
    diagnostics: list[JsonDiagnostic],
    data: Mapping[str, Any],
    version: int,
    *,
    path: str = "$",
    older_hint: str = "convert the file first",
) -> bool:
    """Check ``format_version`` against the version this vBot reads.

    Returns whether the rest of the document may be validated: fields of another
    version have another meaning. ``older_hint`` ends the error of an older
    version; an owner with a converter names how to run it.
    """

    field_path = child_path(path, FORMAT_VERSION_FIELD)
    if FORMAT_VERSION_FIELD not in data:
        # Imported at call time: the database kernel imports this module.
        from core.database.errors import older_format_hint

        add_error(diagnostics, field_path, f"is required. {older_format_hint()}")
        return False
    value = data[FORMAT_VERSION_FIELD]
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        add_error(diagnostics, field_path, "must be a positive integer")
        return False
    if value > version:
        add_error(
            diagnostics,
            field_path,
            f"is {value}, but this vBot reads version {version}; the file was written "
            "by a newer vBot and is left unchanged",
        )
        return False
    if value < version:
        diagnostics.append(
            error_diagnostic(
                field_path,
                f"is {value}, but this vBot reads version {version}; {older_hint}",
                code="older_format",
            )
        )
        return False
    return True


def document_version_state(data: Any, version: int) -> Literal["current", "older", "newer"]:
    """Classify a decoded document's ``format_version`` against the version this vBot reads.

    A document without a valid version predates the contract and counts as
    older. Used where a document outside its contract location, such as an
    archived payload, must be judged before it is validated in full.
    """

    value = data.get(FORMAT_VERSION_FIELD) if isinstance(data, Mapping) else None
    if isinstance(value, bool) or not isinstance(value, int) or value < version:
        return "older"
    return "newer" if value > version else "current"


def validate_collection_root(
    diagnostics: list[JsonDiagnostic],
    data: Any,
    *,
    version: int,
    shape: JsonShape,
    collection: str,
    label: str = "field",
    older_hint: str = "convert the file first",
) -> list[Any] | None:
    """Check the root of a document that holds a named array of entries.

    Returns the entries, or ``None`` when the document cannot be read as this
    version. Owners that keep invalid entries verbatim use the root check alone
    as the write guard of the document.
    """

    if not isinstance(data, dict):
        diagnostics.append(
            error_diagnostic("$", f"Expected a JSON object, got {type(data).__name__}")
        )
        return None
    if not validate_format_version(diagnostics, data, version, older_hint=older_hint):
        return None
    warn_unknown_keys(diagnostics, "$", data, shape.fields, label)
    entries_path = child_path("$", collection)
    if collection not in data:
        add_error(diagnostics, entries_path, "is required")
        return None
    entries = data[collection]
    if not isinstance(entries, list):
        add_error(diagnostics, entries_path, "must be an array")
        return None
    return entries


def strip_unknown_fields(value: Any, shape: JsonShape) -> Any:
    """Return a copy of ``value`` without the fields ``shape`` does not declare."""

    if shape.kind == "object" and isinstance(value, dict):
        return {
            key: _strip_child(item, shape.nested.get(key))
            for key, item in value.items()
            if key in shape.fields
        }
    if shape.kind == "map" and isinstance(value, dict):
        return {
            key: _strip_child(item, _map_value_shape(shape, key)) for key, item in value.items()
        }
    if shape.kind == "list" and isinstance(value, list):
        return [_strip_child(item, shape.items) for item in value]
    return copy.deepcopy(value)


def warn_unknown_fields(
    diagnostics: list[JsonDiagnostic],
    path: str,
    value: Any,
    shape: JsonShape,
    *,
    label: str = "field",
) -> None:
    """Append a warning for every field ``shape`` does not declare, at every level."""

    if shape.kind == "object" and isinstance(value, dict):
        warn_unknown_keys(diagnostics, path, value, shape.fields, label)
        for key, child in shape.nested.items():
            if key in value:
                warn_unknown_fields(
                    diagnostics, child_path(path, key), value[key], child, label=label
                )
    elif shape.kind == "map" and isinstance(value, dict):
        for key, item in value.items():
            value_shape = _map_value_shape(shape, key)
            if value_shape is not None:
                warn_unknown_fields(
                    diagnostics, child_path(path, str(key)), item, value_shape, label=label
                )
    elif shape.kind == "list" and isinstance(value, list) and shape.items is not None:
        for index, item in enumerate(value):
            warn_unknown_fields(diagnostics, f"{path}[{index}]", item, shape.items, label=label)


def preserve_unknown_fields(previous: Any, current: Any, shape: JsonShape) -> Any:
    """Return ``current`` with the unknown fields of ``previous`` merged back.

    Merging happens only where ``current`` still has the modeled object: an owner
    that removes an object or a list entry removes its unknown fields too. The
    result can share unmodified subtrees with both inputs. A field
    ``current`` sets itself always wins.
    """

    if shape.kind == "object":
        if not isinstance(previous, dict) or not isinstance(current, dict):
            return current
        merged = {
            key: _preserve_child(previous, key, item, shape.nested.get(key))
            for key, item in current.items()
        }
        for key, item in previous.items():
            if key not in shape.fields and key not in shape.retired and key not in merged:
                # Unknown JSON is passed through untouched. deepcopy can
                # exhaust the stack well before the JSON decoder's limit.
                merged[key] = item
        return merged
    if shape.kind == "map":
        if not isinstance(previous, dict) or not isinstance(current, dict):
            return current
        return {
            key: _preserve_child(previous, key, item, _map_value_shape(shape, key))
            for key, item in current.items()
        }
    if shape.kind == "list":
        if not isinstance(previous, list) or not isinstance(current, list):
            return current
        assert shape.items is not None and shape.key is not None
        earlier, duplicates = _unique_entries(previous, shape.key)
        # A unique source still has no unambiguous destination when the
        # writer supplies multiple entries with that identity.
        if earlier:
            _, repeated = _unique_entries(current, shape.key)
            for identity in repeated:
                earlier.pop(identity, None)
        result = [_preserve_entry(earlier, entry, shape.items, shape.key) for entry in current]
        if duplicates and shape.retains_rejected:
            _merge_retained_duplicates(
                previous, current, result, duplicates, shape.items, shape.key
            )
        return result
    return current


def check_json_document_writable(path: Path, fmt: JsonDocumentFormat) -> Any:
    """Return the decoded document on disk, or ``None`` when there is none.

    Raises :class:`JsonDocumentWriteError` when the file exists but fails to load
    under ``fmt.validate`` or contains duplicate keys.
    """

    report, data = read_json_file(path, fmt.validate, missing_ok=True)
    if not report.exists:
        return None
    if any(item.code == "duplicate_key" for item in report.diagnostics):
        details = "; ".join(format_report_diagnostics(report))
        raise JsonDocumentWriteError(
            f"Refusing to overwrite {fmt.name} {path}: {details}", diagnostics=report.diagnostics
        )
    if not report.ok:
        raise JsonDocumentWriteError(
            _refusal_message(path, fmt, report), diagnostics=report.diagnostics
        )
    return data


def write_json_document(
    path: Path,
    body: Mapping[str, Any],
    fmt: JsonDocumentFormat,
    *,
    data_dir: Path | None = None,
    reset: bool = False,
    replace_existing: bool = True,
    mode: int | None = None,
    owner_only: bool = False,
    operation: Literal["write", "preview"] = "write",
) -> str:
    """Atomically write one document and return its serialized contents.

    ``body`` holds the owner's modeled fields; ``format_version`` is set here.
    Entries of ``drop_empty`` maps that are still empty objects after the merge
    are left out. ``reset=True`` replaces the file without the load guard or preservation, for
    an explicit user reset. ``replace_existing=False`` skips reading and merging and
    publishes exclusively, raising ``FileExistsError`` if another entry owns the name.
    ``owner_only=True`` restricts the file to the current OS user
    (``core.utils.atomic``). The write is one :func:`document_change`.
    ``operation="preview"`` runs the same guard, merge and encoding without
    entering the change gate or publishing. A write always prepares afresh. Raises
    :class:`JsonDocumentWriteError` when the file on disk failed to load,
    ``TypeError``/``ValueError`` for an unserializable body, and ``OSError`` for
    write failures.
    """

    if operation not in ("write", "preview"):
        raise ValueError(f"Unknown document operation: {operation}")
    with document_change(path) if operation == "write" else nullcontext():
        payload = {key: value for key, value in body.items() if key != FORMAT_VERSION_FIELD}
        if replace_existing and not reset:
            previous = check_json_document_writable(path, fmt)
            if previous is not None:
                payload = preserve_unknown_fields(previous, payload, fmt.shape)
                payload.pop(FORMAT_VERSION_FIELD, None)
        payload = _prepare_document_fields(payload, fmt.shape)
        try:
            text = render_json_document(payload, version=fmt.version, sort_keys=fmt.sort_keys)
        except (ValueError, RecursionError) as exc:
            # A preserved field can exceed the encoder's limits, e.g. a
            # number parsed as infinity. Owners handle failed writes here.
            diagnostic = error_diagnostic(
                "$", "Document exceeds JSON number or nesting limits", code="invalid_json"
            )
            raise JsonDocumentWriteError(
                f"Cannot write {fmt.name} {path}: {diagnostic.message}",
                diagnostics=(diagnostic,),
            ) from exc
        if operation == "preview":
            return text
        path.parent.mkdir(parents=True, exist_ok=True)
        if replace_existing:
            atomic_write_text(path, text, data_dir=data_dir, mode=mode, owner_only=owner_only)
        else:
            atomic_write_bytes(
                path,
                text.encode("utf-8"),
                data_dir=data_dir,
                mode=mode,
                owner_only=owner_only,
                replace_existing=False,
            )
        return text


# Changes of snapshot documents this process ended (:func:`documents_written`).
_CHANGES_LOCK = Lock()
_changes = 0


def documents_written() -> int:
    """How many snapshot document changes this process ended, failed ones included.

    A cheap, I/O-free sign that some configuration document may have changed:
    a caller compares two counts; equal counts mean vBot wrote none in between.
    """
    return _changes


@contextmanager
def document_change(path: Path, *, wait: bool = True) -> Iterator[None]:
    """Admit one change of the snapshot documents at or below ``path``.

    Wrap every write, removal or move of a snapshot document, or of a directory
    that holds them, so that no data snapshot captures it half done: while a
    snapshot copies the data directory the change waits, off the Event Loop,
    until the copies are taken (``core.database.snapshot_barrier``). Entries
    nest freely; a change inside another change of the same data directory never
    waits. The waiting change keeps the locks its thread holds, so an owner
    enters it before any lock Event Loop code takes. A change made under such a
    lock without that entry passes ``wait=False``: where it would wait it raises
    ``core.database.MemberFrozenError``, and the owner gives the lock up, enters
    with waiting and repeats its work.
    """

    global _changes
    try:
        with ExitStack() as stack:
            for data_dir in _document_data_dirs(Path(path)):
                stack.enter_context(member_change(data_dir, wait=wait))
            yield
    finally:
        with _CHANGES_LOCK:
            _changes += 1


def render_json_document(
    payload: Mapping[str, Any],
    *,
    version: int,
    sort_keys: bool = False,
) -> str:
    """Serialize a document with ``format_version`` first and a trailing newline."""

    body = _sorted_json(dict(payload)) if sort_keys else dict(payload)
    body.pop(FORMAT_VERSION_FIELD, None)
    document = {FORMAT_VERSION_FIELD: version, **body}
    text = json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    # A JSON escape can represent an unpaired UTF-16 code unit. Preserve
    # its escape without losing the readable spelling of ordinary Unicode.
    return text if text.isascii() else text.encode("utf-8", "backslashreplace").decode("utf-8")


def snapshot_document_paths(data_dir: Path) -> tuple[str, ...]:
    """Every existing snapshot document in ``data_dir`` as a relative POSIX path.

    Only regular files reached through real directories count. Symbolic links,
    Windows junctions and names starting with ``.`` (staging files) never match, so
    a data snapshot neither copies nor replaces them. Operational listing failures raise
    ``OSError``; a missing directory simply holds no documents.
    """

    return matching_data_paths(data_dir, SNAPSHOT_DOCUMENTS.values())


def is_snapshot_document_path(path: str) -> bool:
    """Whether ``path`` is a relative POSIX path the snapshot document set may contain."""

    return path_matches_patterns(path, SNAPSHOT_DOCUMENTS.values())


def matching_data_paths(data_dir: Path, patterns: Iterable[str]) -> tuple[str, ...]:
    """Every existing regular file below ``data_dir`` that one of ``patterns`` matches.

    A pattern is a relative POSIX path; a segment with ``*``, ``?`` or ``[``
    matches one name that does not start with ``.``, any other segment matches
    itself exactly. Only regular files reached through real directories count;
    symbolic links and Windows junctions never match. Operational listing
    failures raise ``OSError``; a missing directory simply holds no match.
    """

    root = Path(data_dir)
    found: set[str] = set()
    for pattern in patterns:
        found.update(_matching_documents(root, tuple(pattern.split("/")), ()))
    return tuple(sorted(found))


def path_matches_patterns(path: str, patterns: Iterable[str]) -> bool:
    """Whether relative POSIX ``path`` is one :func:`matching_data_paths` could return."""

    if not isinstance(path, str) or not path or any(char in path for char in "\\:\0"):
        return False
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return False
    return any(
        len(parts) == len(pattern) and all(map(_part_matches, parts, pattern, strict=True))
        for pattern in (tuple(value.split("/")) for value in patterns)
    )


def _document_data_dirs(path: Path) -> tuple[Path, ...]:
    """Each data directory that holds ``path`` as a snapshot document or a directory of them.

    A path can match from more than one directory, such as an Agent whose id names
    a document root; every match is admitted, and a directory no snapshot is
    taken of never waits.
    """

    parts = path.resolve().parts
    found: set[Path] = set()
    for pattern in _SNAPSHOT_PATTERNS:
        for depth in range(1, min(len(pattern), len(parts) - 1) + 1):
            tail = parts[len(parts) - depth :]
            if all(map(_segment_matches, tail, pattern[:depth], strict=True)):
                found.add(Path(*parts[: len(parts) - depth]))
    return tuple(sorted(found))


def _segment_matches(name: str, pattern: str) -> bool:
    return not name.startswith(".") and fnmatch.fnmatchcase(name, pattern)


def _part_matches(name: str, pattern: str) -> bool:
    """A wildcard segment as :func:`_matching_documents` lists it; others exactly."""
    if any(char in pattern for char in "*?["):
        return _segment_matches(name, pattern)
    return name == pattern


def _matching_documents(
    directory: Path, parts: tuple[str, ...], prefix: tuple[str, ...]
) -> Iterator[str]:
    segment, rest = parts[0], parts[1:]
    if any(char in segment for char in "*?["):
        try:
            with os.scandir(directory) as entries:
                names = sorted(
                    entry.name for entry in entries if _segment_matches(entry.name, segment)
                )
        except FileNotFoundError, NotADirectoryError:
            return
    else:
        names = [segment]
    for name in names:
        try:
            status = os.lstat(directory / name)
        except FileNotFoundError, NotADirectoryError:
            continue
        if is_link_status(status):
            continue
        if rest:
            if stat.S_ISDIR(status.st_mode):
                yield from _matching_documents(directory / name, rest, (*prefix, name))
        elif stat.S_ISREG(status.st_mode):
            yield "/".join((*prefix, name))


def _refusal_message(path: Path, fmt: JsonDocumentFormat, report: JsonValidationReport) -> str:
    details = "; ".join(format_report_diagnostics(report))
    return (
        f"Refusing to overwrite {fmt.name} {path}: the file failed to load ({details}). "
        "Repair it or reset it explicitly."
    )


def _prepare_document_fields(value: Any, shape: JsonShape | None) -> Any:
    """Leave out retired fields and empty entries of ``drop_empty`` maps."""

    if shape is None:
        return value
    if shape.kind == "object" and isinstance(value, dict):
        return {
            key: _prepare_document_fields(item, shape.nested.get(key))
            for key, item in value.items()
            if key not in shape.retired
        }
    if shape.kind == "map" and isinstance(value, dict):
        entries = {
            key: _prepare_document_fields(item, _map_value_shape(shape, key))
            for key, item in value.items()
        }
        if shape.drop_empty:
            return {key: item for key, item in entries.items() if item != {}}
        return entries
    if shape.kind == "list" and isinstance(value, list):
        return [_prepare_document_fields(item, shape.items) for item in value]
    return value


def _map_value_shape(shape: JsonShape, key: Any) -> JsonShape | None:
    known = shape.known.get(key)
    return known if known is not None else shape.values


def _strip_child(value: Any, shape: JsonShape | None) -> Any:
    if shape is None:
        return copy.deepcopy(value)
    return strip_unknown_fields(value, shape)


def _preserve_child(
    previous: Mapping[str, Any], key: str, current: Any, shape: JsonShape | None
) -> Any:
    if shape is None or key not in previous:
        return current
    return preserve_unknown_fields(previous[key], current, shape)


def _unique_entries(entries: list[Any], key: ListKey) -> tuple[dict[Any, Any], set[Any]]:
    """Index entries by identity, leaving out identities that are not unique."""

    index: dict[Any, Any] = {}
    duplicates: set[Any] = set()
    for entry in entries:
        identity = _identity(entry, key)
        if identity is None:
            continue
        if identity in index:
            duplicates.add(identity)
        index[identity] = entry
    for identity in duplicates:
        del index[identity]
    return index, duplicates


def _merge_retained_duplicates(
    previous: list[Any],
    current: list[Any],
    result: list[Any],
    duplicates: set[Any],
    shape: JsonShape,
    key: ListKey,
) -> None:
    """Match the effective row after accounting for every rejected sibling verbatim.

    Participating catalogs emit their effective rows first, then their raw
    rejects. An unmatched reject (for instance after an external edit) leaves
    the identity ambiguous and no fields are transferred.
    """
    originals: defaultdict[Any, list[Any]] = defaultdict(list)
    for row in previous:
        identity = _identity(row, key)
        if identity in duplicates:
            originals[identity].append(row)
    positions: defaultdict[Any, list[int]] = defaultdict(list)
    for index, row in enumerate(current):
        identity = _identity(row, key)
        if identity in originals:
            positions[identity].append(index)
    for identity, indices in positions.items():
        rows = originals[identity]
        if len(rows) != len(indices):
            continue
        rejects = Counter(json.dumps(current[i], sort_keys=True) for i in indices[1:])
        unmatched = []
        for row in rows:
            signature = json.dumps(row, sort_keys=True)
            if rejects[signature]:
                rejects[signature] -= 1
            else:
                unmatched.append(row)
        if len(unmatched) == 1:
            first = indices[0]
            result[first] = preserve_unknown_fields(unmatched[0], current[first], shape)


def _preserve_entry(earlier: Mapping[Any, Any], entry: Any, shape: JsonShape, key: ListKey) -> Any:
    identity = _identity(entry, key)
    if identity is None or identity not in earlier:
        return entry
    return preserve_unknown_fields(earlier[identity], entry, shape)


def _identity(entry: Any, key: ListKey) -> Any:
    if not isinstance(entry, dict):
        return None
    if callable(key):
        return key(entry)
    identity = entry.get(key)
    if isinstance(identity, bool) or not isinstance(identity, str | int):
        return None
    return identity


def _sorted_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _sorted_json(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [_sorted_json(item) for item in value]
    return value
