"""Project the request and pins shared by checkpoint and soft compaction commits."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from core.chat._request_builder import RequestBuilder
from core.chat._request_images import PINNED_IMAGE_DELIVERY_SLOT, retain_delivery_pin
from core.chat._request_inputs import _CompactionPromptRefresh
from core.chat._run_state import RequestBuildInputs, RequestState
from core.chat._soft_compaction import SoftCompactionFacts, apply_edits, plan_edits
from core.chat._tool_epoch import called_tool_names
from core.chat.messages import ChatMessage, JsonObject
from core.chat.wire_shaping import PINNED_IMAGE_RETIREMENT_SLOT, RequestImageBudget
from core.prompts.pinned_context import (
    PINNED_DYNAMIC_BLOCKS_SLOT,
    PINNED_THINKING_EFFORT_SLOT,
    PINNED_TOOL_DEFINITIONS_SLOT,
    prompt_epoch_pins,
)
from core.sessions import ChatSession, PromptEpoch

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from core.sessions import ChatSessionManager


async def _delivery_pin(sessions: ChatSessionManager, session: ChatSession) -> JsonObject | None:
    return await sessions.run_async(
        sessions.prompt_pin, session.address, PINNED_IMAGE_DELIVERY_SLOT
    )


async def project_fresh_epoch(
    requests: RequestBuilder,
    sessions: ChatSessionManager,
    run_transform: Callable[..., Awaitable[Any]],
    agent: Any,
    session: ChatSession,
    session_messages: list[ChatMessage],
    *,
    checkpoint: ChatMessage | None = None,
    inputs: RequestBuildInputs,
    prompt_refresh: object | None,
    live_request_messages: list[JsonObject] | None,
    facts: SoftCompactionFacts | None = None,
) -> RequestState:
    """Build the first request of a new prompt epoch after *session_messages*.

    A Compaction's *checkpoint* follows them; a soft compaction has none and
    passes its *facts*, for which the soft compaction rules clean the request
    up. Their retirements join the epoch's fresh image budget, which the
    commit persists. A Compaction keeps every image its limits allow: the
    Agent may be in the middle of work on the newest ones.
    """
    refresh = cast(_CompactionPromptRefresh | None, prompt_refresh)
    inputs = inputs.merged_with_refresh(refresh)
    if refresh is not None:
        agent = refresh.run_agent
    delivery_pin = await _delivery_pin(sessions, session)
    image_budget = (inputs.image_budget or RequestImageBudget()).new_epoch(
        delivery_pin,
        model_reference=inputs.reasoning_scope_model,
        temporary_route=inputs.temporary_route,
    )
    # The new epoch lists every Tool offered now and shows every dynamic
    # block as it renders now; the commit persists both pins. On-demand
    # Tools the Agent called in the ending epoch stay in its Tool list;
    # those it only loaded are listed in the System Prompt again.
    called = await run_transform(called_tool_names, session_messages)
    projected_state = await requests.rebuild_live_request_state(
        agent,
        session,
        inputs=replace(
            inputs,
            fresh_prompt_epoch=True,
            keep_listed_tools=called,
            image_budget=image_budget,
        ).with_session_messages(
            [*session_messages, checkpoint] if checkpoint is not None else session_messages
        ),
        live_messages=live_request_messages,
    )
    if facts is None:
        return replace(projected_state, image_budget=image_budget)
    rule_facts = facts

    def clean_up(messages: list[JsonObject]) -> list[JsonObject] | None:
        edits = plan_edits(messages, image_budget, rule_facts)
        return image_budget.project(messages) if apply_edits(edits, image_budget) else None

    cleaned = await run_transform(clean_up, projected_state.messages)
    if cleaned is not None:
        projected_state = replace(projected_state, messages=cleaned)
    return replace(projected_state, image_budget=image_budget)


async def _prompt_epoch(
    sessions: ChatSessionManager,
    session: ChatSession,
    refresh: _CompactionPromptRefresh | None,
    request_state: RequestState,
) -> PromptEpoch:
    """The prompt epoch a committed checkpoint starts: fresh pins and seen Skills.

    The Tool pin, the dynamic block pin and the thinking effort pin of the
    projected request always start the new epoch, even when the rest of the
    prompt refresh failed: the checkpoint drops the notes that announced their
    changes, so the old pins would lose them.
    """
    delivery_pin = await _delivery_pin(sessions, session)
    tool_epoch = request_state.tool_epoch
    prompt_blocks = request_state.prompt_blocks
    request_pins = {
        PINNED_TOOL_DEFINITIONS_SLOT: (
            tool_epoch.pin.to_payload() if tool_epoch is not None else None
        ),
        PINNED_DYNAMIC_BLOCKS_SLOT: (
            prompt_blocks.to_payload() if prompt_blocks is not None else None
        ),
        PINNED_THINKING_EFFORT_SLOT: (
            request_state.effort.pin.to_payload() if request_state.effort is not None else None
        ),
        # The new epoch starts without old retirements, then applies its own limit.
        PINNED_IMAGE_RETIREMENT_SLOT: (
            request_state.image_budget.take_unsaved_pin()
            if request_state.image_budget is not None
            else None
        ),
        PINNED_IMAGE_DELIVERY_SLOT: retain_delivery_pin(delivery_pin, request_state.messages),
    }
    if refresh is None:
        return PromptEpoch(pins=request_pins)
    return PromptEpoch(
        pins={
            **request_pins,
            **prompt_epoch_pins(
                skill_catalog=refresh.skill_catalog,
                skill_project_id=refresh.skill_project_id,
                working_project_context=refresh.working_project_context,
                working_project_id=(
                    refresh.project_prompt_context.project_id
                    if refresh.project_prompt_context is not None
                    else None
                ),
                soul_context=refresh.soul_context,
                memory_files_context=refresh.memory_files_context,
                memory_prompt_mode=refresh.run_agent.memory_prompt_mode,
                memory_project_id=refresh.memory_project_id,
                agent_body=refresh.agent_body if refresh.pins_agent_body else None,
            ),
        },
        seen_skills=refresh.available_skill_names,
    )
