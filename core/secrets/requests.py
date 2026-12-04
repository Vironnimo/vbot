"""Secret requests: an Agent asks the user for a Secret and waits for the answer.

A request is pending while its Tool call waits. The WebUI and TUI show it as a
masked form; the user's answer is stored straight into :class:`AgentSecrets`,
so the value never passes through the Agent, the Run or the Session history.
``/secret NAME value`` answers a pending request of the same name in the same
Session the same way.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final, Literal

from core.projects.address import format_agent_address
from core.secrets._agent_secret_model import (
    KIND_FIELDS,
    OPTIONAL_KIND_FIELDS,
    AgentSecret,
    Lifetime,
    SecretKind,
    SecretRecordError,
    check_description,
    normalize_secret_name,
)
from core.secrets.agent_secrets import AgentSecrets
from core.sessions import SessionAddress
from core.utils.ids import new_id
from core.utils.logging import get_logger
from core.utils.workers import settle_before_cancelling

__all__ = [
    "REQUEST_TIMEOUT_SECONDS",
    "PendingSecretRequest",
    "SecretRequestRefusedError",
    "SecretRequestOutcome",
    "SecretRequests",
]

_LOGGER = get_logger("secrets.requests")

#: How long a request waits for the user before it is withdrawn.
REQUEST_TIMEOUT_SECONDS: Final = 600.0

RequestStatus = Literal["stored", "declined", "expired"]


class SecretRequestRefusedError(SecretRecordError):
    """A form that cannot be opened for this target or its requested fields."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SecretRequestOutcome:
    status: RequestStatus
    secret: AgentSecret | None = None
    replaced: bool = False
    # Only a new request's kind can be repeated after expiry without a current grant.
    expired_new_kind: SecretKind | None = None


@dataclass
class PendingSecretRequest:
    id: str
    agent_id: str
    session_id: str
    project_id: str | None
    name: str
    kind: SecretKind
    description: str
    lifetime: Lifetime
    created_at: datetime
    expires_at: datetime
    # The Secret an answer replaces the values of, when the name exists already.
    replaces: str | None
    passed_only: bool
    outcome: asyncio.Future[SecretRequestOutcome] = field(repr=False)

    @property
    def address(self) -> SessionAddress:
        return SessionAddress(self.project_id, self.agent_id, self.session_id)

    def describe(self) -> dict[str, Any]:
        """The form the user answers: never a value."""
        optional = OPTIONAL_KIND_FIELDS[self.kind]
        return {
            "id": self.id,
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "project_id": self.project_id,
            "name": self.name,
            "kind": self.kind,
            "description": self.description,
            "lifetime": self.lifetime,
            "replaces": self.replaces is not None,
            "fields": [
                {"name": name, "concealed": concealed, "optional": name in optional}
                for name, concealed in KIND_FIELDS[self.kind]
            ],
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
        }


