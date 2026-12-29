"""Durable ownership of native app identities, separate from live connections."""

from __future__ import annotations

import hashlib
import hmac
import re
from pathlib import Path
from typing import Any

from core.access.devices import is_device_id, normalize_device_name
from core.config_validation import (
    JsonDiagnostic,
    JsonValidationReport,
    add_error,
    load_validated_json_file,
    validate_json_file,
)
from core.json_documents import (
    OPAQUE,
    JsonDocumentFormat,
    json_document,
    json_list,
    json_map,
    json_object,
    strip_unknown_fields,
    validate_collection_root,
    warn_unknown_fields,
    write_json_document,
)
from core.settings import is_valid_agent_id
from core.utils.ids import is_safe_id, new_id
from core.utils.native_capabilities import validate_capability_ids
from core.utils.timestamps import parse_timestamp

COMPUTERS_PATH = "access/computers.json"
MAX_COMPUTERS = 32
# The local execution target's display name; a Desktop cannot pose as it.
_RESERVED_NAMES = frozenset({"server"})
_FIELDS = {
    "id",
    "registration_id",
    "name",
    "platform",
    "capabilities",
    "actor",
    "key_hash",
    "android_agents",
}
_ENTRY = json_object(_FIELDS, {"android_agents": json_map(OPAQUE)})
_SHAPE = json_document({"computers"}, {"computers": json_list(_ENTRY, key="id")})
_STORED_PHONE_CAPABILITIES = frozenset(
    {"extension:android:files", "extension:android:calendar", "extension:android:contacts"}
)
PHONE_CAPABILITIES = _STORED_PHONE_CAPABILITIES | {
    "extension:android:status",
    "extension:android:location",
    "extension:android:clock",
    "extension:android:map",
    "extension:android:use",
}


def _read_entry(item: dict[str, Any]) -> dict[str, Any]:
    # Keep the closed Generation 1 platform enum readable on downgrade. The
    # Android-only grant map distinguishes a phone even before its first grant.
    if "android_agents" not in item:
        if item.get("platform") == "android":
            raise ValueError("missing Android metadata")
        return item
    grants = item["android_agents"]
    if (
        item.get("platform") != "linux"
        or not is_device_id(item.get("actor"))
        or not isinstance(grants, dict)
    ):
        raise ValueError("invalid Android metadata")
    for agent_id, created_at in grants.items():
        if not is_valid_agent_id(agent_id):
            raise ValueError("invalid Agent id")
        parse_timestamp(created_at)
    return {**item, "platform": "android"}


def validate_computers_data(data: Any) -> list[JsonDiagnostic]:
    diagnostics: list[JsonDiagnostic] = []
    entries = validate_collection_root(
        diagnostics, data, version=1, shape=_SHAPE, collection="computers"
    )
    if entries is None:
        return diagnostics
    ids: set[str] = set()
    registrations: set[tuple[str, str]] = set()
    for index, item in enumerate(entries):
        path = f"$.computers[{index}]"
        if not isinstance(item, dict):
            add_error(diagnostics, path, "must be an object")
            continue
        warn_unknown_fields(diagnostics, path, item, _ENTRY)
        try:
            validate_description(_read_entry(item))
            if item["id"] in ids:
                raise ValueError("computer id is duplicated")
            ids.add(item["id"])
            if not isinstance(item.get("actor"), str) or not item["actor"]:
                raise ValueError("actor is required")
            if not isinstance(item.get("key_hash"), str) or not re.fullmatch(
                r"[0-9a-f]{64}", item["key_hash"]
            ):
                raise ValueError("key_hash is invalid")
            registration_id = item.get("registration_id", item["id"])
            if not isinstance(registration_id, str) or not (
                is_safe_id(registration_id) and registration_id.startswith("pc_")
            ):
                raise ValueError("registration_id is invalid")
            registration = (registration_id, item["key_hash"])
            if registration in registrations:
                raise ValueError("computer registration is duplicated")
            registrations.add(registration)
        except KeyError, TypeError, ValueError:
            add_error(diagnostics, path, "computer identity or metadata is invalid")
    return diagnostics


def validate_computers_file(path: Path) -> JsonValidationReport:
    return validate_json_file(path, validate_computers_data, missing_ok=True)


def validate_description(value: dict[str, Any]) -> None:
    computer_id = value.get("id")
    if (
        not isinstance(computer_id, str)
        or not is_safe_id(computer_id)
        or not computer_id.startswith("pc_")
    ):
        raise ValueError("Computer id must be a pc_ identity")
    normalize_device_name(value.get("name"))
    if value.get("platform") not in {"win32", "linux", "darwin", "android"}:
        raise ValueError("Computer platform is invalid")
    validate_capabilities(value["platform"], value.get("capabilities"))


def validate_capabilities(platform: str, capabilities: Any) -> None:
    validate_capability_ids(capabilities)
    if platform == "android" and not PHONE_CAPABILITIES.issuperset(capabilities):
        raise ValueError("Invalid Android capability")


