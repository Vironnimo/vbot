"""Execute and conditionally commit a manual Compaction against a single Session snapshot."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from core.chat.usage import latest_context_window, projected_request_input
from core.compaction._run_request import RunCompactionRequest
from core.compaction.compaction import COMPACTION_TRIGGER_MANUAL, CompactionError
from core.compaction.errors import CompactionPromptChangedError
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage
    from core.compaction import CompactionService, CompactionSettings
    from core.compaction.run_coordination import CompactionRunHost
    from core.runs import Run
    from core.sessions import ChatSession, SessionRunHistory, TemporarySessionBinding


_LOGGER = get_logger("compaction.coordination")


async def commit_manual_compaction(
    host: CompactionRunHost,
    run: Run,
    agent: Any,
    session: ChatSession,
    compaction_service: CompactionService,
    *,
    history: SessionRunHistory,
    ordinal: int,
    settings: CompactionSettings,
    compaction_started_perf: float,
    instruction: str | None,
    temporary_binding: TemporarySessionBinding | None,
) -> tuple[ChatMessage, int]:
    """Return the stored checkpoint and the token count of the request it replaced."""
    messages = history.messages
    request = await host.materialize_manual_request(
        run,
        agent,
        session,
        messages,
        settings,
        temporary_binding=temporary_binding,
    )
    try:
        prompt_cache_affinity_id = await host.run_transform(
            host.sessions.prompt_cache_affinity_id,
            session.address,
        )
        # The same rule as a Run: the Session's newest measurement plus the
        # corrected change of the exact request being compacted.
        target = request.active_target
        context_window = await host.run_transform(host.resolve_context_window, agent, target)
        input_limit = target.adapter.input_token_limit(target.model_id)
        # Size the Tail against this target. The Session display still
        # names the Model of its last Assistant step until a new reply.
        accounting = host.context_accounting(messages)
        context_usage = await host.run_transform(
            accounting.project,
            request.request_state.messages,
            target=request.active_target,
            tools=request.request_state.tools,
            scope=prompt_cache_affinity_id,
            context_window=latest_context_window(messages),
        )
        run.terminal_payload_extras["context_usage"] = context_usage
        context_tokens_before = int(context_usage["tokens"])
        request_input = projected_request_input(context_usage)
        active = RunCompactionRequest(
            target=target,
            state=request.request_state,
            default_effort=agent.thinking_effort,
            request_input=request_input,
            settings=settings,
            messages=request.request_state.messages,
            accounting=accounting,
            prompt_cache_affinity_id=prompt_cache_affinity_id,
        )
        _, required_head_tokens = active.pressure(
            context_window=context_window, input_limit=input_limit
        )
        checkpoint = await active.compact(
            compaction_service,
            run,
            session,
            messages,
            storage=host.storage,
            summary=request.summary,
            active_provider_id=request.active_provider_id,
            instruction=instruction,
            trigger=COMPACTION_TRIGGER_MANUAL,
            required_head_tokens=required_head_tokens,
        )
    finally:
        await host.close_manual_request(request)

    checkpoint = await host.finalize_checkpoint(
        checkpoint,
        messages,
        session,
        ordinal=ordinal,
    )
    checkpoint = checkpoint.with_compaction_duration_ms(
        duration_ms=round((time.perf_counter() - compaction_started_perf) * 1000)
    )
    prompt_refresh: object | None = None
    try:
        prompt_refresh = await host.prepare_manual_prompt_refresh(run, agent, request)
    except CompactionPromptChangedError:
        raise
    except Exception:
        _LOGGER.warning(
            "Prompt context refresh failed after manual Compaction (agent=%s session=%s)",
            run.agent_id,
            run.session_id,
            exc_info=True,
        )
    checkpoint, projected_state = await host.project_post_compaction_request(
        agent=agent,
        session=session,
        session_messages=messages,
        checkpoint=checkpoint,
        context_tokens_before=context_tokens_before,
        request_inputs=request.request_inputs,
        prompt_refresh=prompt_refresh,
        active_target=request.active_target,
        accounting=accounting,
    )
    # A Stop during the commit still reports a stored checkpoint as completed.
    run.raise_if_cancelled()
    committed = await host.commit_checkpoint(
        run,
        session,
        checkpoint,
        since=history.cursor,
        prompt_refresh=prompt_refresh,
        request_state=projected_state,
    )
    if not committed:
        run.raise_if_cancelled()
        raise CompactionError("Session context changed during Compaction. Please retry.")
    return checkpoint, context_tokens_before
