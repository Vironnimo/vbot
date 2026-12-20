"""Return the final answer of a Run that took in peer messages to their senders.

A peer message (``peer_session``) starts a Run in an idle recipient or steers
into its active Run. When that Run ends, its final answer goes back to every
Session whose message it took in, as a completion delivery that wakes an idle
sender. The answer keeps its ordinary destination as well; only the copy is
added here. A forwarded answer is a completion, never a peer message, so it
cannot start another round of forwarding.

Following is process-local: an answer whose Run ends after a restart is not
forwarded, and the sender can still read it with ``peer_session``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any, Protocol

from core.runs import (
    Run,
    RunCancelledError,
    RunInterruptedError,
    is_silent_answer,
)
from core.sessions import SessionAddress
from core.sessions.errors import SessionNotFoundError
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage, MessageSender
    from core.sessions import ChatSessionManager

_LOGGER = get_logger("chat")

PEER_REPLY_TEMPLATE = '### Answer from Session "{title}" (Agent {agent})\nid {id}\n\n{answer}'
PEER_REPLY_UNFINISHED_TEMPLATE = (
    '### Session "{title}" (Agent {agent}) ended its turn without a final answer\n'
    "id {id}\n\nIts turn {outcome}.{partial}"
)
PEER_REPLY_PARTIAL_TEMPLATE = "\n\nIts latest text:\n\n{text}"


class CompletionSubmitter(Protocol):
    def __call__(
        self,
        address: SessionAddress,
        *,
        notice_id: str,
        origin_run_id: str,
        body: str,
        expected_session_generation_id: str | None = None,
    ) -> asyncio.Future[None]: ...


class PeerReplyForwarding:
    """Follow Runs that took in peer messages and return their final answer."""

    def __init__(
        self,
        sessions: ChatSessionManager,
        submit: CompletionSubmitter,
        decode: Callable[[str], tuple[SessionAddress, str]],
        reference: Callable[[SessionAddress, str], str],
    ) -> None:
        self._sessions = sessions
        self._submit = submit
        self._decode = decode
        self._reference = reference
        self._senders: dict[str, list[str]] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._closed = False

    def peer_message_committed(self, run: Run, sender: MessageSender) -> None:
        """Record that *run* took in a message from *sender*'s Session."""
        if self._closed or sender.kind != "session":
            return
        senders = self._senders.setdefault(run.id, [])
        if sender.id not in senders:
            senders.append(sender.id)
        if run.id not in self._tasks:
            task = asyncio.create_task(self._follow(run), name=f"peer-reply:{run.id}")
            self._tasks[run.id] = task
            task.add_done_callback(lambda done: self._finish(run.id, done))

    async def close(self) -> None:
        self._closed = True
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _finish(self, run_id: str, task: asyncio.Task[None]) -> None:
        self._tasks.pop(run_id, None)
        self._senders.pop(run_id, None)
        if not task.cancelled() and task.exception() is not None:
            _LOGGER.error(
                "Peer reply forwarding failed (run=%s)", run_id, exc_info=task.exception()
            )

    async def _follow(self, run: Run) -> None:
        outcome = "completed"
        try:
            await run.wait()
        except RunCancelledError:
            outcome = "was cancelled"
        except RunInterruptedError:
            outcome = "was interrupted"
        except Exception:
            outcome = "failed"
        address = SessionAddress(run.project_id, run.agent_id, run.session_id)
        try:
            session = await self._sessions.get_async(address)
        except SessionNotFoundError:
            return
        generation_id = session.generation_id
        if generation_id is None or run.expected_session_generation_id not in (
            None,
            generation_id,
        ):
            return
        try:
            summary = await self._sessions.run_async(self._sessions.summary, address)
        except Exception as error:
            # A display title is optional. The answer itself must still come
            # from the generation-checked Run read below.
            _LOGGER.warning(
                "Peer reply title unavailable (run=%s cause=%s)", run.id, type(error).__name__
            )
            summary = None
        messages = await session.load_run_messages_async(run.id)
        title = str(
            (summary or {}).get("title") or (summary or {}).get("auto_title") or "Untitled Session"
        )[:200]
        body = self._body(run, generation_id, title, outcome, messages)
        if body is None:
            return
        for index, sender_ref in enumerate(self._senders.get(run.id, ())):
            try:
                sender, generation = self._decode(sender_ref)
            except Exception:
                continue
            delivery = self._submit(
                sender,
                notice_id=f"session-reply:{run.id}:{index}",
                origin_run_id=run.id,
                body=body,
                expected_session_generation_id=generation,
            )
            delivery.add_done_callback(partial(_log_delivery, run_id=run.id))

    def _body(
        self,
        run: Run,
        generation_id: str,
        title: str,
        outcome: str,
        messages: list[ChatMessage],
    ) -> str | None:
        progression = [m for m in messages if m.role in {"user", "assistant", "tool", "error"}]
        last = progression[-1] if progression else None
        if last is not None and _is_answer(last):
            text = _text(last)
            if is_silent_answer(text):
                return None
            if text:
                outcome = "completed"
        fields: dict[str, Any] = {
            "title": title,
            "agent": run.agent_id,
            "id": self._reference(
                SessionAddress(run.project_id, run.agent_id, run.session_id), generation_id
            ),
        }
        if outcome == "completed" and last is not None and _is_answer(last):
            return PEER_REPLY_TEMPLATE.format(answer=_text(last), **fields)
        partial = ""
        for message in reversed(messages):
            if (
                message.role == "assistant"
                and (text := _text(message))
                and not is_silent_answer(text)
            ):
                partial = PEER_REPLY_PARTIAL_TEMPLATE.format(text=text)
                break
        if outcome == "completed":
            outcome = "ended"
        return PEER_REPLY_UNFINISHED_TEMPLATE.format(outcome=outcome, partial=partial, **fields)


def _is_answer(message: ChatMessage) -> bool:
    return (
        message.role == "assistant"
        and not message.interrupted
        and not message.tool_calls
        and message.phase != "commentary"
        and bool(_text(message))
    )


def _text(message: ChatMessage | None) -> str | None:
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content.strip() or None
    if isinstance(content, list):
        parts = [
            block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
            for block in content
        ]
        text = "\n".join(part for part in parts if isinstance(part, str) and part)
        return text.strip() or None
    return None


def _log_delivery(delivery: asyncio.Future[None], *, run_id: str) -> None:
    if delivery.cancelled():
        return
    error = delivery.exception()
    if error is not None:
        _LOGGER.warning("Peer reply was not delivered (run=%s): %s", run_id, type(error).__name__)


__all__ = ["CompletionSubmitter", "PeerReplyForwarding"]
