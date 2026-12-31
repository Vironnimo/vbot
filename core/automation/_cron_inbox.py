"""What jobs that run on arrivals keep for their next Run: webhook requests and emails.

A job whose Runs start when something arrives instead of at a time (schedule
types ``webhook`` and ``email``) stores each arrival before the sender is told
it was taken. The arrivals waiting for a Run live in
``cron/<kind directory>/<sha256 of job id>.json``: runtime state outside the
JSON document contract, like once-fire claims and watch baselines, so it
carries no ``format_version``. At most ``INBOX_MAX_ITEMS`` arrivals and
``INBOX_MAX_CHARS`` characters wait; the oldest are dropped first and counted,
and the next Run is told how many it does not see.

The job's task (``_cron_scheduler``) starts a Run while arrivals wait; the Run
takes them all once it holds a Run slot and forgets them once it is admitted,
so arrivals during a Run start one follow-up Run. A Run that is not admitted
leaves its arrivals waiting for the next attempt. A process that stops after
admission but before the arrivals were forgotten on disk runs them again after
the restart.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from core.automation._cron_jobs import (
    CronJobValidationError,
    CronStorageError,
    _parse_utc_timestamp,
)
from core.utils.atomic import AtomicWriteSyncError, atomic_write_text, sync_directory
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.automation.cron import CronService

#: How many arrivals, and how many characters of them, wait for one Run.
INBOX_MAX_ITEMS = 10
INBOX_MAX_CHARS = 16_000

#: How many keys of taken arrivals a job remembers, so a repeated hand-over is
#: recognized (email Message-IDs). The oldest are forgotten first.
INBOX_MAX_KEYS = 1024

_LOGGER = get_logger("automation.cron")


class InboxItem(Protocol):
    """One stored arrival as its Run receives it."""

    @property
    def seq(self) -> int:
        """Its number among the job's arrivals; increases by one per arrival."""
        ...

    @property
    def received_at(self) -> str:
        """When vBot received it, UTC."""
        ...

    @property
    def size(self) -> int:
        """The characters it takes in its Run's note, near enough for the waiting cap."""
        ...

    def to_dict(self) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class InboxKind[Item: InboxItem]:
    """What differs between the arrivals of one schedule type."""

    schedule_type: str
    """The schedule type of the jobs that keep these arrivals."""
    label: str
    """What the arrivals are called in log lines and errors, such as ``webhook requests``."""
    dir_name: str
    """The directory under ``cron/`` that keeps the jobs' state files."""
    items_key: str
    """The state file's key of the waiting arrivals."""
    parse_item: Callable[[Any], Item]
    """Reads one stored arrival; raises ``ValueError`` for an invalid one."""
    log_fields: tuple[str, str]
    """The ``Cron job fired`` line's names of a Run's arrivals and of those dropped."""


@dataclass(frozen=True, slots=True)
class InboxBatch[Item: InboxItem]:
    """The arrivals one Run receives and how many earlier ones it does not see."""

    items: tuple[Item, ...]
    dropped: int

    @property
    def seqs(self) -> frozenset[int]:
        return frozenset(item.seq for item in self.items)


