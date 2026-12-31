"""Claude Code as a Provider, with vBot owning Agents, Tools and System Prompts."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import aclosing
from typing import TYPE_CHECKING, Any, ClassVar, Literal, override

from core.models.models import Capabilities, Model, ReasoningCapabilities
from core.providers._claude_agent_sdk import SDK_POOL, catalog_facts
from core.providers._claude_agent_sessions import ClaudeAgentSessions
from core.providers._native_agent_wire import (
    Conversation,
    JsonObject,
    NativeAgentAdapter,
    history,
    system_prompt,
)
from core.providers.adapter import ModelLookup
from core.providers.errors import CatalogEntrySkipped, ProviderError
from core.providers.providers import AuthConfig, ProviderConfig
from core.providers.reasoning_dialects import render_reasoning
from core.providers.tool_schema import render_tool_definitions
from core.providers.wire_profile import Protocol

if TYPE_CHECKING:
    from core.debug import ProviderDebugRecorder
    from core.providers.http import ProviderHTTPTransportScope
    from core.providers.token_getter import TokenGetter
    from core.storage import TemporaryFileManager

__all__ = ["ClaudeAgentAdapter", "ClaudeAgentSessions"]

CONVERSATION_KEY = "_claude_agent_conversation"
_COMPACTION_SOURCE = "_claude_agent_compaction_source"


class ClaudeAgentAdapter(NativeAgentAdapter):
    """Translate one canonical Model step through a parked native Claude turn."""

    WIRE_PROTOCOLS: ClassVar[tuple[Protocol, ...]] = ("claude_agent",)
    # The SDK is local, but Claude Code sends the images to the Provider.
    _networked_endpoint = True

    def __init__(
        self,
        config: ProviderConfig,
        token_getter: TokenGetter | str | None = None,
        base_url: str | None = None,
        auth_config: AuthConfig | None = None,
        model_lookup: ModelLookup | None = None,
        debug_recorder: ProviderDebugRecorder | None = None,
        *,
        connection_mode: str | None = None,
        http_transport: ProviderHTTPTransportScope | None = None,
        sessions: ClaudeAgentSessions | None = None,
        temporary_files: TemporaryFileManager | None = None,
        connection_id: str | None = None,
    ) -> None:
        super().__init__(model_lookup, debug_recorder)
        del token_getter, base_url, auth_config, http_transport
        self._config = config
        self._connection_mode = connection_mode
        self._connection_id = connection_id or config.connections[0].id
        self._sessions = sessions or ClaudeAgentSessions(temporary_files=temporary_files)
        self._owns_sessions = sessions is None
        self._used: set[Conversation] = set()

    @override
    def request_context_kwargs(
        self,
        *,
        agent_id: str,
        session_id: str,
        project_id: str | None = None,
        prompt_cache_affinity_id: str | None = None,
        session_generation_id: str | None = None,
        request_kind: Literal["chat", "compaction", "utility"] = "chat",
    ) -> JsonObject:
        del prompt_cache_affinity_id
        if request_kind == "utility":
            return {}
        # A summary can read a verified prefix but must never advance Chat.
        key = _COMPACTION_SOURCE if request_kind == "compaction" else CONVERSATION_KEY
        return {
            key: Conversation(
                project_id, agent_id, session_id, session_generation_id, self._connection_id
            )
        }

    @override
    async def aclose(self) -> None:
        if self._owns_sessions:
            await self._sessions.aclose()
        else:
            for conversation in self._used:
                await self._sessions.release(conversation)
        self._used.clear()

    @override
    async def stream(
        self, messages: list[dict], *, model_id: str, **kwargs: Any
    ) -> AsyncGenerator[dict]:
        self._refuse_unadmitted_model(model_id)
        conversation = kwargs.pop(CONVERSATION_KEY, None)
        source = kwargs.pop(_COMPACTION_SOURCE, None)
        if source is not None and (
            conversation is not None or not isinstance(source, Conversation)
        ):
            raise ProviderError("Invalid Claude Agent compaction context", retryable=False)
        if conversation is not None and not isinstance(conversation, Conversation):
            raise ProviderError("Invalid Claude Agent conversation context", retryable=False)
        if conversation is not None:
            self._used.add(conversation)
        tools = await SDK_POOL.run(
            render_tool_definitions, kwargs.get("tools") or [], profile="omit_strict"
        )
        if kwargs.get("tool_choice") == "none":
            tools = []
        controls: JsonObject = {}
        limit = kwargs.get("max_tokens")
        if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
            controls["max_tokens"] = limit
        reasoning = self.wire_profile(model_id).reasoning
        render_reasoning(
            reasoning,
            reasoning.plan(kwargs.get("thinking_effort"), output_allowance=limit),
            controls,
            output_allowance=limit,
        )
        async with aclosing(
            self._sessions.stream(
                conversation=conversation,
                compaction_source=source,
                messages=messages,
                system=system_prompt(messages),
                model=model_id,
                tools=tools,
                controls=controls,
                display_timezone=self.display_timezone,
            )
        ) as stream:
            async for delta in stream:
                yield delta

    @override
    def estimate_request_input_tokens(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model_id: str,
        tools: Sequence[Mapping[str, Any]] | None = None,
    ) -> int:
        # A restored process receives the same turns, Calls and Results natively.
        from core.utils.tokens import estimate_structured_tokens

        payload = [system_prompt(messages), history(messages), tools or []]
        return estimate_structured_tokens(payload, model_id=model_id)[0]

    @classmethod
    def normalize_catalog_entry(
        cls, raw: Mapping[str, Any], defaults: Mapping[str, Any] | None = None
    ) -> Model:
        del defaults
        model_id = raw.get("value")
        if not isinstance(model_id, str) or not model_id or model_id == "default":
            raise CatalogEntrySkipped("Claude Code model has no stable id")
        facts = catalog_facts(raw)
        efforts = tuple(facts.get("supportedEffortLevels", ()))
        return Model(
            model_id=model_id,
            name=facts.get("displayName", model_id),
            capabilities=Capabilities(
                vision=True,
                tools=True,
                json_mode=False,
                reasoning=ReasoningCapabilities(
                    supported=True if efforts else None,
                    control="levels" if efforts else None,
                    levels=efforts,
                    mandatory=bool(efforts) and facts.get("supportsThinkingOff") is False,
                ),
                input_modalities=("text", "image", "pdf"),
                output_modalities=("text",),
            ),
            context_window=facts.get("contextWindow"),
            max_output_tokens=None,
            metadata={"claude_agent": {"resolved_model": facts["resolvedModel"]}}
            if "resolvedModel" in facts
            else {},
        )
