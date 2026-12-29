"""Concurrent Session writers, write locks and id allocation."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from weakref import ref

import pytest

from core.chat import ChatMessage, ChatSessionError
from core.database import DatabaseUnavailableError
from core.runs import RunKind
from core.sessions import SESSION_RUN_KINDS_META_KEY, ChatSessionManager, _store_fts
from tests.core.sessions.history_fixtures import admit_run
from tests.core.sessions.sessions_test_support import _address, contended_session_read


@pytest.mark.asyncio
async def test_session_worker_waits_for_read_admission_without_replaying_the_job(
    manager: ChatSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    address = manager.create("coder").address
    database = manager._store.database
    attempts = 0

    def read_once() -> str:
        nonlocal attempts
        attempts += 1
        return manager.get(address).id

    with contended_session_read(manager, monkeypatch):
        with pytest.raises(DatabaseUnavailableError):
            await database.run_async(manager.get, address)
        assert await manager.run_async(read_once) == address.session_id
    assert attempts == 1


def test_search_worker_waits_for_canonical_reader_on_first_catch_up(
    manager: ChatSessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(_store_fts.SearchIndex(manager.database, maintain=True)) as index:
        finished = threading.Event()
        reconcile = index.reconcile

        def first_pass(*, wait: bool) -> None:
            try:
                reconcile(wait=wait)
            finally:
                finished.set()

        monkeypatch.setattr(index, "reconcile", first_pass)
        with contended_session_read(manager, monkeypatch):
            index.kick()
            assert finished.wait(5)
        assert manager.is_fts_available()


@pytest.mark.asyncio
async def test_concurrent_run_admissions_keep_every_run_kind(manager) -> None:
    address = _address("coder", "session-one")
    manager.create("coder", session_id=address.session_id)

    await asyncio.gather(
        admit_run(manager, address, RunKind.USER),
        admit_run(manager, address, RunKind.REFLECTION),
    )

    assert set(manager.get_metadata(address)[SESSION_RUN_KINDS_META_KEY]) == {
        RunKind.USER.value,
        RunKind.REFLECTION.value,
    }


@pytest.mark.timeout(120)  # Covers durable writes and the store's bounded SQLite contention retry.
def test_two_managers_append_concurrently_without_losing_messages(
    manager: ChatSessionManager,
) -> None:
    address = _address("coder", "session-one")
    manager.create("coder", session_id=address.session_id)
    barrier = threading.Barrier(2)

    def append(manager: ChatSessionManager, prefix: str) -> None:
        session = manager.get(address)
        barrier.wait(timeout=10)  # A failed peer setup must not leave this thread waiting forever.
        for index in range(20):
            session.append(ChatMessage.user(f"{prefix}-{index}"))

    with closing(ChatSessionManager(manager.data_dir, maintain_search=False)) as second:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(append, manager, "first"),
                pool.submit(append, second, "second"),
            ]
            for future in futures:
                future.result()

        contents = [message.content for message in manager.get(address).load()]
        assert len(contents) == 40
        assert set(contents) == {
            *(f"first-{index}" for index in range(20)),
            *(f"second-{index}" for index in range(20)),
        }


def test_two_managers_get_or_create_one_live_generation(manager: ChatSessionManager) -> None:
    address = _address("coder", "session-one")
    barrier = threading.Barrier(2)

    def create(manager: ChatSessionManager):
        barrier.wait(timeout=10)
        return manager.get_or_create(address)

    with closing(ChatSessionManager(manager.data_dir, maintain_search=False)) as second:
        with ThreadPoolExecutor(max_workers=2) as pool:
            handles = [
                pool.submit(create, manager),
                pool.submit(create, second),
            ]
            assert [future.result().address for future in handles] == [address, address]
        assert [session.id for session in manager.list("coder")] == [address.session_id]


def test_write_lock_is_reentrant_for_child_tasks(manager) -> None:
    address = _address("coder", "session-one")
    manager.create("coder", session_id=address.session_id)

    async def scenario() -> None:
        original_context = set(contextvars.copy_context())
        lock = manager.write_lock(address)
        retained = ref(lock)
        async with lock:

            async def child() -> None:
                async with manager.write_lock(address):
                    manager.get(address).append(ChatMessage.note("child"))

            await asyncio.create_task(child())
        assert set(contextvars.copy_context()) == original_context
        del lock
        assert retained() is None

    asyncio.run(scenario())
    assert [message.content for message in manager.get(address).load()] == ["child"]


@pytest.mark.parametrize(
    ("agent_id", "session_id"),
    [
        ("../outside", "session-one"),
        ("coder", ""),
        ("coder", "../outside"),
        ("coder", "_leading-punctuation"),
        ("coder", "x" * 129),
    ],
)
def test_create_rejects_unsafe_agent_and_session_ids(manager, agent_id, session_id) -> None:
    with pytest.raises(ChatSessionError):
        manager.create(agent_id, session_id=session_id)


@pytest.mark.asyncio
async def test_generated_ids_skip_live_and_archived_collisions(manager, monkeypatch):
    from core.utils import ids

    values = iter((1, 1, 2, 1, 2, 3, 1, 2, 3, 4))
    monkeypatch.setattr(ids.secrets, "randbits", lambda _bits: next(values))
    first = manager.create("agent")
    second = manager.create("agent")
    await manager.archive(_address("agent", first.id))
    third = manager.create("agent")
    # A fork allocates its short id in the same way.
    fork = await manager.fork(third.address)
    assert (first.id, second.id, third.id, fork.id) == (
        "ses_000000000001",
        "ses_000000000002",
        "ses_000000000003",
        "ses_000000000004",
    )
    assert manager.get(_address("agent", second.id)).id == second.id
    assert manager.get(third.address).id == third.id


def test_parallel_generated_sessions_claim_ids_in_the_write_transaction(manager, monkeypatch):
    from core.utils import ids

    values = iter((1, 1, 2))
    monkeypatch.setattr(ids.secrets, "randbits", lambda _bits: next(values))
    with ThreadPoolExecutor(max_workers=2) as pool:
        sessions = list(pool.map(lambda _: manager.create("agent"), range(2)))
    assert {session.id for session in sessions} == {"ses_000000000001", "ses_000000000002"}