@dataclass(slots=True)
class InboxState[Item: InboxItem]:
    """What a job keeps between arrivals and Runs."""

    job_id: str
    next_seq: int = 0
    last_received_at: str | None = None
    dropped: int = 0
    """Arrivals dropped unseen since the last Run started."""
    items: list[Item] = field(default_factory=list)
    """The arrivals waiting for a Run, oldest first."""
    keys: list[str] = field(default_factory=list)
    """Keys of the latest arrivals taken, oldest first, at most ``INBOX_MAX_KEYS``."""

    binding: str | None = None
    """The source Channel of an email inbox; absent in older state files."""

    latest_receipt: str | None = None
    """The latest signed webhook's receipt, persisted together with its arrival."""

    def copy(self) -> InboxState[Item]:
        return InboxState(
            self.job_id,
            self.next_seq,
            self.last_received_at,
            self.dropped,
            list(self.items),
            list(self.keys),
            self.binding,
            self.latest_receipt,
        )

    def add(self, item: Item, *, taken: frozenset[int] = frozenset()) -> None:
        """Queue an arrival, dropping the oldest waiting ones beyond the caps.

        ``taken`` are the arrivals a starting Run already took; they never count
        toward the caps and are never dropped here. The newest arrival is always
        kept.
        """
        self.items.append(item)
        self.next_seq = max(self.next_seq, item.seq + 1)
        self.last_received_at = item.received_at
        self.trim_waiting(taken=taken)

    def trim_waiting(self, *, taken: frozenset[int] = frozenset()) -> bool:
        """Keep the newest waiting arrivals within the caps, always keeping the latest."""
        waiting = self.waiting(taken=taken)
        size = sum(item.size for item in waiting)
        dropped = 0
        while len(waiting) - dropped > 1 and (
            len(waiting) - dropped > INBOX_MAX_ITEMS or size > INBOX_MAX_CHARS
        ):
            size -= waiting[dropped].size
            dropped += 1
        if not dropped:
            return False
        discarded = {item.seq for item in waiting[:dropped]}
        self.items = [item for item in self.items if item.seq not in discarded]
        self.dropped += dropped
        return True

    def waiting(self, *, taken: frozenset[int] = frozenset()) -> list[Item]:
        return [item for item in self.items if item.seq not in taken]

    def consume(self, batch: InboxBatch[Item]) -> None:
        """Forget the arrivals of a Run that started; later drops stay counted."""
        seqs = batch.seqs
        self.items = [item for item in self.items if item.seq not in seqs]
        self.dropped = max(self.dropped - batch.dropped, 0)

    def to_dict(self, items_key: str) -> dict[str, Any]:
        data: dict[str, Any] = {
            "job_id": self.job_id,
            "next_seq": self.next_seq,
            "last_received_at": self.last_received_at,
            "dropped": self.dropped,
            items_key: [item.to_dict() for item in self.items],
        }
        if self.keys:
            data["keys"] = list(self.keys)
        if self.binding is not None:
            data["binding"] = self.binding
        if self.latest_receipt is not None:
            data["latest_receipt"] = self.latest_receipt
        return data


@dataclass(frozen=True, slots=True)
class InboxCounts:
    """What a job shows about the arrivals it keeps."""

    last_received_at: str | None
    waiting: int
    """Arrivals waiting for the next Run."""
    dropped: int
    """Arrivals dropped unseen since the last Run started."""
    error: str | None = None
    """Why the waiting arrivals cannot be read; None while they can."""


class InboxWriteError(CronStorageError):
    """An arrival could not be stored; its sender must hand it over again."""


#: What became of an arrival: stored, refused by the caller's check, or a key
#: the job already took.
InboxAdded = Literal["added", "refused", "duplicate"]


