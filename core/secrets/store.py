"""The Secret Store: credentials and OAuth tokens encrypted at rest.

One Generation 1 JSON document, ``<data-dir>/secrets.json`` (owner-only), holds
every entry sealed on its own with AES-256-GCM under the store's data key
(:mod:`core.secrets._crypto`); the key is protected per system
(:mod:`core.secrets._keys`). The document holds only ciphertext, so it is a
member of data snapshots and configuration backups like any other document.

A store is in one of three states:

- ``absent``: no document. Reads are empty; the first write creates the store
  and its key.
- ``available``: the document loads and the key opens its key check. An entry
  that does not authenticate is damaged: it reads as missing, is reported, and
  stays untouched until it is replaced or removed explicitly.
- ``unavailable``: the document cannot be read or validated, or its key is
  missing, wrong or cannot be opened. Reads are empty, every write is refused,
  and nothing is ever overwritten; only :meth:`SecretStore.reset`, an explicit
  operator command, moves the store to quarantine and starts a new one.

A read that fails with an I/O error (a scanner or backup tool holding the file,
a key file that cannot be read) is retried briefly; when it keeps failing, the
store reads as unavailable for that access only and the next access tries
again. A document that does not validate, or a key that is missing or wrong,
stays unavailable until the document changes.

Every write holds ``<data-dir>/secrets.lock``, an OS-owned file lock, around
its read-modify-write, so writers in different processes (the server, the
CLI, an update's verification start) never lose each other's changes.

Entry values are never logged.
"""

from __future__ import annotations

import copy
import os
import re
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import IO, Any, Final

from core.config_validation import (
    JsonValidationReport,
    add_error,
    read_json_file,
)
from core.json_documents import (
    JsonDocumentWriteError,
    document_change,
    write_json_document,
)
from core.secrets._crypto import (
    associated_data,
    encryption_backend,
    fingerprint,
    open_sealed,
    seal,
)
from core.secrets._document import (
    AGENT_SECRETS as AGENT_SECRETS,
)
from core.secrets._document import (
    CREDENTIALS as CREDENTIALS,
)
from core.secrets._document import (
    ENTRY_NAME_PATTERN as ENTRY_NAME_PATTERN,
)
from core.secrets._document import (
    OAUTH_TOKENS as OAUTH_TOKENS,
)
from core.secrets._document import (
    PLAINTEXT_IMPORT_FIELD as PLAINTEXT_IMPORT_FIELD,
)
from core.secrets._document import (
    SECRET_STORE_FILE_NAME as SECRET_STORE_FILE_NAME,
)
from core.secrets._document import (
    SECRET_STORE_FORMAT as SECRET_STORE_FORMAT,
)
from core.secrets._document import (
    SECRET_STORE_FORMAT_VERSION as SECRET_STORE_FORMAT_VERSION,
)
from core.secrets._document import (
    SECRET_STORE_SHAPE as SECRET_STORE_SHAPE,
)
from core.secrets._document import (
    SECTIONS as SECTIONS,
)
from core.secrets._document import (
    WEBHOOK_SECRETS as WEBHOOK_SECRETS,
)
from core.secrets._document import (
    Section as Section,
)
from core.secrets._document import (
    validate_secret_store_data as validate_secret_store_data,
)
from core.secrets._keys import (
    KEY_FILE_PROTECTION,
    KeyProtection,
)
from core.secrets._store_lock import LOCK_FILE_NAME as LOCK_FILE_NAME
from core.secrets._store_lock import StoreWriteLock, lock_handle
from core.secrets._store_lock import _release_write_lock as _release_write_lock
from core.secrets._store_views import SecretStoreState as SecretStoreState
from core.secrets._store_views import SecretStoreStatus as SecretStoreStatus
from core.secrets._store_views import StoreViews, _section, _unavailable_message, _View
from core.secrets._transaction import SecretEntryUnavailableError as SecretEntryUnavailableError
from core.secrets._transaction import SecretStoreError as SecretStoreError
from core.secrets._transaction import SecretStoreUnavailableError as SecretStoreUnavailableError
from core.secrets._transaction import SecretTransaction as SecretTransaction
from core.secrets._transaction import _damaged_entry, _entry_revision
from core.secrets._transaction import _entry_for_log as _entry_for_log
from core.utils.atomic import atomic_write_bytes
from core.utils.file_status import stat_or_none
from core.utils.logging import get_logger
from core.utils.owner_only import restrict_to_owner

