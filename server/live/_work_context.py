"""Read the active chat for Live and remember which calls stayed in that chat.

Only the voice Session carries the link. A fork copies metadata, so both ends
of a link include the generation, even though voice Session ids are unique
while live. A call that switched chats permanently loses its link.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator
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
from core.utils.tokens import estimate_tokens
from server.live._feed import pending_approvals
from server.live._work_delivery import active_work_id
from server.live._work_target import ConversationUnavailable, WorkTarget

if TYPE_CHECKING:
    from core.runtime.interfaces import RuntimeServices
    from core.sessions import ChatSession, SessionChatHistorySnapshot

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


def _history_pages(
    session: ChatSession, generation: str, *, captions: bool
) -> Iterator[SessionChatHistorySnapshot]:
    before = None
    # Tool-only Assistant messages can fill many pages without a single
    # spoken word. Bound the scan as well as the returned text.
    for _ in range(16):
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
        yield snapshot
        before = snapshot.page.before_cursor
        if not before:
            break


def _compacted_request(
    snapshot: SessionChatHistorySnapshot,
    checkpoint: ChatMessage,
    run_id: str,
    pages: Iterator[SessionChatHistorySnapshot],
    masker: SecretMasker,
) -> _Turn | None:
    """Recover only the current Run's own User input, never a checkpoint Note."""
    page = snapshot.page
    index = next(i for i, message in enumerate(page.messages) if message is checkpoint)
    if page.record_run_ids[index] != run_id:
        return None
    while True:
        run = next((run for run in snapshot.runs if run["run_id"] == run_id), None)
        if (
            not run
            or run["status"] != "running"
            or run["start_sequence"] < page.fork_point
            or run.get("automation")
        ):
            return None
        for i in reversed(range(index)):
            if page.record_run_ids[i] != run_id:
                return None
            message = page.messages[i]
            if (
                message.role == "user"
                and message.input_origin != "extension"
                and not message.subagent_reply_target
                and not message.external_history
            ):
                turn = _turn(message, masker, captions=False)
                if turn and turn["role"] == "user":
                    return turn
        if not page.record_sequences or page.record_sequences[0] <= run["start_sequence"]:
            return None
        older = next(pages, None)
        if older is None:
            return None
        snapshot = older
        page = snapshot.page
        index = len(page.messages)


def _history(
    sessions: ChatSessionManager,
    address: SessionAddress,
    generation: str,
    masker: SecretMasker,
    *,
    max_chars: int,
    active_run_id: str | None = None,
) -> tuple[list[_Turn], bool]:
    turns: list[_Turn] = []
    has_user = False
    pages = _history_pages(sessions.get(address), generation, captions=False)
    for snapshot in pages:
        messages = list(snapshot.page.messages)
        checkpoint = latest_compaction_checkpoint(messages)
        if checkpoint:
            messages = effective_compaction_messages(messages)
        for message in reversed(messages):
            # Even when an answer alone fills the budget, keep looking for
            # its question within the same bounded scan.
            if max_chars <= 0 and message.role != "user":
                continue
            if turn := _turn(message, masker, captions=False):
                has_user |= turn["role"] == "user"
                if max_chars <= 0 and not has_user:
                    continue
                turns.append(turn)
                max_chars -= len(turn["text"])
                if max_chars <= 0 and has_user:
                    return turns[::-1], True
        if checkpoint:
            if not has_user and active_run_id:
                request = _compacted_request(snapshot, checkpoint, active_run_id, pages, masker)
                if request:
                    turns.append(request)
            # The projection's leading Note is a System Reminder. Use only
            # the separately stored summary, never the Note or its guidance.
            summary = masker.mask_unbound(message_search_text(checkpoint))
            turns.append({"role": "summary", "text": summary})
            return turns[::-1], max_chars <= 0
    return turns[::-1], max_chars <= 0 or snapshot.page.has_more


def _captions(
    session: ChatSession, generation: str, masker: SecretMasker, max_chars: int
) -> tuple[list[_Turn], bool]:
    # A correction Note and the speech it revises may be on different pages.
    # Project them in chronological order over the same bounded scan.
    messages: list[ChatMessage] = []
    speech = 0
    for snapshot in _history_pages(session, generation, captions=True):
        page = snapshot.page
        messages[:0] = page.messages
        speech += sum(message.role in ("user", "assistant") for message in page.messages)
        if speech >= 64:
            break
    _correct_captions(messages)
    turns: list[_Turn] = []
    for message in reversed(messages):
        if turn := _turn(message, masker, captions=True):
            if len(turns) == 64:
                return turns[::-1], True
            turns.append(turn)
            max_chars -= len(turn["text"])
            if max_chars <= 0:
                return turns[::-1], True
    return turns[::-1], page.has_more


