"""Local terminal drafts, isolated by server and safe across concurrent accessors.

This is accessor state outside the server data directory, never Session history.
Writes preserve unknown fields and concurrent edits; no stored input is submitted.
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from cli.tui.state import Conversation, JsonObject
from core.config_validation import (
    JsonConfigValidationError,
    JsonDiagnostic,
    add_error,
    load_validated_json_file,
)
from core.json_documents import (
    JsonDocumentFormat,
    json_document,
    json_map,
    json_object,
    strip_unknown_fields,
    validate_format_version,
    write_json_document,
)
from core.secrets.detection import contains_potential_api_key
from core.utils.file_lock import acquire_file_lock, release_file_lock
from core.utils.workers import BoundedWorkerPool

_FIELDS = frozenset(
    {
        "agent",
        "session",
        "generation_id",
        "project",
        "project_selected",
        "ssh_directory",
        "title",
        "draft",
        "attachments",
        "mentions",
        "mention_roots",
        "overrides",
        "uncertain",
        "uncertain_submission",
        "retry_submission",
        "pending_session_id",
    }
)
_SHAPE = json_document(
    {"server", "drafts"}, {"drafts": json_map(json_object(_FIELDS | {"edit_recovery"}))}
)


def _validate_input(value: JsonObject, location: str, errors: list[JsonDiagnostic]) -> None:
    roots = value.get("mention_roots", {})
    if not isinstance(roots, dict) or not all(isinstance(root, str) for root in roots.values()):
        add_error(errors, f"{location}.mention_roots", "must map file paths to working directories")
    for key in ("attachments", "mentions"):
        values = value.get(key)
        if not isinstance(values, list):
            add_error(errors, f"{location}.{key}", "must be a list")
            continue
        for item in values:
            valid = (
                isinstance(item, dict)
                and all(isinstance(item.get(field), str) for field in ("attachment_id", "filename"))
                if key == "attachments"
                else isinstance(item, str)
            )
            if not valid:
                add_error(errors, f"{location}.{key}", "contains an invalid entry")


def _validate(value: Any) -> list[JsonDiagnostic]:
    errors: list[JsonDiagnostic] = []
    if not isinstance(value, dict):
        add_error(errors, "$", "must be an object")
        return errors
    if not validate_format_version(errors, value, 1):
        return errors
    if not isinstance(value.get("server"), str):
        add_error(errors, "$.server", "must be a server URL")
    records = value.get("drafts")
    if not isinstance(records, dict):
        add_error(errors, "$.drafts", "must be an object")
        return errors
    for identifier, record in records.items():
        location = f"$.drafts.{identifier}"
        if not isinstance(record, dict):
            add_error(errors, location, "must be a draft object")
            continue
        for key in ("agent", "title", "draft"):
            if not isinstance(record.get(key), str):
                add_error(errors, f"{location}.{key}", "must be a string")
        for key in ("session", "generation_id", "project", "pending_session_id"):
            if record.get(key) is not None and not isinstance(record[key], str):
                add_error(errors, f"{location}.{key}", "must be a string or null")
        ssh = record.get("ssh_directory")
        if ssh is not None and not (
            isinstance(ssh, dict)
            and all(isinstance(ssh.get(key), str) and ssh[key] for key in ("host", "path"))
        ):
            add_error(errors, f"{location}.ssh_directory", "must name an SSH host and directory")
        for key in ("project_selected", "uncertain"):
            if not isinstance(record.get(key), bool):
                add_error(errors, f"{location}.{key}", "must be a boolean")
        _validate_input(record, location, errors)
        if not isinstance(record.get("overrides"), dict):
            add_error(errors, f"{location}.overrides", "must be an object")
        for field in ("uncertain_submission", "retry_submission"):
            submission = record.get(field)
            if submission is not None:
                if not isinstance(submission, dict):
                    add_error(errors, f"{location}.{field}", "must be an object or null")
                else:
                    _validate_input(submission, f"{location}.{field}", errors)
                    if not isinstance(submission.get("text"), str):
                        add_error(errors, f"{location}.{field}.text", "must be a string")
        recovery = record.get("edit_recovery")
        if recovery is not None and (
            not isinstance(recovery, dict)
            or recovery.get("operation") != "chat.edit"
            or not isinstance(recovery.get("message_id"), str)
            or not isinstance(recovery.get("uncertain"), bool)
            or not isinstance(recovery.get("request"), dict)
        ):
            add_error(errors, f"{location}.edit_recovery", "must describe a saved edit")
    return errors


_FORMAT = JsonDocumentFormat("terminal drafts", 1, _SHAPE, _validate)

_SECRET_COMMAND = "/secret"


def secret_command_argument(text: str) -> str | None:
    """The text after `/secret` (empty for the bare command), or None for other input.

    Matches the command as the server does: case-insensitive, surrounding blanks
    ignored. Any blank may follow the name here, so `/secret` and a line break
    still count as the command that carries a value.
    """
    stripped = text.strip()
    if stripped[: len(_SECRET_COMMAND)].lower() != _SECRET_COMMAND:
        return None
    rest = stripped[len(_SECRET_COMMAND) :]
    if rest and not rest[0].isspace():
        return None
    return rest.strip()


def holds_secret(text: str) -> bool:
    """A `/secret` command with arguments: its value lives only in the composer.

    Such text never becomes a draft, a checkpoint, a saved input or input history.
    """
    return bool(secret_command_argument(text))


def kept_draft(text: str) -> str:
    """The composer text a conversation keeps as its draft."""
    return "" if holds_secret(text) or contains_potential_api_key(text) else text


def _contains_api_key(value: Any) -> bool:
    if isinstance(value, str):
        return bool(contains_potential_api_key(value))
    if isinstance(value, dict):
        return any(_contains_api_key(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_api_key(item) for item in value)
    return False


def draft_record(view: Conversation) -> JsonObject | None:
    draft = kept_draft(view.draft)
    if not (draft or view.attachments or view.uncertain or view.has_draft_settings):
        return None
    record = {key: copy.deepcopy(getattr(view, key)) for key in _FIELDS}
    record["draft"] = draft
    if not draft:
        record["mentions"] = []
        record["mention_roots"] = {}
    for field in ("uncertain_submission", "retry_submission"):
        if _contains_api_key(record[field]):
            record[field] = None
            if field == "uncertain_submission":
                record["uncertain"] = False
    return record


def restore_draft(identifier: str, record: JsonObject) -> Conversation:
    values = {key: copy.deepcopy(value) for key, value in record.items() if key in _FIELDS}
    return Conversation(**values, draft_id=identifier)


def saved_input_record(value: JsonObject) -> JsonObject:
    """Convert displaced input history into an independently recoverable draft."""
    view = Conversation(
        value["agent"],
        session=value.get("session"),
        generation_id=value.get("generation_id"),
        project=value.get("project"),
        project_selected=value.get("project_selected", False),
        ssh_directory=value.get("ssh_directory"),
        draft=kept_draft(value["text"]),
        overrides=copy.deepcopy(value.get("overrides", {})),
        attachments=copy.deepcopy(value.get("attachments", [])),
        mentions=list(value.get("mentions", [])),
        mention_roots=dict(value.get("mention_roots", {})),
        retry_submission=(
            None
            if _contains_api_key(value.get("retry_submission"))
            else copy.deepcopy(value.get("retry_submission"))
        ),
    )
    record = {key: copy.deepcopy(getattr(view, key)) for key in _FIELDS}
    if value.get("operation") == "chat.edit" and not _contains_api_key(value.get("request")):
        record["edit_recovery"] = {
            key: copy.deepcopy(value[key])
            for key in ("operation", "message_id", "uncertain", "request")
        }
    return record


def readdress_saved_inputs(
    saved: list[JsonObject],
    source: str,
    destination: str,
    *,
    session: str | None = None,
) -> bool:
    """Move local recovery routing; retain original uncertain request envelopes."""
    changed = False
    for record in saved:
        if record["agent"] == source and (session is None or record.get("session") == session):
            record["agent"] = destination
            changed = True
    return changed


class DraftStore:
    """Merge only this accessor's edits, retaining a second writer's conflicting draft."""

    def __init__(self, server: str, *, directory: Path | None = None) -> None:
        self.server = server.rstrip("/")
        root = directory if directory is not None else Path.home() / ".vbot-tui-state"
        self.path = root / f"{hashlib.sha256(self.server.encode()).hexdigest()}.json"
        self._known: dict[str, JsonObject] = {}
        self._worker = BoundedWorkerPool(name="tui-drafts", max_workers=1)

    async def load_async(self) -> dict[str, JsonObject]:
        return await self._worker.run(self.load)

    async def save_async(self, records: dict[str, JsonObject]) -> dict[str, str]:
        return await self._worker.run(self.save, records)

    def close(self) -> None:
        self._worker.shutdown(wait=False)

    def _read(self) -> JsonObject:
        result = load_validated_json_file(
            self.path,
            _validate,
            missing_ok=True,
            missing_default={"format_version": 1, "server": self.server, "drafts": {}},
        )
        if result["server"] != self.server:
            raise JsonConfigValidationError(
                "Stored drafts belong to another server; the file is unchanged."
            )
        return cast(JsonObject, strip_unknown_fields(result, _SHAPE))

    def load(self) -> dict[str, JsonObject]:
        self._known = copy.deepcopy(self._read()["drafts"])
        return copy.deepcopy(self._known)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.path.with_suffix(".lock").open("a+b") as handle:
            acquire_file_lock(handle.fileno(), blocking=True)
            try:
                yield
            finally:
                release_file_lock(handle.fileno())

    def save(self, records: dict[str, JsonObject]) -> dict[str, str]:
        """Persist a captured local snapshot; return ids forked due to concurrent edits."""
        if records == self._known:
            return {}
        remapped: dict[str, str] = {}
        with self._locked():
            document = self._read()
            current = document["drafts"]
            for identifier in self._known.keys() - records.keys():
                if current.get(identifier) == self._known[identifier]:
                    current.pop(identifier, None)
            for identifier, record in records.items():
                if record == self._known.get(identifier):
                    continue
                destination = identifier
                if identifier in current and current[identifier] != self._known.get(identifier):
                    destination = uuid4().hex
                    remapped[identifier] = destination
                current[destination] = copy.deepcopy(record)
            write_json_document(self.path, document, _FORMAT, mode=0o600)
        self._known = {
            remapped.get(identifier, identifier): copy.deepcopy(record)
            for identifier, record in records.items()
        }
        return remapped