#: The quarantine child of a store that ``reset`` replaced.
QUARANTINE_NAME = "secret-store"

# A document modified this recently may change again within the same filesystem
# timestamp tick, so its stat stamp cannot prove it unchanged yet.
_RACY_WINDOW_NS = 3_000_000_000
# A read that fails with an I/O error is repeated after these delays; scanners
# and backup tools release a file within milliseconds.
_READ_RETRY_DELAYS = (0.05, 0.2)
# How long a write waits for another process's write to finish.
_WRITE_LOCK_TIMEOUT_SECONDS = 30.0
# Tests patch this seam instead of the process-wide ``time.sleep``.
_sleep = time.sleep

_LOGGER = get_logger("secrets")


#: Whether credential names ignore case, as environment-variable names do on Windows.
CREDENTIAL_NAMES_IGNORE_CASE: Final = sys.platform == "win32"
#: A credential name: an environment-variable name, since consumers resolve
#: credentials by it and Storage, the RPCs and the CLI accept only such names.
#: Stricter than ``ENTRY_NAME_PATTERN``, which also admits OAuth token ids.
CREDENTIAL_NAME_PATTERN: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,199}$")


def credential_name_key(name: str) -> str:
    """The name under which ``name`` is one credential on this system.

    Uppercase on Windows, where the process environment ignores case and
    ``os.environ`` reports names uppercased; ``name`` itself elsewhere.
    """
    return name.upper() if CREDENTIAL_NAMES_IGNORE_CASE else name


def fold_credential_names(entries: Mapping[str, str]) -> dict[str, str]:
    """One entry per credential of ``entries``, chosen the same way on every call.

    On Windows, names differing only in case are one credential: its
    all-uppercase spelling wins, otherwise the first spelling in sorted order.
    Elsewhere every name is its own credential.
    """
    if not CREDENTIAL_NAMES_IGNORE_CASE:
        return dict(entries)
    chosen: dict[str, str] = {}
    for name in sorted(entries):
        key = credential_name_key(name)
        current = chosen.get(key)
        if current is None or (name == key and current != key):
            chosen[key] = name
    return {name: entries[name] for name in sorted(chosen.values())}


@dataclass(frozen=True)
class SecretStoreReset:
    """The outcome of :meth:`SecretStore.reset`."""

    quarantine: Path | None
    status: SecretStoreStatus


