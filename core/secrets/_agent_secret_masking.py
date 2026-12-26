"""Keep retired values protected and build the mask for one receiving Session."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from datetime import datetime

from core.secrets._agent_secret_model import (
    TOTP_FIELD,
    AgentSecret,
)
from core.secrets._references import (
    MIN_MASKED_LENGTH,
    REDACTED,
    SecretMasker,
)
from core.secrets._totp import TotpSeedError, totp_code
from core.sessions import SessionAddress


class SecretMasks:
    """All mutations and Session projections run under the records' memory lock."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        self._clock = clock
        # External values stay masked for this process. Only the latest
        # observed value of a live source field can identify its reference.
        self.runtime_values: set[str] = set()
        self.source_values: dict[tuple[str, str], str] = {}
        self.retired_values: set[str] = set()
        self.system_values: dict[str, str] = {}
        # Rebuilt after every change of the known values; read without a lock.
        self.anonymous = SecretMasker({}, filter_references=True)
        self.sessions: OrderedDict[
            tuple[SessionAddress, bool, int], tuple[datetime | None, SecretMasker]
        ] = OrderedDict()

    def project(
        self,
        key: tuple[SessionAddress, bool, int],
        secrets: Iterable[AgentSecret],
        labels: Mapping[str, str],
    ) -> SecretMasker:
        values: dict[str, str] = {}
        allowed: dict[str, frozenset[str | None]] = {}
        prepared: dict[tuple[str, str | None], tuple[str, bool]] = {}
        catalog: dict[str, AgentSecret] = {}
        source_labels: dict[str, str] = {}
        environment = set()
        expires = None
        for secret in secrets:
            if secret.source is not None:
                source = secret.source.source
                source_labels[secret.name] = labels.get(source, source)
            catalog[secret.name] = replace(
                secret,
                fields=tuple(
                    replace(item, value=None if item.concealed else item.value, source_field=None)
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
                    self.source_values.get((secret.id, item.name))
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
            if secret.expires_at is not None and (expires is None or secret.expires_at < expires):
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
            self.anonymous.for_session(
                values, allowed, frozenset(environment), matches, catalog, source_labels
            )
            if allowed
            else self.anonymous
        )
        self.sessions[key] = (expires, masker)
        self.sessions.move_to_end(key)
        if len(self.sessions) > 128:
            self.sessions.popitem(last=False)
        return masker

    def publish(self, records: Mapping[str, AgentSecret]) -> None:
        """Build the masker over the current values; the caller holds ``_memory_lock``."""
        visible = {
            item.value
            for secret in records.values()
            for item in secret.fields
            if not item.concealed
        }
        known = self.retired_values.difference(visible)
        known.update(self.system_values.values(), self.runtime_values)
        for secret in records.values():
            for item in secret.fields:
                if item.value is not None and item.concealed:
                    known.add(item.value)
        self.anonymous = SecretMasker(dict.fromkeys(known, REDACTED), filter_references=True)
        self.sessions.clear()

    def remember_retired(self, secret: AgentSecret, current: AgentSecret | None) -> None:
        """Keep redacting retired values for this process, like resolved source values.

        The caller holds ``_memory_lock`` and publishes the masker afterwards.
        """
        for item in secret.fields:
            active = current.field_named(item.name) if current is not None else None
            if secret.source is not None and (
                current is None or current.source != secret.source or active != item
            ):
                self.source_values.pop((secret.id, item.name), None)
            if active is not None and active.value == item.value:
                continue
            if item.concealed and item.value is not None and len(item.value) >= MIN_MASKED_LENGTH:
                self.retired_values.add(item.value)
