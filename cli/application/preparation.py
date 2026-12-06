"""Prepare one signed channel candidate for the current installation.

The independent worker only downloads, stages and checks dependencies. The
explicit update worker shares its preparation lock, so it can adopt a ready
candidate or do the ordinary preparation itself. The record grants no
authority to activate anything.
"""

from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import psutil  # type: ignore[import-untyped]

from cli.application import availability
from cli.application._payload_receipt import AUTOMATIC_RECEIPT, load_receipt, save_receipt
from cli.application.operations import spawn_update_process, worker_identity_alive
from cli.application.packages import (
    ActivationVerification,
    ReleaseOfferChangedError,
    digest,
    download_release,
    require_access_compatible_release,
    require_version_switch_release,
    stage_package,
)
from cli.application.state import (
    ApplicationError,
    Installation,
    contained,
    ensure_not_removing,
    exclusive,
    load_installation,
    operations,
    read_json,
    timestamp,
    write_json,
)
from core.utils.file_status import exists_strict, is_file_strict
from core.utils.ids import is_safe_id, new_id
from core.utils.log_conditions import LoggedConditions
from core.utils.server_control import process_started
from core.utils.timestamps import parse_timestamp

if TYPE_CHECKING:
    from collections.abc import Callable

_LOGGER = logging.getLogger("vbot.application.preparation")
_SCHEDULE_FAILURES = LoggedConditions()
_RECORD = "update-preparation.json"
WORKSPACE_NAME = "update-preparation"
_RETRY_INTERVAL = timedelta(hours=1)


class PreparedCandidateError(ApplicationError):
    """A previously verified automatic candidate can no longer be adopted."""

    def __init__(self, version_id: str, attempt_id: str, reason: str) -> None:
        self.version_id = version_id
        self.attempt_id = attempt_id
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class _Preparation:
    id: str
    channel: str
    base: str
    version_id: str | None
    signing_key: str
    attempted_at: str
    phase: str = "preparing"
    worker_pid: int | None = None
    worker_created: float | None = None
    manifest_sha256: str | None = None
    receipt_sha256: str | None = None

    def save(self, install: Installation) -> None:
        write_json(contained(install.root, _RECORD), {"schema_version": 1, **asdict(self)})

    def matches(self, install: Installation, version_id: str | None) -> bool:
        return (
            self.channel == install.channel
            and self.base == install.version().name
            and self.version_id == version_id
            and self.signing_key == _key_id(install)
        )

    def alive(self) -> bool:
        return self.phase == "preparing" and worker_identity_alive(
            self.worker_pid, self.worker_created
        )


def _read(install: Installation) -> _Preparation | None:
    try:
        value = read_json(contained(install.root, _RECORD), limit=4096)
        if value.pop("schema_version", None) != 1:
            return None
        record = _Preparation(**value)
        if record.phase not in {"preparing", "ready", "failed"}:
            return None
        if not is_safe_id(record.id) or not is_safe_id(record.base):
            return None
        if record.version_id is not None and not is_safe_id(record.version_id):
            return None
        if not isinstance(record.attempted_at, str):
            return None
        if record.worker_pid is not None and type(record.worker_pid) is not int:
            return None
        if record.worker_created is not None and type(record.worker_created) not in {int, float}:
            return None
        if record.phase == "ready" and not isinstance(record.manifest_sha256, str):
            return None
        return record
    except ApplicationError, OSError, TypeError:
        return None


def _key_id(install: Installation) -> str:
    return hashlib.sha256(install.release_public_key.encode("utf-8")).hexdigest()


def _offer(install: Installation) -> str | None:
    checked = availability.read(install)
    if checked is None or checked.available is None:
        return None
    return checked.available.version_id


def _ready(
    install: Installation, record: _Preparation | None, version_id: str
) -> _Preparation | None:
    if (
        record is not None
        and record.phase == "ready"
        and record.matches(install, version_id)
        and is_file_strict(install.version(version_id) / "release.json")
    ):
        return record
    return None


def ready(install: Installation, version_id: str) -> bool:
    """Whether this offer has a prepared candidate for the current base and channel."""
    try:
        current = load_installation(install.root)
        return (
            _ready(current, _read(current), version_id) is not None
            and _offer(current) == version_id
        )
    except ApplicationError, OSError:
        return False


def pending(install: Installation, version_id: str) -> bool:
    """Whether an independent worker is preparing this offer."""
    try:
        current = load_installation(install.root)
        record = _read(current)
        return bool(record and record.matches(current, version_id) and record.alive())
    except ApplicationError, OSError:
        return False


def retained_version(install: Installation) -> str | None:
    """The one automatic candidate the version-retention owner must keep."""
    record = _read(install)
    if record is None or record.version_id is None:
        return None
    current = load_installation(install.root)
    checked = availability.read(current)
    if checked is not None and (
        checked.available is None or checked.available.version_id != record.version_id
    ):
        return None
    return record.version_id if _ready(current, record, record.version_id) is not None else None