class SecretStore:
    """Owns ``<data-dir>/secrets.json``: one instance per data directory and process.

    Thread-safe: every read and write holds one lock, and every write re-reads
    the document first while it holds the inter-process write lock.
    ``protections`` are the key protections this process can open; the first
    one protects a new store.
    Offline diagnostics disable ``repair_permissions`` to leave file permissions alone.
    """

    def __init__(
        self,
        data_dir: str | Path,
        *,
        protections: Sequence[KeyProtection] | None = None,
        repair_permissions: bool = True,
    ) -> None:
        self.data_dir = Path(data_dir).expanduser()
        self.path = self.data_dir / SECRET_STORE_FILE_NAME
        self._views = StoreViews(self.path, protections)
        self._lock = RLock()
        self._private_stamp: tuple[int, int, int] | None = None
        self._repair_permissions = repair_permissions
        self._write_lock = StoreWriteLock(self.data_dir)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def status(self) -> SecretStoreStatus:
        """The store's state, counts and damaged entries."""
        with self._lock:
            return self._views.status(self._current())

    def entries(self, section: Section, *, require_available: bool = False) -> dict[str, str]:
        """Return readable entries. By default an unavailable store reads as empty."""
        with self._lock:
            view = self._current()
            if require_available and view.state != "available":
                raise SecretStoreUnavailableError(_unavailable_message(view))
            return dict(view.values.get(section, {}))

    def entry(self, section: Section, name: str) -> str | None:
        """One entry, or ``None`` when it is not stored.

        Raises :class:`SecretStoreUnavailableError` while the store is
        unavailable and :class:`SecretEntryUnavailableError` for a damaged entry.
        """
        with self._lock:
            view = self._current()
            if view.state == "unavailable":
                raise SecretStoreUnavailableError(_unavailable_message(view))
            if name not in _section(view.document, section):
                return None
            value = view.values.get(section, {}).get(name)
            if value is None:
                raise _damaged_entry(section, name)
            return value

    def entry_names(self, section: Section) -> tuple[str, ...]:
        """Every stored name of ``section``, damaged entries included.

        Names need no key: they are listed while the key is unavailable, as
        long as the document itself loads.
        """
        with self._lock:
            return tuple(sorted(_section(self._current().document, section)))

    def entry_revisions(self, section: Section) -> dict[str, str]:
        """Snapshot entry identities for a later conditional mutation, damaged ones included."""
        with self._lock:
            view = self._current()
            if view.state == "unavailable":
                raise SecretStoreUnavailableError(_unavailable_message(view))
            return {
                name: _entry_revision(sealed)
                for name, sealed in _section(view.document, section).items()
            }

    def import_record(self, *, require_read: bool = False) -> dict[str, Any] | None:
        """Return the pending import record, optionally refusing a failed document read."""
        with self._lock:
            view = self._current()
            document = view.document
            if require_read and document is None and view.transient:
                raise SecretStoreUnavailableError(_unavailable_message(view))
            record = None if document is None else document.get(PLAINTEXT_IMPORT_FIELD)
            return copy.deepcopy(record) if isinstance(record, dict) else None

    def fingerprint(self, content: bytes) -> str:
        """A keyed digest of ``content`` under this store's key; reveals nothing without it.

        Raises :class:`SecretStoreUnavailableError` unless the store is available.
        """
        with self._lock:
            view = self._current()
            if view.state != "available" or view.key is None:
                raise SecretStoreUnavailableError(_unavailable_message(view))
            return fingerprint(view.key, content)

    def reload(self) -> SecretStoreStatus:
        """Forget the cached version and read the document again."""
        with self._lock:
            self._views.cached = None
            return self.status()

    def seal_data(
        self, content: bytes, *, purpose: str, identity: str, create_store: bool = True
    ) -> str:
        """Protect an opaque durable payload without changing its contents.

        The ciphertext belongs to this store and the caller's purpose and
        identity. Create the key before publishing the ciphertext anywhere.
        Inside a database transaction use ``create_store=False`` after ensuring
        the key exists: taking the document snapshot lock there would invert
        the snapshot's database/document lock order.
        """
        if create_store and self.status().state == "absent":
            self.update(lambda transaction: transaction.ensure_created())
        with self._lock:
            view = self._current()
            if view.state != "available" or view.key is None or view.store_id is None:
                raise SecretStoreUnavailableError(_unavailable_message(view))
            return seal(
                view.key,
                content,
                associated_data(view.store_id, str(view.key_record["id"]), purpose, identity),
            )

    def open_data(self, content: str, *, purpose: str, identity: str) -> bytes:
        """Open a payload protected by :meth:`seal_data`; never create a key."""
        with self._lock:
            view = self._current()
            if view.state != "available" or view.key is None or view.store_id is None:
                raise SecretStoreUnavailableError(_unavailable_message(view))
            return open_sealed(
                view.key,
                content,
                associated_data(view.store_id, str(view.key_record["id"]), purpose, identity),
            )

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def set_entry(self, section: Section, name: str, value: str) -> bool:
        """Store one entry; whether the stored value changed."""
        return self.update(lambda transaction: transaction.set(section, name, value))

    def remove_entry(self, section: Section, name: str) -> bool:
        """Remove one entry; whether it existed. An absent store stays absent."""
        return self.update(lambda transaction: transaction.remove(section, name))

    def update[Result](self, change: Callable[[SecretTransaction], Result]) -> Result:
        """Apply ``change`` to a fresh copy of the store and write it once.

        Creates the store when it is absent. Holds the inter-process write lock
        from the read to the write, so a concurrent writer in another process
        waits and then sees this change. Raises
        :class:`SecretStoreUnavailableError` while it is unavailable and
        :class:`SecretStoreError` when the document cannot be written; the
        document on disk is then unchanged.
        """
        # The snapshot freeze first: a waiting change keeps the locks it holds.
        # Checked before a key is created: no key file is left behind for a store
        # that cannot be written.
        with document_change(self.path), self._lock, self._write_lock.hold(_acquire_write_lock):
            view = self._load()
            if view.state == "unavailable":
                raise SecretStoreUnavailableError(_unavailable_message(view))
            if view.state == "absent":
                transaction = SecretTransaction(
                    {CREDENTIALS: {}, OAUTH_TOKENS: {}}, None, {}, create=self._create_key
                )
            else:
                assert view.document is not None and view.key is not None
                transaction = SecretTransaction(
                    copy.deepcopy(view.document),
                    view.key,
                    {section: dict(view.values.get(section, {})) for section in SECTIONS},
                )
            result = change(transaction)
            if transaction.changed:
                document = transaction.document
                if transaction.created:
                    self._require_absent()
                self._write(document)
                if transaction.created:
                    _LOGGER.info(
                        "Secret Store created (store=%s protection=%s)",
                        document["store_id"],
                        document["key"]["protection"],
                    )
            return result

    def reset(self) -> SecretStoreReset:
        """Quarantine the current document and atomically publish a new empty store.

        The old store opens again with its key. Keep it at the original path
        until its quarantine copy is written and the new store is ready.
        Refuses, under the write lock, a store that this process opens and one
        that cannot be read right now (an I/O error is no lost key).
        """
        with document_change(self.path), self._lock, self._write_lock.hold(_acquire_write_lock):
            quarantine: Path | None = None
            current = self._load()
            if current.state == "available":
                raise SecretStoreError(
                    "the Secret Store opens; reset only replaces a store whose key is lost or wrong"
                )
            if current.transient:
                raise SecretStoreError(
                    f"the Secret Store cannot be checked right now ({current.reason}); try "
                    "again, a reset only replaces a store whose key is lost or wrong"
                )
            if current.state != "absent":
                stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
                quarantine = (
                    self.data_dir
                    / "quarantine"
                    / QUARANTINE_NAME
                    / f"{stamp}-{uuid.uuid4().hex[:8]}"
                )
                try:
                    atomic_write_bytes(
                        quarantine / SECRET_STORE_FILE_NAME,
                        self.path.read_bytes(),
                        data_dir=self.data_dir,
                        owner_only=True,
                    )
                except OSError as exc:
                    raise SecretStoreError(
                        f"the Secret Store could not be copied to quarantine: {exc}"
                    ) from exc
            transaction = SecretTransaction(
                {CREDENTIALS: {}, OAUTH_TOKENS: {}}, None, {}, create=self._create_key
            )
            transaction.ensure_created()
            if quarantine is None:
                self._require_absent()
            self._write(transaction.document, reset=quarantine is not None)
            if quarantine is not None:
                _LOGGER.warning(
                    "Previous Secret Store kept in quarantine after reset (quarantine=%s)",
                    quarantine,
                )
            status = self.status()
            _LOGGER.info(
                "Secret Store created by an explicit reset (store=%s protection=%s)",
                status.store_id,
                status.protection,
            )
            return SecretStoreReset(quarantine=quarantine, status=status)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _current(self) -> _View:
        view = self._views.cached
        if (
            view is not None
            and view.stamp is not None
            and view.key_record.get("protection") != KEY_FILE_PROTECTION
        ):
            try:
                stamp = _stamp(stat_or_none(self.path))
            except OSError:
                stamp = None
            if stamp == view.stamp and time.time_ns() - stamp[2] >= _RACY_WINDOW_NS:
                return view
        return self._load()

    def _load(self) -> _View:
        view = self._read()
        self._views.publish(view)
        return view

    def _read(self) -> _View:
        """Read the document; an I/O failure is retried briefly and never cached."""
        view = self._read_once()
        for delay in _READ_RETRY_DELAYS:
            if not view.transient:
                break
            _sleep(delay)
            view = self._read_once()
        return view

    def _read_once(self) -> _View:
        try:
            with self.path.open("rb") as handle:
                stamp = _stamp(os.fstat(handle.fileno()))
                if self._repair_permissions and stamp != self._private_stamp:
                    # Also protect documents written before owner-only writes.
                    restrict_to_owner(self.path)
                    self._private_stamp = stamp
                raw = handle.read()
        except OSError as exc:
            if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
                # An open or a later read can report "not found" while the
                # directory entry still exists. Never authorize a reset on that.
                with suppress(OSError):
                    if stat_or_none(self.path, follow_symlinks=False) is None:
                        return _View("absent")
            return _View(
                "unavailable",
                reason=f"secrets.json cannot be read right now: {exc}",
                transient=True,
            )
        return self._views.open_document(raw, stamp, encryption_backend)

    def _create_key(self, document: dict[str, Any]) -> bytes:
        """Give an absent store its identity and key; the caller writes the document."""
        try:
            encryption_backend()
        except (ImportError, OSError) as error:
            raise SecretStoreUnavailableError(
                "the cryptography library cannot be loaded"
            ) from error
        return self._views.create_key(document)

    def _require_absent(self) -> None:
        """A new store never replaces a document, whatever an earlier read reported."""
        try:
            present = stat_or_none(self.path, follow_symlinks=False) is not None
        except OSError as exc:
            raise SecretStoreError(f"{self.path} cannot be checked: {exc}") from exc
        if present:
            raise SecretStoreError(
                "secrets.json appeared while a new Secret Store was being created; nothing "
                "was written"
            )

    def _write(self, document: Mapping[str, Any], *, reset: bool = False) -> None:
        try:
            self._write_lock.require_data_dir()
            write_json_document(
                self.path,
                document,
                SECRET_STORE_FORMAT,
                data_dir=self.data_dir,
                reset=reset,
                mode=0o600,
                owner_only=True,
            )
        except JsonDocumentWriteError as exc:
            raise SecretStoreUnavailableError(str(exc)) from exc
        except (OSError, TypeError, ValueError) as exc:
            raise SecretStoreError(f"secrets.json could not be written: {exc}") from exc
        finally:
            # The next read loads the version on disk, written or not.
            self._views.cached = None


