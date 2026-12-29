"""Owner-bound Extension databases on the shared database kernel.

An Extension opens its SQLite state through ``host.open_database(...)`` on its
owner-bound host instead of opening files itself. Each database is a canonical
kernel database named ``ext.<owner>.<name>`` at
``<data-dir>/extension-data/<owner>/<name>.db``: the kernel supplies identity,
the data-store marker registration, additive schema evolution, data snapshots
and automatic restore. The Extension keeps its DDL, queries and meaning.

A handle belongs to one Extension registration. Shutdown, live disable and
reload release the registration, which closes its handles; the next
registration opens the database again.

Removing an Extension (deleting its directory) leaves its databases registered:
data snapshots keep copying their files and refuse once a file is gone.
``unregister`` is the operator's release of such a database; it is refused
while an Extension has it open.
"""

from __future__ import annotations

import asyncio
import threading
import weakref
from collections.abc import Awaitable, Callable, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from core.database import (
    APPLICATION_IDS,
    CANONICAL,
    Database,
    DatabaseError,
    DatabaseSpec,
    DatabaseUnavailableError,
    Migration,
    UnregisteredDatabase,
    canonical_database_path,
    open_database,
    unregister_database,
)
from core.extensions._declarations import ExtensionUnavailableError
from core.utils.ids import is_safe_id
from core.utils.logging import get_logger
from core.utils.workers import OwnerWorkerPools, settle_before_cancelling

if TYPE_CHECKING:
    from core.secrets.store import SecretStore

__all__ = [
    "FORMAT_GENERATION",
    "Database",
    "DatabaseError",
    "ExtensionDatabaseOpener",
    "ExtensionDataProtection",
    "OwnerDataProtection",
    "ExtensionDatabases",
    "Migration",
    "extension_database_name",
    "extension_database_spec",
]

_LOGGER = get_logger("extensions")
# A restarted Runtime can inherit a data directory before a retired open
# physically returns. Serialize only I/O on the same canonical database.
_FILE_LOCKS: weakref.WeakValueDictionary[tuple[Path, str], threading.Lock] = (
    weakref.WeakValueDictionary()
)
_FILE_LOCKS_GUARD = threading.Lock()

# Extension databases are format generation 1 of the shared Extension identity;
# an Extension evolves its schema additively and through named migrations.
FORMAT_GENERATION = 1

ExtensionDatabaseOpener = Callable[..., Awaitable[Database]]


def extension_database_name(owner: str, name: str) -> str:
    """The kernel name ``ext.<owner>.<name>`` after validating both ids."""
    if not is_safe_id(owner):
        raise ValueError(
            f"Extension {owner!r} cannot open databases: its id must be a lowercase "
            "safe id (letters, digits, '_' or '-', starting with a letter or digit)"
        )
    if not is_safe_id(name):
        raise ValueError(
            f"Invalid Extension database name {name!r}: use a lowercase id of letters, "
            "digits, '_' or '-' that starts with a letter or digit"
        )
    return f"ext.{owner}.{name}"


def extension_database_spec(
    data_dir: Path,
    owner: str,
    name: str,
    schema_sql: str,
    *,
    migrations: Sequence[Migration] = (),
    retired_indexes: Sequence[str] = (),
) -> DatabaseSpec:
    """Declare Extension database ``name`` of ``owner`` inside ``data_dir``.

    Tests use this to build the same database an Extension opens through its
    host.
    """
    if not isinstance(schema_sql, str) or not schema_sql.strip():
        raise ValueError("Extension database schema_sql must contain the CREATE statements")
    database_name = extension_database_name(owner, name)
    return DatabaseSpec(
        name=database_name,
        path=canonical_database_path(data_dir, database_name),
        profile=CANONICAL,
        application_id=APPLICATION_IDS["extensions"],
        format_generation=FORMAT_GENERATION,
        schema_sql=schema_sql,
        migrations=tuple(migrations),
        retired_indexes=tuple(retired_indexes),
    )


@dataclass(frozen=True)
class _OpenDatabase:
    owner: Any
    database: Database


class ExtensionDataProtection(Protocol):
    def seal(self, identity: str, content: bytes) -> str: ...
    def open(self, identity: str, ciphertext: str) -> bytes: ...


class OwnerDataProtection:
    """Authenticated encryption bound to an Extension and its caller-chosen record id."""

    def __init__(self, store: SecretStore, owner: str, require_current: Callable[[], None]) -> None:
        self._store = store
        self._purpose = f"extension-state/1/{owner}"
        self._require_current = require_current

    def seal(self, identity: str, content: bytes) -> str:
        """Blocking. Seal before entering the database transaction that publishes it."""
        self._require_current()
        return self._store.seal_data(content, purpose=self._purpose, identity=identity)

    def open(self, identity: str, ciphertext: str) -> bytes:
        self._require_current()
        return self._store.open_data(ciphertext, purpose=self._purpose, identity=identity)


