"""Disposable change evidence bound to a verified installed release manifest."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from cli.application._package_payload import MAX_FILES
from cli.application.state import ApplicationError, contained
from core.utils.atomic import atomic_write_text

if TYPE_CHECKING:
    from pathlib import Path

    from cli.application._ntfs_revision import Revision

_MAX_RECEIPT_BYTES = 64 * 1024**2
_FILE_ID = re.compile(r"[0-9a-f]{32}")
_LOGGER = logging.getLogger("vbot.application.packages")
AUTOMATIC_RECEIPT = "update-preparation.receipt.json"
MANUAL_RECEIPT = "update-manual.receipt.json"


def _revision(value: object) -> Revision:
    if not isinstance(value, list) or len(value) != 5:
        raise ValueError("Invalid NTFS revision")
    volume, file_id, usn, change, size = value
    if (
        type(volume) is not int
        or not 0 <= volume < 2**64
        or not isinstance(file_id, str)
        or _FILE_ID.fullmatch(file_id) is None
        or type(usn) is not int
        or not 0 < usn < 2**63
        or type(change) is not int
        or not 0 < change < 2**63
        or type(size) is not int
        or not 0 <= size < 2**63
    ):
        raise ValueError("Invalid NTFS revision")
    return volume, file_id, usn, change, size


@dataclass(frozen=True, slots=True)
class PayloadReceipt:
    boot: str
    volume: str
    journal_id: int
    journal_watermark: int
    manifest_sha256: str
    anchor: Revision
    files: dict[str, Revision]

    def save(self, path: Path) -> str:
        content = (
            json.dumps(
                {
                    "schema_version": 1,
                    "boot": self.boot,
                    "volume": self.volume,
                    "journal_id": self.journal_id,
                    "journal_watermark": self.journal_watermark,
                    "manifest_sha256": self.manifest_sha256,
                    "anchor": self.anchor,
                    "files": self.files,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + "\n"
        )
        encoded = content.encode()
        if len(encoded) > _MAX_RECEIPT_BYTES:
            raise ApplicationError("Prepared payload receipt is too large")
        atomic_write_text(path, content, mode=0o600)
        return hashlib.sha256(encoded).hexdigest()

    @classmethod
    def load(cls, path: Path, *, digest: str, manifest_sha256: str) -> PayloadReceipt | None:
        try:
            with path.open("rb") as handle:
                content = handle.read(_MAX_RECEIPT_BYTES + 1)
            if len(content) > _MAX_RECEIPT_BYTES or hashlib.sha256(content).hexdigest() != digest:
                return None
            record = json.loads(content)
            if (
                not isinstance(record, dict)
                or record.get("schema_version") != 1
                or record.get("manifest_sha256") != manifest_sha256
            ):
                return None
            boot, volume = record["boot"], record["volume"]
            journal_id, journal_watermark = record["journal_id"], record["journal_watermark"]
            anchor, files = _revision(record["anchor"]), record["files"]
            if (
                not isinstance(boot, str)
                or _FILE_ID.fullmatch(boot) is None
                or not isinstance(volume, str)
                or _FILE_ID.fullmatch(volume) is None
                or type(journal_id) is not int
                or not 0 < journal_id < 2**64
                or type(journal_watermark) is not int
                or not anchor[2] < journal_watermark < 2**63
                or not isinstance(files, dict)
                or len(files) > MAX_FILES
            ):
                return None
            revisions = {name: _revision(revision) for name, revision in files.items()}
            if any(
                revision[0] != anchor[0] or revision[2] >= journal_watermark
                for revision in revisions.values()
            ):
                return None
            return cls(
                boot, volume, journal_id, journal_watermark, manifest_sha256, anchor, revisions
            )
        except OSError, KeyError, ValueError, RecursionError:
            return None


def save_receipt(root: Path, slot: str, receipt: PayloadReceipt | None) -> str | None:
    if receipt is not None:
        try:
            return receipt.save(contained(root, slot))
        except ApplicationError, OSError:
            _LOGGER.debug("Could not save prepared payload receipt", exc_info=True)
    return None


def load_receipt(
    root: Path, slot: str, *, digest: str | None, manifest_sha256: str | None
) -> PayloadReceipt | None:
    if isinstance(digest, str) and manifest_sha256 is not None:
        try:
            return PayloadReceipt.load(
                contained(root, slot), digest=digest, manifest_sha256=manifest_sha256
            )
        except ApplicationError:
            _LOGGER.debug("Could not read prepared payload receipt", exc_info=True)
    return None
