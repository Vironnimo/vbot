"""Bounded discovery of short Scratch names written before reverse lookups existed."""

from __future__ import annotations

import errno
import os
import time
from collections.abc import Callable
from concurrent.futures import Future, wait
from pathlib import Path
from threading import Lock
from weakref import WeakValueDictionary, finalize

from core.utils._daemon_executor import DaemonExecutor
from core.utils.ids import is_safe_id

# A disposable Scratch lookup cannot wait indefinitely for an old ownership
# record. Start up to four reads together so a slow file leaves readers for
# neighbouring records. These probes only read; they never claim or remove data.
_LOOKUP_SECONDS = 0.5


def _ready_result[T](future: Future[T], timeout: float) -> T:
    """Use the same bounded wait for the inventory, its probes and individual reads."""
    if not future.done() and not wait((future,), timeout=timeout).done:
        raise TimeoutError
    return future.result()


class LegacyScratchOwners:
    def __init__(self, root: Path, read: Callable[[Path], str | None]) -> None:
        self._root = root
        self._read = read
        self._lock = Lock()
        self._readers = DaemonExecutor(4, name="scratch_legacy")
        finalize(self, self._readers.shutdown, wait=False, cancel_futures=True)
        self._in_flight: WeakValueDictionary[str, Future[str | None]] = WeakValueDictionary()
        self._indexed: WeakValueDictionary[str, Future[str | None]] = WeakValueDictionary()
        self._all: dict[str, list[str]] | None = None
        self._snapshot: Future[dict[Future[str | None], str]] | None = None
        self._prefetched = False

    def prefetch(self, names: list[str]) -> None:
        """Use the startup sweep's inventory before the first unindexed lookup."""
        with self._lock:
            if self._all is None and self._snapshot is None:
                self._snapshot = self._readers.submit(self._schedule, names)
                self._prefetched = True

    def matching(self, root_id: str) -> list[str]:
        deadline = time.monotonic() + _LOOKUP_SECONDS
        with self._lock:
            if self._all is not None:
                return self._all.get(root_id, [])
            if self._snapshot is None:
                self._snapshot = self._readers.submit(self._schedule)
                self._prefetched = False
            snapshot = self._snapshot
            prefetched = self._prefetched
        try:
            probes = _ready_result(snapshot, max(0, deadline - time.monotonic()))
        except TimeoutError:
            # No inventory yet. Allocating a different area could split a live tree.
            raise OSError(errno.EAGAIN, "Scratch ownership lookup is incomplete") from None
        except OSError:
            with self._lock:
                if self._snapshot is snapshot:
                    self._snapshot = None
            raise
        if prefetched:
            # A startup failure may already have cleared. Never allocate a second
            # folder from a negative probe made before this lookup began.
            probes = {
                self._probe(name)
                if probe.done() and (probe.exception() is not None or probe.result() is None)
                else probe: name
                for probe, name in probes.items()
            }
        done, pending = wait(probes, timeout=max(0, deadline - time.monotonic()))
        owners: dict[str, list[str]] = {}
        unreadable = False
        for probe in done:
            try:
                owner = probe.result()
            except OSError:
                unreadable = True
                continue
            if owner is not None:
                owners.setdefault(owner, []).append(probes[probe])
        if not pending:
            with self._lock:
                if self._snapshot is snapshot:
                    # A different unindexed root may first ask after a formerly
                    # unreadable file has recovered. Only cache a clean inventory.
                    self._all = None if unreadable else owners
                    self._snapshot = None
        found = owners.get(root_id, [])
        if not found and any(not probe.running() and not probe.done() for probe in pending):
            # Let a later attempt see the records that have not even been inspected yet.
            raise OSError(errno.EAGAIN, "Scratch ownership lookup is incomplete")
        return found

    def read(self, name: str, *, indexed: bool = False) -> str | None:
        # A maintenance sweep must be able to skip a stalled owner and to stop.
        # Reuse a still-running read on retry; refresh completed reads so a
        # repaired record can become available again.
        if indexed:
            # The identified tree has its own read even if every migration
            # worker is inspecting unresponsive files from other generations.
            with self._lock:
                future = self._indexed.get(name)
                if future is None or future.done():
                    worker = DaemonExecutor(1, name="scratch_indexed_owner")
                    try:
                        future = worker.submit(self._read, self._root / name)
                        self._indexed[name] = future
                    finally:
                        worker.shutdown(wait=False)
        else:
            future = self._probe(name)
        try:
            return _ready_result(future, _LOOKUP_SECONDS)
        except TimeoutError:
            raise OSError(errno.EAGAIN, "Scratch ownership lookup is incomplete") from None

    def _probe(self, name: str) -> Future[str | None]:
        with self._lock:
            pending = self._in_flight.get(name)
            if pending is None or pending.done():
                pending = self._readers.submit(self._read, self._root / name)
                self._in_flight[name] = pending
            return pending

    def _schedule(self, names: list[str] | None = None) -> dict[Future[str | None], str]:
        if names is None:
            names = os.listdir(self._root)
        return {
            self._probe(name): name for name in names if name.startswith("sc_") and is_safe_id(name)
        }
