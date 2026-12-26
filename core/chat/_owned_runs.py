"""Extension binding checks and target resolution for temporary and owned Chat Runs."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.chat._session_admission import get_session
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.errors import ChatError
from core.chat.model_resolution import validate_run_model
from core.sessions import ChatSession, SessionAddress, TemporarySessionBinding
from core.sessions.errors import SessionNotFoundError

if TYPE_CHECKING:
    from core.chat._run_state import ChatLoopDependencies


@dataclass(frozen=True)
class OwnedTarget:
    session: ChatSession
    working_project_id: str | None
    binding: TemporarySessionBinding | None


class OwnedRuns:
    """Check the live owner and the Session selected under admission preparation."""

    def __init__(self, dependencies: ChatLoopDependencies) -> None:
        self._dependencies = dependencies

    async def temporary_target(
        self,
        binding: TemporarySessionBinding,
        bind_project: Callable[[str | None], Awaitable[None]],
    ) -> OwnedTarget:
        current = await self._dependencies.sessions.run_async(
            self._dependencies.sessions.temporary_binding, binding.address
        )
        if current != binding:
            raise ChatError(
                "This Session is no longer available. Check its state through its Extension."
            )
        return await self._target(binding.address, binding, bind_project)

    async def continuation_target(
        self,
        address: SessionAddress,
        owner: Any,
        bind_project: Callable[[str | None], Awaitable[None]],
    ) -> OwnedTarget:
        parent = await self._dependencies.sessions.run_async(
            self._dependencies.sessions.temporary_binding_by_participant,
            owner_name=owner.extension,
            group_id=owner.group_id,
            participant_id=owner.participant_id,
        )
        if parent is not None and (
            parent.address.agent_id != address.agent_id
            or parent.address.project_id != address.project_id
        ):
            parent = None
        return await self._target(address, parent, bind_project)

    async def _target(
        self,
        address: SessionAddress,
        binding: TemporarySessionBinding | None,
        bind_project: Callable[[str | None], Awaitable[None]],
    ) -> OwnedTarget:
        agent = (
            await self._dependencies.agent_resolver.resolve_temporary_agent_async(
                binding.address, generation_id=binding.generation_id, session=address
            )
            if binding is not None
            else await self._dependencies.agent_resolver.resolve_agent_async(
                address.project_id, address.agent_id, session_id=address.session_id
            )
        )
        working_project_id = await self._dependencies.agent_resolver.resolve_working_project_async(
            address.project_id, agent, session_id=address.session_id
        )
        await bind_project(working_project_id)
        await _CHAT_TRANSFORM_WORKERS.run(validate_run_model, self._dependencies, agent)
        session = await get_session(
            self._dependencies, address.agent_id, address.session_id, project_id=address.project_id
        )
        return OwnedTarget(session, working_project_id, binding)

    async def input_binding(
        self, address: SessionAddress, *, allow_app_chat: bool = False
    ) -> TemporarySessionBinding | None:
        """Only explicitly registered app chat bindings accept an operator's ordinary input."""
        try:
            binding = await self._dependencies.sessions.run_async(
                self._dependencies.sessions.temporary_binding, address
            )
        except SessionNotFoundError:
            return None
        return self.checked_input_binding(binding, allow_app_chat=allow_app_chat)

    def checked_input_binding(
        self, binding: TemporarySessionBinding | None, *, allow_app_chat: bool
    ) -> TemporarySessionBinding | None:
        """Apply the current Extension grant to a stored binding."""
        if binding is not None:
            if allow_app_chat and binding.config.get("app_chat_profile"):
                registry = self._dependencies.get_extension_registry()
                if (
                    registry is None
                    or registry.session_capability(binding, self._dependencies.tools) is None
                ):
                    raise ChatError(
                        "This Extension chat profile changed or was disabled. "
                        "Open a new conversation in its page."
                    )
                return binding
            raise ChatError(
                "This Session is managed by an Extension. Use that Extension to resume it."
            )
        return None
