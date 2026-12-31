"""Owner-bound Extension databases: naming, registration, lifetime and admission."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest

from core.database import (
    APPLICATION_IDS,
    Database,
    DatabaseUnavailableError,
    read_marker,
    write_bootstrap_marker,
)
from core.extensions import ExtensionRegistrationIdentity
from core.extensions import databases as databases_module
from core.extensions._declarations import ExtensionUnavailableError
from core.extensions.databases import (
    ExtensionDatabases,
    Migration,
    extension_database_name,
    extension_database_spec,
)
from core.secrets.store import SecretStore

SCHEMA = "CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL) STRICT;"


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    write_bootstrap_marker(tmp_path)
    return tmp_path


@pytest.fixture
def databases(data_dir: Path):
    owner = ExtensionDatabases(data_dir)
    yield owner
    owner.close()


def _identity(name: str = "notes_ext", epoch: str = "epoch-1") -> ExtensionRegistrationIdentity:
    return ExtensionRegistrationIdentity(name, epoch)


def _insert(database, body: str) -> None:
    database.write(
        lambda connection: connection.execute("INSERT INTO notes (body) VALUES (?)", (body,))
    )


def _bodies(database) -> list[str]:
    with database.read() as connection:
        return [row["body"] for row in connection.execute("SELECT body FROM notes ORDER BY id")]


def test_open_creates_a_registered_canonical_database_once(databases, data_dir) -> None:
    identity = _identity()

    database = asyncio.run(databases.opener(identity)("notes", SCHEMA))

    spec = extension_database_spec(data_dir, "notes_ext", "notes", SCHEMA)
    assert database.name == spec.name == extension_database_name("notes_ext", "notes")
    assert database.name == "ext.notes_ext.notes"
    assert database.path == spec.path == data_dir / "extension-data" / "notes_ext" / "notes.db"
    marker = read_marker(data_dir)
    assert marker is not None
    assert marker.databases["ext.notes_ext.notes"].database_id == database.database_id
    assert marker.databases["ext.notes_ext.notes"].format_generation == 1
    with database.read() as connection:
        assert (
            connection.execute("PRAGMA application_id").fetchone()[0]
            == (APPLICATION_IDS["extensions"])
        )
    with pytest.raises(ValueError, match="already open"):
        asyncio.run(databases.open(identity, "notes", SCHEMA))
    assert databases.open_databases() == (database,)
    with pytest.raises(ValueError, match="schema_sql"):
        extension_database_spec(data_dir, "notes_ext", "notes", "  ")


def test_release_closes_the_owner_handles_and_a_new_registration_reopens(
    databases, data_dir, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_owner, other_owner = _identity(), _identity("other_ext")
    first = asyncio.run(databases.open(first_owner, "notes", SCHEMA))
    other = asyncio.run(databases.open(other_owner, "notes", SCHEMA))
    _insert(first, "kept")
    store = SecretStore(data_dir)
    protection = databases.protection(first_owner, store)
    sealed = protection.seal("row", b"test-owned-result")
    with pytest.raises(ValueError):
        databases.protection(other_owner, store).open("row", sealed)

    # The worker has published a second handle, but the Extension's open
    # coroutine has not resumed to return it when its registration retires.
    settle = databases_module.settle_before_cancelling

    async def release_before_return(work):
        result = await settle(work)
        if isinstance(result, Database):
            await databases.release(first_owner)
            assert result.is_closed()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(databases_module, "settle_before_cancelling", release_before_return)
        with pytest.raises(ExtensionUnavailableError):
            asyncio.run(databases.open(first_owner, "late", SCHEMA))

    assert first.is_closed()
    assert not other.is_closed()
    assert databases.open_databases() == (other,)
    with pytest.raises(ExtensionUnavailableError):
        asyncio.run(databases.open(first_owner, "notes", SCHEMA))
    reloaded = asyncio.run(databases.open(_identity(epoch="epoch-2"), "notes", SCHEMA))
    assert _bodies(reloaded) == ["kept"]
    with pytest.raises(ExtensionUnavailableError):
        protection.open("row", sealed)
    current = databases.protection(_identity(epoch="epoch-2"), store)
    assert current.open("row", sealed) == b"test-owned-result"
    with pytest.raises(ValueError):
        current.open("different-row", sealed)


def test_close_closes_every_handle_and_refuses_later_opens(databases) -> None:
    database = asyncio.run(databases.open(_identity(), "notes", SCHEMA))

    databases.close()

    assert database.is_closed()
    assert databases.open_databases() == ()
    with pytest.raises(ExtensionUnavailableError):
        asyncio.run(databases.open(_identity("late_ext"), "notes", SCHEMA))
    asyncio.run(databases.release(_identity()))  # a late release stays harmless


@pytest.mark.asyncio
async def test_cancelled_open_releases_only_the_unclaimed_handle(
    databases, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _identity()
    existing = await databases.open(owner, "current", SCHEMA)
    opening = asyncio.Event()
    resume = threading.Event()
    opened: list[Database] = []
    loop = asyncio.get_running_loop()
    real_open = databases_module.open_database

    def delayed_open(spec):
        database = real_open(spec)
        opened.append(database)
        loop.call_soon_threadsafe(opening.set)
        assert resume.wait(5)
        return database

    with monkeypatch.context() as patch:
        patch.setattr(databases_module, "open_database", delayed_open)
        attempt = asyncio.create_task(databases.open(owner, "notes", SCHEMA))
        try:
            await asyncio.wait_for(opening.wait(), 2)
            attempt.cancel()
        finally:
            resume.set()
        with pytest.raises(asyncio.CancelledError):
            await attempt

    assert opened[0].is_closed()
    assert databases.open_databases() == (existing,)
    retry = await databases.open(owner, "notes", SCHEMA)
    assert retry.database_id == opened[0].database_id


@pytest.mark.asyncio
@pytest.mark.parametrize("retire", ["release", "close", "aclose"])
async def test_cold_opens_cannot_hold_other_owners_or_shutdown(
    databases, data_dir: Path, monkeypatch: pytest.MonkeyPatch, retire: str
) -> None:
    slow = _identity("slow")
    already_open = await databases.open(slow, "current", SCHEMA)
    loop = asyncio.get_running_loop()
    arrived = [asyncio.Event(), asyncio.Event()]
    release = threading.Event()
    old_handles: dict[str, Database] = {}
    real_open = databases_module.open_database

    def opening(spec):
        if spec.name in old_handles:
            assert old_handles[spec.name].is_closed()
            return real_open(spec)
        handle = real_open(spec)
        if spec.name.startswith("ext.slow."):
            slot = int(spec.name[-1])
            old_handles[spec.name] = handle
            loop.call_soon_threadsafe(arrived[slot].set)
            assert release.wait(5)
        return handle

    monkeypatch.setattr(databases_module, "open_database", opening)
    cold = [asyncio.create_task(databases.open(slow, f"cold{i}", SCHEMA)) for i in range(2)]
    replacement = databases if retire == "release" else ExtensionDatabases(data_dir)
    try:
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in arrived)), 2)
        if retire == "release":
            released = asyncio.create_task(databases.release(slow))
            healthy = await asyncio.wait_for(databases.open(_identity("other"), "good", SCHEMA), 2)
            await asyncio.wait_for(released, 2)
            assert databases.open_databases() == (healthy,)
        elif retire == "aclose":
            await asyncio.wait_for(databases.aclose(), 2)
        else:
            databases.close()
        assert already_open.is_closed()
        results = await asyncio.wait_for(asyncio.gather(*cold, return_exceptions=True), 2)
        assert all(isinstance(item, ExtensionUnavailableError) for item in results)
        reopening = asyncio.create_task(
            replacement.open(_identity("slow", "epoch-2"), "cold0", SCHEMA)
        )
        await asyncio.sleep(0)
    finally:
        release.set()
        await asyncio.gather(*cold, return_exceptions=True)
    try:
        assert (await asyncio.wait_for(reopening, 2)).name == "ext.slow.cold0"
        async with asyncio.timeout(2):
            while not all(handle.is_closed() for handle in old_handles.values()):
                await asyncio.sleep(0.001)
    finally:
        if replacement is not databases:
            await replacement.aclose()


def test_unregister_is_refused_while_open_and_releases_after_the_owner_is_released(
    databases, data_dir
) -> None:
    owner = _identity()
    database = asyncio.run(databases.open(owner, "notes", SCHEMA))
    _insert(database, "old")

    with pytest.raises(DatabaseUnavailableError, match="disable the Extension"):
        asyncio.run(databases.unregister("ext.notes_ext.notes"))
    asyncio.run(databases.release(owner))
    released = asyncio.run(databases.unregister("ext.notes_ext.notes"))

    assert released.quarantine is not None
    assert (released.quarantine / "notes.db").is_file()
    marker = read_marker(data_dir)
    assert marker is not None and "ext.notes_ext.notes" not in marker.databases
    reinstalled = asyncio.run(databases.open(_identity(epoch="epoch-2"), "notes", SCHEMA))
    assert _bodies(reinstalled) == []
    assert reinstalled.database_id != database.database_id


@pytest.mark.asyncio
async def test_an_open_during_unregister_waits_and_then_creates_a_new_database(
    databases, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _identity()
    database = await databases.open(owner, "notes", SCHEMA)
    _insert(database, "old")
    await databases.release(owner)
    loop = asyncio.get_running_loop()
    entered, waiting = asyncio.Event(), asyncio.Event()
    proceed = threading.Event()
    real_unregister = databases_module.unregister_database
    attempts = 0

    def slow_unregister(data_dir: Path, name: str) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts > 1:
            raise DatabaseUnavailableError("the data-store operation lock is busy")
        loop.call_soon_threadsafe(entered.set)
        assert proceed.wait(5)
        return real_unregister(data_dir, name)

    # A pending task alone cannot tell us whether the worker has reached the wait.
    real_wait = databases._changed.wait

    def observe_wait(timeout=None):
        loop.call_soon_threadsafe(waiting.set)
        return real_wait(timeout)

    monkeypatch.setattr(databases_module, "unregister_database", slow_unregister)
    async with asyncio.TaskGroup() as tasks:
        unregistering = tasks.create_task(databases.unregister(database.name))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            with pytest.raises(DatabaseUnavailableError):
                await databases.unregister(database.name)
            assert attempts == 1
            monkeypatch.setattr(databases._changed, "wait", observe_wait)
            opening = tasks.create_task(databases.open(_identity(epoch="epoch-2"), "notes", SCHEMA))
            await asyncio.wait_for(waiting.wait(), 2)
            assert not opening.done()
        finally:
            proceed.set()

    assert unregistering.result().quarantine is not None
    assert _bodies(opening.result()) == []


def test_migrations_and_additive_schema_changes_apply_on_reopen(databases) -> None:
    applied: list[str] = []

    def backfill(connection) -> None:
        applied.append("backfill")
        connection.execute("UPDATE notes SET tag='legacy' WHERE tag IS NULL")

    first = asyncio.run(databases.open(_identity(), "notes", SCHEMA))
    _insert(first, "old")
    asyncio.run(databases.release(_identity()))

    evolved = SCHEMA.replace("body TEXT NOT NULL", "body TEXT NOT NULL, tag TEXT")
    reopened = asyncio.run(
        databases.open(
            _identity(epoch="epoch-2"),
            "notes",
            evolved,
            migrations=(Migration("tag_backfill", apply=backfill),),
        )
    )

    with reopened.read() as connection:
        rows = connection.execute("SELECT body, tag FROM notes").fetchall()
    assert [tuple(row) for row in rows] == [("old", "legacy")]
    assert applied == ["backfill"]


def test_unsafe_database_names_and_owner_ids_are_rejected(databases, data_dir) -> None:
    for name in ("", "Notes", "../notes", "notes.db", "a/b", "con", "-notes", "x" * 129, 7):
        with pytest.raises(ValueError, match="Invalid Extension database name"):
            asyncio.run(databases.open(_identity(), name, SCHEMA))
    with pytest.raises(ValueError, match="cannot open databases"):
        asyncio.run(databases.open(_identity("Notes.Ext"), "notes", SCHEMA))

    assert not (data_dir / "extension-data").exists()
