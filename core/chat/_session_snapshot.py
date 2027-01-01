"""One Run's serialized Session cursor, active history and durable writes."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass
from functools import partial
from sys import getsizeof
from typing import Any, Protocol

from core.chat._message_history import effective_compaction_messages
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.messages import ChatMessage, JsonObject
from core.chat.usage import (
    _latest_context_anchor_index,
    add_session_turn_usage,
    aggregate_session_usage,
    assistant_context_window,
)
from core.chat.wire_shaping import notes_missing_from_request, request_tail_notes
from core.providers.reasoning import ReasoningReplayPolicy
from core.sessions import (
    IMPORT_REMINDER_PREFIX,
    ChatSession,
    PromptEpoch,
    RunHistoryPrefix,
    SeenSkillsUpdate,
    SessionReadBatch,
    SessionReadCursor,
    ToolResultFacts,
    editable_session_message_index,
    latest_project_tool_context_id,
)
from core.sessions.history import PROJECT_TOOL_MESSAGE_NAME, image_reference_stats

_INLINE_HISTORY_LIMIT = 256


class _HistoryWrite(Protocol):
    def __call__(self, *, since: SessionReadCursor) -> Awaitable[SessionReadBatch | None]: ...


@dataclass
class _SessionSnapshot:
    """Run-local canonical Session state refreshed through append-only deltas.

    Notes that reach the snapshot with a delta rather than through its own
    appends are *arrived*: notes the Run added through its note buffers and
    notes other writers added (a Secret, a Channel or goal note).
    :meth:`missing_arrived_notes` checks them against the live request.
    """

    session_usage: JsonObject
    cursor: SessionReadCursor
    active_lineage: list[ChatMessage]
    prefix: RunHistoryPrefix = RunHistoryPrefix()
    pending_edit_message_id: str | None = None
    _arrived_note_ids: set[str] = field(default_factory=set, init=False, repr=False)
    _weighed_messages: int = field(default=0, init=False, repr=False)
    _retained_bytes: int = field(default=0, init=False, repr=False)
    # Session write ownership is scope-reentrant across a Run's child Tasks.
    # This mutex owns the mutable cursor and its in-memory delta application.
    _mutation_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    @property
    def active_messages(self) -> list[ChatMessage]:
        """Return the Run's history window, excluding a pending edit's replaced tail."""
        active = self.active_lineage
        if self.pending_edit_message_id is None:
            return active
        target_index = editable_session_message_index(active, self.pending_edit_message_id)
        return active[:target_index]

    def begin_edit(self, message_id: str) -> None:
        editable_session_message_index(self.active_lineage, message_id)
        self.pending_edit_message_id = message_id

    @classmethod
    async def load(cls, session: ChatSession, *, full: bool = False) -> _SessionSnapshot:
        history = await session.load_run_history_async(full=full)
        return cls(history.usage, history.cursor, history.messages, history.prefix)

    async def refresh(self, session: ChatSession) -> list[ChatMessage] | None:
        """Advance to the Session's newest entry.

        Returns the active messages appended since the previous cursor, or
        ``None`` when the cursor could not continue (an edit or takeover) and
        the whole snapshot was replaced.
        """
        async with self._mutation_lock:
            batch = await session.load_since_async(self.cursor)
            await self._apply(session, batch)
            return None if batch is None else list(batch.active_messages)

    async def cache_weight(self, limit: int) -> int:
        """Bound payload retention without serializing history or revisiting its old prefix."""
        self._retained_bytes += await _CHAT_TRANSFORM_WORKERS.run(
            _retained_history_bytes,
            self.active_lineage[self._weighed_messages :],
            limit - self._retained_bytes,
        )
        self._weighed_messages = len(self.active_lineage)
        return self._retained_bytes

    async def append(
        self,
        session: ChatSession,
        messages: list[ChatMessage],
        *,
        seen_skills: SeenSkillsUpdate | None = None,
        tool_results: Mapping[str, ToolResultFacts] | None = None,
        subagent_reply_target: str | None = None,
    ) -> None:
        """Persist *messages* and advance past them in the same transaction.

        *tool_results* reports how each appended Tool Result's call ended.
        *seen_skills* commits in that transaction too, so a Skill is marked
        seen exactly when the note announcing it persists, and so does
        *subagent_reply_target*, the destination for the Sub-Agent's next answers.
        """
        if not messages:
            raise ValueError("a snapshot append requires Messages")
        await self.commit(
            session,
            partial(
                session.append_many_async,
                messages,
                seen_skills=seen_skills,
                tool_results=tool_results,
                subagent_reply_target=subagent_reply_target,
            ),
            written=messages,
        )

    async def apply_edit(
        self,
        session: ChatSession,
        messages: list[ChatMessage],
        *,
        seen_skills: SeenSkillsUpdate | None = None,
        subagent_reply_target: str | None = None,
    ) -> None:
        """Commit the admitted edit with its replacement *messages* in one transaction.

        *subagent_reply_target* commits in that transaction too. The snapshot is
        replaced by the Session's state after the edit.
        """
        async with self._mutation_lock:
            target = self.pending_edit_message_id
            if target is None:
                raise ValueError("no history edit was admitted")
            batch = await session.apply_edit_async(
                target,
                messages,
                seen_skills=seen_skills,
                subagent_reply_target=subagent_reply_target,
            )
            self.pending_edit_message_id = None
            self.prefix = RunHistoryPrefix()
            self.session_usage = await _CHAT_TRANSFORM_WORKERS.run(
                aggregate_session_usage, batch.messages
            )
            self.active_lineage = list(batch.active_messages)
            self.cursor = batch.cursor
            await self._trim_history()

    async def commit_checkpoint(
        self,
        session: ChatSession,
        checkpoint: ChatMessage,
        *,
        epoch: PromptEpoch,
    ) -> bool:
        """Persist a Compaction *checkpoint* and its prompt *epoch* while this snapshot is current.

        Advances past the checkpoint and returns ``True``, or returns ``False``
        without writing or advancing when another writer changed the Session
        since this snapshot's cursor.
        """
        async with self._mutation_lock:
            committed = await session.commit_compaction_async(
                checkpoint, since=self.cursor, epoch=epoch
            )
            if committed is None:
                return False
            await self._apply(session, committed)
            return True

    async def commit(
        self,
        session: ChatSession,
        write: _HistoryWrite,
        *,
        written: Sequence[ChatMessage] = (),
    ) -> None:
        """Run one history *write* of this Session and advance to its result.

        *write* returns every record after *since* from its own transaction,
        including other writers' appends, exactly as :meth:`refresh` would.
        *written* are the Messages the write itself appends.
        """
        async with self._mutation_lock:
            committed = await write(since=self.cursor)
            if committed is not None:
                session.acknowledge_deferred_notes(committed.messages)
            await self._apply(session, committed, written={message.id for message in written})

    async def flush_deferred_notes(self, session: ChatSession) -> None:
        """Persist deferred notes, then include every newer record."""
        notes = session.take_deferred_notes()
        if notes:
            await self.append(session, notes)
        else:
            # A different writer can add a durable Note without touching this buffer.
            await self.refresh(session)

    async def missing_arrived_notes(
        self,
        request_messages: list[JsonObject],
        *,
        replay_policy: ReasoningReplayPolicy,
        agent_model: str | None,
        server_files: bool = True,
        delivering: Sequence[ChatMessage] = (),
    ) -> tuple[list[ChatMessage], bool]:
        """Check the arrived notes against the live *request_messages*.

        Returns the arrived notes the request does not show, in history order,
        and whether one of them precedes the request's last sent message: a
        note another writer added while the Model answered is replayed before
        that answer, where no request boundary can add it. *delivering* are
        notes the caller adds to the request itself. Arrived notes the request
        shows are forgotten; the missing ones stay arrived until
        :meth:`forget_arrived_notes`. The whole-history comparison runs only
        when a note arrived.
        """
        async with self._mutation_lock:
            self._arrived_note_ids.difference_update(note.id for note in delivering)
            if not self._arrived_note_ids:
                return [], False
            missing, misplaced = await _CHAT_TRANSFORM_WORKERS.run(
                _missing_arrived_notes,
                list(self.active_messages),
                list(request_messages),
                frozenset(self._arrived_note_ids),
                replay_policy,
                agent_model,
                server_files,
            )
            self._arrived_note_ids = {note.id for note in missing}
            return missing, misplaced

    def forget_arrived_notes(self) -> None:
        """Treat every note in the snapshot as shown, after a request build from it."""
        self._arrived_note_ids.clear()

    async def _apply(
        self,
        session: ChatSession,
        batch: SessionReadBatch | None,
        *,
        written: Collection[str] = (),
    ) -> None:
        if batch is None:
            replacement = await session.load_run_history_async(
                full=self.pending_edit_message_id is not None
            )
            # A checkpoint can have shifted the window since the last read.
            # Canonical positions survive gaps from edits and fork detachment.
            arrived: Sequence[ChatMessage] = [
                message
                for seq, message in zip(replacement.sequences, replacement.messages, strict=True)
                if seq >= self.cursor.next_seq
            ]
            self.session_usage = replacement.usage
            self.cursor = replacement.cursor
            self.active_lineage = replacement.messages
            self.prefix = replacement.prefix
            self._weighed_messages = self._retained_bytes = 0
        else:
            for message in batch.messages:
                if message.role == "assistant" and message.usage is not None:
                    self.session_usage = add_session_turn_usage(self.session_usage, message.usage)
            arrived = batch.active_messages
            trim = self.pending_edit_message_id is None and _should_trim_history(
                self.active_lineage, arrived
            )
            self.active_lineage.extend(arrived)
            self.cursor = batch.cursor
            if trim:
                await self._trim_history()
        self._arrived_note_ids.update(
            message.id
            for message in arrived
            if message.role == "note" and message.id not in written
        )

    async def _trim_history(self) -> None:
        """Release superseded Context even when many checkpoints land in one Run."""
        previous = self.active_lineage
        self.active_lineage, self.prefix = await _CHAT_TRANSFORM_WORKERS.run(
            _trimmed_history, previous, self.prefix
        )
        if self.active_lineage is not previous:
            self._weighed_messages = self._retained_bytes = 0


def _should_trim_history(previous: Sequence[ChatMessage], arrived: Sequence[ChatMessage]) -> bool:
    """Skip unnecessary trims but leave long history scans to the transform worker."""
    if len(arrived) > _INLINE_HISTORY_LIMIT or any(
        message.role == "compaction_checkpoint" for message in arrived
    ):
        return True
    if not any(message.role == "assistant" and message.usage is not None for message in arrived):
        return False
    # A Context window can arrive later than the first Usage measurement.
    # Stop at the preceding measurement so repeated appends stay incremental.
    has_window = any(assistant_context_window(message) for message in arrived)
    for index, message in enumerate(reversed(previous)):
        if index == _INLINE_HISTORY_LIMIT or message.role == "compaction_checkpoint":
            return True
        if (
            message.role == "assistant"
            and message.usage is not None
            and (not has_window or assistant_context_window(message))
        ):
            return False
    return False


def _trimmed_history(
    messages: list[ChatMessage], prefix: RunHistoryPrefix
) -> tuple[list[ChatMessage], RunHistoryPrefix]:
    """Advance the same window as a cold Run read, without reloading any payload."""
    checkpoint = next(
        (i for i in reversed(range(len(messages))) if messages[i].role == "compaction_checkpoint"),
        None,
    )
    if checkpoint is None or checkpoint == 0:
        return messages, prefix
    anchor = _latest_context_anchor_index(messages)
    lower = min(anchor, checkpoint) if anchor is not None else checkpoint
    # A checkpoint can omit the newest unconsumed Tool batch. Keep its
    # ordinary Assistant and results even across consecutive checkpoints.
    # For Steers, even a programmatic Assistant ends the batch of fresh Users.
    assistant = carrier = None
    for i in reversed(range(checkpoint)):
        if messages[i].role == "assistant":
            if assistant is None:
                assistant = i
            if not messages[i].programmatic:
                carrier = i
                break
    window = next(
        (i for i in reversed(range(len(messages))) if assistant_context_window(messages[i])),
        None,
    )
    retained: list[ChatMessage] = []
    omitted: list[ChatMessage] = []
    for i, message in enumerate(messages[:lower]):
        if (
            i in (assistant, carrier, window)
            or (message.role == "user" and (assistant is None or i > assistant))
            or (
                message.role == "tool"
                and carrier is not None
                and i > carrier
                and (not message.programmatic or message.name == PROJECT_TOOL_MESSAGE_NAME)
            )
        ):
            retained.append(message)
        else:
            omitted.append(message)
    retained.extend(messages[lower:])
    count, highest = image_reference_stats(omitted)
    sources = set(prefix.import_sources)
    seen = prefix.transition_seen
    for message in omitted:
        if message.external_history is not None:
            sources.add(str(message.external_history["source"]))
        elif (
            message.role == "note"
            and isinstance(message.content, str)
            and message.content.startswith(IMPORT_REMINDER_PREFIX)
        ):
            seen = True
    return retained, RunHistoryPrefix(
        checkpoints=prefix.checkpoints + sum(m.role == "compaction_checkpoint" for m in omitted),
        image_count=prefix.image_count + count,
        highest_image_reference=max(prefix.highest_image_reference, highest),
        project_id=latest_project_tool_context_id(omitted) or prefix.project_id,
        import_sources=frozenset(sources),
        transition_seen=seen,
    )


def _retained_history_bytes(messages: Sequence[ChatMessage], limit: int) -> int:
    """Conservatively size decoded records, with a cutoff for large histories."""
    remaining = limit - getsizeof(messages)
    pending: list[Iterator[Any]] = [iter(messages)]
    while pending and remaining >= 0:
        try:
            value = next(pending[-1])
        except StopIteration:
            pending.pop()
            continue
        remaining -= getsizeof(value)
        if remaining < 0:
            break
        if isinstance(value, dict):
            # Keys also occupy memory, even when many records use the same one.
            remaining -= sum(getsizeof(key) for key in value)
            pending.append(iter(value.values()))
        elif isinstance(value, (list, tuple)):
            pending.append(iter(value))
        elif is_dataclass(value):
            attrs = getattr(value, "__dict__", None)
            if attrs is not None:
                remaining -= getsizeof(attrs)
                pending.append(iter(attrs.values()))
            else:
                pending.append(iter(tuple(getattr(value, item.name) for item in fields(value))))
    return limit - remaining


def _missing_arrived_notes(
    history: list[ChatMessage],
    request_messages: list[JsonObject],
    arrived: frozenset[str],
    replay_policy: ReasoningReplayPolicy,
    agent_model: str | None,
    server_files: bool = True,
) -> tuple[list[ChatMessage], bool]:
    """Find the *arrived* notes a live request lacks, and whether one precedes its tail."""
    effective = effective_compaction_messages(history)
    missing = [
        note
        for note in notes_missing_from_request(
            effective,
            request_messages,
            replay_policy=replay_policy,
            agent_model=agent_model,
            server_files=server_files,
        )
        if note.id in arrived
    ]
    if not missing:
        return [], False
    tail = {
        note.id
        for note in request_tail_notes(
            effective, replay_policy=replay_policy, agent_model=agent_model
        )
    }
    return missing, any(note.id not in tail for note in missing)
