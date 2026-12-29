"""Session worker read admission, reentrant write leases and chat-history cursors."""

from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Self
from weakref import WeakValueDictionary

from core.sessions._metadata import _validate_session_id
from core.sessions._types import _CHAT_HISTORY_CURSOR_PREFIX, SessionAddress
from core.utils.workers import worker_call_name

_READ_PATIENCE_S = 20.0
_READ_JOB = threading.local()


def session_worker_job[Result](
    function: Callable[..., Result], *arguments: Any, **keyword_arguments: Any
) -> Callable[[], Result]:
    """Bind a job for a worker that reads Sessions, including a projection's own worker.

    Only connection checkout may wait. Never replay a job that may also write or publish.
    The deadline starts on the executing thread and stays there even if a callback
    passes its context back to the Event Loop.
    """

    def run() -> Result:
        if hasattr(_READ_JOB, "deadline"):
            return function(*arguments, **keyword_arguments)
        _READ_JOB.deadline = time.monotonic() + _READ_PATIENCE_S
        try:
            return function(*arguments, **keyword_arguments)
        finally:
            del _READ_JOB.deadline

    run.__qualname__ = worker_call_name(function)
    return run


def _read_patience() -> float:
    deadline = getattr(_READ_JOB, "deadline", None)
    return max(0.0, deadline - time.monotonic()) if deadline is not None else 0.0


class _SessionWriteLocks:
    """Retain one write lock per address only while callers still use it."""

    def __init__(self) -> None:
        self._locks: WeakValueDictionary[SessionAddress, _SessionWriteLock] = WeakValueDictionary()
        self._guard = threading.Lock()

    def clear(self) -> None:
        with self._guard:
            self._locks.clear()

    def get(self, address: SessionAddress) -> _SessionWriteLock:
        _validate_session_id(address.session_id)
        with self._guard:
            lock = self._locks.get(address)
            if lock is None:
                lock = _SessionWriteLock()
                self._locks[address] = lock
            return lock


class SessionWriteLeaseScope:
    """Lets work started by one task share the Session write leases that task holds.

    Session write locks are reentrant for the holding task and the tasks it
    starts while it holds them. Work started *before* the holder took a lock
    does not carry that lease: if the holder then waits for such work while the
    work waits for the same lock, both stop. Inside this scope, a lease the
    owning task takes is shared with every task whose context carries the scope,
    so that work joins the lease instead of waiting for it. Leases the other
    tasks take themselves stay their own.
    """

    def __init__(self) -> None:
        self._owner: asyncio.Task[object] | None = None
        self._token: contextvars.Token[SessionWriteLeaseScope | None] | None = None

    def __enter__(self) -> Self:
        if self._token is not None:
            raise RuntimeError("session write lease scope is already active")
        self._owner = asyncio.current_task()
        self._token = _LEASE_SCOPE.set(self)
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._token is not None:
            _LEASE_SCOPE.reset(self._token)
            self._token = None
        self._owner = None

    def _shares(self) -> bool:
        return self._owner is not None and asyncio.current_task() is self._owner


_LEASE_SCOPE: contextvars.ContextVar[SessionWriteLeaseScope | None] = contextvars.ContextVar(
    "session_write_lease_scope", default=None
)


@dataclass
class _SessionWriteLease:
    holders: int = 1
    active: bool = True
    # The scope whose tasks may join this lease; ``None`` keeps it private.
    scope: SessionWriteLeaseScope | None = None


@dataclass
class _SessionWriteEntry:
    lease: _SessionWriteLease
    token: contextvars.Token[tuple[_SessionWriteEntry, ...]] | None = None


class _SessionWriteLock:
    def __init__(self) -> None:
        self._held: _SessionWriteLease | None = None
        self._waiters: list[asyncio.Future[None]] = []
        self._leases: contextvars.ContextVar[tuple[_SessionWriteEntry, ...]] = (
            contextvars.ContextVar("session_write_lock_leases", default=())
        )

    def locked(self) -> bool:
        return self._held is not None

    async def __aenter__(self) -> Self:
        stack = tuple(entry for entry in self._leases.get() if entry.lease.active)
        if stack:
            lease = stack[-1].lease
            lease.holders += 1
            entry = _SessionWriteEntry(lease)
            entry.token = self._leases.set((*stack, entry))
            return self
        scope = _LEASE_SCOPE.get()
        while True:
            held = self._held
            if held is None:
                lease = _SessionWriteLease(
                    scope=scope if scope is not None and scope._shares() else None
                )
                self._held = lease
                break
            if scope is not None and held.scope is scope:
                held.holders += 1
                lease = held
                break
            waiter = asyncio.get_running_loop().create_future()
            self._waiters.append(waiter)
            try:
                await waiter
            finally:
                self._waiters.remove(waiter)
        entry = _SessionWriteEntry(lease)
        entry.token = self._leases.set((*stack, entry))
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        stack = self._leases.get()
        if not stack:
            raise RuntimeError("session write lock exited without an active lease")
        entry = stack[-1]
        assert entry.token is not None
        self._leases.reset(entry.token)
        lease = entry.lease
        lease.holders -= 1
        if lease.holders == 0:
            lease.active = False
            self._held = None
            # Every waiter checks again; one takes the lock, the rest wait on.
            for waiter in self._waiters:
                if not waiter.done():
                    waiter.set_result(None)


def _encode_chat_history_cursor(generation_id: str, sequence: int) -> str:
    body = json.dumps(
        {"generation_id": generation_id, "sequence": sequence},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(body).digest()
    token = base64.urlsafe_b64encode(body + digest).decode("ascii").rstrip("=")
    return f"{_CHAT_HISTORY_CURSOR_PREFIX}{token}"
