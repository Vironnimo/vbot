"""Deliver only intentional user input to the regular Chat bound to a Live call."""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.model_tasks.live import live_tool_withdrawn
from core.runs import RunStatus
from core.tools.live import MAX_LIVE_TEXT_CHARS
from server.live._context import LiveToolError, RpcInvoker
from server.live._work_target import ConversationUnavailable, WorkTarget, validate_work_target
from server.rpc.errors import (
    RPC_ERROR_AGENT_NOT_FOUND,
    RPC_ERROR_INVALID_REQUEST,
    RPC_ERROR_METHOD_NOT_FOUND,
    RPC_ERROR_PROJECT_NOT_FOUND,
    RpcError,
)
from server.rpc.validation import CHAT_INPUT_ORIGIN_LIVE_VOICE

if TYPE_CHECKING:
    from core.runtime.interfaces import RuntimeServices


class WorkDeliveryError(LiveToolError):
    """A safe receipt for the voice Model, without RPC details or user content."""


async def _check_target(runtime: RuntimeServices, target: WorkTarget) -> None:
    try:
        await validate_work_target(runtime, target)
    except ConversationUnavailable as exc:
        raise WorkDeliveryError(
            "work_unavailable", "The selected chat is unavailable. Nothing was changed."
        ) from exc
    if live_tool_withdrawn():
        raise WorkDeliveryError("tool_stopped", "The voice model withdrew this action.")


async def submit_work(
    runtime: RuntimeServices, target: WorkTarget, text: str, *, steer: bool, rpc: RpcInvoker
) -> str:
    """Admit a single literal message. Chat owns the Run or Queue item from then on."""
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_LIVE_TEXT_CHARS:
        raise WorkDeliveryError(
            "invalid_message",
            f"Send a nonempty message of at most {MAX_LIVE_TEXT_CHARS} characters.",
        )
    await _check_target(runtime, target)
    unknown = WorkDeliveryError(
        "delivery_unknown", "Delivery is unconfirmed. Check the chat and do not resend."
    )
    try:
        result = await rpc(
            "chat.stream",
            {
                "agent_id": target.agent_id,
                "session_id": target.session_id,
                "expected_generation_id": target.generation_id,
                "input_origin": CHAT_INPUT_ORIGIN_LIVE_VOICE,
                "content": text,
                "steer": steer,
            },
        )
    except RpcError as exc:
        if exc.data and exc.data.get("reason") == "tool_stopped":
            raise WorkDeliveryError(
                "tool_stopped", "The voice model withdrew this message before Chat accepted it."
            ) from exc
        if (exc.data and exc.data.get("accepted") is False) or exc.code in {
            RPC_ERROR_INVALID_REQUEST,
            RPC_ERROR_AGENT_NOT_FOUND,
            RPC_ERROR_PROJECT_NOT_FOUND,
            RPC_ERROR_METHOD_NOT_FOUND,
            "access_denied",
        }:
            raise WorkDeliveryError("work_rejected", "Chat refused the message.") from exc
        # A database or response failure can follow durable acceptance.
        raise unknown from exc
    except Exception as exc:
        raise unknown from exc
    if result.get("session_id") != target.session_id or not result.get("input_id"):
        raise unknown
    if result.get("queued") is True:
        item = result.get("item")
        if not isinstance(item, dict) or not item.get("id") or item.get("steering") is not steer:
            raise unknown
        if steer:
            return (
                "Selected for steering at the next Model request. "
                "If this Run ends first, a new Run can take the message."
            )
        return "Queued the message for a later Run."
    if result.get("run_id") and result.get("agent_id") == target.address.agent_id:
        return "Chat accepted the message and started a Run."
    raise unknown


def active_work_id(runtime: RuntimeServices, target: WorkTarget) -> str | None:
    """Capture the bound Run before waiting for the voice request to be interpreted."""
    address = target.address
    run = runtime.chat_run_manager.active_run(
        agent_id=address.agent_id, session_id=address.session_id, project_id=address.project_id
    )
    if run is None or run.expected_session_generation_id not in (None, target.generation_id):
        return None
    return run.id


async def stop_work(
    runtime: RuntimeServices, target: WorkTarget, *, rpc: RpcInvoker, expected_run_id: str | None
) -> str:
    """Cancel only the captured Run, even if the Queue advanced during interpretation."""
    await _check_target(runtime, target)
    if expected_run_id is None:
        return "No Run was active when stop was requested."
    if active_work_id(runtime, target) != expected_run_id:
        return "That Run is no longer active in this chat. Nothing was stopped."
    unknown = WorkDeliveryError(
        "stop_unknown", "The stop is unconfirmed. Check the chat before acting again."
    )
    try:
        result = await rpc("chat.cancel", {"run_id": expected_run_id})
    except Exception as exc:
        raise unknown from exc
    if result.get("run_id") != expected_run_id or result.get("session_id") != target.session_id:
        raise unknown
    status = result.get("status")
    if status == RunStatus.CANCELLED:
        return "Stopped the active Run. Queued work can still start."
    if status in (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.INTERRUPTED):
        return "That Run ended before it could be stopped."
    raise unknown