def _retry_due(record: _Preparation) -> bool:
    try:
        attempted = parse_timestamp(record.attempted_at)
    except ValueError:
        return True
    return not attempted <= _utc_now() < attempted + _RETRY_INTERVAL


def _utc_now() -> datetime:
    return datetime.now(UTC)


def schedule(install: Installation, checked: availability.Availability) -> None:
    """Start preparation from a background observer and return after dispatch."""
    try:
        if _schedule(install, checked) and _SCHEDULE_FAILURES.ended(install.root):
            _LOGGER.info("Application update preparation scheduling recovered")
    except (ApplicationError, OSError) as exc:
        if _SCHEDULE_FAILURES.started(install.root, (type(exc), str(exc))):
            _LOGGER.warning("Could not schedule application update preparation (reason=%s)", exc)


def _schedule(install: Installation, checked: availability.Availability) -> bool:
    """Whether this observation confirms scheduling is healthy."""
    offered = checked.available.version_id if checked.available else None
    if checked.error or (offered is not None and not is_safe_id(offered)):
        return False
    current = load_installation(install.root)
    record = _read(current)
    if offered is None and record is None:
        return True
    if record is not None and record.matches(current, offered):
        if record.alive() or (offered is not None and _ready(current, record, offered)):
            return True
        if not _retry_due(record):
            return False
    with exclusive(current.root, "dispatch", timeout=5):
        ensure_not_removing(current.root)
        current = load_installation(current.root)
        if (
            not current.release_public_key
            or checked.active_version_id != current.version().name
            or checked.channel != current.channel
            or _offer(current) != offered
            or any(not item.terminal for item in operations(current))
        ):
            return False
        record = _read(current)
        if record is not None and record.alive():
            return True
        if offered is None and record is None:
            return True
        if offered is not None and _ready(current, record, offered):
            return True
        if record is not None and record.matches(current, offered) and not _retry_due(record):
            return False
        record = _Preparation(
            new_id("prep"),
            current.channel,
            current.version().name,
            offered,
            _key_id(current),
            timestamp(),
        )
        # Publish one attempt even if dispatch or the requester dies before
        # the worker claims it. The retry interval applies to that attempt too.
        record.save(current)
        try:
            pid, created = spawn_update_process(
                current, ["--prepare", record.id], "update-preparation-startup.log"
            )
            replace(record, worker_pid=pid, worker_created=created).save(current)
        except ApplicationError, OSError:
            replace(record, phase="failed").save(current)
            raise
        return True


def run(install: Installation, attempt_id: str) -> None:
    """Settle a recorded preparation attempt in the independent worker."""
    # Dispatch reserved the worker PID and creation time before release.
    with exclusive(install.root, "dispatch", timeout=5):
        record = _read(install)
        if (
            record is None
            or record.id != attempt_id
            or record.phase != "preparing"
            or record.worker_pid != os.getpid()
            or record.worker_created is None
            or abs(record.worker_created - process_started(psutil.Process())) >= 0.001
        ):
            return
    with exclusive(install.root, "preparation", timeout=3600):
        current = load_installation(install.root)
        try:
            if record.version_id is not None and record.matches(current, _offer(current)):
                # Clean a superseded candidate and attempt workspace before
                # allocating another complete version.
                _cleanup(current)
                _prepare(current, record)
        except ReleaseOfferChangedError:
            availability.check(current)
        except (ApplicationError, OSError) as exc:
            _LOGGER.warning("Application update preparation failed (reason=%s)", exc)
        except Exception:
            _LOGGER.exception("Application update preparation failed")
        finally:
            cleaned = _cleanup(current)
            latest = _read(current)
            if latest is not None and latest.id == record.id and latest.phase == "preparing":
                if record.version_id is None and cleaned:
                    contained(current.root, _RECORD).unlink(missing_ok=True)
                else:
                    replace(record, phase="failed").save(current)


def _cleanup(install: Installation) -> bool:
    from cli.application.retention import remove_retired, retire

    try:
        with exclusive(install.root, timeout=30):
            paths, retired = retire(install)
        return remove_retired(install, paths) and retired
    except ApplicationError, OSError:
        _LOGGER.debug("Deferred automatic update cleanup", exc_info=True)
        return False


