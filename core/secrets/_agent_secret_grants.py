"""Session binding, grant paths and changes to Agent Secret authority."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Literal

from core.secrets._agent_secret_model import (
    DEFAULT_SINKS,
    SECRET_ID_PREFIX,
    AgentSecret,
    Lifetime,
    SecretKind,
    SecretRecordError,
    SessionGrant,
    SourceBinding,
    _build_fields,
    _check_lifetime,
    _with_values,
    agent_address,
    check_description,
    check_sinks,
    normalize_secret_name,
    session_address,
    with_given_lifetime,
)
from core.secrets._agent_secret_records import SecretChange, SecretRecords
from core.secrets.store import (
    credential_name_key,
)
from core.sessions import SessionAddress, SessionNotFoundError
from core.utils.ids import new_id
from core.utils.logging import get_logger

_LOGGER = get_logger("secrets")
SecretUseFailure = Literal[
    "unknown_secret",
    "not_granted",
    "unknown_field",
    "sink_not_allowed",
    "source_failed",
    "optional_field_missing",
]


class SecretNameInUseError(SecretRecordError):
    """The calling Session already has a Secret under the requested name."""


class SecretUseError(Exception):
    """A reference cannot be used here; the message tells the Agent what to do."""

    def __init__(self, code: SecretUseFailure, message: str) -> None:
        super().__init__(message)
        self.code: SecretUseFailure = code


_SESSION_UNAVAILABLE = (
    "Nothing was changed. The target Session is no longer available. Choose an active Session."
)


class SecretGrants(SecretRecords):
    """Resolve and change authority using each Session's live generation."""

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
                self._write_changes({secret.id: secret for secret in created})
        for secret in created:
            _LOGGER.info(
                "Agent Secret %s created (kind=token lifetime=session actor=%s)", secret.name, actor
            )
            self._notify(SecretChange("created", secret, actor))
        return references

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
            self._write_changes({secret.id: secret})
        _LOGGER.info("Agent Secret %s changed (actor=%s)", secret.name, actor)
        self._notify(SecretChange("changed", secret, actor))
        return secret

    def delete(self, secret_id: str, *, actor: str) -> AgentSecret:
        with self._lock:
            secret = self._require(secret_id)
            self._write_changes({secret.id: None})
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
                    self._masks.sessions.clear()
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
                    self._masks.sessions.clear()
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

    def _names_text(self, address: SessionAddress, passed_only: bool) -> str:
        usable = self.usable(address, passed_only=passed_only)
        names = [item.name for item in usable]
        return ", ".join(names) if names else "none"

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
