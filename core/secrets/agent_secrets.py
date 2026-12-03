"""Agent Secrets: values Agents use by reference without seeing them.

:class:`AgentSecrets` owns the Secrets of one data directory: their records in
the Secret Store's ``agent_secrets`` section, lifetimes and grants, the Secret
Sources that supply bound values, resolution of a reference for one Agent and
Session, and the set of known values that masking replaces with references.

Tools never resolve values themselves: the Tool registry substitutes references
in declared sink arguments (:meth:`AgentSecrets.substitute`), and Chat masks
every Tool result, user message and Provider request for its receiving Session.
"""

from __future__ import annotations

import asyncio
import secrets as _random
import string
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import datetime
from threading import RLock
from typing import Any, Final, Literal, Protocol

from core.secrets._agent_secret_model import (
    DEFAULT_SINKS,
    LIFETIMES,
    SECRET_ID_PREFIX,
    SECRET_KINDS,
    SINK_CLASSES,
    TOTP_FIELD,
    AgentSecret,
    Lifetime,
    SecretField,
    SecretKind,
    SecretRecordError,
    SessionGrant,
    SinkClass,
    SourceBinding,
    _build_fields,
    _check_lifetime,
    _with_values,
    agent_address,
    check_description,
    check_sinks,
    decode_record,
    encode_record,
    main_field_name,
    normalize_secret_name,
    session_address,
    with_given_lifetime,
)
from core.secrets._document import ARCHIVE_REVOCATIONS
from core.secrets._references import (
    EMPTY_MASKER,
    MIN_MASKED_LENGTH,
    REDACTED,
    REFERENCE_PATTERN,
    Reference,
    SecretMasker,
    find_references,
    has_reference,
    has_reference_or_escape,
    iter_strings,
    map_strings,
    unescape_references,
)
from core.secrets._references import substitute as substitute_references
from core.secrets._totp import TotpSeedError, totp_code
from core.secrets.sources import SecretSource, SecretSourceError, SourceStatus, secret_source_call
from core.secrets.store import (
    AGENT_SECRETS,
    SecretStore,
    SecretStoreError,
    SecretTransaction,
    credential_name_key,
)
from core.sessions import SessionAddress, SessionNotFoundError
from core.utils.ids import new_id
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools

__all__ = [
    "LIFETIMES",
    "RecordedUse",
    "DEFAULT_PASSWORD_SYMBOLS",
    "REFERENCE_PATTERN",
    "SECRET_KINDS",
    "SINK_CLASSES",
    "AgentSecret",
    "AgentSecrets",
    "SecretEnvironmentTargets",
    "EMPTY_MASKER",
    "ChangeListener",
    "Lifetime",
    "SecretChange",
    "SecretField",
    "SecretKind",
    "SecretMasker",
    "SecretNameInUseError",
    "SecretRecordError",
    "SecretUse",
    "SecretUseError",
    "SinkClass",
    "SourceBinding",
    "describe_uses",
    "find_references",
    "has_reference",
    "has_reference_or_escape",
    "main_field_name",
    "normalize_secret_name",
    "unescape_references",
]


def _observe_source_completion[R](future: asyncio.Future[R]) -> None:
    if not future.cancelled():
        future.exception()


_LOGGER = get_logger("secrets")
# Status is an optional part of an interactive Secret overview.
SECRET_SOURCE_STATUS_TIMEOUT = 2.0

# env_keys selector -> environment variable -> equivalent Secret field labels.
type SecretEnvironmentTargets = dict[str, dict[str, tuple[str, ...]]]

SecretUseFailure = Literal[
    "unknown_secret",
    "not_granted",
    "unknown_field",
    "sink_not_allowed",
    "source_failed",
    "optional_field_missing",
]
ChangeKind = Literal["created", "changed", "deleted"]

#: Symbols a generated password contains unless the caller names others.
DEFAULT_PASSWORD_SYMBOLS: Final = "!#$%&()*+,-./:;<=>?@[]^_{|}~"
_MIN_PASSWORD = 8
_RECENT_USES = 20
_MAX_PASSWORD = 128


class SecretNameInUseError(SecretRecordError):
    """The calling Session already has a Secret under the requested name."""


class SecretUseError(Exception):
    """A reference cannot be used here; the message tells the Agent what to do."""

    def __init__(self, code: SecretUseFailure, message: str) -> None:
        super().__init__(message)
        self.code: SecretUseFailure = code


@dataclass(frozen=True)
class SecretUse:
    """One substitution: which Secret field went into which sink class."""

    name: str
    field: str
    sink: SinkClass
    # The exact grant/value revision resolved by this call, never exposed in output.
    secret: AgentSecret | None = dataclass_field(default=None, repr=False, compare=False)
    value: str | None = dataclass_field(default=None, repr=False, compare=False)

    @property
    def label(self) -> str:
        return f"{self.name}.{self.field}"


def describe_uses(uses: Iterable[SecretUse]) -> list[str]:
    """How a call's display names the Secrets it used (``GITHUB.password (terminal)``)."""
    return list(dict.fromkeys(f"{use.label} ({use.sink})" for use in uses))


@dataclass(frozen=True)
class RecordedUse:
    """One substitution as Settings shows it: never a value."""

    field: str
    sink: SinkClass
    agent_id: str
    session_id: str
    at: datetime


@dataclass(frozen=True)
class SecretChange:
    kind: ChangeKind
    secret: AgentSecret
    actor: str


ChangeListener = Callable[[SecretChange], None]

_SESSION_UNAVAILABLE = (
    "Nothing was changed. The target Session is no longer available. Choose an active Session."
)


class SessionGenerations(Protocol):
    @property
    def revision(self) -> int: ...

    def lookup(self, addresses: Sequence[SessionAddress]) -> tuple[str | None, ...]: ...


