"""Size and submit the active Chat request for manual or automatic Compaction."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any

from core.compaction.compaction import (
    COMPACTION_TRIGGER_AUTO,
    MIN_AUTO_COMPACTION_RECLAIM_TOKENS,
    TRIGGER_INPUT_TOKENS,
)
from core.providers.providers import RequestInput, context_capacity

if TYPE_CHECKING:
    from core.chat import RequestState
    from core.chat.messages import ChatMessage, JsonObject
    from core.chat.usage import ContextTarget, RequestContextUsage
    from core.compaction.compaction import CompactionService, CompactionSettings
    from core.compaction.run_coordination import SummaryTarget
    from core.runs import Run
    from core.sessions import ChatSession


@dataclass(frozen=True)
class RunCompactionRequest:
    """Keep the route and measured request used to evaluate pressure together through submission."""

    target: ContextTarget
    state: RequestState
    default_effort: str | None
    request_input: RequestInput
    settings: CompactionSettings
    messages: list[JsonObject]
    accounting: RequestContextUsage
    prompt_cache_affinity_id: str

    def pressure(
        self,
        *,
        context_window: int | None,
        input_limit: int | None,
        provider_overflow: bool = False,
    ) -> tuple[str | None, int]:
        """Apply the current route's hard limits to both automatic and manual Compaction."""
        state, target = self.state, self.target
        request_input, settings = self.request_input, self.settings
        effort = state.effort.current if state.effort is not None else self.default_effort
        reservation = target.adapter.minimum_output_tokens(target.model_id, effort)
        window_full = context_window is not None and request_input.tokens >= context_window
        reason = None
        if provider_overflow:
            reason = "provider_context_overflow"
        elif input_limit is not None and request_input.upper_bound > input_limit:
            reason = "input_limit"
        elif (
            context_window is not None
            and reservation > 0
            and request_input.upper_bound > context_window - reservation
        ):
            reason = "output_reservation"
        elif window_full and settings.trigger == TRIGGER_INPUT_TOKENS:
            # A fixed token trigger can exceed a newly selected Model's window.
            reason = "context_window"
        if not (reason or window_full) or settings.strategy != "summary_tail":
            return reason, 0

        # A fresh estimate needs room for its margin, prompt and Tool definitions.
        # An unknown remote limit still needs a nonempty Head even if the configured
        # Tail would cover the entire history.
        room = context_capacity(context_window, input_limit) if context_window else input_limit
        room = room or request_input.tokens
        if context_window is not None:
            room = min(room, context_window - reservation)
        return reason, max(
            1 if provider_overflow else MIN_AUTO_COMPACTION_RECLAIM_TOKENS,
            request_input.tokens - room + RequestInput.estimate(room).margin,
        )

    async def compact(
        self,
        service: CompactionService,
        run: Run,
        session: ChatSession,
        session_messages: list[ChatMessage],
        *,
        storage: Any,
        summary: SummaryTarget,
        active_provider_id: str,
        required_head_tokens: int,
        minimum_reclaim_tokens: int = 0,
        trigger: str = COMPACTION_TRIGGER_AUTO,
        instruction: str | None = None,
    ) -> ChatMessage:
        """Translate Run ownership, active route and Summary target into Engine inputs."""
        owner = run.execution_owner
        factor = self.accounting.factor(self.target)
        return await service.compact(
            session_messages,
            session_address=session.address,
            session_generation_id=session.generation_id,
            run_id=run.id,
            owner_name=owner.extension if owner is not None else None,
            group_id=owner.group_id if owner is not None else None,
            working_project_id=run.working_project_id,
            prompt_cache_affinity_id=self.prompt_cache_affinity_id,
            summary_adapter=summary.adapter,
            summary_model_id=summary.model_id,
            summary_model_reference=summary.model_reference,
            on_summary_usage_limit=summary.on_usage_limit,
            summary_credentials_current=summary.credentials_current,
            active_model_reference=f"{active_provider_id}/{self.target.model_id}",
            storage=storage,
            settings=self.settings,
            request_messages=self.messages,
            active_adapter=self.target.adapter,
            active_model_id=self.target.model_id,
            active_tools=self.state.tools,
            active_thinking_effort=self.default_effort,
            active_effort=self.state.effort,
            model_shell_name=self.state.model_shell_name,
            server_files=self.state.model_shell_name is None,
            minimum_reclaim_tokens=minimum_reclaim_tokens,
            required_head_tokens=required_head_tokens,
            estimate_factor=factor,
            active_budget=partial(
                self.accounting.changed_request_input,
                target=self.target,
                tools=self.state.tools,
                scope=self.prompt_cache_affinity_id,
                factor=factor,
            ),
            trigger=trigger,
            instruction=instruction,
        )