class CronInbox[Item: InboxItem]:
    """The stored arrivals and Run batches of the jobs of one schedule type."""

    def __init__(self, owner: CronService, kind: InboxKind[Item]) -> None:
        self._owner = owner
        self._kind = kind
        self._states: dict[str, InboxState[Item]] = {}
        self._state_errors: dict[str, str] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._wakes: dict[str, asyncio.Event] = {}
        self._taken: dict[str, InboxBatch[Item]] = {}
        self._conditions = LoggedConditions()

    @property
    def kind(self) -> InboxKind[Item]:
        return self._kind

    @property
    def schedule_type(self) -> str:
        return self._kind.schedule_type

    @property
    def state_dir(self) -> Path:
        return self._owner._cron_dir / self._kind.dir_name

    def counts(self, job_id: str) -> InboxCounts:
        state = self._states.get(job_id)
        taken = self._taken_seqs(job_id)
        return InboxCounts(
            last_received_at=None if state is None else state.last_received_at,
            waiting=0 if state is None else len(state.waiting(taken=taken)),
            dropped=0 if state is None else state.dropped,
            error=self._state_errors.get(job_id),
        )

    async def load_states(self, job_ids: list[str]) -> None:
        """Refresh stored arrivals before their scheduling tasks start."""
        for job_id in job_ids:
            async with self._lock(job_id):
                try:
                    state = await self._owner._writer.call_async(partial(self._read_state, job_id))
                except CronStorageError:
                    # A stopped scheduler can restart on the same instance. Never
                    # overwrite unread arrivals from the previous in-memory copy.
                    self._states.pop(job_id, None)
                else:
                    self._states[job_id] = self._bound_state(state)

    def wake(self, job_id: str) -> asyncio.Event:
        """The event a job's task waits on; set when an arrival is stored."""
        return self._wakes.setdefault(job_id, asyncio.Event())

    async def waiting(self, job_id: str) -> int:
        async with self._lock(job_id):
            state = await self._state(job_id)
            return len(state.waiting(taken=self._taken_seqs(job_id)))

    async def discard_after(
        self, job_id: str, commit: Callable[[], Awaitable[None]], *, previous_binding: str | None
    ) -> None:
        """Commit an edit, then reset its inbox before a replacement task can read it.

        A failed edit keeps the old arrivals. Existing waiters retain their
        wake event and lock; in-flight batches cannot consume later arrivals
        because sequence numbers keep increasing across the reset.
        """
        async with self._lock(job_id):
            # Bind even older untagged state before the job file can name a
            # replacement Channel. A crash between that save and cleanup then
            # cannot hand the old mail to the replacement after restart.
            previous = await self._state(job_id)
            # A non-email job owns no mail. Retire any leftover state before
            # publishing a new email binding, even when it names the same
            # Channel as an activation whose cleanup a crash interrupted.
            checkpoint = (
                previous.copy()
                if previous_binding is not None
                else InboxState(job_id, next_seq=previous.next_seq)
            )
            checkpoint.binding = previous_binding
            await self._write(checkpoint)
            self._states[job_id] = checkpoint
            await commit()
            self._states[job_id] = InboxState(
                job_id, next_seq=checkpoint.next_seq, binding=self._binding(job_id)
            )
            self._state_errors.pop(job_id, None)
            self._taken.pop(job_id, None)
            await self._owner._writer.call_async(
                partial(remove_state, self._kind, self.state_dir, job_id)
            )
            self.wake(job_id).set()

    async def discard(self, job_id: str, *, require_removal: bool = False) -> None:
        """Forget the job's waiting arrivals and the keys it took."""
        async with self._lock(job_id):
            await self._owner._writer.call_async(
                partial(
                    remove_state,
                    self._kind,
                    self.state_dir,
                    job_id,
                    require_removal=require_removal,
                )
            )
            self._states.pop(job_id, None)
            self._state_errors.pop(job_id, None)
            self._taken.pop(job_id, None)
        self._wakes.pop(job_id, None)
        self._locks.pop(job_id, None)

    async def add(
        self,
        job_id: str,
        make: Callable[[int], Item] | None,
        *,
        key: str | None = None,
        key_aliases: tuple[str, ...] = (),
        wanted: Callable[[], bool] = lambda: True,
    ) -> tuple[InboxAdded, InboxState[Item] | None]:
        """Store one arrival for the job's next Run and wake its task.

        ``make`` builds the arrival from its sequence number, or is None to
        remember a key without queuing a Run. ``wanted`` is
        checked under the job's lock, after any earlier arrival settled; an
        arrival it refuses is not stored. A ``key`` the job already took is a
        ``duplicate``. Raises ``CronStorageError`` when the waiting arrivals
        cannot be read and ``InboxWriteError`` when the arrival could not be
        stored. Once its save starts, caller cancellation waits for both
        persistence and publication.
        """
        async with self._lock(job_id):
            if not wanted():
                return "refused", None
            state = await self._state(job_id)
            duplicate = key is not None and await self._already_took(state, key)
            if key_aliases and not set(key_aliases).isdisjoint(state.keys):
                duplicate = True
            # The caller's check may have changed while reading the state or receipts.
            if not wanted():
                return "refused", None
            if duplicate:
                return "duplicate", state
            # Duplicates and setup pings need no further Run. A new arrival
            # must have room for a Run before we acknowledge it or save its key.
            if make is not None and not self._owner._execution.can_queue_arrival(job_id):
                return "refused", None
            updated = state.copy()
            updated.binding = self._binding(job_id)
            if make is not None:
                updated.add(make(state.next_seq), taken=self._taken_seqs(job_id))
            if key is not None:
                self._remember_key(updated, key)
            await settle_before_cancelling(self._commit_added(updated, wake=make is not None))
        return "added", updated

    async def _already_took(self, state: InboxState[Item], key: str) -> bool:
        return key in state.keys

    def _remember_key(self, state: InboxState[Item], key: str) -> None:
        state.keys.append(key)
        del state.keys[:-INBOX_MAX_KEYS]

    async def _commit_added(self, state: InboxState[Item], *, wake: bool) -> None:
        """Persist and publish a stored arrival before honoring caller cancellation."""
        try:
            await self._write(state)
        except CronStorageError as error:
            raise InboxWriteError(str(error)) from error
        self._states[state.job_id] = state
        if wake:
            self.wake(state.job_id).set()
            self._owner._notify_changed()

    async def take(self, job_id: str) -> InboxBatch[Item] | None:
        """Take the waiting arrivals for a Run about to start; None when none wait."""
        async with self._lock(job_id):
            state = await self._state(job_id)
            waiting = state.waiting(taken=self._taken_seqs(job_id))
            if not waiting:
                return None
            batch = InboxBatch(tuple(waiting), state.dropped)
            self._taken[job_id] = batch
            return batch

    async def release(self, job_id: str, batch: InboxBatch[Item]) -> None:
        """Return an unadmitted batch to the waiting arrivals under the same caps."""
        async with self._lock(job_id):
            if self._taken.get(job_id) is not batch:
                return
            self._taken.pop(job_id, None)
            state = self._states[job_id]
            if state.trim_waiting():
                try:
                    await self._write(state)
                except CronStorageError as error:
                    _LOGGER.error(
                        "Could not save Cron %s after Run admission failed (job=%s): %s",
                        self._kind.label,
                        job_id,
                        error,
                    )
        self._owner._notify_changed()

    async def consume(self, job_id: str, batch: InboxBatch[Item]) -> None:
        """Forget the arrivals of an admitted Run. A failed write is logged.

        Memory moves on at once; the arrivals stay on disk only until the next
        successful write, or run again after a restart.
        """
        async with self._lock(job_id):
            if self._taken.get(job_id) is not batch:
                return
            self._taken.pop(job_id, None)
            updated = self._states[job_id].copy()
            updated.consume(batch)
            self._states[job_id] = updated
            try:
                await self._write(updated)
            except CronStorageError as error:
                _LOGGER.error(
                    "Cron %s of a started Run not removed; they run again after a restart "
                    "(job=%s): %s",
                    self._kind.label,
                    job_id,
                    error,
                )
        self._owner._notify_changed()

    async def _state(self, job_id: str) -> InboxState[Item]:
        state = self._states.get(job_id)
        if state is None:
            previous_error = self._state_errors.get(job_id)
            try:
                state = await self._owner._writer.call_async(partial(self._read_state, job_id))
            finally:
                if previous_error != self._state_errors.get(job_id):
                    self._owner._notify_changed()
            # Another caller may have loaded or changed it meanwhile.
            state = self._states.setdefault(job_id, state)
        state = self._bound_state(state)
        self._states[job_id] = state
        return state

    def _binding(self, job_id: str) -> str | None:
        """The current source identity, if this inbox kind binds to one."""
        return None

    def _bound_state(self, state: InboxState[Item]) -> InboxState[Item]:
        binding = self._binding(state.job_id)
        if binding is not None and state.binding is not None and binding != state.binding:
            return InboxState(state.job_id, next_seq=state.next_seq, binding=binding)
        return state

    def _read_state(self, job_id: str) -> InboxState[Item]:
        try:
            state = read_state(self._kind, self.state_dir, job_id)
        except CronStorageError as error:
            self._state_errors[job_id] = str(error)
            if self._conditions.started(("state", job_id)):
                _LOGGER.warning(
                    "Cron %s unavailable; retained for retry (job=%s)", self._kind.label, job_id
                )
            raise
        self._state_errors.pop(job_id, None)
        if self._conditions.ended(("state", job_id)):
            _LOGGER.info("Cron %s readable again (job=%s)", self._kind.label, job_id)
        return state

    async def _write(self, state: InboxState[Item]) -> None:
        await self._owner._writer.call_async(
            partial(
                write_state,
                self.state_dir,
                state.job_id,
                state.to_dict(self._kind.items_key),
            )
        )

    def _taken_seqs(self, job_id: str) -> frozenset[int]:
        batch = self._taken.get(job_id)
        return frozenset() if batch is None else batch.seqs

    def _lock(self, job_id: str) -> asyncio.Lock:
        return self._locks.setdefault(job_id, asyncio.Lock())