def _previous(
    sessions: ChatSessionManager, target: WorkTarget, masker: SecretMasker, max_chars: int
) -> tuple[list[_Turn], bool]:
    candidates = sessions.recent_voice_sessions(target.generation_id, limit=65)
    for address, generation in candidates[:64]:
        link = _link(target, generation)
        try:
            metadata = sessions.get_metadata(address, expected_generation_id=generation)
            if metadata.get(_LINK) != link:
                continue
            turns, more = _captions(sessions.get(address), generation, masker, max_chars)
            # Only a provably empty call permits falling back to an older one.
            if not turns and not more:
                continue
            current = sessions.get_metadata(address, expected_generation_id=generation)
            if current.get(_LINK) == link:
                return turns, more
        except SessionNotFoundError:
            continue
        except ConversationUnavailable, SessionPageCursorError:
            return [], True
    return [], len(candidates) > 64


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
            # An oversized request can put the question before a pasted log
            # and constraints at the end. For answers, keep the latest text.
            split = turn["role"] == "user"
            low, high = 0, min(budget, len(text))
            while low < high:
                size = (low + high + 1) // 2
                head = size // 2 if split else 0
                preview = text[:head] + "…" + text[head - size :]
                if len(quote_external_value({**turn, "text": preview})) <= budget:
                    low = size
                else:
                    high = size - 1
            if low:
                # Guard both cuts on the already masked text. A granted
                # reference can survive masking, but must never be split.
                project = masker.slice_projector(text, preserve_whole=True)
                head = low // 2 if split else 0
                prefix = project(0, head) if head else ""
                suffix = project(len(text) - low + head, len(text))
                kept.append({**turn, "text": prefix + "…" + suffix})
            return kept[::-1], True
        kept.append(turn)
        budget -= cost
    return kept[::-1], False


def _fit_history(turns: list[_Turn], budget: int, masker: SecretMasker) -> tuple[list[_Turn], bool]:
    """Reserve up to a third for the latest question when newer turns crowd it out."""
    for index in reversed(range(len(turns))):
        if turns[index]["role"] != "user":
            continue
        if index == len(turns) - 1:
            break
        request, _ = _fit([turns[index]], budget // 3, masker)
        if request:
            remaining = budget - len(quote_external_value(request[0])) - 2
            recent, cut = _fit(turns[index + 1 :], remaining, masker)
            if cut:
                return request + recent, True
        break
    return _fit(turns, budget, masker)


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
    active_run_id: str | None,
    max_tokens: int | None,
) -> str:
    sessions = runtime.chat_sessions
    project = _local_project(runtime, target)
    history, more = _history(
        sessions,
        target.address,
        target.generation_id,
        masker,
        max_chars=max_chars,
        active_run_id=active_run_id,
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
    # Fit the already masked snapshot in memory. Reslicing the finished JSON
    # would lose its structure and could split Secret references.
    while True:
        rendered = _render_snapshot(
            data.copy(), history, previous, more or older, masker, max_chars
        )
        if max_tokens is None or max_chars <= 2:
            break
        cost, _ = estimate_tokens(rendered, byte_fallback=True)
        if cost <= max_tokens:
            break
        max_chars = min(max_chars * 9 // 10, len(rendered) * max_tokens // cost)
    if _local_project(runtime, target) != project:
        raise ConversationUnavailable()
    return rendered


def _render_snapshot(
    data: dict[str, Any],
    history: list[_Turn],
    previous: list[_Turn],
    more: bool,
    masker: SecretMasker,
    max_chars: int,
) -> str:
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
        more |= shortened
        remaining = max_chars - len(quote_external_value(data))
    data["history"], cut = _fit_history(history, remaining, masker)
    data["truncated"] = more or cut
    return quote_external_value(data)


async def work_context(
    runtime: Any,
    target: WorkTarget,
    masker: SecretMasker,
    *,
    max_chars: int,
    include_previous: bool = False,
    max_tokens: int | None = None,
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
            active_work_id(runtime, target),
            max_tokens,
        )
    except (SessionNotFoundError, SessionPageCursorError) as exc:
        raise ConversationUnavailable() from exc