def validate_secret_store_file(path: str | Path) -> JsonValidationReport:
    """Validate ``secrets.json`` and check that its key opens it, for ``doctor``."""
    store_path = Path(path)
    report, _data = read_json_file(store_path, validate_secret_store_data, missing_ok=False)
    if not report.ok or not report.exists:
        return report
    status = SecretStore(store_path.parent, repair_permissions=False).status()
    diagnostics = list(report.diagnostics)
    if status.state == "unavailable":
        add_error(
            diagnostics,
            "$.key",
            f"the store cannot be opened: {status.reason}. Restore its key, or start a new "
            "store with `vbot data-store secrets reset --yes`",
        )
    for damaged in status.damaged:
        section, _, name = damaged.partition("/")
        add_error(diagnostics, f"$.{section}.{name}", "does not decrypt; set it again")
    return JsonValidationReport(store_path, True, tuple(diagnostics))


def _acquire_write_lock(path: Path) -> IO[bytes]:
    """Take the OS-owned lock on byte 0 of ``path``, waiting for another writer.

    The operating system releases it when a process ends, so a crashed writer
    never leaves the store locked.
    """
    try:
        handle = path.open("a+b")
    except OSError as exc:
        raise SecretStoreError(
            f"the Secret Store write lock {path} cannot be opened: {exc}"
        ) from exc
    return lock_handle(handle, _WRITE_LOCK_TIMEOUT_SECONDS, _sleep)


def _stamp(status: os.stat_result | None) -> tuple[int, int, int] | None:
    if status is None:
        return None
    return (status.st_ino, status.st_size, status.st_mtime_ns)
