"""Operator-safe evidence about an update checkpoint before publication."""

from __future__ import annotations

import json
import logging
import stat
from pathlib import Path

from core.database._snapshot_manifest import capture_order
from core.database._snapshot_verification import UNUSABLE_COPY_ERRORS
from core.database._update_checkpoint import (
    _directory_present,
    raw_update_checkpoint_ids,
    raw_update_checkpoint_path,
    read_raw_update_checkpoint,
)
from core.database.errors import DatabaseCorruptError, DatabaseError
from core.utils.atomic import atomic_write_text, read_replaced_bytes
from core.utils.file_status import is_link_status, stat_or_none
from core.utils.timestamps import is_canonical_timestamp, utc_now_timestamp

_LOGGER = logging.getLogger("vbot.database")
_FAILURE_FILE = "verification.json"
_FAILURE_LIMIT = 1024
_FAILURE_REASONS = {
    "integrity_check_failed": "The captured files failed hash or integrity verification.",
    "verification_unavailable": (
        "The checkpoint could not be verified. See the application update log."
    ),
}


def record_checkpoint_verification_failure(
    data_dir: Path, snapshot_id: str, error: BaseException
) -> None:
    """Record a failed attempt while the caller owns the finalization lease."""
    code = (
        "integrity_check_failed"
        if isinstance(error, UNUSABLE_COPY_ERRORS)
        else "verification_unavailable"
    )
    try:
        directory = raw_update_checkpoint_path(data_dir, snapshot_id)
        if _directory_present(directory.parent) and _directory_present(directory):
            atomic_write_text(
                directory / _FAILURE_FILE,
                json.dumps(
                    {
                        "format_version": 1,
                        "code": code,
                        "observed_at": utc_now_timestamp(),
                        "retry": "automatic" if code == "verification_unavailable" else "explicit",
                    }
                )
                + "\n",
                mode=0o600,
                write_through=True,
            )
    except DatabaseError, OSError:
        _LOGGER.warning("Could not save update checkpoint status (snapshot=%s)", snapshot_id)


def read_checkpoint_verification_failure(data_dir: Path, snapshot_id: str) -> dict[str, str] | None:
    """Read the last failed attempt without reading captured member bytes."""
    directory = raw_update_checkpoint_path(data_dir, snapshot_id)
    if not _directory_present(directory.parent) or not _directory_present(directory):
        return None
    path = directory / _FAILURE_FILE
    status = stat_or_none(path, follow_symlinks=False)
    if status is None:
        return None
    if (
        is_link_status(status)
        or not stat.S_ISREG(status.st_mode)
        or status.st_size > _FAILURE_LIMIT
    ):
        raise DatabaseCorruptError("the update checkpoint verification record is invalid")
    try:
        record = json.loads(read_replaced_bytes(path, limit=_FAILURE_LIMIT))
    except FileNotFoundError:
        # Publication may have just retired the source directory.
        return None
    except (ValueError, RecursionError) as exc:
        raise DatabaseCorruptError("the update checkpoint verification record is invalid") from exc
    if not isinstance(record, dict) or type(record.get("format_version")) is not int:
        raise DatabaseCorruptError("the update checkpoint verification record is invalid")
    code, observed_at = record.get("code"), record.get("observed_at")
    if (
        record["format_version"] != 1
        or not isinstance(code, str)
        or code not in _FAILURE_REASONS
        or not isinstance(observed_at, str)
        or not is_canonical_timestamp(observed_at)
    ):
        raise DatabaseCorruptError("the update checkpoint verification record is invalid")
    # Older writers also used verification_unavailable for some permanent failures.
    retry = (
        "explicit"
        if code == "integrity_check_failed"
        else ("automatic" if record.get("retry") == "automatic" else "once")
    )
    return {
        "code": code,
        "reason": _FAILURE_REASONS[code],
        "observed_at": observed_at,
        "retry": retry,
    }


def pending_update_checkpoint_status(
    data_dir: Path,
) -> tuple[list[dict[str, str | None]], str | None]:
    """Summarize private checkpoints independently of verified snapshot inventory."""
    try:
        ids = raw_update_checkpoint_ids(data_dir)
    except DatabaseError:
        return [], "The update checkpoint inventory is unavailable."
    entries: list[tuple[tuple[int, str, str], dict[str, str | None]]] = []
    for snapshot_id in ids:
        # Keep unreadable captures visible after the ordered inventory.
        order = (-1, "", snapshot_id)
        captured_at: str | None = None
        try:
            checkpoint = read_raw_update_checkpoint(data_dir, snapshot_id)
            if checkpoint is None:
                # The verified copy has been published and the raw one retired.
                continue
            captured_at = checkpoint.created_at
            order = capture_order(checkpoint)
            failure = read_checkpoint_verification_failure(data_dir, snapshot_id)
        except DatabaseError, OSError:
            state = "unavailable"
            details = {"reason": "The update checkpoint metadata is unavailable."}
        else:
            state = "verification_failed" if failure is not None else "pending_verification"
            details = (
                {key: failure[key] for key in ("code", "reason", "observed_at")} if failure else {}
            )
        entries.append(
            (
                order,
                {"snapshot_id": snapshot_id, "captured_at": captured_at, "state": state, **details},
            )
        )
    entries.sort(key=lambda entry: entry[0], reverse=True)
    pending = [item for _, item in entries]
    for item in pending:
        if "reason" in item:
            return pending, f"Update checkpoint {item['snapshot_id']}. {item['reason']}"
    return pending, None
