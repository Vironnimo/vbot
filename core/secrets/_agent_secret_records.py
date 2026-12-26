"""Agent Secret transactions, lifetime and publication of committed records."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from threading import RLock
from typing import Any, Literal, Protocol

from core.secrets._agent_secret_masking import SecretMasks
from core.secrets._agent_secret_model import (
    AgentSecret,
    SecretRecordError,
    decode_record,
    encode_record,
)
from core.secrets._document import ARCHIVE_REVOCATIONS
from core.secrets._references import (
    MIN_MASKED_LENGTH,
    SecretMasker,
)
from core.secrets.store import (
    AGENT_SECRETS,
    SecretStore,
    SecretStoreError,
    SecretTransaction,
    credential_name_key,
)
from core.sessions import SessionAddress
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool

_LOGGER = get_logger("secrets")
ChangeKind = Literal["created", "changed", "deleted"]


@dataclass(frozen=True)
class SecretChange:
    kind: ChangeKind
    secret: AgentSecret
    actor: str


ChangeListener = Callable[[SecretChange], None]


class SessionGenerations(Protocol):
    @property
    def revision(self) -> int: ...

    def lookup(self, addresses: Sequence[SessionAddress]) -> tuple[str | None, ...]: ...


class SecretRecords:
    """Serialize changes to the store while serving reads from committed state."""

    def __init__(
        self,
        store: SecretStore,
        *,
        clock: Callable[[], datetime],
        credential_names: Callable[[], Iterable[str]],
        session_secrets_reserved: Callable[[SessionAddress], bool],
    ) -> None:
        self._store = store
        self._store_workers = BoundedWorkerPool(
            name="agent-secret-store", max_workers=1, daemon=True
        )
        self._clock = clock
        self._credential_names = credential_names
        self._session_secrets_reserved = session_secrets_reserved
        # Serializes record writes, which hold it across the Secret Store write.
        self._lock = RLock()
        # Guards the in-memory state below; never held during I/O, so the
        # Event Loop's reads and masking never wait for a store write.
        self._memory_lock = RLock()
        # Replaced, never changed in place, after each committed write: readers
        # take no lock.
        self._records: dict[str, AgentSecret] = {}
        self._blocked_session_grants: frozenset[SessionAddress] = frozenset()
        self._session_generations: SessionGenerations | None = None
        self._masks = SecretMasks(clock)
        self._listeners: list[ChangeListener] = []

    # -- loading and listeners -------------------------------------------------

    def bind_session_generations(self, generations: SessionGenerations) -> None:
        """Bind Session authority to the Runtime's committed identity view."""
        with self._lock, self._memory_lock:
            self._session_generations = generations
            self._masks.sessions.clear()

    def reload(self) -> None:
        """Read every record from the store (blocking); damaged records are skipped."""
        entries = self._store.entries(AGENT_SECRETS)
        records: dict[str, AgentSecret] = {}
        for secret_id, text in entries.items():
            try:
                records[secret_id] = decode_record(secret_id, text)
            except SecretRecordError as error:
                _LOGGER.warning("Agent Secret %s is unreadable and ignored: %s", secret_id, error)
        with self._lock, self._memory_lock:
            for previous in self._records.values():
                self._masks.remember_retired(previous, records.get(previous.id))
            self._records = records
            self._masks.publish(self._records)
        self.sweep()

    def now(self) -> datetime:
        """The time lifetimes are measured against."""
        return self._clock()

    def add_change_listener(self, listener: ChangeListener) -> None:
        self._listeners.append(listener)

    def _notify(self, change: SecretChange) -> None:
        for listener in list(self._listeners):
            try:
                listener(change)
            except Exception:
                _LOGGER.exception("Agent Secret change listener failed")

    def all(self) -> list[AgentSecret]:
        """Every live Secret, in name order."""
        now = self._clock()
        return sorted(
            (item for item in self._records.values() if not item.expired(now)),
            key=lambda item: (item.name, item.id),
        )

    def get(self, secret_id: str) -> AgentSecret | None:
        secret = self._records.get(secret_id)
        return None if secret is None or secret.expired(self._clock()) else secret

    async def run_async[R](self, operation: Callable[..., R], /, *args: Any, **kwargs: Any) -> R:
        """Run local persistence on the worker of this serialized Secret Store."""
        return await self._store_workers.run(operation, *args, **kwargs)

    async def run_guarded[R](
        self,
        guard: Callable[[], Awaitable[None]],
        operation: Callable[..., R],
        /,
        *args: Any,
        **kwargs: Any,
    ) -> R:
        """Recheck the caller's live authority after this Store admits the write."""
        return await self._store_workers.run_guarded(guard, operation, *args, **kwargs)

    def sweep(self) -> int:
        """Remove expired Secrets (blocking); how many were removed."""
        now = self._clock()
        with self._lock:
            expired = [item for item in self._records.values() if item.expired(now)]
            try:
                self._write_changes({item.id: None for item in expired})
            except SecretStoreError as error:
                _LOGGER.warning(
                    "Expired Agent Secrets remain unusable; deletion will retry: %s", error
                )
                return 0
        for secret in expired:
            _LOGGER.info("Agent Secret %s expired", secret.name)
            self._notify(SecretChange("deleted", secret, "expiry"))
        return len(expired)

    @property
    def masker(self) -> SecretMasker:
        """Anonymous projection for recipients without a Session grant."""
        return self._masks.anonymous

    def set_system_values(self, values: Mapping[str, str]) -> None:
        """Replace the system credentials whose values are masked anonymously."""
        with self._memory_lock:
            old_values = set(self._masks.system_values.values())
            self._masks.system_values = {
                credential_name_key(name).upper(): value
                for name, value in values.items()
                if isinstance(value, str) and len(value) >= MIN_MASKED_LENGTH
            }
            self._masks.retired_values.update(
                old_values.difference(self._masks.system_values.values())
            )
            self._masks.publish(self._records)

    def remember_value(self, value: str) -> None:
        """Mask a value that reached a process from outside the store (a source, the shell)."""
        if len(value) < MIN_MASKED_LENGTH:
            return
        with self._memory_lock:
            if value in self._masks.runtime_values:
                return
            self._masks.runtime_values.add(value)
            self._masks.publish(self._records)

    def _require(self, secret_id: str) -> AgentSecret:
        secret = self._records.get(secret_id)
        if secret is None:
            raise SecretRecordError(f"No Secret with id {secret_id}.")
        return secret

    def _write_changes(
        self, changes: Mapping[str, AgentSecret | None], *, revocation_id: str | None = None
    ) -> bool:
        """Persist updates and removals as a unit before publishing the new grants."""
        if not changes and revocation_id is None:
            return True
        texts = {
            key: None if secret is None else encode_record(secret)
            for key, secret in changes.items()
        }

        def write(change: SecretTransaction) -> bool:
            if (
                revocation_id is not None
                and change.get(ARCHIVE_REVOCATIONS, revocation_id) is not None
            ):
                return not texts
            for key, text in texts.items():
                if text is None:
                    change.remove(AGENT_SECRETS, key)
                else:
                    change.set(AGENT_SECRETS, key, text)
            if revocation_id is not None:
                change.set(ARCHIVE_REVOCATIONS, revocation_id, "revoked")
            return True

        if not self._store.update(write):
            return False
        if changes:
            self._commit(changes)
        return True

    def _commit(self, changes: Mapping[str, AgentSecret | None]) -> None:
        """Publish records a store write committed (``None``: removed) and the new masker.

        The caller holds ``_lock``; readers see either the old records or the new ones.
        """
        records = dict(self._records)
        with self._memory_lock:
            for secret_id, secret in changes.items():
                if previous := records.pop(secret_id, None):
                    self._masks.remember_retired(previous, secret)
                if secret is not None:
                    records[secret_id] = secret
            self._records = records
            self._masks.publish(self._records)