def state_path(directory: Path, job_id: str) -> Path:
    digest = hashlib.sha256(job_id.encode("utf-8")).hexdigest()
    return directory / f"{digest}.json"


def read_state[Item: InboxItem](
    kind: InboxKind[Item], directory: Path, job_id: str
) -> InboxState[Item]:
    """Read stored arrivals; only a missing file means an empty queue."""
    path = state_path(directory, job_id)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        # Escaped lone surrogates and nonfinite numbers can pass json.loads
        # but cannot round-trip through a finite UTF-8 inbox or Run payload.
        json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return _parse_state(kind, payload, job_id)
    except FileNotFoundError:
        return InboxState(job_id)
    except (OSError, ValueError, TypeError, RecursionError, CronJobValidationError) as error:
        raise CronStorageError(
            f"Waiting {kind.label} could not be read; retrying without replacing them."
        ) from error


def write_state(directory: Path, job_id: str, payload: dict[str, Any]) -> None:
    """Persist ``payload``, an ``InboxState.to_dict``, atomically.

    Blocking; raises ``CronStorageError``.
    """
    path = state_path(directory, job_id)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        try:
            atomic_write_text(path, serialized)
        except AtomicWriteSyncError:
            # The file is already visible. Retry just the missing directory
            # flush before asking a sender to repeat a published delivery.
            sync_directory(directory)
    except OSError as error:
        raise CronStorageError(f"Cannot write {path}: {error}") from error


