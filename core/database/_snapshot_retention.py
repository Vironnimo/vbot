"""Named retention claims within the snapshot owner's operation lock.

An updater keeps the snapshot needed by its retained application version.
Ordinary count, byte and free-space cleanup cannot remove such a snapshot.
An unreadable claim record refuses cleanup rather than guessing which data
is still needed. Owners release their own claims after publishing a successor.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from core.database._files import directories_present, read_optional_record
from core.database._snapshot_manifest import _SNAPSHOT_ID_PATTERN, snapshot_root
from core.database.errors import DatabaseUnavailableError
from core.database.marker import operation_lock
from core.utils.atomic import atomic_write_text
from core.utils.ids import is_safe_id

_MAX_RETENTION_BYTES = 64 * 1024


def retention_path(data_dir: Path) -> Path:
    return snapshot_root(data_dir) / "retention.json"


def _read(data_dir: Path) -> dict[str, Any]:
    path = retention_path(data_dir)
    try:
        directories_present(path.parent)
        raw = read_optional_record(path, limit=_MAX_RETENTION_BYTES)
        if raw is None:
            return {"format_version": 1, "owners": {}}
        value = json.loads(raw)
        if (
            not isinstance(value, dict)
            or type(value.get("format_version")) is not int
            or value["format_version"] != 1
            or not isinstance(value.get("owners"), dict)
            or any(
                not is_safe_id(owner)
                or not isinstance(snapshot, str)
                or _SNAPSHOT_ID_PATTERN.fullmatch(snapshot) is None
                for owner, snapshot in value["owners"].items()
            )
        ):
            raise ValueError("invalid retention claims")
        return value
    except (OSError, ValueError, RecursionError) as exc:
        raise DatabaseUnavailableError("snapshot retention claims cannot be read") from exc


def retained_snapshot_ids(data_dir: Path) -> set[str]:
    """Read retention claims; the caller holds the data-store operation lock."""
    return set(_read(data_dir)["owners"].values())


def retained_snapshot_id(data_dir: Path, owner: str) -> str | None:
    """The snapshot bound to one owner; the caller holds the operation lock."""
    snapshot = _read(data_dir)["owners"].get(owner)
    return str(snapshot) if snapshot is not None else None


def retain_snapshot_locked(data_dir: Path, owner: str, snapshot_id: str) -> None:
    """Claim a verified, published snapshot before capture's lock is released."""
    if not is_safe_id(owner) or _SNAPSHOT_ID_PATTERN.fullmatch(snapshot_id) is None:
        raise ValueError("invalid snapshot retention owner or snapshot id")
    value = _read(data_dir)
    value["owners"][owner] = snapshot_id
    _write(data_dir, value)


@contextmanager
def retain_snapshot_for_publication_locked(
    data_dir: Path, owners: Collection[str], snapshot_id: str
) -> Iterator[None]:
    """Set claims before publishing a raw checkpoint and restore them if publication fails."""
    if any(not is_safe_id(owner) for owner in owners) or (
        _SNAPSHOT_ID_PATTERN.fullmatch(snapshot_id) is None
    ):
        raise ValueError("invalid snapshot retention owner or snapshot id")
    previous = _read(data_dir)
    claims = previous["owners"] | dict.fromkeys(owners, snapshot_id)
    try:
        _write(data_dir, {**previous, "owners": claims})
        yield
    except BaseException:
        if _read(data_dir) != previous:
            _write(data_dir, previous)
        raise


def release_snapshot_retention(data_dir: Path, owner: str) -> None:
    """Release one owner's claim, leaving other owners and the snapshot intact."""
    with operation_lock(data_dir):
        release_snapshot_retentions_locked(data_dir, (owner,))


def release_snapshot_retentions_locked(
    data_dir: Path, owners: Collection[str], *, protected_snapshot_ids: Collection[str] = ()
) -> None:
    """Release obsolete claims in one record write while the operation lock is held."""
    if any(not is_safe_id(owner) for owner in owners):
        raise ValueError("invalid snapshot retention owner")
    value = _read(data_dir)
    claims = value["owners"]
    obsolete = {
        owner for owner in owners if owner in claims and claims[owner] not in protected_snapshot_ids
    }
    if obsolete:
        for owner in obsolete:
            del claims[owner]
        _write(data_dir, value)


def _write(data_dir: Path, value: dict[str, Any]) -> None:
    payload = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    # Never replace readable claims with a record the next operation must reject.
    if len(payload.encode("utf-8")) > _MAX_RETENTION_BYTES:
        raise DatabaseUnavailableError("snapshot retention claims exceed the size limit")
    atomic_write_text(retention_path(data_dir), payload, mode=0o600, write_through=True)