class AgentSecrets:
    """The Agent Secrets of one data directory; one instance per process.

    Reads are served from an in-memory copy, so the hot paths (masking,
    listing) do no I/O. Every write goes through the Secret Store and its lock;
    callers run writes and source calls off the Event Loop.
    """

    def __init__(
        self,
        store: SecretStore,
        *,
        clock: Callable[[], datetime],
        credential_names: Callable[[], Iterable[str]] = tuple,
        session_secrets_reserved: Callable[[SessionAddress], bool] = lambda _address: False,
    ) -> None:
        self._store = store
        self._retiring_sources: set[asyncio.Task[None]] = set()
        self._store_workers = BoundedWorkerPool(
            name="agent-secret-store", max_workers=1, daemon=True
        )
        self._output_workers = BoundedWorkerPool(
            name="agent-secret-output", max_workers=4, daemon=True
        )
        # A scope lookup can wait for the grant writer and the Session store.
        # Isolate it from plain shell output, but keep it in the same admitted
        # operation as masking so a queued publication cannot carry stale grants.
        self._scoped_output_workers = BoundedWorkerPool(
            name="agent-secret-scoped-output", max_workers=2, daemon=True
        )
        self._source_workers = OwnerWorkerPools[tuple[str, int]](
            name="agent-secret-source", max_workers=2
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
        self._sources: dict[str, SecretSource] = {}
        self._source_labels: dict[str, str] = {}
        # External values stay masked for this process. Only the latest
        # observed value of a live source field can identify its reference.
        self._runtime_values: set[str] = set()
        self._source_values: dict[tuple[str, str], str] = {}
        self._retired_values: set[str] = set()
        self._system_values: dict[str, str] = {}
        # Rebuilt after every change of the known values; read without a lock.
        self._masker = SecretMasker({}, filter_references=True)
        self._session_maskers: OrderedDict[
            tuple[SessionAddress, bool, int], tuple[datetime | None, SecretMasker]
        ] = OrderedDict()
        self._listeners: list[ChangeListener] = []
        self._loaded = False
        # The latest uses of each Secret since this process started, newest last.
        self._uses: dict[str, deque[RecordedUse]] = {}

    # -- loading and listeners -------------------------------------------------

    def bind_session_generations(self, generations: SessionGenerations) -> None:
        """Bind Session authority to the Runtime's committed identity view."""
        with self._lock, self._memory_lock:
            self._session_generations = generations
            self._session_maskers.clear()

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
                self._remember_retired(previous, records.get(previous.id))
            self._records = records
            self._publish_masker()
            self._loaded = True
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

    # -- sources ---------------------------------------------------------------

    def replace_sources(self, sources: Iterable[SecretSource]) -> None:
        """Install the startup registry, or replace it for a synchronous caller."""
        offered = [self._source_metadata(source) for source in sources]
        for name, source in self._publish_sources(offered).items():
            self._lock_removed_source(name, source)

    async def replace_sources_async(self, sources: Iterable[SecretSource]) -> None:
        """Withdraw stale bindings before attempting to lock their external Sources."""

        async def metadata(source: SecretSource) -> tuple[str, str, SecretSource] | None:
            try:
                return await self.read_source_status(
                    f"registration:{id(source)}", self._source_metadata, source
                )
            except TimeoutError:
                _LOGGER.warning("Skipped a Secret Source with unresponsive metadata")
                return None

        removed = self._publish_sources(
            await asyncio.gather(*(metadata(source) for source in sources))
        )
        if removed:
            pending = []
            for name, source in removed.items():
                task = asyncio.create_task(self._retire_source(name, source))
                self._retiring_sources.add(task)
                task.add_done_callback(self._retirement_finished)
                pending.append(task)
            # Hot reload can publish other contributions while a removed vault
            # is offline. Its queued lock attempt still owns the retired object.
            await asyncio.wait(pending, timeout=SECRET_SOURCE_STATUS_TIMEOUT)

    async def _retire_source(self, name: str, source: SecretSource) -> None:
        worker = self.source_workers(name, source)
        future = await worker.submit_guarded(None, self._lock_removed_source, name, source)
        future.add_done_callback(_observe_source_completion)
        await asyncio.shield(future)

    def _retirement_finished(self, task: asyncio.Task[None]) -> None:
        self._retiring_sources.discard(task)
        if not task.cancelled() and task.exception() is not None:
            _LOGGER.warning("Could not run a retired Secret Source lock")

    @staticmethod
    def _source_metadata(source: SecretSource) -> tuple[str, str, SecretSource] | None:
        try:
            with secret_source_call():
                name, label = source.name, source.label
                if not isinstance(name, str) or not isinstance(label, str):
                    raise TypeError
                return name, label, source
        except SecretSourceError:
            _LOGGER.warning("Skipped a Secret Source with unreadable metadata")
            return None

    def _publish_sources(
        self, entries: Iterable[tuple[str, str, SecretSource] | None]
    ) -> dict[str, SecretSource]:
        offered = {}
        labels = {}
        for entry in entries:
            if entry is not None:
                name, label, source = entry
                offered[name] = source
                labels[name] = label
        with self._memory_lock:
            removed = {
                name: source
                for name, source in self._sources.items()
                if offered.get(name) is not source
            }
            self._sources = offered
            if self._source_labels != labels:
                self._source_labels = labels
                self._session_maskers.clear()
            if removed:
                for secret in self._records.values():
                    if secret.source is not None and secret.source.source in removed:
                        for item in secret.fields:
                            self._source_values.pop((secret.id, item.name), None)
                self._session_maskers.clear()
        return removed

    def _lock_removed_source(self, name: str, source: SecretSource) -> None:
        if self.source(name) is source:
            return
        try:
            with secret_source_call():
                source.lock()
        except SecretSourceError:
            _LOGGER.warning("Secret Source %s did not lock", name)

    def sources(self) -> list[SecretSource]:
        return list(self._sources.values())

    def source_items(self) -> list[tuple[str, SecretSource]]:
        return list(self._sources.items())

    def source(self, name: str) -> SecretSource | None:
        return self._sources.get(name)

    def source_label(self, name: str) -> str:
        return self._source_labels.get(name, name)

    def source_workers(self, name: str, source: SecretSource | None = None) -> BoundedWorkerPool:
        """Allow concurrent preparations against one Source, independently of every other Source."""
        return self._source_workers.for_owner(
            (name, id(source if source is not None else self.source(name)))
        )

    async def read_source_status[R](self, name: str, operation: Callable[..., R], *args: Any) -> R:
        """An overview may abandon a status read. The real callback retains its Source slot."""
        pending = None
        try:
            async with asyncio.timeout(SECRET_SOURCE_STATUS_TIMEOUT):
                pending = await self.source_workers(name).submit_guarded(None, operation, *args)
                return await asyncio.shield(pending)
        finally:
            if pending is not None:
                pending.add_done_callback(_observe_source_completion)

    async def source_status_async(self, name: str) -> SourceStatus:
        try:
            return await self.read_source_status(name, self.source_status, name)
        except TimeoutError:
            return SourceStatus("unavailable", "The Secret Source status timed out.")

    def source_status(self, name: str) -> SourceStatus:
        source = self.source(name)
        if source is None:
            return SourceStatus("unavailable", "its Extension is not enabled")
        try:
            with secret_source_call():
                return SourceStatus.from_source(source.status())
        except SecretSourceError as error:
            return SourceStatus("unavailable", str(error))

    # -- queries ---------------------------------------------------------------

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

    def usable(self, address: SessionAddress, *, passed_only: bool = False) -> list[AgentSecret]:
        """The Secrets this Agent may use in this Session, one per name.

        A Secret bound to or passed into the Session wins over one granted to
        the Agent under the same name. A Sub-Agent Session (``passed_only``)
        has only the Secrets bound to or passed into it.
        """
        chosen: dict[str, AgentSecret] = {}
        for secret in self.all():
            if not self._grant_for(secret, address, passed_only):
                continue
            current = chosen.get(secret.name)
            if current is None or _session_bound(secret, address) > _session_bound(
                current, address
            ):
                chosen[secret.name] = secret
        return [chosen[name] for name in sorted(chosen)]

    def lookup(
        self, address: SessionAddress, name: str, *, passed_only: bool = False
    ) -> AgentSecret | None:
        usable = self.usable(address, passed_only=passed_only)
        return next((item for item in usable if item.name == name), None)

    def replacement_target(
        self, address: SessionAddress, name: str, *, passed_only: bool
    ) -> AgentSecret | None:
        """A user giving a value here can replace only a directly held record."""
        secret = self.lookup(address, name, passed_only=passed_only)
        if secret is None:
            return None
        grant = self._grant_for(secret, address, passed_only)
        return secret if grant is not None and grant.path == (address,) else None

    def describe(self, secret: AgentSecret, *, source_state: str | None = None) -> dict[str, Any]:
        """What an Agent or the WebUI may know about a Secret: never a concealed value."""
        described: dict[str, Any] = {
            "id": secret.id,
            "name": secret.name,
            "kind": secret.kind,
            "reference": secret.reference(),
            "fields": [
                {
                    "name": item.name,
                    "concealed": item.concealed,
                    "reference": secret.reference(item.name),
                    **({} if item.concealed or item.value is None else {"value": item.value}),
                }
                for item in secret.fields
            ],
            "environment": secret.environment_names(),
            "lifetime": secret.lifetime,
            "sinks": sorted(secret.sinks),
            "agents": list(secret.agents),
            "created_at": secret.created_at.isoformat(),
            "created_by": secret.created_by,
        }
        if secret.description:
            described["description"] = secret.description
        if secret.session_id is not None:
            described["session_id"] = secret.session_id
        if secret.expires_at is not None:
            described["expires_at"] = secret.expires_at.isoformat()
        if secret.source is not None:
            described["source"] = {
                "source": secret.source.source,
                "reference": secret.source.reference,
                "state": source_state or self.source_status(secret.source.source).state,
            }
        return described

    # -- writes ----------------------------------------------------------------

    def create(
        self,
        *,
        name: str,
        kind: SecretKind,
        values: Mapping[str, str],
        actor: str,
        lifetime: Lifetime = "permanent",
        session_id: str | None = None,
        expires_at: datetime | None = None,
        agents: Sequence[str] = (),
        description: str = "",
        concealed: Mapping[str, bool] | None = None,
        sinks: Iterable[str] | None = None,
        source: SourceBinding | None = None,
        source_fields: Mapping[str, str] | None = None,
        passed_only: bool = False,
        require_unused_name: bool = False,
        expected_session_generation_id: str | None = None,
    ) -> AgentSecret:
        """Store a new Secret (blocking); :class:`SecretRecordError` when invalid."""
        secret_name = normalize_secret_name(name)
        fields = _build_fields(
            kind, values, concealed or {}, source_fields, bound=source is not None
        )
        now = self._clock()
        _check_lifetime(lifetime, session_id, expires_at, now)
        if session_id and not agents:
            raise SecretRecordError("A Session Secret needs its Agent address.")
        for agent in agents:
            session_address(agent, session_id or "")
        if lifetime == "permanent" and expires_at is not None:
            lifetime = "until"
        secret = AgentSecret(
            id="",
            name=secret_name,
            kind=kind,
            description=check_description(description),
            fields=fields,
            lifetime=lifetime,
            session_id=session_id if lifetime in ("session", "once") else None,
            expires_at=expires_at,
            agents=tuple(dict.fromkeys(agents)),
            # The Session it was given in keeps it, a Sub-Agent Session too.
            sessions=(session_id,) if session_id and lifetime in ("permanent", "until") else (),
            session_grants=tuple(
                SessionGrant(agent, (session_address(agent, session_id),)) for agent in agents
            )
            if session_id and lifetime in ("permanent", "until")
            else (),
            sinks=DEFAULT_SINKS[kind] if sinks is None else check_sinks(sinks),
            source=source,
            created_at=now,
            created_by=actor,
        )
        with self._lock:
            addresses = (
                tuple(session_address(agent, session_id) for agent in secret.agents)
                if session_id
                else ()
            )
            generations: tuple[str, ...] = ()
            if addresses:
                self._check_session_bindings(addresses)
                generations = self._require_generations(addresses)
            if expected_session_generation_id is not None and generations != (
                expected_session_generation_id,
            ):
                raise SecretRecordError(
                    "This call cannot verify its original Session. Generate the password "
                    "from the intended active Session."
                )
            if require_unused_name and any(
                self.lookup(address, secret.name, passed_only=passed_only) is not None
                for address in addresses
            ):
                raise SecretNameInUseError("That Secret already exists. Choose another name.")
            if generations:
                bindings = dict(zip(secret.agents, generations, strict=True))
                secret = replace(
                    secret,
                    session_generations=tuple(sorted(bindings.items()))
                    if secret.session_id
                    else (),
                    session_grants=tuple(
                        replace(grant, generation_ids=(bindings[grant.agent],))
                        for grant in secret.session_grants
                    ),
                )
            self._check_name_free(secret, passed_only=passed_only)
            superseded = []
            if passed_only and secret.session_id is not None:
                for other in self.all():
                    if other.name != secret.name:
                        continue
                    updated = other
                    for agent in agents:
                        updated = updated.without_grants_through(
                            frozenset((session_address(agent, secret.session_id),)),
                            generation_ids=frozenset(generations) if generations else None,
                        )
                    if updated != other:
                        superseded.append(updated)
            secret = replace(
                secret, id=new_id(SECRET_ID_PREFIX, claim=lambda item: item not in self._records)
            )
            self._write_changes({item.id: item for item in (*superseded, secret)})
        for updated in superseded:
            self._notify(SecretChange("changed", updated, actor))
        _LOGGER.info(
            "Agent Secret %s created (kind=%s lifetime=%s actor=%s)",
            secret.name,
            secret.kind,
            secret.lifetime,
            actor,
        )
        self._notify(SecretChange("created", secret, actor))
        return secret

    def capture_api_keys(
        self,
        address: SessionAddress,
        candidates: Sequence[tuple[str, str]],
        *,
        source: Literal["user", "tool"] = "user",
        passed_only: bool = False,
        resolve_scope: Callable[[], tuple[SessionAddress, bool] | None] | None = None,
    ) -> dict[str, str]:
        """Capture received values atomically and return their local masking references.

        Human input never grants an already-known value. A Tool may independently
        rediscover an automatically captured value and receive its own Session
        copy. Explicit grants, one-time values and retired values stay protected.
        """
        from core.projects.address import format_agent_address

        created: list[AgentSecret] = []
        references: dict[str, str] = {}
        with self._lock:
            # Lifecycle operations move/archive Sessions before retargeting or
            # removing their Secrets under this same lock. Resolve a captured
            # generation here so a reused old address receives no grants.
            if resolve_scope is not None:
                current = resolve_scope()
                if current is None:
                    raise SessionNotFoundError("The output's Session no longer exists")
                address, passed_only = current
            if not candidates:
                return {}
            self._check_session_bindings((address,))
            generations = self._require_generations((address,))
            actor = f"agent:{address.agent_id}" if source == "tool" else "user"
            available = self.usable(address, passed_only=passed_only)
            usable_values = {
                field.value: secret.reference(field.name)
                for secret in available
                for field in secret.fields
                if field.concealed and field.value is not None
            }
            names = {item.name for item in available}
            names.update(credential_name_key(item).upper() for item in self._credential_names())
            values: set[str] = set()
            for base, value in candidates:
                if value in values:
                    continue
                values.add(value)
                if value in usable_values:
                    references[value] = usable_values[value]
                    continue
                if self.masker.matches_exactly(value):
                    rediscovered = source == "tool" and any(
                        secret.extra.get("captured_from") == "tool"
                        and any(field.concealed and field.value == value for field in secret.fields)
                        for secret in self.all()
                    )
                    if not rediscovered:
                        continue
                base = normalize_secret_name(base)
                name = base
                suffix = 2
                while name in names:
                    tail = f"_{suffix}"
                    name = base[: 64 - len(tail)] + tail
                    suffix += 1
                names.add(name)
                secret = AgentSecret(
                    id=new_id(
                        SECRET_ID_PREFIX,
                        claim=lambda item: (
                            item not in self._records
                            and all(item != existing.id for existing in created)
                        ),
                    ),
                    name=name,
                    kind="token",
                    description="",
                    fields=_build_fields("token", {"value": value}, {}, None, bound=False),
                    lifetime="session",
                    session_id=address.session_id,
                    session_generations=(
                        ((agent_address(address), generations[0]),) if generations else ()
                    ),
                    expires_at=None,
                    agents=(format_agent_address(address.agent_id, address.project_id),),
                    sessions=(),
                    session_grants=(),
                    sinks=DEFAULT_SINKS["token"],
                    source=None,
                    created_at=self._clock(),
                    created_by=actor,
                    extra={"captured_from": "tool"} if source == "tool" else {},
                )
                created.append(secret)
                references[value] = secret.reference("value")
            if created:

                def write(change: SecretTransaction) -> None:
                    for secret in created:
                        change.set(AGENT_SECRETS, secret.id, encode_record(secret))

                self._store.update(write)
                self._commit({secret.id: secret for secret in created})
        for secret in created:
            _LOGGER.info(
                "Agent Secret %s created (kind=token lifetime=session actor=%s)", secret.name, actor
            )
            self._notify(SecretChange("created", secret, actor))
        return references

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

    async def protect_output_async(
        self,
        address: SessionAddress,
        text: str,
        *,
        passed_only: bool = False,
        growing: bool = False,
        resolve_scope: Callable[[], tuple[SessionAddress, bool] | None] | None = None,
    ) -> str:
        if len(text) <= 4096:
            text, candidates = self._scan_output(text, growing)
        else:
            text, candidates = await self._output_workers.run(self._scan_output, text, growing)
        if candidates:
            await self.run_async(
                self.capture_api_keys,
                address,
                candidates,
                source="tool",
                passed_only=passed_only,
                resolve_scope=resolve_scope,
            )
        workers = self._output_workers if resolve_scope is None else self._scoped_output_workers
        return await workers.run(
            self._project_output,
            address,
            text,
            passed_only=passed_only,
            growing=growing,
            resolve_scope=resolve_scope,
        )

    def protect_output(
        self,
        address: SessionAddress,
        text: str,
        *,
        passed_only: bool = False,
        growing: bool = False,
        resolve_scope: Callable[[], tuple[SessionAddress, bool] | None] | None = None,
    ) -> str:
        """Capture output keys before publication, preserving this Session's references."""
        text, candidates = self._scan_output(text, growing)
        if candidates:
            self.capture_api_keys(
                address,
                candidates,
                source="tool",
                passed_only=passed_only,
                resolve_scope=resolve_scope,
            )
        return self._project_output(
            address,
            text,
            passed_only=passed_only,
            growing=growing,
            resolve_scope=resolve_scope,
        )

    @staticmethod
    def _scan_output(text: str, growing: bool) -> tuple[str, list[tuple[str, str]]]:
        from core.secrets.detection import complete_output_prefix, detect_api_keys

        if growing:
            text = complete_output_prefix(text)
        return text, [(item.name, item.value) for item in detect_api_keys(text)]

    def _project_output(
        self,
        address: SessionAddress,
        text: str,
        *,
        passed_only: bool,
        growing: bool,
        resolve_scope: Callable[[], tuple[SessionAddress, bool] | None] | None,
    ) -> str:
        if resolve_scope is None:
            masker = self.masker_for(address, passed_only=passed_only)
        else:
            # Capture may have notified listeners or yielded the write lock.
            # Resolve again when taking the projection so another generation
            # cannot supply names through a reused address.
            with self._lock:
                scope = resolve_scope()
                if scope is None:
                    raise SessionNotFoundError("The output's Session no longer exists")
                address, passed_only = scope
                masker = self.masker_for(address, passed_only=passed_only)
        return masker.mask_growing(text) if growing else masker.mask(text)

    def update(
        self,
        secret_id: str,
        *,
        actor: str,
        values: Mapping[str, str] | None = None,
        description: str | None = None,
        concealed: Mapping[str, bool] | None = None,
        agents: Sequence[str] | None = None,
        sinks: Iterable[str] | None = None,
        expires_at: datetime | None = None,
        clear_expiry: bool = False,
        permanent: bool = False,
        lifetime: Lifetime | None = None,
        given_to: SessionAddress | None = None,
        passed_only: bool = False,
    ) -> AgentSecret:
        """Change a Secret (blocking); only the given parts change."""
        with self._lock:
            current = self._require(secret_id)
            if given_to is not None:
                self._check_session_bindings((given_to,))
            if (
                given_to is not None
                and self.replacement_target(given_to, current.name, passed_only=passed_only)
                != current
            ):
                raise SecretRecordError("This Session no longer holds the Secret it would replace.")
            secret = current
            if values:
                if secret.source is not None:
                    raise SecretRecordError(
                        f"{secret.name} takes its values from {secret.source.source}; "
                        "change them there."
                    )
                secret = replace(secret, fields=_with_values(secret, values))
            if concealed:
                secret = replace(
                    secret,
                    fields=tuple(
                        replace(item, concealed=bool(concealed.get(item.name, item.concealed)))
                        for item in secret.fields
                    ),
                )
            if description is not None:
                secret = replace(secret, description=check_description(description))
            if sinks is not None:
                secret = replace(secret, sinks=check_sinks(sinks))
            if lifetime is not None:
                if given_to is None:
                    raise SecretRecordError("A replacement lifetime needs its receiving Session.")
                generations = self._require_generations((given_to,))
                secret = with_given_lifetime(
                    secret,
                    lifetime,
                    given_to,
                    expires_at,
                    self._clock(),
                    generation_id=generations[0] if generations else None,
                )
            if permanent and secret.lifetime != "permanent":
                secret = replace(
                    secret,
                    lifetime="permanent",
                    expires_at=None,
                    session_id=None,
                    session_generations=(),
                )
            if clear_expiry and secret.lifetime == "until":
                secret = replace(secret, lifetime="permanent", expires_at=None)
            if expires_at is not None:
                _check_lifetime("until", None, expires_at, self._clock())
                secret = replace(
                    secret,
                    expires_at=expires_at,
                    lifetime=secret.lifetime if secret.lifetime != "permanent" else "until",
                )
            if agents is not None:
                if secret.lifetime not in ("permanent", "until"):
                    raise SecretRecordError(
                        f"{secret.name} belongs to one Session; make it permanent to grant it."
                    )
                for agent in agents:
                    session_address(agent, "")
                secret = replace(
                    secret,
                    agents=tuple(dict.fromkeys(agents)),
                    session_grants=tuple(
                        grant for grant in secret.session_grants if grant.agent in agents
                    ),
                )
            if secret == current:
                return current
            if secret.extra.get("captured_from") == "tool":
                # An explicit edit replaces the automatic capture policy with
                # the user's chosen lifetime, fields and grants.
                secret = replace(
                    secret,
                    extra={
                        key: value for key, value in secret.extra.items() if key != "captured_from"
                    },
                )
            if (secret.lifetime, secret.session_id, secret.agents) != (
                current.lifetime,
                current.session_id,
                current.agents,
            ):
                self._check_name_free(secret, passed_only=passed_only)
            self._write(secret)
        _LOGGER.info("Agent Secret %s changed (actor=%s)", secret.name, actor)
        self._notify(SecretChange("changed", secret, actor))
        return secret

    def delete(self, secret_id: str, *, actor: str) -> AgentSecret:
        with self._lock:
            secret = self._require(secret_id)
            self._remove(secret)
        _LOGGER.info("Agent Secret %s deleted (actor=%s)", secret.name, actor)
        self._notify(SecretChange("deleted", secret, actor))
        return secret

    def passable(
        self, address: SessionAddress, names: Sequence[str], *, passed_only: bool = False
    ) -> list[AgentSecret]:
        """The caller's Secrets ``names`` stand for; :class:`SecretUseError` names the others."""
        granted: list[AgentSecret] = []
        missing = []
        for raw in names:
            try:
                name = normalize_secret_name(raw)
            except SecretRecordError:
                missing.append(str(raw))
                continue
            secret = self.lookup(address, name, passed_only=passed_only)
            if secret is None:
                missing.append(name)
            elif secret not in granted:
                granted.append(secret)
        if missing:
            raise SecretUseError(
                "unknown_secret",
                f"You cannot pass {', '.join(missing)}: "
                f"{'it is' if len(missing) == 1 else 'they are'} not among your Secrets. "
                f"Your Secrets: {self._names_text(address, passed_only)}.",
            )
        return granted

    async def pass_to_session_async(
        self,
        address: SessionAddress,
        names: Sequence[str],
        child: SessionAddress,
        *,
        passed_only: bool = False,
    ) -> list[AgentSecret]:
        return await self.run_async(
            self.pass_to_session, address, names, child, passed_only=passed_only
        )

    def pass_to_session(
        self,
        address: SessionAddress,
        names: Sequence[str],
        child: SessionAddress,
        *,
        passed_only: bool = False,
    ) -> list[AgentSecret]:
        """Pass grants to an exact child Session, retaining their revocation path."""
        changed = []
        with self._lock:
            self._check_session_bindings((address, child))
            granted = self.passable(address, names, passed_only=passed_only)
            for secret in granted:
                authority = self._grant_for(secret, address, passed_only)
                if authority is None:
                    raise SecretRecordError(_SESSION_UNAVAILABLE)
                self._check_session_bindings(authority.path)
                if child in authority.path:
                    raise SecretRecordError("A Secret cannot be passed back into its grant path.")
                path = (*authority.path, child)
                generations = self._require_generations(path)
                if generations and generations[:-1] != authority.generation_ids:
                    raise SecretRecordError(_SESSION_UNAVAILABLE)
                grant = SessionGrant(authority.agent, path, generations)
                if grant in secret.session_grants:
                    continue
                updated = replace(
                    secret,
                    sessions=tuple(dict.fromkeys((*secret.sessions, child.session_id))),
                    session_grants=(*secret.session_grants, grant),
                )
                changed.append(updated)
            self._write_changes({secret.id: secret for secret in changed})
        for secret in changed:
            self._notify(SecretChange("changed", secret, f"session:{address.session_id}"))
        return granted

    def remove_session(self, address: SessionAddress, *, generation_id: str | None = None) -> None:
        """Withdraw the Session's own and derived grants, without touching namesakes."""
        generations = self._session_generations
        if generations is not None and generation_id is None:
            generation_id = generations.lookup((address,))[0]
        if generations is None or generation_id is not None:
            self._remove_sessions(
                frozenset((address,)),
                generation_ids=frozenset((generation_id,))
                if generations and generation_id
                else None,
            )

    def remove_archived_sessions(
        self,
        revocation_id: str,
        addresses: Sequence[SessionAddress],
        generation_ids: frozenset[str] = frozenset(),
    ) -> bool:
        """Revoke reserved bindings and record the completed cleanup in one transaction.

        Returning false means that cleanup already completed and the addresses
        have new bindings. A data snapshot can rewind Sessions without rewinding
        the Secret Store, so these bindings cannot be revoked or inherited.
        """
        return self._remove_sessions(
            frozenset(addresses),
            revocation_id=revocation_id,
            generation_ids=generation_ids if self._session_generations is not None else None,
        )

    def _remove_sessions(
        self,
        addresses: frozenset[SessionAddress],
        *,
        revocation_id: str | None = None,
        generation_ids: frozenset[str] | None = None,
    ) -> bool:
        if not addresses:
            return True
        scopes = {(agent_address(address), address.session_id) for address in addresses}
        changes: list[SecretChange] = []
        with self._lock:
            if revocation_id is not None:
                # A write failure leaves these grants hidden until a retry can revoke them.
                with self._memory_lock:
                    self._blocked_session_grants |= addresses
                    self._session_maskers.clear()
            updated: dict[str, AgentSecret | None] = {}
            for secret in self._records.values():
                kept = secret.without_grants_through(addresses, generation_ids=generation_ids)
                if generation_ids is not None:
                    bindings = tuple(
                        (agent, generation)
                        for agent, generation in secret.session_generations
                        if generation not in generation_ids
                    )
                    if bindings != secret.session_generations:
                        if not bindings:
                            updated[secret.id] = None
                            changes.append(SecretChange("deleted", secret, "session removed"))
                            continue
                        kept = replace(
                            kept,
                            agents=tuple(agent for agent, _ in bindings),
                            session_generations=bindings,
                        )
                elif secret.lifetime in ("session", "once") and any(
                    (agent, secret.session_id) in scopes for agent in secret.agents
                ):
                    updated[secret.id] = None
                    changes.append(SecretChange("deleted", secret, "session removed"))
                    continue
                if kept != secret:
                    updated[secret.id] = kept
                    changes.append(SecretChange("changed", kept, "session removed"))
            if not self._write_changes(updated, revocation_id=revocation_id):
                return False
            if revocation_id is not None:
                with self._memory_lock:
                    self._blocked_session_grants -= addresses
                    self._session_maskers.clear()
        for change in changes:
            self._notify(change)
        return True

    def naming_identity_agent(self, agent_id: str) -> list[AgentSecret]:
        """The Secrets whose grants name Identity Agent ``agent_id``, sorted by name.

        Exactly what :meth:`retarget_agent` moves and :meth:`remove_identity_agent`
        drops: an Agent grant, a pass-through root, or a Session of the Agent on a
        pass-through path.
        """
        return sorted(
            (
                secret
                for secret in self._records.values()
                if _names_identity_agent(secret, agent_id)
            ),
            key=lambda secret: secret.name,
        )

    def remove_identity_agent(self, agent_id: str) -> int:
        """Drop every grant naming Identity Agent ``agent_id`` (blocking).

        For a purged archived Agent, so no grant waits for an Agent that cannot
        return: its Agent grants and the pass-through paths rooted in it or
        through its Sessions go, and the ``session`` and ``once`` Secrets of its
        Sessions are deleted, in one store write. The Secrets themselves stay
        with the user. Repeating it changes nothing. Returns how many Secrets
        changed or went.
        """
        changes: list[SecretChange] = []
        with self._lock:
            updated: dict[str, AgentSecret | None] = {}
            for secret in self._records.values():
                if not _names_identity_agent(secret, agent_id):
                    continue
                if secret.lifetime in ("session", "once") and agent_id in secret.agents:
                    updated[secret.id] = None
                    changes.append(SecretChange("deleted", secret, "agent purged"))
                    continue
                grants = tuple(
                    grant
                    for grant in secret.session_grants
                    if not _grant_names_identity_agent(grant, agent_id)
                )
                kept = replace(
                    secret,
                    agents=tuple(item for item in secret.agents if item != agent_id),
                    session_grants=grants,
                    sessions=tuple(dict.fromkeys(grant.path[-1].session_id for grant in grants)),
                )
                updated[secret.id] = kept
                changes.append(SecretChange("changed", kept, "agent purged"))
            self._write_changes(updated)
        for change in changes:
            self._notify(change)
        return len(changes)

    def retarget_agent(self, agent_id: str, new_agent_id: str) -> int:
        """Move the grants of Identity Agent ``agent_id`` to ``new_agent_id`` (blocking).

        For an Identity Agent rename, whose Sessions keep their ids: the Agent
        grants, the Secrets of its Sessions and pass-through paths through them
        follow in one store write. Selects only what names ``agent_id``, so
        swapping the ids reverts it. Returns how many Secrets changed.
        """

        def moved(address: SessionAddress) -> SessionAddress:
            if address.project_id is None and address.agent_id == agent_id:
                return replace(address, agent_id=new_agent_id)
            return address

        with self._lock:
            changed: list[AgentSecret] = []
            for secret in self._records.values():
                agents = tuple(
                    dict.fromkeys(
                        new_agent_id if item == agent_id else item for item in secret.agents
                    )
                )
                grants = tuple(
                    replace(
                        grant,
                        agent=new_agent_id if grant.agent == agent_id else grant.agent,
                        path=tuple(moved(address) for address in grant.path),
                    )
                    for grant in secret.session_grants
                )
                bindings = tuple(
                    (new_agent_id if agent == agent_id else agent, generation)
                    for agent, generation in secret.session_generations
                )
                updated = replace(
                    secret, agents=agents, session_grants=grants, session_generations=bindings
                )
                if updated != secret:
                    changed.append(updated)
            self._write_changes({secret.id: secret for secret in changed})
        for secret in changed:
            self._notify(SecretChange("changed", secret, "agent renamed"))
        return len(changed)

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

    def generate_password(self, length: int = 24, symbols: str = DEFAULT_PASSWORD_SYMBOLS) -> str:
        """A random password of letters, digits and ``symbols``, with each group at least once."""
        if not _MIN_PASSWORD <= length <= _MAX_PASSWORD:
            raise SecretRecordError(
                f"Generated passwords have {_MIN_PASSWORD} to {_MAX_PASSWORD} characters."
            )
        chosen_symbols = "".join(
            dict.fromkeys(char for char in symbols if char.isascii() and char.isprintable())
        ).replace(" ", "")
        groups = [string.ascii_lowercase, string.ascii_uppercase, string.digits]
        if chosen_symbols:
            groups.append(chosen_symbols)
        alphabet = "".join(groups)
        while True:
            password = "".join(_random.choice(alphabet) for _ in range(length))
            if all(any(char in group for char in password) for group in groups):
                return password

    # -- use -------------------------------------------------------------------

    def resolve(
        self,
        address: SessionAddress,
        reference: Reference,
        sink: SinkClass,
        *,
        passed_only: bool = False,
        consume: bool = True,
    ) -> tuple[str, SecretUse]:
        """The value a reference stands for in this sink (blocking for source-bound Secrets).

        A ``once`` Secret is deleted here unless ``consume`` is false; then the
        caller passes the uses to :meth:`consume` once its whole call can run.
        """
        secret, target = self._resolve_field(address, reference, sink, passed_only)
        value = self.field_value(secret, target)
        self._record_use(secret, target.name, sink, address)
        use = SecretUse(secret.name, target.name, sink, secret, value)
        if consume:
            self.consume(address, [use], passed_only=passed_only)
        return value, use

    def _resolve_field(
        self, address: SessionAddress, reference: Reference, sink: SinkClass, passed_only: bool
    ) -> tuple[AgentSecret, SecretField]:
        secret = self.lookup(address, reference.name, passed_only=passed_only)
        if secret is None:
            raise self._unknown(address, reference, passed_only)
        target = secret.field_named(reference.field) if reference.field else secret.default_field()
        if target is None:
            available = ", ".join(secret.reference(item.name) for item in secret.fields)
            raise SecretUseError(
                "unknown_field",
                f"{secret.name} has no field {reference.field or '(default)'}; use {available}.",
            )
        if sink not in secret.sinks:
            allowed = ", ".join(sorted(secret.sinks)) or "none"
            raise SecretUseError(
                "sink_not_allowed",
                f"{secret.name} may not be used in {_SINK_WORDS[sink]} (allowed: {allowed}). "
                "Tell the user if this use is needed; they can allow it in Settings -> Secrets.",
            )
        return secret, target

    def _check_prepared_secret(
        self, address: SessionAddress, secret: AgentSecret, passed_only: bool
    ) -> None:
        if self.lookup(address, secret.name, passed_only=passed_only) != secret:
            raise SecretUseError(
                "not_granted",
                "A Secret changed, expired or was used while this call was prepared. "
                "Nothing was run. List the available Secrets before trying again.",
            )

    def _prepared_field_value(
        self, address: SessionAddress, secret: AgentSecret, target: SecretField, passed_only: bool
    ) -> str:
        self._check_prepared_secret(address, secret, passed_only)
        return self.field_value(secret, target)

    def _field_workers(self, secret: AgentSecret) -> BoundedWorkerPool:
        return (
            self.source_workers(secret.source.source)
            if secret.source is not None
            else self._store_workers
        )

    async def validate_prepared_values_async(self, uses: Iterable[SecretUse]) -> None:
        for use in uses:
            secret = use.secret
            if secret is not None and (secret.source is not None or use.field == TOTP_FIELD):
                await self._field_workers(secret).run(self.validate_prepared_values, [use])

    def validate_prepared_values(self, uses: Iterable[SecretUse]) -> None:
        """Recheck dynamic source and TOTP values before committing prepared uses.

        Source I/O runs without the store lock; :meth:`consume` subsequently
        validates grants and record revisions atomically.
        """
        for use in uses:
            secret = use.secret
            if secret is None or (secret.source is None and use.field != TOTP_FIELD):
                continue
            target = secret.field_named(use.field)
            if target is None or use.value is None or self.field_value(secret, target) != use.value:
                raise SecretUseError(
                    "not_granted",
                    "A Secret changed while this call was waiting. Nothing was run. "
                    "List the available Secrets before trying again.",
                )

    def consume(
        self,
        address: SessionAddress,
        uses: Iterable[SecretUse],
        *,
        passed_only: bool = False,
    ) -> None:
        """Validate all resolved revisions and atomically spend the call's one-time grants.

        Source reads need no global lock. A concurrent use, revocation, expiry or
        replacement refuses the entire call before any of its handlers can run.
        """
        with self._lock:
            once: dict[str, AgentSecret] = {}
            for use in uses:
                secret = use.secret
                current = self.lookup(address, use.name, passed_only=passed_only)
                if secret is None or current != secret:
                    raise SecretUseError(
                        "not_granted",
                        "A Secret changed, expired or was used while this call was prepared. "
                        "Nothing was run. List the available Secrets before trying again.",
                    )
                if secret.lifetime == "once":
                    once[secret.id] = secret
            if once:

                def remove(change: SecretTransaction) -> None:
                    for key in once:
                        change.remove(AGENT_SECRETS, key)

                self._store.update(remove)
                self._commit(dict.fromkeys(once))
        for secret in once.values():
            self._notify(SecretChange("deleted", secret, "used once"))

    def field_value(self, secret: AgentSecret, target: SecretField) -> str:
        """The value of one field: stored, from its source, or the current TOTP code."""
        if secret.source is not None:
            value = self._source_value(secret, target)
        elif target.value is None:
            raise SecretUseError("unknown_field", f"{secret.name}.{target.name} has no value.")
        else:
            value = target.value
        if target.name == TOTP_FIELD:
            try:
                return totp_code(value, self._clock())
            except TotpSeedError as error:
                raise SecretUseError(
                    "source_failed", f"{secret.name}.totp is not a usable TOTP seed: {error}."
                ) from None
        return value

    def substitute(
        self,
        address: SessionAddress,
        value: Any,
        sink: SinkClass,
        *,
        passed_only: bool = False,
        consume: bool = True,
        literals: dict[str, str] | None = None,
    ) -> tuple[Any, list[SecretUse]]:
        """``value`` (JSON-like) with references replaced; raises :class:`SecretUseError`.

        An escaped reference (``{{!secret:NAME}}``) becomes the reference text.
        ``literals``, when given, receives each substituted value with the
        reference text it replaced, so a caller can tell the two readings apart.
        """
        # One value per reference and call, so a ``once`` Secret named twice
        # in the same call is resolved (and consumed) once.
        resolved_values: dict[tuple[str, str | None], tuple[str, SecretUse]] = {}

        def resolve(reference: Reference) -> tuple[str, SecretUse]:
            key = (reference.name, reference.field)
            if key not in resolved_values:
                resolved_values[key] = self.resolve(
                    address, reference, sink, passed_only=passed_only, consume=False
                )
            return resolved_values[key]

        changed, uses = self._substitute_values(value, literals, resolve)
        if consume:
            self.consume(address, uses, passed_only=passed_only)
        return changed, uses

    async def substitute_async(
        self,
        address: SessionAddress,
        value: Any,
        sink: SinkClass,
        *,
        passed_only: bool = False,
        literals: dict[str, str] | None = None,
    ) -> tuple[Any, list[SecretUse]]:
        """Prepare references per Source. The Tool commits grants after its final checks."""
        resolved: dict[tuple[str, str | None], tuple[str, SecretUse]] = {}
        for text in iter_strings(value):
            for ref in find_references(text):
                key = (ref.name, ref.field)
                if key in resolved:
                    continue
                secret, target = self._resolve_field(address, ref, sink, passed_only)
                data = await self._field_workers(secret).run(
                    self._prepared_field_value, address, secret, target, passed_only
                )
                self._record_use(secret, target.name, sink, address)
                resolved[key] = (data, SecretUse(secret.name, target.name, sink, secret, data))

        return self._substitute_values(value, literals, lambda ref: resolved[(ref.name, ref.field)])

    @staticmethod
    def _substitute_values(
        value: Any,
        literals: dict[str, str] | None,
        resolve_value: Callable[[Reference], tuple[str, SecretUse]],
    ) -> tuple[Any, list[SecretUse]]:
        uses: list[SecretUse] = []

        def replace_text(text: str) -> str:
            def resolve(reference: Reference) -> str:
                resolved, use = resolve_value(reference)
                if use not in uses:
                    uses.append(use)
                if literals is not None:
                    literals.setdefault(resolved, text[reference.start : reference.end])
                return resolved

            return substitute_references(text, resolve)

        changed = map_strings(value, replace_text)
        return changed, uses

    def environment_names(
        self, address: SessionAddress, *, passed_only: bool = False
    ) -> frozenset[str]:
        """Every name ``env_keys`` accepts for this Agent: Secret names and field variables."""
        return frozenset(self.environment_targets(address, passed_only=passed_only))

    def environment_targets(
        self, address: SessionAddress, *, passed_only: bool = False
    ) -> SecretEnvironmentTargets:
        """Fields each env_keys selector supplies, including the default field's short label."""
        targets: SecretEnvironmentTargets = {}
        for secret in self.usable(address, passed_only=passed_only):
            default = secret.default_field()
            fields: dict[str, tuple[str, ...]] = {
                variable: (f"{secret.name}.{field}", secret.name)
                if default is not None and field == default.name
                else (f"{secret.name}.{field}",)
                for field, variable in secret.environment_names().items()
            }
            targets.setdefault(secret.name, fields)
            for name, labels in fields.items():
                targets.setdefault(name, {name: labels})
        return targets

    def environment(
        self,
        address: SessionAddress,
        name: str,
        *,
        passed_only: bool = False,
        consume: bool = True,
        expected_secret: AgentSecret | None = None,
    ) -> tuple[dict[str, str], list[SecretUse]] | None:
        """Shell variables for a name in ``env_keys``; ``None`` if no Secret has it.

        A Secret name gives every field (``NAME`` or ``NAME_<FIELD>``); one
        field's variable name (``GITHUB_PASSWORD``) gives only that field.
        """
        selected = self._environment_fields(address, name, passed_only)
        if selected is None:
            return None
        secret, fields = selected
        if expected_secret is not None:
            self._check_prepared_secret(address, expected_secret, passed_only)
            if secret != expected_secret:
                raise SecretUseError(
                    "not_granted", "The selected environment Secret changed before use."
                )
        wanted = name.upper()
        variables = secret.environment_names()
        if "environment" not in secret.sinks:
            raise SecretUseError(
                "sink_not_allowed",
                f"{secret.name} may not be used as a shell environment variable. "
                "Tell the user if this use is needed; they can allow it in "
                "Settings -> Secrets.",
            )
        values: dict[str, str] = {}
        uses: list[SecretUse] = []
        for item in fields:
            try:
                values[variables[item.name]] = self.field_value(secret, item)
            except SecretUseError as error:
                if secret.name == wanted and error.code == "optional_field_missing":
                    continue
                raise
            uses.append(SecretUse(secret.name, item.name, "environment", secret))
            self._record_use(secret, item.name, "environment", address)
        if not values:
            raise SecretUseError(
                "source_failed", f"{secret.name} has no available fields in its Secret Source."
            )
        if consume:
            self.consume(address, uses, passed_only=passed_only)
        return values, uses

    async def environment_async(
        self, address: SessionAddress, name: str, *, passed_only: bool = False
    ) -> tuple[dict[str, str], list[SecretUse]] | None:
        selected = self._environment_fields(address, name, passed_only)
        if selected is None:
            return None
        secret, _ = selected
        return await self._field_workers(secret).run(
            self.environment,
            address,
            name,
            passed_only=passed_only,
            consume=False,
            expected_secret=secret,
        )

    def _environment_fields(
        self, address: SessionAddress, name: str, passed_only: bool
    ) -> tuple[AgentSecret, list[SecretField]] | None:
        wanted = name.upper()
        for secret in self.usable(address, passed_only=passed_only):
            variables = secret.environment_names()
            if secret.name == wanted:
                fields = list(secret.fields)
            else:
                fields = [item for item in secret.fields if variables[item.name] == wanted]
                if not fields:
                    continue
            return secret, fields
        return None

    def recent_uses(self, secret_id: str) -> list[RecordedUse]:
        """The latest uses of a Secret since this process started, newest first."""
        with self._memory_lock:
            return list(reversed(self._uses.get(secret_id, ())))

    def _record_use(
        self, secret: AgentSecret, field_name: str, sink: SinkClass, address: SessionAddress
    ) -> None:
        use = RecordedUse(field_name, sink, address.agent_id, address.session_id, self._clock())
        with self._memory_lock:
            self._uses.setdefault(secret.id, deque(maxlen=_RECENT_USES)).append(use)
        _LOGGER.debug(
            "Agent Secret %s.%s used (sink=%s agent=%s)",
            secret.name,
            field_name,
            sink,
            agent_address(address),
        )

    # -- masking ---------------------------------------------------------------

    @property
    def masker(self) -> SecretMasker:
        """Anonymous projection for recipients without a Session grant."""
        return self._masker

    def masker_for(self, address: SessionAddress, *, passed_only: bool = False) -> SecretMasker:
        """A read-only projection of the receiving Session's current grants."""
        generations = self._session_generations
        with self._memory_lock:
            key = (address, passed_only, generations.revision if generations else 0)
            cached = self._session_maskers.get(key)
            if cached is not None and (cached[0] is None or self._clock() < cached[0]):
                self._session_maskers.move_to_end(key)
                return cached[1]
            values: dict[str, str] = {}
            allowed: dict[str, frozenset[str | None]] = {}
            prepared: dict[tuple[str, str | None], tuple[str, bool]] = {}
            catalog: dict[str, AgentSecret] = {}
            source_labels: dict[str, str] = {}
            environment = set()
            expires = None
            for secret in self.usable(address, passed_only=passed_only):
                if secret.source is not None:
                    source = secret.source.source
                    source_labels[secret.name] = self._source_labels.get(source, source)
                catalog[secret.name] = replace(
                    secret,
                    fields=tuple(
                        replace(
                            item, value=None if item.concealed else item.value, source_field=None
                        )
                        for item in secret.fields
                    ),
                    source=None,
                    extra={},
                )
                fields: set[str | None] = set()
                default = secret.default_field()
                if default is not None:
                    fields.add(None)
                for item in secret.fields:
                    fields.add(item.name)
                    value = (
                        self._source_values.get((secret.id, item.name))
                        if secret.source is not None
                        else item.value
                    )
                    if value:
                        entry = (value, item.name == TOTP_FIELD)
                        prepared[(secret.name, item.name)] = entry
                        if item == default:
                            prepared[(secret.name, None)] = entry
                        if item.concealed or secret.source is not None:
                            values.setdefault(value, secret.reference(item.name))
                allowed[secret.name] = frozenset(fields)
                if "environment" in secret.sinks:
                    environment.add(secret.name)
                    environment.update(secret.environment_names().values())
                if secret.expires_at is not None and (
                    expires is None or secret.expires_at < expires
                ):
                    expires = secret.expires_at

            def matches(name: str, field: str | None, literal: str) -> bool:
                entry = prepared.get((name, field))
                if entry is None:
                    return False
                value, is_totp = entry
                if is_totp:
                    try:
                        return totp_code(value, self._clock()) == literal
                    except TotpSeedError:
                        return False
                return value == literal

            masker = (
                self._masker.for_session(
                    values, allowed, frozenset(environment), matches, catalog, source_labels
                )
                if allowed
                else self._masker
            )
            self._session_maskers[key] = (expires, masker)
            self._session_maskers.move_to_end(key)
            if len(self._session_maskers) > 128:
                self._session_maskers.popitem(last=False)
            return masker

    def _publish_masker(self) -> None:
        """Build the masker over the current values; the caller holds ``_memory_lock``."""
        visible = {
            item.value
            for secret in self._records.values()
            for item in secret.fields
            if not item.concealed
        }
        known = self._retired_values.difference(visible)
        known.update(self._system_values.values(), self._runtime_values)
        for secret in self._records.values():
            for item in secret.fields:
                if item.value is not None and item.concealed:
                    known.add(item.value)
        self._masker = SecretMasker(dict.fromkeys(known, REDACTED), filter_references=True)
        self._session_maskers.clear()

    def set_system_values(self, values: Mapping[str, str]) -> None:
        """Replace the system credentials whose values are masked anonymously."""
        with self._memory_lock:
            old_values = set(self._system_values.values())
            self._system_values = {
                credential_name_key(name).upper(): value
                for name, value in values.items()
                if isinstance(value, str) and len(value) >= MIN_MASKED_LENGTH
            }
            self._retired_values.update(old_values.difference(self._system_values.values()))
            self._publish_masker()

    def remember_value(self, value: str) -> None:
        """Mask a value that reached a process from outside the store (a source, the shell)."""
        if len(value) < MIN_MASKED_LENGTH:
            return
        with self._memory_lock:
            if value in self._runtime_values:
                return
            self._runtime_values.add(value)
            self._publish_masker()

    # -- internals -------------------------------------------------------------

    def _source_value(self, secret: AgentSecret, target: SecretField) -> str:
        assert secret.source is not None
        source = self.source(secret.source.source)
        if source is None:
            raise SecretUseError(
                "source_failed",
                f"{secret.name} comes from {secret.source.source}, which is not available. "
                "Tell the user to enable it in Settings -> Secrets.",
            )
        try:
            with secret_source_call():
                value = source.resolve(secret.source.reference, target.source_field or target.name)
                if not isinstance(value, str):
                    raise TypeError
        except SecretSourceError as error:
            hint = (
                "Tell the user to unlock it in Settings -> Secrets."
                if error.code == "locked"
                else "Tell the user what failed."
            )
            raise SecretUseError(
                "optional_field_missing"
                if error.code == "optional_field_missing"
                else "source_failed",
                f"{self.source_label(secret.source.source)} did not deliver "
                f"{secret.name}.{target.name}: {error} {hint}",
            ) from None
        key = (secret.id, target.name)
        with self._memory_lock:
            current = self._records.get(secret.id)
            if (
                current is not None
                and current.source == secret.source
                and current.field_named(target.name) == target
                and self.source(secret.source.source) is source
                and self._source_values.get(key) != value
            ):
                self._source_values[key] = value
                self._session_maskers.clear()
            self.remember_value(value)
            if self.source(secret.source.source) is not source:
                raise SecretUseError(
                    "source_failed", "The Secret Source changed during resolution."
                )
        return value

    def _unknown(
        self, address: SessionAddress, reference: Reference, passed_only: bool
    ) -> SecretUseError:
        names = self._names_text(address, passed_only)
        next_step = (
            "If you need it, ask your Parent Agent to pass it."
            if passed_only
            else "Use the secrets Tool to request it from the user."
        )
        return SecretUseError(
            "unknown_secret",
            f"{reference.name} is unavailable in this Session. Your Secrets: {names}. "
            f"{next_step} To write the reference as literal text, use "
            f"{{{{!secret:{reference.text_name}}}}}.",
        )

    def _names_text(self, address: SessionAddress, passed_only: bool) -> str:
        usable = self.usable(address, passed_only=passed_only)
        names = [item.name for item in usable]
        return ", ".join(names) if names else "none"

    def _require(self, secret_id: str) -> AgentSecret:
        secret = self._records.get(secret_id)
        if secret is None:
            raise SecretRecordError(f"No Secret with id {secret_id}.")
        return secret

    def _check_session_bindings(self, addresses: Iterable[SessionAddress]) -> None:
        if any(self._session_secrets_reserved(address) for address in addresses):
            raise SecretRecordError(
                "Nothing was changed. Session Secret cleanup is pending. "
                "Ask the user to resolve the pending cleanup in Archive before retrying."
            )

    def _require_generations(self, addresses: Sequence[SessionAddress]) -> tuple[str, ...]:
        generations = self._session_generations
        if generations is None:
            return ()
        found = tuple(item for item in generations.lookup(addresses) if item is not None)
        if len(found) != len(addresses):
            raise SecretRecordError(_SESSION_UNAVAILABLE)
        return found

    def _grant_for(
        self, secret: AgentSecret, address: SessionAddress, passed_only: bool
    ) -> SessionGrant | None:
        generations = self._session_generations
        return secret.grant_for(
            address,
            passed_only=passed_only,
            blocked_sessions=self._blocked_session_grants,
            resolve_generations=generations.lookup if generations else None,
        )

    def _check_name_free(self, secret: AgentSecret, *, passed_only: bool) -> None:
        system = {credential_name_key(item).upper() for item in self._credential_names()}
        if secret.name in system:
            raise SecretRecordError("That Secret name is unavailable here. Choose another name.")
        now = self._clock()
        for other in self._records.values():
            if other.id == secret.id or other.name != secret.name or other.expired(now):
                continue
            same_session = (
                secret.session_id is not None
                and other.session_id == secret.session_id
                and bool(set(secret.agents) & set(other.agents))
            )
            if self._session_generations is not None:
                same_session = bool(
                    {generation for _, generation in secret.session_generations}
                    & {generation for _, generation in other.session_generations}
                )
            occupied_agent_name = secret.session_id is None and (
                other.session_id is None or passed_only
            )
            if same_session or occupied_agent_name:
                raise SecretRecordError(
                    "That Secret name is unavailable here. Choose another name."
                )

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

    def _write(self, secret: AgentSecret) -> None:
        text = encode_record(secret)
        self._store.update(lambda change: change.set(AGENT_SECRETS, secret.id, text))
        self._commit({secret.id: secret})

    def _remove(self, secret: AgentSecret) -> None:
        self._store.update(lambda change: change.remove(AGENT_SECRETS, secret.id))
        self._commit({secret.id: None})

    def _commit(self, changes: Mapping[str, AgentSecret | None]) -> None:
        """Publish records a store write committed (``None``: removed) and the new masker.

        The caller holds ``_lock``; readers see either the old records or the new ones.
        """
        records = dict(self._records)
        with self._memory_lock:
            for secret_id, secret in changes.items():
                if previous := records.pop(secret_id, None):
                    self._remember_retired(previous, secret)
                if secret is not None:
                    records[secret_id] = secret
            self._records = records
            self._publish_masker()

    def _remember_retired(self, secret: AgentSecret, current: AgentSecret | None) -> None:
        """Keep redacting retired values for this process, like resolved source values.

        The caller holds ``_memory_lock`` and publishes the masker afterwards.
        """
        for item in secret.fields:
            active = current.field_named(item.name) if current is not None else None
            if secret.source is not None and (
                current is None or current.source != secret.source or active != item
            ):
                self._source_values.pop((secret.id, item.name), None)
            if active is not None and active.value == item.value:
                continue
            if item.concealed and item.value is not None and len(item.value) >= MIN_MASKED_LENGTH:
                self._retired_values.add(item.value)


_SINK_WORDS: Final[Mapping[SinkClass, str]] = {
    "environment": "shell environment variables",
    "terminal": "terminal input",
    "files": "file contents",
    "typing": "typed text",
    "external_tools": "arguments sent to external Tools (MCP, Extensions)",
}


def _session_bound(secret: AgentSecret, address: SessionAddress) -> int:
    if secret.session_id == address.session_id and agent_address(address) in secret.agents:
        return 2
    return int(any(grant.path[-1] == address for grant in secret.session_grants))


def _grant_names_identity_agent(grant: SessionGrant, agent_id: str) -> bool:
    return grant.agent == agent_id or any(
        address.project_id is None and address.agent_id == agent_id for address in grant.path
    )


def _names_identity_agent(secret: AgentSecret, agent_id: str) -> bool:
    return agent_id in secret.agents or any(
        _grant_names_identity_agent(grant, agent_id) for grant in secret.session_grants
    )
