"""The retention sweep: which entries it purges, when it runs and how it stops.

The sweep timer is replaced (``_retention._wait``) and the clock is fixed, so
no test waits for real time: a test ends a timer wait with ``elapse()`` and
knows a sweep finished when the next wait begins.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from core.archive import (
    ArchiveRetentionUnknownError,
    ArchiveService,
    PendingPurge,
    _purge,
    _retention,
)
from core.chat import ChatMessage
from core.sessions import ARCHIVE_KIND_FILES, ARCHIVE_TREE_FILES, ArchiveEntryFilter, ArchiveTree
from core.utils.timestamps import format_canonical_timestamp
from tests.core.archive.archive_test_support import (
    ArchiveWorld,
    agent_with_session,
    legacy_agent_entry,
)
from tests.core.archive.archive_test_support import world as world

_NOW = datetime(2026, 10, 1, 12, tzinfo=UTC)


class _Timer:
    """The sweep timer: records each wait; ``elapse`` ends the current one."""

    def __init__(self) -> None:
        self._waits: asyncio.Queue[float] = asyncio.Queue()
        self._elapsed = asyncio.Event()

    async def wait(self, wake: asyncio.Event, seconds: float) -> None:
        self._elapsed = asyncio.Event()
        self._waits.put_nowait(seconds)
        waiters = {
            asyncio.ensure_future(self._elapsed.wait()),
            asyncio.ensure_future(wake.wait()),
        }
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()

    async def next_wait(self) -> float:
        """The length of the next timer wait, once the sweep reached it."""
        return await asyncio.wait_for(self._waits.get(), timeout=10)

    def elapse(self) -> None:
        self._elapsed.set()


@pytest.fixture
def timer(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Timer]:
    fake = _Timer()
    monkeypatch.setattr(_retention, "_wait", fake.wait)
    yield fake


class _Setting:
    """``archive.retention_days`` as the running service reads it; ``unknown``: unreadable."""

    def __init__(self, days: int | None, *, unknown: bool = False) -> None:
        self.days = days
        self.unknown = unknown

    def __call__(self) -> int | None:
        if self.unknown:
            raise ArchiveRetentionUnknownError("settings.json: Invalid JSON")
        return self.days


def _service(world: ArchiveWorld, setting: _Setting) -> ArchiveService:
    service = ArchiveService(replace(world.services, retention_days=setting, clock=lambda: _NOW))
    service.add_changed_callback(lambda: world.changes.append(None))
    return service


def _rest(world: ArchiveWorld, entry_id: str, days: float) -> None:
    """Start the entry's retention clock ``days`` before now."""
    start = format_canonical_timestamp(_NOW - timedelta(days=days))
    with sqlite3.connect(world.data_dir / "sessions.db") as connection:
        connection.execute(
            "UPDATE archive_entries SET retention_start = ? WHERE entry_id = ?", (start, entry_id)
        )


def _set_origin(world: ArchiveWorld, entry_id: str, origin: str) -> None:
    with sqlite3.connect(world.data_dir / "sessions.db") as connection:
        connection.execute(
            "UPDATE archive_entries SET origin = ? WHERE entry_id = ?", (origin, entry_id)
        )


async def _archived_agent(world: ArchiveWorld, agent_id: str, *, days: float) -> str:
    agent_with_session(world, agent_id)
    entry_id = (await world.service.archive_agent(agent_id)).entry_id
    _rest(world, entry_id, days)
    return entry_id


async def _sweep_once(service: ArchiveService, timer: _Timer) -> None:
    """Start the service, let the first sweep run and close the service."""
    service.start()
    assert await timer.next_wait() == _retention.FIRST_SWEEP_DELAY_SECONDS
    timer.elapse()
    assert await timer.next_wait() == _retention.SWEEP_INTERVAL_SECONDS
    await service.aclose()


