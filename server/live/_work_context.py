"""Read the active chat for Live and remember which calls stayed in that chat.

Only the voice Session carries the link. A fork copies metadata, so both ends
of a link include the generation, even though voice Session ids are unique
while live. A call that switched chats permanently loses its link.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict, replace
from typing import TYPE_CHECKING, Any

from core.activity import SessionActivityState
from core.agents import LIVE_VOICE_AGENT_ID
from core.chat import ChatMessage, effective_compaction_messages, latest_compaction_checkpoint
from core.chat.messages import INPUT_ORIGIN_SPEECH_TRANSCRIPTION
from core.chat.wire_shaping import quote_external_value
from core.model_tasks.live import LIVE_CORRECTION_PREFIX
from core.runs import is_silent_answer
from core.secrets.agent_secrets import SecretMasker
from core.sessions import ChatSessionManager, SessionAddress, SessionWorkingProject
from core.sessions.errors import SessionNotFoundError, SessionPageCursorError
from core.sessions.search_content import message_is_searchable, message_search_text
from server.live._feed import pending_approvals
from server.live._work_target import ConversationUnavailable, WorkTarget

if TYPE_CHECKING:
    from core.runtime.interfaces import RuntimeServices

_LINK = "live_work_session"
_EXCLUDED = ("system", "note", "error", "run_summary", "history_edit", "agent_takeover", "tool")
type _Turn = dict[str, str]


def _link(target: WorkTarget, generation: str) -> dict[str, str]:
    return {
        "agent_id": target.agent_id,
        "agent_created_at": target.agent_created_at,
        "session_id": target.session_id,
        "generation_id": target.generation_id,
        "voice_generation_id": generation,
    }


async def link_voice_session(runtime: Any, voice_session_id: str, target: WorkTarget) -> str:
    """Bind an opening call to one work Session, returning the revocation guard."""
    sessions: ChatSessionManager = runtime.chat_sessions
    address = SessionAddress(None, LIVE_VOICE_AGENT_ID, voice_session_id)

    def bind() -> str:
        generation = sessions.get(address).generation_id
        if not generation:
            raise ConversationUnavailable()
        sessions.mutate_metadata(
            address,
            lambda metadata: metadata.update({_LINK: _link(target, generation)}),
            expected_generation_id=generation,
        )
        return generation

    try:
        return await sessions.run_async(bind)
    except SessionNotFoundError as exc:
        raise ConversationUnavailable() from exc


async def unlink_voice_session(runtime: Any, voice_session_id: str, generation_id: str) -> None:
    """Revoke before switching, so a mixed transcript cannot be recalled later."""
    sessions: ChatSessionManager = runtime.chat_sessions

    def unlink(metadata: dict[str, Any]) -> None:
        metadata.pop(_LINK, None)

    try:
        await sessions.run_async(
            sessions.mutate_metadata,
            SessionAddress(None, LIVE_VOICE_AGENT_ID, voice_session_id),
            unlink,
            expected_generation_id=generation_id,
        )
    except SessionNotFoundError as exc:
        raise ConversationUnavailable() from exc


def _turn(message: ChatMessage, masker: SecretMasker, *, captions: bool) -> _Turn | None:
    role: str = message.role
    if role not in ("user", "assistant") or not message_is_searchable(message):
        return None
    if captions and role == "user" and message.input_origin != INPUT_ORIGIN_SPEECH_TRANSCRIPTION:
        return None
    text = message_search_text(message)
    if not text.strip() or (role == "assistant" and is_silent_answer(text)):
        return None
    if message.sender and message.sender.kind == "session":
        role = "peer"
    elif role == "assistant" and (message.interrupted or message.phase == "commentary"):
        role = "progress"
    return {"role": role, "text": masker.mask_unbound(text)}


def _correct_captions(messages: list[ChatMessage]) -> None:
    """Project only recorded revisions onto their earlier speech, never expose notes."""
    counts = Counter(message.id for message in messages)
    positions: dict[str, int] = {}
    for index, message in enumerate(messages):
        if message.role in ("user", "assistant"):
            positions[message.id] = index
            continue
        content = message.content
        if (
            message.role != "note"
            or not isinstance(content, str)
            or not content.startswith(LIVE_CORRECTION_PREFIX)
        ):
            continue
        try:
            revision = json.loads(content[len(LIVE_CORRECTION_PREFIX) :])
        except ValueError, RecursionError:
            continue
        if not isinstance(revision, dict):
            continue
        key, text = revision.get("message_id"), revision.get("text")
        if not isinstance(key, str) or key not in positions or not isinstance(text, str):
            continue
        if counts[key] != 1:
            # Message ids can recur in a Session. Never guess which text belongs where.
            raise ConversationUnavailable()
        position = positions[key]
        original = messages[position]
        if original.role == revision.get("role") and text.strip():
            messages[position] = replace(original, content=text)


def _history(
    sessions: ChatSessionManager,
    address: SessionAddress,
    generation: str,
    masker: SecretMasker,
    *,
    max_chars: int,
    captions: bool = False,
) -> tuple[list[_Turn], bool]:
    session = sessions.get(address)
    before = None
    turns: list[_Turn] = []
    # Tool-only Assistant messages can fill many pages without a single
    # spoken word. Bound the scan as well as the returned text.
    for _ in range(1 if captions else 16):
        snapshot = session.read_chat_history_snapshot(
            limit=64,
            before=before,
            excluded_roles=tuple(role for role in _EXCLUDED if role != "note")
            if captions
            else _EXCLUDED,
            include_summary_state=False,
            include_inherited=not captions,
        )
        if snapshot.generation_id != generation:
            raise ConversationUnavailable()
        messages = list(snapshot.page.messages)
        if captions:
            _correct_captions(messages)
        checkpoint = None if captions else latest_compaction_checkpoint(messages)
        if checkpoint:
            messages = effective_compaction_messages(messages)
        for message in reversed(messages):
            if turn := _turn(message, masker, captions=captions):
                turns.append(turn)
                max_chars -= len(turn["text"])
                if max_chars <= 0:
                    return turns[::-1], True
        if checkpoint:
            # The projection's leading Note is a System Reminder. Use only
            # the separately stored summary, never the Note or its guidance.
            summary = masker.mask_unbound(message_search_text(checkpoint))
            turns.append({"role": "summary", "text": summary})
            return turns[::-1], False
        before = snapshot.page.before_cursor
        if not before:
            return turns[::-1], False
    return turns[::-1], True


def _previous(
    sessions: ChatSessionManager, target: WorkTarget, masker: SecretMasker, max_chars: int
) -> tuple[list[_Turn], bool]:
    page = sessions.list_summaries_page([(None, LIVE_VOICE_AGENT_ID)], limit=64)
    addresses = [SessionAddress(None, LIVE_VOICE_AGENT_ID, row["id"]) for row in page.sessions]
    sources = sessions.descriptor_sources(addresses)
    for address in addresses:
        source = sources.get(address)
        if not source or not source.generation_id:
            continue
        link = _link(target, source.generation_id)
        if source.metadata.get(_LINK) != link:
            continue
        try:
            turns, more = _history(
                sessions, address, source.generation_id, masker, max_chars=max_chars, captions=True
            )
            # The just-opened call may already be linked but have no captions.
            if not turns:
                continue
            current = sessions.get_metadata(address, expected_generation_id=source.generation_id)
            if current.get(_LINK) == link:
                return turns, more
        except SessionNotFoundError, ConversationUnavailable:
            continue
    return [], False


def _recent_tools(
    sessions: ChatSessionManager, target: WorkTarget, masker: SecretMasker
) -> tuple[list[dict[str, Any]], bool]:
    page = sessions.inspection_page(target.address, summary=True, limit=6)
    if page["generation_id"] != target.generation_id:
        raise ConversationUnavailable()
    tools = []
    truncated = False
    for entry in page["entries"]:
        if entry["role"] != "tool" or not entry.get("tool") or entry.get("ok") not in (0, 1):
            continue
        # Neither the action preview nor the result/error text is safe to
        # copy: they can contain arbitrary payloads, already cut inside a Secret.
        name = masker.mask_unbound(entry["tool"])
        truncated |= len(name) > 80
        outcome = {"tool": masker.guard_slice(name, 0, 80), "ok": bool(entry["ok"])}
        if isinstance(entry.get("exit_code"), int):
            outcome["exit_code"] = entry["exit_code"]
        tools.append(outcome)
    return tools, truncated


def _fit(turns: list[_Turn], budget: int, masker: SecretMasker) -> tuple[list[_Turn], bool]:
    """Fill an existing JSON array from the end, counting escapes and separators."""
    kept: list[_Turn] = []
    for turn in reversed(turns):
        if kept:
            budget -= 2
        text = turn["text"]
        cost = len(text) if len(text) > budget else len(quote_external_value(turn))
        if cost > budget:
            # Keep even the tail of an oversized last answer. The input has
            # already been masked in full, before taking any substring.
            low, high = 0, min(budget, len(text))
            while low < high:
                size = (low + high + 1) // 2
                if len(quote_external_value({**turn, "text": "…" + text[-size:]})) <= budget:
                    low = size
                else:
                    high = size - 1
            if low:
                # A granted reference can survive masking. Guard the final cut
                # once, after the search. This can only shorten the JSON tail.
                tail = masker.guard_slice(text, -low, len(text))
                kept.append({**turn, "text": "…" + tail})
            return kept[::-1], True
        kept.append(turn)
        budget -= cost
    return kept[::-1], False


def _local_project(runtime: RuntimeServices, target: WorkTarget) -> SessionWorkingProject:
    project = runtime.chat_sessions.working_project(target.address)
    if project.archived or project.generation_id != target.generation_id:
        raise ConversationUnavailable()
    try:
        ssh = runtime.agent_resolver.session_ssh_directory(target.address)
    except ValueError as exc:
        raise ConversationUnavailable() from exc
    if ssh is not None:
        raise ConversationUnavailable()
    return project


def _snapshot(
    runtime: RuntimeServices,
    target: WorkTarget,
    activity: SessionActivityState,
    approval_required: bool,
    masker: SecretMasker,
    max_chars: int,
    include_previous: bool,
) -> str:
    sessions = runtime.chat_sessions
    project = _local_project(runtime, target)
    history, more = _history(
        sessions, target.address, target.generation_id, masker, max_chars=max_chars
    )
    agent = masker.mask_unbound(target.agent_name)
    title = masker.mask_unbound(target.title)
    more |= len(agent) > 160 or len(title) > 160
    data: dict[str, Any] = {
        "agent": masker.guard_slice(agent, 0, 160),
        "title": masker.guard_slice(title, 0, 160),
        "project": masker.mask_unbound(project.project_id) if project.project_id else None,
        "activity": activity.state,
        "history": [],
        "truncated": False,
    }
    if activity.waiting_for:
        data["waiting_for"] = asdict(activity.waiting_for)
    if approval_required:
        data["approval_required"] = True
    tools, shortened = _recent_tools(sessions, target, masker)
    if tools:
        data["recent_tools"] = tools
        more |= shortened
    previous, older = (
        _previous(sessions, target, masker, max_chars) if include_previous else ([], False)
    )
    if previous:
        data["previous_call"] = []
    for key in ("recent_tools", "title", "project", "waiting_for", "agent", "activity"):
        if len(quote_external_value(data)) + 64 <= max_chars:
            break
        if key in data:
            del data[key]
            more = True
    remaining = max_chars - len(quote_external_value(data))
    if remaining < 0:
        return '{"truncated":true}' if max_chars >= 18 else "{}"
    if previous:
        # Reserve up to a quarter for continuity while favouring the current
        # chat. A short chat leaves the rest for the previous call.
        reserve = remaining // 4
        if sum(len(turn["text"]) for turn in history) < remaining - reserve:
            reserve = max(reserve, remaining - len(quote_external_value(history)) + 2)
        data["previous_call"], shortened = _fit(previous, reserve, masker)
        more |= older or shortened
        remaining = max_chars - len(quote_external_value(data))
    data["history"], cut = _fit(history, remaining, masker)
    data["truncated"] = more or cut
    if _local_project(runtime, target) != project:
        raise ConversationUnavailable()
    return quote_external_value(data)


async def work_context(
    runtime: Any,
    target: WorkTarget,
    masker: SecretMasker,
    *,
    max_chars: int,
    include_previous: bool = False,
) -> str:
    """Quoted reference data for Live, never appended to the work Session."""
    sessions: ChatSessionManager = runtime.chat_sessions
    pending = pending_approvals(
        runtime.chat_run_manager.approvals_snapshot(), (target.agent_id, target.session_id)
    )
    try:
        return await sessions.run_async(
            _snapshot,
            runtime,
            target,
            runtime.session_activity.state(target.address),
            bool(pending),
            masker,
            max_chars,
            include_previous,
        )
    except (SessionNotFoundError, SessionPageCursorError) as exc:
        raise ConversationUnavailable() from exc