class ExtensionDatabases:
    """Open Extension databases per owner registration and close them on release.

    ``owner`` values are Extension registration identities: hashable, with the
    Extension id as ``.name``. A released registration can never open again;
    the reloaded Extension gets a new registration.
    """

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = Path(data_dir)
        self._changed = threading.Condition()
        self._open: dict[str, _OpenDatabase] = {}
        self._pending: dict[str, Any] = {}
        self._unregistering: set[str] = set()
        self._closing: set[str] = set()
        self._released: set[Any] = set()
        self._closed = False
        self._workers = OwnerWorkerPools[str](name="extension-databases", max_workers=2)
        self._open_waiters: dict[Any, set[Future[None]]] = {}

    def protection(self, owner: Any, store: SecretStore) -> ExtensionDataProtection:
        """Share the database lifetime so a shutdown handler can save its final result."""

        def require_current() -> None:
            with self._changed:
                self._require_admission(owner)

        return OwnerDataProtection(store, owner.name, require_current)

    def _file_lock(self, name: str) -> threading.Lock:
        with _FILE_LOCKS_GUARD:
            return _FILE_LOCKS.setdefault((self._data_dir.absolute(), name), threading.Lock())

    def opener(self, owner: Any) -> ExtensionDatabaseOpener:
        """The ``host.open_database`` capability of one owner registration."""

        async def open_extension_database(
            name: str,
            schema_sql: str,
            migrations: Sequence[Migration] = (),
            retired_indexes: Sequence[str] = (),
        ) -> Database:
            return await self.open(
                owner,
                name,
                schema_sql,
                migrations=migrations,
                retired_indexes=retired_indexes,
            )

        return open_extension_database

    async def open(
        self,
        owner: Any,
        name: str,
        schema_sql: str,
        *,
        migrations: Sequence[Migration] = (),
        retired_indexes: Sequence[str] = (),
    ) -> Database:
        spec = extension_database_spec(
            self._data_dir,
            owner.name,
            name,
            schema_sql,
            migrations=migrations,
            retired_indexes=retired_indexes,
        )
        with self._changed:
            self._require_admission(owner)
            workers = self._workers.for_owner(owner.name)
            revoked: Future[None] = Future()
            self._open_waiters.setdefault(owner, set()).add(revoked)

        async def submit() -> Database:
            worker = await workers.submit_guarded(None, self._open_blocking, owner, spec)
            # The worker owns publication or disposal even after its loop exits.
            worker.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            return await asyncio.shield(worker)

        async def finish() -> Database:
            task = asyncio.create_task(submit())
            retired = asyncio.wrap_future(revoked)
            try:
                await asyncio.wait((task, retired), return_when=asyncio.FIRST_COMPLETED)
                if revoked.done():
                    raise ExtensionUnavailableError("Extension registration is no longer current")
                return task.result()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                with self._changed:
                    waiters = self._open_waiters.get(owner)
                    if waiters is not None:
                        waiters.discard(revoked)
                        if not waiters:
                            del self._open_waiters[owner]
                retired.cancel()

        opening = asyncio.create_task(finish())
        try:
            database = await settle_before_cancelling(opening)
        except asyncio.CancelledError:
            # A completed open may have published a handle that the cancelled
            # caller never received. Release only that handle, so it can retry.
            if not opening.cancelled() and opening.exception() is None:
                database = opening.result()
                with self._changed:
                    entry = self._open.get(spec.name)
                    if entry is None or entry.database is not database:
                        raise  # release or shutdown took ownership
                    del self._open[spec.name]
                    self._closing.add(spec.name)
                await self._close_released([database])
            raise
        # Release can close a published handle after finish() has removed its
        # waiter, before this task resumes to hand it to the Extension.
        with self._changed:
            self._require_admission(owner)
            return database

    def _open_blocking(self, owner: Any, spec: DatabaseSpec) -> Database:
        with self._changed:
            # An open racing an operator unregister waits, then creates anew.
            while (
                spec.name in self._unregistering
                or spec.name in self._closing
                or (spec.name in self._pending and self._pending[spec.name] in self._released)
            ):
                self._require_admission(owner)
                self._changed.wait()
            self._require_admission(owner)
            if spec.name in self._open or spec.name in self._pending:
                raise ValueError(
                    f"Extension database {spec.name!r} is already open; "
                    "reuse the handle returned by the first open_database call"
                )
            self._pending[spec.name] = owner
        try:
            with self._file_lock(spec.name):
                with self._changed:
                    self._require_admission(owner)
                database = open_database(spec)
                with self._changed:
                    if not self._closed and owner not in self._released:
                        self._open[spec.name] = _OpenDatabase(owner, database)
                        _LOGGER.debug("Extension database opened (name=%s)", spec.name)
                        return database
                database.close()
                raise ExtensionUnavailableError("Extension registration is no longer current")
        finally:
            with self._changed:
                del self._pending[spec.name]
                self._changed.notify_all()

    def _require_admission(self, owner: Any) -> None:
        if self._closed or owner in self._released:
            raise ExtensionUnavailableError("Extension registration is no longer current")

    async def release(self, owner: Any) -> None:
        """Close every database of ``owner`` and refuse its later opens."""
        with self._changed:
            if self._closed:
                return
            self._released.add(owner)
            for waiter in self._open_waiters.pop(owner, ()):
                waiter.set_result(None)
            names = [name for name, entry in self._open.items() if entry.owner == owner]
            databases = [self._open.pop(name).database for name in names]
            self._closing.update(names)
            self._changed.notify_all()
        if databases:
            await self._close_released(databases)

    async def _close_released(self, databases: Sequence[Database]) -> None:
        try:
            await settle_before_cancelling(self._close_async(databases))
        finally:
            with self._changed:
                self._closing.difference_update(database.name for database in databases)
                self._changed.notify_all()

    async def unregister(self, name: str) -> UnregisteredDatabase:
        """Release registered Extension database ``name`` whose Extension was removed.

        Moves its files to quarantine and drops its data-store registration
        (``core.database.unregister_database``, which also refuses core and
        unregistered names). Refused while an Extension registration has the
        database open or is opening it; an open that starts meanwhile waits and
        then creates a new, empty database.
        """
        with self._changed:
            if self._closed:
                raise DatabaseUnavailableError("Extension databases are shut down")
            # Route only canonical Extension ids to individual pools. Let the
            # database kernel produce its normal refusal for other targets.
            prefix, sep, rest = name.partition(".")
            owner_name = rest.partition(".")[0]
            owner_name = (
                owner_name if prefix == "ext" and sep and is_safe_id(owner_name) else "unregister"
            )
            workers = self._workers.for_owner(owner_name)
        return await workers.run(self._unregister_blocking, name)

    def _unregister_blocking(self, name: str) -> UnregisteredDatabase:
        with self._changed:
            if self._closed:
                raise DatabaseUnavailableError("Extension databases are shut down")
            if name in self._unregistering:
                raise DatabaseUnavailableError(f"the {name} database is already being unregistered")
            entry = self._open.get(name)
            if (
                name in self._pending
                or name in self._closing
                or (entry is not None and not entry.database.is_closed())
            ):
                raise DatabaseUnavailableError(
                    f"the {name} database is open by its Extension; disable the Extension "
                    "before unregistering the database"
                )
            self._unregistering.add(name)
        try:
            with self._file_lock(name):
                with self._changed:
                    if self._closed:
                        raise DatabaseUnavailableError("Extension databases are shut down")
                return unregister_database(self._data_dir, name)
        finally:
            with self._changed:
                self._unregistering.remove(name)
                self._changed.notify_all()

    def open_databases(self) -> tuple[Database, ...]:
        """Every open Extension database handle, for data snapshots and status."""
        with self._changed:
            entries = tuple(self._open.values())
        return tuple(entry.database for entry in entries if not entry.database.is_closed())

    def close(self) -> None:
        """Close every remaining handle and stop admitting opens (Runtime shutdown)."""
        self._close_all(self._stop_admission())

    async def aclose(self) -> None:
        """Retire cold opens immediately and close published handles off the serving loop."""
        await settle_before_cancelling(self._close_async(self._stop_admission()))

    async def _close_async(self, databases: Sequence[Database]) -> None:
        async def close(database: Database) -> None:
            if not database.is_closed():
                await self._workers.for_owner(database.name).run(self._close_all, [database])

        await asyncio.gather(*(close(database) for database in databases))

    def _stop_admission(self) -> list[Database]:
        with self._changed:
            self._closed = True
            for waiters in self._open_waiters.values():
                for waiter in waiters:
                    waiter.set_result(None)
            self._open_waiters.clear()
            databases = [entry.database for entry in self._open.values()]
            self._open.clear()
            self._changed.notify_all()
            return databases

    def _close_all(self, databases: Sequence[Database]) -> None:
        for database in databases:
            try:
                with self._file_lock(database.name):
                    database.close()
            except Exception:
                _LOGGER.exception("Extension database close failed (name=%s)", database.name)
            else:
                _LOGGER.debug("Extension database closed (name=%s)", database.name)