def remove_state(
    kind: InboxKind[Any], directory: Path, job_id: str, *, require_removal: bool = False
) -> None:
    path = state_path(directory, job_id)
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        if require_removal:
            raise CronStorageError(
                f"Previous {kind.label} could not be cleared. Retry when storage is writable."
            ) from error
        _LOGGER.warning("Cannot remove Cron %s for job=%s: %s", kind.label, job_id, error)


def _parse_state[Item: InboxItem](
    kind: InboxKind[Item], payload: Any, job_id: str
) -> InboxState[Item]:
    if not isinstance(payload, dict) or payload.get("job_id") != job_id:
        raise ValueError("job_id mismatch")
    next_seq, dropped = payload.get("next_seq"), payload.get("dropped")
    last_received_at = payload.get("last_received_at")
    for name, value in (("next_seq", next_seq), ("dropped", dropped)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} must be a whole number")
    if last_received_at is not None:
        if not isinstance(last_received_at, str):
            raise ValueError("last_received_at must be a timestamp or null")
        _parse_utc_timestamp(last_received_at, field_name="last_received_at")
    items = payload.get(kind.items_key)
    if not isinstance(items, list):
        raise ValueError(f"{kind.items_key} must be a list")
    keys = payload.get("keys", [])
    if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
        raise ValueError("keys must be a list of text")
    latest_receipt = payload.get("latest_receipt")
    if latest_receipt is not None and (
        not isinstance(latest_receipt, str) or re.fullmatch(r"[0-9a-f]{64}", latest_receipt) is None
    ):
        raise ValueError("latest_receipt must be a digest")
    binding = payload.get("binding")
    if binding is not None and not isinstance(binding, str):
        raise ValueError("binding must be text or null")
    parsed = [kind.parse_item(item) for item in items]
    assert isinstance(next_seq, int) and isinstance(dropped, int)
    if any(left.seq >= right.seq for left, right in pairwise(parsed)):
        raise ValueError("arrival sequence numbers must strictly increase")
    if any(item.seq >= next_seq for item in parsed):
        raise ValueError("an item's seq is not below next_seq")
    state = InboxState(
        job_id,
        next_seq,
        last_received_at,
        dropped,
        parsed,
        keys[-INBOX_MAX_KEYS:],
        binding,
        latest_receipt,
    )
    # Every retained arrival waits again after a restart, including a batch
    # that had been taken before the process stopped.
    state.trim_waiting()
    return state