class ComputerClaimError(Exception):
    """A registration the store refuses for a reason its owner can fix."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _identity_conflict() -> ComputerClaimError:
    return ComputerClaimError(
        "computer_identity_conflict",
        "Computer identity belongs to another installation.",
    )


class ComputerStore:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.entries: dict[str, dict[str, Any]] = {}
        if path is not None:
            raw = load_validated_json_file(path, validate_computers_data, missing_ok=True)
            if raw is not None:
                self.entries = {
                    item["id"]: _read_entry(item)
                    for item in strip_unknown_fields(raw, _SHAPE)["computers"]
                }

    def claim(self, description: dict[str, Any], key: str, actor: str) -> str:
        """Publish an identity only after durable ownership was checked and written.

        The registration key proves the installation. A changed sign-in takes the
        registration over, except that a connection without one ("open") cannot
        take over a registration made with one.
        """
        validate_description(description)
        android = description["platform"] == "android"
        if android and not is_device_id(actor):
            raise _identity_conflict()
        if not isinstance(key, str) or not 32 <= len(key) <= 256:
            raise ValueError("Computer registration key is invalid")
        digest = hashlib.sha256(key.encode()).hexdigest()
        requested = description["id"]
        existing = self.entries.get(requested)
        if existing is None:
            # A protocol-1 client may repeat its original hello, even if the
            # first welcome was lost. Only its key can recover the assignment.
            existing = next(
                (
                    item
                    for item in self.entries.values()
                    if item.get("registration_id") == requested
                    and hmac.compare_digest(item["key_hash"], digest)
                ),
                None,
            )
        if existing is not None:
            if not hmac.compare_digest(existing["key_hash"], digest) or (
                (existing["platform"] == "android") != android
            ):
                raise _identity_conflict()
            if actor == "open" and existing["actor"] != "open":
                raise ComputerClaimError(
                    "computer_sign_in_required",
                    "This computer was registered with a sign-in, but this connection has "
                    "none. Sign this Desktop app in to the server again, or remove the "
                    "computer in the server's Settings and connect again.",
                )
        if existing is None or existing["name"] != description["name"]:
            self._check_name(existing["id"] if existing else None, description["name"])
        if existing is None and len(self.entries) >= MAX_COMPUTERS:
            raise ComputerClaimError(
                "computer_limit_reached",
                f"This server already has {MAX_COMPUTERS} registered computers. Remove one "
                "you no longer use in the server's Settings, then connect again.",
            )
        if existing is None:
            unavailable = {
                requested,
                *self.entries,
                *(item.get("registration_id") for item in self.entries.values()),
            }
            computer_id = new_id("pc", claim=lambda candidate: candidate not in unavailable)
            identity = {"id": computer_id, "registration_id": requested}
        else:
            computer_id = existing["id"]
            identity = {"id": computer_id}
            if "registration_id" in existing:
                identity["registration_id"] = existing["registration_id"]
        candidate = {**description, **identity, "actor": actor, "key_hash": digest}
        if android:
            # Earlier Generation 1 readers reject the entire store for an unknown
            # phone capability. The registry publishes the full live hello separately.
            candidate["capabilities"] = [
                cap for cap in description["capabilities"] if cap in _STORED_PHONE_CAPABILITIES
            ]
            # A fresh pairing needs fresh consent even with the same installation key.
            candidate["android_agents"] = (
                existing["android_agents"] if existing and existing["actor"] == actor else {}
            )
        if existing != candidate:
            self._write({**self.entries, computer_id: candidate})
        return computer_id

    def set_phone_agent(
        self, computer_id: str, agent_id: str, created_at: str, allowed: bool
    ) -> None:
        entry = self.entries[computer_id]
        grants = dict(entry["android_agents"])
        if allowed:
            grants[agent_id] = created_at
        else:
            grants.pop(agent_id, None)
        if grants != entry["android_agents"]:
            self._write({**self.entries, computer_id: {**entry, "android_agents": grants}})

    def forget(self, computer_id: str) -> None:
        """Remove a registration; its installation can register again as new."""
        if computer_id in self.entries:
            self._write({key: value for key, value in self.entries.items() if key != computer_id})

    def _check_name(self, computer_id: str | None, name: str) -> None:
        folded = normalize_device_name(name).casefold()
        if folded in _RESERVED_NAMES:
            raise ComputerClaimError(
                "computer_name_reserved",
                f"The name {name!r} is reserved for the server itself. Choose another "
                "name for this computer in its app.",
            )
        if any(
            other_id != computer_id and normalize_device_name(entry["name"]).casefold() == folded
            for other_id, entry in self.entries.items()
        ):
            raise ComputerClaimError(
                "computer_name_taken",
                f"Another computer on this server is already named {name!r}. Choose "
                "another name for this computer in its app.",
            )

    def _write(self, entries: dict[str, dict[str, Any]]) -> None:
        if self.path is not None:
            write_json_document(
                self.path,
                {
                    "computers": [
                        {**entry, "platform": "linux"} if entry["platform"] == "android" else entry
                        for entry in entries.values()
                    ]
                },
                JsonDocumentFormat("computers", 1, _SHAPE, validate_computers_data),
                owner_only=True,
            )
        self.entries = entries