def _prepare(install: Installation, record: _Preparation) -> None:
    from cli.application.dependencies import prepare_for_version

    archive = download_release(install, WORKSPACE_NAME, reviewed_version_id=record.version_id)
    if archive is None:
        return
    install = load_installation(install.root)
    if not record.matches(install, _offer(install)):
        return
    # Version publication and removal both take the preparation lock. Staging
    # can fetch a runtime, so it leaves the server lifecycle lock available.
    verification = ActivationVerification(collect_receipt=True)
    candidate = stage_package(
        install, archive, staging_name=WORKSPACE_NAME, verification=verification
    )
    if candidate != record.version_id:
        raise ApplicationError("The prepared update has a different release identity")
    manifest_path = install.version(candidate) / "release.json"
    manifest = verification.release or read_json(manifest_path, limit=32 * 1024**2)
    manifest_sha256 = verification.manifest_sha256 or digest(manifest_path)
    active_manifest = read_json(install.version() / "release.json", limit=32 * 1024**2)
    if active_manifest.get("version_switch_protocol") is not None:
        require_version_switch_release(manifest)
    # An equal runtime already shares the active site. Resolving a different
    # runtime writes only that inactive fingerprint; the activation worker will
    # check again against the current recipe before it stops the server.
    prepare_for_version(install, candidate)
    receipt_sha256 = save_receipt(install.root, AUTOMATIC_RECEIPT, verification.receipt)
    with exclusive(install.root, timeout=30):
        install = load_installation(install.root)
        checked = availability.read(install)
        if (
            checked is None
            or checked.available is None
            or not record.matches(install, checked.available.version_id)
        ):
            return
        # The older tray also reads this ready record. Establish the notice
        # requirement against the bound manifest before publishing that record.
        if verification.notes_expected or checked.notes_expected:
            availability.require_advertised_notice(manifest)
        require_access_compatible_release(manifest, install.access)
        replace(
            record,
            phase="ready",
            manifest_sha256=manifest_sha256,
            receipt_sha256=receipt_sha256,
        ).save(install)
        _LOGGER.info("Application update prepared (version=%s)", candidate)


def prepared_path(install: Installation, version_id: str) -> tuple[Path, str] | None:
    """Check the ready record's binding to the manifest from the signed package."""
    record = _read(install)
    if record is None or record.phase != "ready" or not record.matches(install, version_id):
        return None
    path = install.version(version_id)
    if not exists_strict(path, follow_symlinks=False):
        # Cleanup can retire the tree even when its status record is unwritable.
        return None
    manifest_path = path / "release.json"
    if not is_file_strict(manifest_path) or digest(manifest_path) != record.manifest_sha256:
        raise PreparedCandidateError(
            version_id,
            record.id,
            "The prepared update's signed manifest changed after verification",
        )
    return path, record.id


def _mark_damaged(install: Installation, record: _Preparation) -> None:
    try:
        replace(record, phase="failed", attempted_at=timestamp()).save(install)
    except ApplicationError, OSError:
        _LOGGER.warning(
            "Could not record damaged update candidate (attempt=%s)", record.id, exc_info=True
        )


def invalidate(install: Installation, error: PreparedCandidateError) -> None:
    """Retire an exact candidate that failed verification during notice review."""
    from cli.application.retention import remove_retired, retire

    try:
        with (
            exclusive(install.root, "preparation", timeout=5),
            exclusive(install.root, timeout=5),
        ):
            install = load_installation(install.root)
            record = _read(install)
            if (
                record is None
                or record.id != error.attempt_id
                or record.phase != "ready"
                or not record.matches(install, error.version_id)
            ):
                return
            _mark_damaged(install, record)
            paths, _ = retire(install, damaged_candidate=error.version_id)
        remove_retired(install, paths)
    except ApplicationError, OSError:
        _LOGGER.warning("Deferred cleanup of a damaged prepared update", exc_info=True)


def adopt(
    install: Installation,
    reviewed_version_id: str | None,
    *,
    progress: Callable[[str, str | None], None],
    verification: ActivationVerification,
) -> str | None:
    """Verify a prepared channel candidate in place, without a network request."""
    record = _read(install)
    if record is None or record.phase != "ready":
        return None
    checked = availability.read(install)
    if checked is None or checked.available is None:
        return None
    offered = checked.available.version_id
    if (reviewed_version_id is not None and reviewed_version_id != offered) or not record.matches(
        install, offered
    ):
        return None
    try:
        prepared = prepared_path(install, offered)
        if prepared is None:
            return None
        path, _ = prepared
        progress("Verifying the prepared version", None)
        assert record.manifest_sha256 is not None
        verification.require_manifest(record.manifest_sha256)
        verification.manifest_sha256 = record.manifest_sha256
        verification.notes_expected = checked.notes_expected
        verification.collect_receipt = True
        verification.receipt = load_receipt(
            install.root,
            AUTOMATIC_RECEIPT,
            digest=record.receipt_sha256,
            manifest_sha256=record.manifest_sha256,
        )
        return stage_package(install, path, verification=verification)
    except (ApplicationError, OSError) as exc:
        _mark_damaged(install, record)
        raise PreparedCandidateError(offered, record.id, str(exc)) from exc
