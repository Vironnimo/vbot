"""Install Secret Sources and retire replaced instances on their own workers."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping

from core.secrets.sources import SecretSource, SecretSourceError, secret_source_call
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools


def _observe_source_completion[R](future: asyncio.Future[R]) -> None:
    if not future.cancelled():
        future.exception()


_LOGGER = get_logger("secrets")


class SourceRegistry:
    def __init__(self) -> None:
        self._retiring_sources: set[asyncio.Task[None]] = set()
        self._workers = OwnerWorkerPools[tuple[str, int]](name="agent-secret-source", max_workers=2)
        self.sources: dict[str, SecretSource] = {}
        self.labels: dict[str, str] = {}

    async def retire(self, removed: Mapping[str, SecretSource], timeout: float) -> None:
        if removed:
            pending = []
            for name, source in removed.items():
                task = asyncio.create_task(self._retire_source(name, source))
                self._retiring_sources.add(task)
                task.add_done_callback(self._retirement_finished)
                pending.append(task)
            # Hot reload can publish other contributions while a removed vault
            # is offline. Its queued lock attempt still owns the retired object.
            await asyncio.wait(pending, timeout=timeout)

    async def _retire_source(self, name: str, source: SecretSource) -> None:
        worker = self.workers_for(name, source)
        future = await worker.submit_guarded(None, self.lock_removed_source, name, source)
        future.add_done_callback(_observe_source_completion)
        await asyncio.shield(future)

    def _retirement_finished(self, task: asyncio.Task[None]) -> None:
        self._retiring_sources.discard(task)
        if not task.cancelled() and task.exception() is not None:
            _LOGGER.warning("Could not run a retired Secret Source lock")

    @staticmethod
    def metadata(source: SecretSource) -> tuple[str, str, SecretSource] | None:
        try:
            with secret_source_call():
                name, label = source.name, source.label
                if not isinstance(name, str) or not isinstance(label, str):
                    raise TypeError
                return name, label, source
        except SecretSourceError:
            _LOGGER.warning("Skipped a Secret Source with unreadable metadata")
            return None

    def publish(
        self, entries: Iterable[tuple[str, str, SecretSource] | None]
    ) -> dict[str, SecretSource]:
        offered = {}
        labels = {}
        for entry in entries:
            if entry is not None:
                name, label, source = entry
                offered[name] = source
                labels[name] = label
        removed = {
            name: source for name, source in self.sources.items() if offered.get(name) is not source
        }
        self.sources = offered
        self.labels = labels
        return removed

    def lock_removed_source(self, name: str, source: SecretSource) -> None:
        if self.sources.get(name) is source:
            return
        try:
            with secret_source_call():
                source.lock()
        except SecretSourceError:
            _LOGGER.warning("Secret Source %s did not lock", name)

    def workers_for(self, name: str, source: SecretSource | None) -> BoundedWorkerPool:
        """Allow concurrent preparations against one Source, independently of every other Source."""
        return self._workers.for_owner((name, id(source)))