class SecretRequests:
    """The pending Secret requests of one process.

    ``on_change`` receives the id of each request that appears or goes away.
    Requests live only in memory: a restart ends the Tool calls that wait.
    """

    def __init__(
        self,
        secrets: AgentSecrets,
        *,
        clock: Callable[[], datetime],
        on_change: Callable[[str], None] | None = None,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self._secrets = secrets
        self._clock = clock
        self._on_change = on_change
        self._timeout = timeout
        self._pending: dict[str, PendingSecretRequest] = {}
        self._answers: dict[tuple[SessionAddress, str], asyncio.Future[None]] = {}

    def set_change_listener(self, on_change: Callable[[str], None] | None) -> None:
        self._on_change = on_change

    def target(
        self, address: SessionAddress, name: str, kind: SecretKind | None, *, passed_only: bool
    ) -> AgentSecret | None:
        """Return the directly held Secret a request can replace, or refuse before any form."""
        existing = self._secrets.replacement_target(address, name, passed_only=passed_only)
        if existing is not None and existing.source is not None:
            raise SecretRequestRefusedError(
                "secret_from_source",
                f"Nothing was requested. {name} comes from "
                f"{self._secrets.source_label(existing.source.source)}; ask the user "
                "in your reply to correct it there or to unlock it in Settings -> Secrets.",
            )
        if existing is not None and kind is not None and existing.kind != kind:
            raise SecretRequestRefusedError(
                "invalid_arguments",
                f"Nothing was requested. {name} already holds a {existing.kind} Secret. "
                f"Request a new name for a {kind} Secret.",
            )
        return existing

    async def request(
        self,
        *,
        agent_id: str,
        session_id: str,
        project_id: str | None,
        name: str,
        kind: SecretKind | None,
        description: str,
        lifetime: Lifetime,
        passed_only: bool = False,
    ) -> SecretRequestOutcome:
        """Wait for the user's answer; ``expired`` after the timeout.

        A second request for the same name in the same Session replaces the
        first, whose caller then gets ``declined``.
        """
        secret_name = normalize_secret_name(name)
        address = SessionAddress(project_id, agent_id, session_id)
        # An accepted answer owns its write and outcome. A new request takes its
        # replacement snapshot only after that write has settled.
        while (answer := self._answers.get((address, secret_name))) is not None:
            await asyncio.shield(answer)
        existing = self.target(address, secret_name, kind, passed_only=passed_only)
        try:
            description = check_description(description)
        except SecretRecordError as error:
            raise SecretRequestRefusedError(
                "invalid_arguments", f"Nothing was requested. {error}"
            ) from None
        now = self._clock()
        pending = PendingSecretRequest(
            id=new_id("sreq", claim=lambda item: item not in self._pending),
            agent_id=agent_id,
            session_id=session_id,
            project_id=project_id,
            name=secret_name,
            kind=existing.kind if existing is not None else kind or "token",
            description=description or (existing.description if existing is not None else ""),
            lifetime=lifetime,
            created_at=now,
            expires_at=now + timedelta(seconds=self._timeout),
            replaces=existing.id if existing is not None else None,
            passed_only=passed_only,
            outcome=asyncio.get_running_loop().create_future(),
        )
        for other in list(self._pending.values()):
            if other.address == pending.address and other.name == secret_name:
                self._finish(other, SecretRequestOutcome("declined"))
        self._pending[pending.id] = pending
        self._changed(pending.id)
        _LOGGER.info("Secret %s requested (agent=%s session=%s)", secret_name, agent_id, session_id)
        try:
            async with asyncio.timeout(self._timeout):
                return await asyncio.shield(pending.outcome)
        except TimeoutError:
            # Expiry withdraws unanswered requests, not a write already accepted
            # from the user. Its outcome must agree with the committed value.
            while (answer := self._answers.get((address, secret_name))) is not None:
                await asyncio.shield(answer)
            if pending.outcome.done():
                return pending.outcome.result()
            _LOGGER.info("Secret request for %s expired unanswered", secret_name)
            return SecretRequestOutcome(
                "expired", expired_new_kind=None if pending.replaces else pending.kind
            )
        finally:
            if self._pending.pop(pending.id, None) is not None:
                self._changed(pending.id)

    def list(self, address: SessionAddress | None = None) -> list[dict[str, Any]]:
        # RPC overviews run on a worker while the Event Loop adds and withdraws
        # requests. Describe a snapshot, never iterate that changing dictionary.
        pending = tuple(self._pending.values())
        return [item.describe() for item in pending if address is None or item.address == address]

    def pending_for(self, address: SessionAddress, name: str) -> PendingSecretRequest | None:
        try:
            secret_name = normalize_secret_name(name)
        except SecretRecordError:
            return None
        return next(
            (
                item
                for item in self._pending.values()
                if item.address == address and item.name == secret_name
            ),
            None,
        )

    async def answer(
        self,
        request_id: str,
        values: Mapping[str, str],
        *,
        lifetime: Lifetime | None = None,
        expires_at: datetime | None = None,
        actor: str = "user",
    ) -> AgentSecret:
        """Store the user's answer; :class:`SecretRecordError` leaves the request pending.

        Without ``lifetime`` and ``expires_at``, a replaced Secret keeps its
        lifetime and grants, and a new one takes the lifetime the Agent asked for.
        """
        pending = self._pending.get(request_id)
        if pending is None or pending.outcome.done():
            raise SecretRecordError("This request is no longer waiting; the Agent stopped asking.")
        key = (pending.address, pending.name)
        if key in self._answers:
            raise SecretRecordError("An answer is already being saved. Wait for it to finish.")
        chosen: Lifetime | None = lifetime
        if chosen is None and expires_at is not None:
            chosen = "until"
        if expires_at is not None and chosen == "permanent":
            chosen = "until"
        settled = asyncio.get_running_loop().create_future()
        self._answers[key] = settled

        async def store_and_finish() -> AgentSecret:
            secret, replaced = await self._secrets.run_async(
                self._store, pending, dict(values), chosen, expires_at, actor
            )
            self._finish(pending, SecretRequestOutcome("stored", secret, replaced))
            return secret

        try:
            return await settle_before_cancelling(store_and_finish())
        finally:
            self._answers.pop(key)
            settled.set_result(None)

    def decline(self, request_id: str) -> None:
        pending = self._pending.get(request_id)
        if pending is None:
            raise SecretRecordError("This request is no longer waiting; the Agent stopped asking.")
        if (pending.address, pending.name) in self._answers:
            raise SecretRecordError("An answer is already being saved. Wait for it to finish.")
        _LOGGER.info("Secret request for %s declined", pending.name)
        self._finish(pending, SecretRequestOutcome("declined"))

    def _store(
        self,
        pending: PendingSecretRequest,
        values: dict[str, str],
        lifetime: Lifetime | None,
        expires_at: datetime | None,
        actor: str,
    ) -> tuple[AgentSecret, bool]:
        if pending.replaces is not None:
            return self._secrets.update(
                pending.replaces,
                actor=actor,
                values=values,
                lifetime=lifetime,
                given_to=pending.address,
                passed_only=pending.passed_only,
                expires_at=expires_at,
            ), True
        return (
            self._secrets.create(
                name=pending.name,
                kind=pending.kind,
                values=values,
                actor=actor,
                lifetime=lifetime or pending.lifetime,
                session_id=pending.session_id,
                expires_at=expires_at,
                agents=[format_agent_address(pending.agent_id, pending.project_id)],
                description=pending.description,
                passed_only=pending.passed_only,
            ),
            False,
        )

    def _finish(self, pending: PendingSecretRequest, outcome: SecretRequestOutcome) -> None:
        if not pending.outcome.done():
            pending.outcome.set_result(outcome)
        if self._pending.pop(pending.id, None) is not None:
            self._changed(pending.id)

    def _changed(self, request_id: str) -> None:
        if self._on_change is None:
            return
        try:
            self._on_change(request_id)
        except Exception:
            _LOGGER.exception("Secret request change listener failed")
