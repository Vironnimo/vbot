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
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime
from typing import Any, Final

from core.secrets._agent_secret_grants import SecretGrants as _SecretGrants
from core.secrets._agent_secret_grants import SecretNameInUseError, SecretUseError
from core.secrets._agent_secret_grants import SecretUseFailure as SecretUseFailure
from core.secrets._agent_secret_model import (
    LIFETIMES,
    SECRET_KINDS,
    SINK_CLASSES,
    TOTP_FIELD,
    AgentSecret,
    Lifetime,
    SecretField,
    SecretKind,
    SecretRecordError,
    SinkClass,
    SourceBinding,
    agent_address,
    main_field_name,
    normalize_secret_name,
)
from core.secrets._agent_secret_records import ChangeKind as ChangeKind
from core.secrets._agent_secret_records import ChangeListener, SecretChange
from core.secrets._agent_secret_records import SessionGenerations as SessionGenerations
from core.secrets._references import (
    EMPTY_MASKER,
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
from core.secrets._source_registry import SourceRegistry, _observe_source_completion
from core.secrets._totp import TotpSeedError, totp_code
from core.secrets.sources import SecretSource, SecretSourceError, SourceStatus, secret_source_call
from core.secrets.store import (
    SecretStore,
)
from core.sessions import SessionAddress, SessionNotFoundError
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool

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


_LOGGER = get_logger("secrets")
# Status is an optional part of an interactive Secret overview.
SECRET_SOURCE_STATUS_TIMEOUT = 2.0

# env_keys selector -> environment variable -> equivalent Secret field labels.
type SecretEnvironmentTargets = dict[str, dict[str, tuple[str, ...]]]


#: Symbols a generated password contains unless the caller names others.
DEFAULT_PASSWORD_SYMBOLS: Final = "!#$%&()*+,-./:;<=>?@[]^_{|}~"
_MIN_PASSWORD = 8
_RECENT_USES = 20
_MAX_PASSWORD = 128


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


class AgentSecrets(_SecretGrants):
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
        super().__init__(
            store,
            clock=clock,
            credential_names=credential_names,
            session_secrets_reserved=session_secrets_reserved,
        )
        self._registry = SourceRegistry()
        self._output_workers = BoundedWorkerPool(
            name="agent-secret-output", max_workers=4, daemon=True
        )
        # A scope lookup can wait for the grant writer and the Session store.
        # Isolate it from plain shell output, but keep it in the same admitted
        # operation as masking so a queued publication cannot carry stale grants.
        self._scoped_output_workers = BoundedWorkerPool(
            name="agent-secret-scoped-output", max_workers=2, daemon=True
        )
        # The latest uses of each Secret since this process started, newest last.
        self._uses: dict[str, deque[RecordedUse]] = {}

    # -- sources ---------------------------------------------------------------

    def replace_sources(self, sources: Iterable[SecretSource]) -> None:
        """Install the startup registry, or replace it for a synchronous caller."""
        offered = [self._registry.metadata(source) for source in sources]
        for name, source in self._publish_sources(offered).items():
            self._registry.lock_removed_source(name, source)

    async def replace_sources_async(self, sources: Iterable[SecretSource]) -> None:
        """Withdraw stale bindings before attempting to lock their external Sources."""

        async def metadata(source: SecretSource) -> tuple[str, str, SecretSource] | None:
            try:
                return await self.read_source_status(
                    f"registration:{id(source)}", self._registry.metadata, source
                )
            except TimeoutError:
                _LOGGER.warning("Skipped a Secret Source with unresponsive metadata")
                return None

        removed = self._publish_sources(
            await asyncio.gather(*(metadata(source) for source in sources))
        )
        await self._registry.retire(removed, SECRET_SOURCE_STATUS_TIMEOUT)

    def _publish_sources(
        self, entries: Iterable[tuple[str, str, SecretSource] | None]
    ) -> dict[str, SecretSource]:
        with self._memory_lock:
            previous = self._registry.labels
            removed = self._registry.publish(entries)
            if previous != self._registry.labels or removed:
                self._masks.sessions.clear()
            if removed:
                for secret in self._records.values():
                    if secret.source is not None and secret.source.source in removed:
                        for item in secret.fields:
                            self._masks.source_values.pop((secret.id, item.name), None)
        return removed

    def sources(self) -> list[SecretSource]:
        return list(self._registry.sources.values())

    def source_items(self) -> list[tuple[str, SecretSource]]:
        return list(self._registry.sources.items())

    def source(self, name: str) -> SecretSource | None:
        return self._registry.sources.get(name)

    def source_label(self, name: str) -> str:
        return self._registry.labels.get(name, name)

    def source_workers(self, name: str, source: SecretSource | None = None) -> BoundedWorkerPool:
        """Allow concurrent preparations against one Source, independently of every other Source."""
        return self._registry.workers_for(name, source if source is not None else self.source(name))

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
                self._write_changes(dict.fromkeys(once))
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

    def masker_for(self, address: SessionAddress, *, passed_only: bool = False) -> SecretMasker:
        """A read-only projection of the receiving Session's current grants."""
        generations = self._session_generations
        with self._memory_lock:
            key = (address, passed_only, generations.revision if generations else 0)
            cached = self._masks.sessions.get(key)
            if cached is not None and (cached[0] is None or self._clock() < cached[0]):
                self._masks.sessions.move_to_end(key)
                return cached[1]
            return self._masks.project(
                key, self.usable(address, passed_only=passed_only), self._registry.labels
            )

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
                and self._masks.source_values.get(key) != value
            ):
                self._masks.source_values[key] = value
                self._masks.sessions.clear()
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


_SINK_WORDS: Final[Mapping[SinkClass, str]] = {
    "environment": "shell environment variables",
    "terminal": "terminal input",
    "files": "file contents",
    "typing": "typed text",
    "external_tools": "arguments sent to external Tools (MCP, Extensions)",
}