def _purged(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("Archive entry purged")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("page_size", [100, 1], ids=["one-page", "page-per-entry"])
async def test_a_sweep_purges_due_entries_oldest_first_and_keeps_every_other_entry(
    world: ArchiveWorld,
    timer: _Timer,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    page_size: int,
) -> None:
    monkeypatch.setattr(_retention, "_DUE_PAGE", page_size)
    due = await _archived_agent(world, "due", days=31)
    oldest = await _archived_agent(world, "oldest", days=45)
    fresh = await _archived_agent(world, "fresh", days=29)
    # Retention never deletes folders the user may own, other files, or a payload
    # found without its entry, whose age nothing records; only a manual purge does.
    legacy = legacy_agent_entry(world, tmp_path / "notes", record_workspace_origin=False)
    (world.data_dir / "archive" / "loose").mkdir(parents=True)
    files = world.sessions.archive_ledger.adopt_payload(
        "arc_files",
        ARCHIVE_KIND_FILES,
        subject_id="loose",
        archived_at=format_canonical_timestamp(_NOW),
        trees=(ArchiveTree("archive/loose", ARCHIVE_TREE_FILES),),
    ).entry_id
    recovered = await _archived_agent(world, "recovered", days=400)
    _set_origin(world, recovered, "recovered")
    for entry_id in (legacy, files):
        # Adopted by the migration, not found at a start.
        _set_origin(world, entry_id, "backfill")
        _rest(world, entry_id, 400)
    caplog.set_level(logging.INFO, logger="vbot.archive")

    await _sweep_once(_service(world, _Setting(30)), timer)

    ledger = world.sessions.archive_ledger
    assert {
        entry_id
        for entry_id in (due, oldest, fresh, legacy, files, recovered)
        if ledger.entry(entry_id)
    } == {fresh, legacy, files, recovered}
    assert world.session_rows("due") == world.session_rows("oldest") == []
    assert _purged(caplog) == [
        f"Archive entry purged (entry={entry_id} kind=agent subject={subject} sessions=1 "
        "reason=retention actor=retention)"
        for entry_id, subject in ((oldest, "oldest"), (due, "due"))
    ]
    assert world.changes
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "restore",
        "raised-period",
        "disabled-during-usage-import",
        "reset-during-usage-import",
        "protected-during-usage-import",
        "disabled-during-secret-cleanup",
    ],
)
async def test_a_restore_or_retention_change_before_the_claim_wins(
    world: ArchiveWorld, timer: _Timer, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    entry_id = await _archived_agent(world, "coder", days=31)
    setting = _Setting(30)
    due_page = _retention._due_page

    def change_after_reading(*args: Any) -> Any:
        page = due_page(*args)
        if change == "restore":
            world.sessions.archive_ledger.begin_restore(entry_id, {"target_id": None})
        elif change == "raised-period":
            setting.days = 60
        return page

    monkeypatch.setattr(_retention, "_due_page", change_after_reading)

    if change.endswith("-during-usage-import"):

        def import_usage() -> None:
            world.usage_imports.append(None)
            if change == "disabled-during-usage-import":
                setting.days = None
            elif change == "reset-during-usage-import":
                _rest(world, entry_id, 0)
            else:
                entry = world.entry(entry_id)
                world.sessions.archive_ledger.update_facts(
                    entry.entry_key, {"user_folders": [entry.trees[0].path]}
                )

        world.services = replace(world.services, import_usage=import_usage)
    elif change == "disabled-during-secret-cleanup":
        world.sessions.archive_ledger.update_facts(
            world.entry(entry_id).entry_key, {"session_secrets_pending": True}
        )

        def finish_cleanup(*_args: Any) -> bool:
            setting.days = None
            return True

        world.services = replace(world.services, remove_session_secrets=finish_cleanup)

    await _sweep_once(_service(world, setting), timer)

    assert world.entry(entry_id).state == ("restoring" if change == "restore" else "archived")
    assert len(world.session_rows("coder")) == 1
    assert world.payload(entry_id, "agent").is_dir()
    if change.endswith("-during-usage-import"):
        assert world.usage_imports == [None]
    if change == "disabled-during-secret-cleanup":
        assert setting.days is None


@pytest.mark.asyncio
async def test_an_unreadable_period_deletes_nothing_for_retention_until_it_reads_again(
    world: ArchiveWorld, timer: _Timer, caplog: pytest.LogCaptureFixture
) -> None:
    due = await _archived_agent(world, "due", days=4000)
    interrupted = await _archived_agent(world, "interrupted", days=0)
    ledger = world.sessions.archive_ledger
    ledger.begin_purge(interrupted)
    # A broken settings file must never widen retention to the default period.
    setting = _Setting(None, unknown=True)
    service = _service(world, setting)
    caplog.set_level(logging.INFO, logger="vbot.archive")

    page = await service.list(ArchiveEntryFilter())
    detail = await service.show(due)
    assert (detail.retention_unknown, detail.retention_days, detail.listing.purge_at) == (
        True,
        None,
        None,
    )
    service.start()
    assert await timer.next_wait() == _retention.FIRST_SWEEP_DELAY_SECONDS
    for _sweep in range(2):
        timer.elapse()
        assert await timer.next_wait() == _retention.SWEEP_INTERVAL_SECONDS
    kept = ledger.entry(due) is not None
    setting.unknown = False
    setting.days = 30
    timer.elapse()
    assert await timer.next_wait() == _retention.SWEEP_INTERVAL_SECONDS
    await service.aclose()

    assert (page.retention_days, page.retention_unknown) == (None, True)
    assert {item.purge_at for item in page.entries} == {None}
    # Interrupted purges still continue; retention resumes once the period reads.
    assert kept
    assert ledger.entry(interrupted) is None
    assert ledger.entry(due) is None
    assert [
        (record.levelname, record.getMessage().split(";")[0])
        for record in caplog.records
        if record.levelno >= logging.WARNING or "read again" in record.getMessage()
    ] == [
        ("WARNING", "Archive retention period cannot be read"),
        ("INFO", "Archive retention period can be read again"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
async def test_immediate_restart_resumes_timer_and_manual_purges(
    world: ArchiveWorld, timer: _Timer, warm: bool
) -> None:
    entry_id = await _archived_agent(world, "coder", days=0)
    service = _service(world, _Setting(30))
    service.start()
    if warm:
        assert await timer.next_wait() == _retention.FIRST_SWEEP_DELAY_SECONDS
    service.stop()
    service.start()
    service.start()
    try:
        assert await timer.next_wait() == _retention.FIRST_SWEEP_DELAY_SECONDS
        [purged] = (await service.purge([entry_id])).purged
        assert purged.entry_id == entry_id
        service.retention_changed()
        assert await timer.next_wait() == _retention.SWEEP_INTERVAL_SECONDS
        service.stop()
        service.start()
    finally:
        await service.aclose()
    assert timer._waits.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_read", ["pending_purges", "expired_ephemeral_addresses"])
async def test_independent_sweep_phases_survive_read_failures(
    world: ArchiveWorld, timer: _Timer, monkeypatch: pytest.MonkeyPatch, failed_read: str
) -> None:
    due = await _archived_agent(world, "due", days=31)
    interrupted = await _archived_agent(world, "interrupted", days=0)
    ledger = world.sessions.archive_ledger
    ledger.begin_purge(interrupted)

    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise OSError("injected read failure")

    owner = ledger if failed_read == "pending_purges" else world.sessions
    with monkeypatch.context() as patch:
        patch.setattr(owner, failed_read, unavailable)
        await _sweep_once(_service(world, _Setting(30)), timer)
    assert ledger.entry(due) is None
    assert (ledger.entry(interrupted) is None) == (failed_read != "pending_purges")


@pytest.mark.asyncio
async def test_unreadable_entry_does_not_block_later_entries_or_pages(
    world: ArchiveWorld,
    timer: _Timer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    oldest = await _archived_agent(world, "oldest", days=45)
    middle = await _archived_agent(world, "middle", days=38)
    last = await _archived_agent(world, "last", days=31)
    ledger = world.sessions.archive_ledger
    read_entry = ledger.entry
    failures = 0

    def read_except_oldest(entry_id: str):
        nonlocal failures
        if entry_id == oldest:
            failures += 1
            raise OSError("injected read failure")
        return read_entry(entry_id)

    with monkeypatch.context() as patch:
        patch.setattr(_retention, "_DUE_PAGE", 2)
        patch.setattr(ledger, "entry", read_except_oldest)
        await _sweep_once(_service(world, _Setting(30)), timer)
    assert failures == 1
    assert oldest in caplog.text
    assert world.entry(oldest).state == "archived"
    assert ledger.entry(middle) is ledger.entry(last) is None

    await _sweep_once(_service(world, _Setting(30)), timer)
    assert ledger.entry(oldest) is None


@pytest.mark.asyncio
async def test_a_changed_retention_period_applies_at_once(
    world: ArchiveWorld, timer: _Timer
) -> None:
    entry_id = await _archived_agent(world, "coder", days=10)
    setting = _Setting(30)
    service = _service(world, setting)
    service.start()
    assert await timer.next_wait() == _retention.FIRST_SWEEP_DELAY_SECONDS
    timer.elapse()
    assert await timer.next_wait() == _retention.SWEEP_INTERVAL_SECONDS
    assert world.sessions.archive_ledger.entry(entry_id) is not None

    # A lowered period makes the entry due; the change wakes the sweep without the timer.
    setting.days = 7
    service.retention_changed()
    assert await timer.next_wait() == _retention.SWEEP_INTERVAL_SECONDS
    await service.aclose()

    assert world.sessions.archive_ledger.entry(entry_id) is None


@pytest.mark.asyncio
async def test_a_manual_purge_left_pending_is_continued_at_once(
    world: ArchiveWorld, timer: _Timer, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry_id = await _archived_agent(world, "coder", days=0)
    service = _service(world, _Setting(30))
    service.start()
    assert await timer.next_wait() == _retention.FIRST_SWEEP_DELAY_SECONDS
    failures = iter([PermissionError(errno.EACCES, "held open by another program")])
    remove_tree = _purge.remove_tree

    def remove_once_held(path: Path, **kwargs: Any) -> None:
        if error := next(failures, None):
            raise error
        remove_tree(path, **kwargs)

    monkeypatch.setattr(_purge, "remove_tree", remove_once_held)

    outcome = await service.purge([entry_id])

    assert outcome.pending == (PendingPurge(entry_id, "PermissionError"),)
    # The pending purge wakes the sweep before its timer ends.
    assert await timer.next_wait() == _retention.SWEEP_INTERVAL_SECONDS
    await service.aclose()
    assert world.sessions.archive_ledger.entry(entry_id) is None


@pytest.mark.asyncio
async def test_without_a_retention_period_only_interrupted_purges_continue(
    world: ArchiveWorld, timer: _Timer, caplog: pytest.LogCaptureFixture
) -> None:
    kept = await _archived_agent(world, "kept", days=4000)
    interrupted = await _archived_agent(world, "interrupted", days=0)
    world.sessions.archive_ledger.begin_purge(interrupted)
    caplog.set_level(logging.INFO, logger="vbot.archive")

    await _sweep_once(_service(world, _Setting(None)), timer)

    assert world.sessions.archive_ledger.entry(kept) is not None
    assert world.sessions.archive_ledger.entry(interrupted) is None
    assert _purged(caplog) == [
        f"Archive entry purged (entry={interrupted} kind=agent subject=interrupted sessions=1 "
        "reason=resumed actor=retention)"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["cleanup", "sessions", "tree"])
async def test_stopping_ends_a_purge_partway_and_the_next_start_finishes_it(
    world: ArchiveWorld, timer: _Timer, during: str
) -> None:
    agent_with_session(world, "coder")
    for session_id in ("two", "three"):
        world.sessions.create("coder", session_id=session_id)
    entry_id = (await world.service.archive_agent("coder")).entry_id
    _rest(world, entry_id, 31)
    service = _service(world, _Setting(30))
    ledger = world.sessions.archive_ledger
    purge_next_session = ledger.purge_next_session
    remove_tree = _purge.remove_tree
    loop = asyncio.get_running_loop()
    stopped = asyncio.Event()

    async def stop() -> None:
        service.stop()
        stopped.set()

    def shut_down() -> None:
        asyncio.run_coroutine_threadsafe(stop(), loop).result(timeout=10)

    cleanup_agent = _purge.cleanup_agent

    def cleanup_then_stop(*args: Any) -> tuple[str, ...]:
        cleaned = cleanup_agent(*args)
        shut_down()
        return cleaned

    def purge_one_then_stop(entry_key: int) -> bool:
        # Runtime shutdown arrives while the first Session is deleted.
        deleted = purge_next_session(entry_key)
        shut_down()
        return deleted

    def remove_one_then_stop(path: Path, *, within: Path, stop: Callable[[], None]) -> None:
        # Runtime shutdown arrives inside a large payload tree.
        calls: list[None] = []

        def check() -> None:
            calls.append(None)
            if len(calls) == 2:
                shut_down()
            stop()

        remove_tree(path, within=within, stop=check)

    with pytest.MonkeyPatch.context() as patch:
        if during == "cleanup":
            with sqlite3.connect(world.data_dir / "sessions.db") as connection:
                connection.execute(
                    "UPDATE archive_entries SET cleanup_pending = 1 WHERE entry_id = ?", (entry_id,)
                )
            patch.setattr(_purge, "cleanup_agent", cleanup_then_stop)
        elif during == "sessions":
            patch.setattr(ledger, "purge_next_session", purge_one_then_stop)
        else:
            patch.setattr(_purge, "remove_tree", remove_one_then_stop)
        service.start()
        assert await timer.next_wait() == _retention.FIRST_SWEEP_DELAY_SECONDS
        timer.elapse()
        await asyncio.wait_for(stopped.wait(), timeout=10)
        await service.aclose()

    assert world.entry(entry_id).state == "purging"
    assert len(world.session_rows("coder")) == {"cleanup": 3, "sessions": 2, "tree": 0}[during]
    assert world.payload(entry_id, "agent").is_dir()

    await _sweep_once(_service(world, _Setting(30)), timer)

    assert ledger.entry(entry_id) is None
    assert world.session_rows("coder") == []
    assert not world.payload(entry_id, "agent").exists()


@pytest.mark.asyncio
async def test_a_failing_purge_warns_once_until_it_succeeds(
    world: ArchiveWorld, timer: _Timer, caplog: pytest.LogCaptureFixture
) -> None:
    entry_id = await _archived_agent(world, "coder", days=31)
    failures = iter([OSError("usage ledger unavailable")] * 2)

    def import_usage() -> None:
        if error := next(failures, None):
            raise error

    caplog.set_level(logging.INFO, logger="vbot.archive")
    service = ArchiveService(
        replace(
            world.services,
            import_usage=import_usage,
            retention_days=_Setting(30),
            clock=lambda: _NOW,
        )
    )
    service.start()
    assert await timer.next_wait() == _retention.FIRST_SWEEP_DELAY_SECONDS
    for _attempt in range(3):
        timer.elapse()
        assert await timer.next_wait() == _retention.SWEEP_INTERVAL_SECONDS
    await service.aclose()

    assert world.sessions.archive_ledger.entry(entry_id) is None
    assert [
        (record.levelname, record.getMessage().split(";")[0])
        for record in caplog.records
        if record.levelno >= logging.WARNING or "no longer fails" in record.getMessage()
    ] == [
        ("WARNING", "Usage import before a purge failed"),
        ("INFO", "Usage import before a purge no longer fails"),
    ]


@pytest.mark.asyncio
async def test_a_sweep_deletes_idle_ephemeral_sessions_and_keeps_fresh_busy_and_normal_ones(
    world: ArchiveWorld,
    timer: _Timer,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_with_session(world, "coder")
    idle_hours = {
        "idle": 25,
        "fresh": 23,
        "busy": 30,
        "normal": 30,
        "backdated": 30,
        "new": 1,
        "resumed": 30,
        "retained": 30,
        "resumed_during_cleanup": 30,
    }
    addresses = {}
    for session_id, hours in idle_hours.items():
        metadata = {} if session_id == "normal" else {"ephemeral": True}
        addresses[session_id] = world.sessions.create(
            "coder", session_id=session_id, metadata=metadata
        ).address
        with sqlite3.connect(world.data_dir / "sessions.db") as connection:
            connection.execute(
                "UPDATE sessions SET created_at = ?1, last_activity_at = ?1 "
                "WHERE agent_id = 'coder' AND session_id = ?",
                (format_canonical_timestamp(_NOW - timedelta(hours=hours)), session_id),
            )

    def delayed() -> ChatMessage:
        return ChatMessage.note("Delayed delivery", timestamp=_NOW - timedelta(hours=30))

    def recent_activity() -> list[ChatMessage]:
        return [ChatMessage.user("Continue", timestamp=_NOW), delayed()]

    world.sessions.get(addresses["new"]).append(delayed())
    world.sessions.get(addresses["backdated"]).append_many(recent_activity())
    caplog.set_level(logging.INFO, logger="vbot.archive")
    select_expired = world.sessions.expired_ephemeral_addresses

    def resume_after_selection(before: str, *, limit: int, offset: int = 0):
        selected = select_expired(before, limit=limit, offset=offset)
        assert addresses["new"] not in selected
        assert addresses["backdated"] not in selected
        world.sessions.get(addresses["resumed"]).append_many(recent_activity())
        world.sessions.mutate_metadata(
            addresses["retained"], lambda metadata: metadata.update(ephemeral=False)
        )
        return selected

    monkeypatch.setattr(world.sessions, "expired_ephemeral_addresses", resume_after_selection)
    roots_for_archive = world.scratch_areas.roots_for_archive

    async def resume_during_cleanup(members):
        assert addresses["resumed"] not in members
        address = addresses["resumed_during_cleanup"]
        if address in members:
            await world.sessions.get(address).append_many_async(recent_activity())
        return await roots_for_archive(members)

    monkeypatch.setattr(world.scratch_areas, "roots_for_archive", resume_during_cleanup)

    # Without a retention period too: the lifetime is the Session's own.
    async with world.runs.session_admission_guard(addresses["busy"]):
        await _sweep_once(_service(world, _Setting(None)), timer)

    assert {
        session_id for session_id, address in addresses.items() if world.sessions.exists(address)
    } == idle_hours.keys() - {"idle"}
    # Deleted permanently: no row and no archive entry is left.
    assert ("idle", "live") not in world.session_rows("coder")
    assert not world.sessions.archive_ledger.page(ArchiveEntryFilter()).entries
    assert world.recall_removals == [(None, "coder", "idle")]
    assert "Deleted 1 expired Ephemeral Sessions" in caplog.messages
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]

    # With a full first page held by another operation, later sweeps still
    # reach an independently expired Session, then return to earlier ones.
    monkeypatch.setattr(world.sessions, "expired_ephemeral_addresses", select_expired)
    monkeypatch.setattr("core.archive.archive._EPHEMERAL_PAGE", 1)
    service = _service(world, _Setting(None))
    with sqlite3.connect(world.data_dir / "sessions.db") as connection:
        connection.execute(
            "UPDATE sessions SET created_at = ?1, last_activity_at = ?1 WHERE session_id = 'fresh'",
            (format_canonical_timestamp(_NOW - timedelta(hours=26)),),
        )
    async with world.runs.session_admission_guard(addresses["busy"]):
        assert await service.expire_ephemeral_sessions() == 0
        assert await service.expire_ephemeral_sessions() == 1
        assert not world.sessions.exists(addresses["fresh"])
    assert world.sessions.exists(addresses["busy"])
    assert await service.expire_ephemeral_sessions() == 1
    assert not world.sessions.exists(addresses["busy"])


@pytest.mark.asyncio
@pytest.mark.parametrize("retention_unknown", [False, True], ids=["disabled", "unreadable"])
async def test_an_ephemeral_session_whose_purge_is_skipped_is_retried_after_restart(
    world: ArchiveWorld,
    timer: _Timer,
    caplog: pytest.LogCaptureFixture,
    retention_unknown: bool,
) -> None:
    agent_with_session(world, "coder")
    for session_id in ("first", "second"):
        world.sessions.create("coder", session_id=session_id, metadata={"ephemeral": True})
    with sqlite3.connect(world.data_dir / "sessions.db") as connection:
        connection.execute(
            "UPDATE sessions SET created_at = ?1, last_activity_at = ?1 WHERE agent_id = 'coder'",
            (format_canonical_timestamp(_NOW - timedelta(hours=30)),),
        )
    failures = iter([OSError("usage ledger unavailable")])

    def import_usage() -> None:
        if error := next(failures, None):
            raise error

    caplog.set_level(logging.INFO, logger="vbot.archive")
    service = ArchiveService(
        replace(
            world.services,
            import_usage=import_usage,
            retention_days=_Setting(None),
            clock=lambda: _NOW,
        )
    )
    await _sweep_once(service, timer)

    # The other Session is still deleted; the skipped one keeps its expiry intent.
    assert ("first", "live") not in world.session_rows("coder")
    assert ("second", "live") not in world.session_rows("coder")
    entries = world.sessions.archive_ledger.page(ArchiveEntryFilter()).entries
    assert len(entries) == 1
    assert entries[0].facts["ephemeral_expiry"] is True
    assert "Deleted 1 expired Ephemeral Sessions" in caplog.messages
    assert [
        record.getMessage().split(" (")[0]
        for record in caplog.records
        if record.levelno >= logging.WARNING and "Ephemeral" in record.getMessage()
    ] == ["Could not purge an expired Ephemeral Session"]

    # A retry must still find the expiry intent when it claims the entry.
    def clear_expiry() -> None:
        world.sessions.archive_ledger.update_facts(
            entries[0].entry_key, {"ephemeral_expiry": False}
        )

    retry = ArchiveService(
        replace(world.services, import_usage=clear_expiry, retention_days=_Setting(None))
    )
    await _sweep_once(retry, timer)
    assert world.entry(entries[0].entry_id).state == "archived"

    # A new service must retry from durable intent, with ordinary retention off.
    world.sessions.archive_ledger.update_facts(entries[0].entry_key, {"ephemeral_expiry": True})
    await _sweep_once(_service(world, _Setting(None, unknown=retention_unknown)), timer)
    assert not world.sessions.archive_ledger.page(ArchiveEntryFilter()).entries
    assert all(session_id != "first" for session_id, _state in world.session_rows("coder"))


@pytest.mark.asyncio
async def test_ephemeral_expiry_survives_stop_after_archive_before_cleanup(
    world: ArchiveWorld, timer: _Timer, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_with_session(world, "coder")
    address = world.sessions.create(
        "coder", session_id="expired", metadata={"ephemeral": True}
    ).address
    with sqlite3.connect(world.data_dir / "sessions.db") as connection:
        connection.execute(
            "UPDATE sessions SET created_at = ?1, last_activity_at = ?1 WHERE agent_id = 'coder' "
            "AND session_id = 'expired'",
            (format_canonical_timestamp(_NOW - timedelta(hours=30)),),
        )

    async def stop_after_archive(_roots: Any) -> None:
        raise asyncio.CancelledError

    with monkeypatch.context() as interruption:
        interruption.setattr(world.scratch_areas, "remove_areas", stop_after_archive)
        with pytest.raises(asyncio.CancelledError):
            await _service(world, _Setting(None)).expire_ephemeral_sessions()

    assert not world.sessions.exists(address)
    entries = world.sessions.archive_ledger.page(ArchiveEntryFilter()).entries
    assert len(entries) == 1
    assert entries[0].facts["ephemeral_expiry"] is True

    await _sweep_once(_service(world, _Setting(None)), timer)
    assert not world.sessions.archive_ledger.page(ArchiveEntryFilter()).entries
    assert all(session_id != "expired" for session_id, _state in world.session_rows("coder"))
