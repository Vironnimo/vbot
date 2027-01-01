"""Path-free Session handle and buffered note lifecycle."""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from core.chat.errors import ChatSessionError
from core.sessions._execution_store import TRANSCRIPT_WRITE_PATIENCE_S
from core.sessions._metadata import _decode_chat_history_cursor
from core.sessions._types import (
    JsonObject,
    PromptEpoch,
    SeenSkillsUpdate,
    SessionAddress,
    SessionChatHistorySnapshot,
    SessionMessagePage,
    SessionReadBatch,
    SessionReadCursor,
    SessionRunAdmission,
    SessionRunHistory,
    SessionRunRecord,
    SessionRunResult,
    SessionStatusSnapshot,
    SessionToolInvocationBatch,
    SessionToolResultText,
    ToolResultFacts,
)
from core.sessions.errors import SessionNotFoundError
from core.sessions.history import (
    _skill_context_note_content,
    current_skill_activation_contents,
    skill_activation_contents,
    skill_activation_packages,
)
from core.sessions.store import SessionStore
from core.skills.policy import SkillPackageRef
from core.utils.surrogates import replace_lone_surrogates, without_lone_surrogates
from core.utils.timestamps import utc_now_timestamp

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage, GoalEvent, ModelFallback, SubAgentMessage
    from core.runs import RunContinuationSource


@dataclass
class _SessionBuffers:
    pending_notes: deque[ChatMessage] = field(default_factory=deque)
    defer_notes: bool = False
    deferred_note_messages: list[ChatMessage] = field(default_factory=list)
    activated_skill_contents: dict[str, str] = field(default_factory=dict)
    activated_skill_packages: dict[str, SkillPackageRef | None] = field(default_factory=dict)
    activated_skill_cache_loaded: bool = False
    registered_skills: set[str] = field(default_factory=set)
    lock: threading.RLock = field(default_factory=threading.RLock)
    activation_write_lock: threading.RLock = field(default_factory=threading.RLock)


class ChatSession:
    """Path-free Session handle backed by the canonical SQLite store."""

    def __init__(
        self,
        store: SessionStore,
        address: SessionAddress,
        *,
        run_id: str | None = None,
        generation_id: str | None = None,
    ) -> None:
        self._store = store
        self.address = address
        # Existing-Session lookups capture the generation for later admission;
        # address-only handles retain deliberate create-missing semantics.
        self.generation_id = generation_id
        self.run_id = run_id
        self.assistant_message_id: str | None = None
        self._buffers = _SessionBuffers()

    async def attachment_delivery_id(self, *, full_access: bool) -> str | None:
        """Restricted Runs use their own generation. Full access shares a separate fork folder."""
        if self.generation_id is None or not full_access:
            return self.generation_id
        scope = await self._store.run_async(
            self._store.full_access_attachment_scope, self.address, self.generation_id
        )
        return f"full-{scope}"

    def start_run(self, run_id: str) -> ChatSession:
        """Admit a plain User Run now and return its explicitly bound Session writer."""
        self._store.execution.admit_run(
            self.address,
            SessionRunAdmission(
                run_id=run_id,
                run_kind="user",
                started_at=utc_now_timestamp(),
                expected_generation_id=self.generation_id,
            ),
        )
        return self.for_run(run_id)

    def for_run(self, run_id: str) -> ChatSession:
        """Bind writes to a Run while sharing the Session's pending context."""
        handle = ChatSession(
            self._store, self.address, run_id=run_id, generation_id=self.generation_id
        )
        handle._buffers = self._buffers
        return handle

    @property
    def id(self) -> str:
        return self.address.session_id

    def append(self, message: ChatMessage) -> None:
        self.append_many([message])

    def append_many(
        self,
        messages: list[ChatMessage],
        *,
        tool_results: Mapping[str, ToolResultFacts] | None = None,
        seen_skills: SeenSkillsUpdate | None = None,
        subagent_reply_target: str | None = None,
        since: SessionReadCursor | None = None,
        accessor_input_ids: Sequence[str] = (),
        steering_source: RunContinuationSource | None = None,
        metadata_update: JsonObject | None = None,
        assistant_message_id: str | None = None,
        expected_generation_id: str | None = None,
    ) -> SessionReadBatch | None:
        """Append *messages*; see ``SessionStore.append_messages`` for the options."""
        if self.generation_id is not None:
            if expected_generation_id is not None and expected_generation_id != self.generation_id:
                raise SessionNotFoundError("The target Session was replaced")
            expected_generation_id = self.generation_id
        return self._store.append_messages(
            self.address,
            messages,
            run_id=self.run_id,
            assistant_message_id=assistant_message_id or self.assistant_message_id,
            tool_results=tool_results,
            seen_skills=seen_skills,
            subagent_reply_target=subagent_reply_target,
            since=since,
            accessor_input_ids=accessor_input_ids,
            steering_source=steering_source,
            metadata_update=metadata_update,
            expected_generation_id=expected_generation_id,
            on_append=lambda: self._appended(messages),
        )

    def commit_compaction(
        self,
        checkpoint: ChatMessage,
        *,
        since: SessionReadCursor,
        epoch: PromptEpoch,
    ) -> SessionReadBatch | None:
        """Commit a Compaction *checkpoint* and its prompt epoch while *since* is current.

        One transaction verifies the cursor, appends the checkpoint, and
        replaces the prompt epoch's pins and seen Skills; the prompt-cache
        affinity stays. Returns the entries after *since*, or ``None`` (nothing
        written) when another writer advanced the Session first.
        """
        if self.generation_id is not None and since.generation_id != self.generation_id:
            return None
        committed = self._store.commit_compaction(
            self.address, checkpoint, since=since, epoch=epoch, run_id=self.run_id
        )
        if committed is not None:
            self._appended([checkpoint])
        return committed

    async def commit_compaction_async(
        self,
        checkpoint: ChatMessage,
        *,
        since: SessionReadCursor,
        epoch: PromptEpoch,
    ) -> SessionReadBatch | None:
        return await self._store.write_async(
            lambda: self.commit_compaction(checkpoint, since=since, epoch=epoch),
            patience_s=TRANSCRIPT_WRITE_PATIENCE_S,
        )

    async def start_prompt_epoch_async(self, epoch: PromptEpoch) -> None:
        """Start a prompt epoch without a checkpoint; see ``SessionStore.start_prompt_epoch``."""
        await self._store.write_async(
            lambda: self._store.start_prompt_epoch(
                self.address, epoch, expected_generation_id=self.generation_id
            ),
            patience_s=TRANSCRIPT_WRITE_PATIENCE_S,
        )

    def apply_edit(
        self,
        target_message_id: str,
        messages: list[ChatMessage],
        *,
        seen_skills: SeenSkillsUpdate | None = None,
        subagent_reply_target: str | None = None,
    ) -> SessionReadBatch:
        """Replace history from *target_message_id* on with *messages*, in one transaction.

        See ``SessionStore.apply_edit``.
        """
        result = self._store.apply_edit(
            self.address,
            expected_generation_id=self.generation_id,
            target_message_id=target_message_id,
            messages=messages,
            run_id=self.run_id,
            seen_skills=seen_skills,
            subagent_reply_target=subagent_reply_target,
        )
        self.acknowledge_deferred_notes(messages)
        # The edit deactivated the tail it replaced; reload the Skill cache on next use.
        with self._buffers.lock:
            self._buffers.activated_skill_contents = {}
            self._buffers.activated_skill_packages = {}
            self._buffers.activated_skill_cache_loaded = False
            self._buffers.registered_skills.clear()
        return result

    async def apply_edit_async(
        self,
        target_message_id: str,
        messages: list[ChatMessage],
        *,
        seen_skills: SeenSkillsUpdate | None = None,
        subagent_reply_target: str | None = None,
    ) -> SessionReadBatch:
        return await self._store.write_async(
            lambda: self.apply_edit(
                target_message_id,
                list(messages),
                seen_skills=seen_skills,
                subagent_reply_target=subagent_reply_target,
            ),
            patience_s=TRANSCRIPT_WRITE_PATIENCE_S,
        )

    def _appended(self, messages: list[ChatMessage]) -> None:
        self.acknowledge_deferred_notes(messages)
        if any(message.role == "compaction_checkpoint" for message in messages):
            # The appended checkpoint is now the newest history entry, so only
            # activations later in this same batch survive it.
            with self._buffers.lock:
                self._buffers.activated_skill_contents = current_skill_activation_contents(messages)
                self._buffers.activated_skill_packages = skill_activation_packages(messages)
                self._buffers.activated_skill_cache_loaded = True
                self._buffers.registered_skills.clear()

    async def append_async(self, message: ChatMessage) -> None:
        await self._store.write_async(self.append, message, patience_s=TRANSCRIPT_WRITE_PATIENCE_S)

    async def append_many_async(
        self,
        messages: list[ChatMessage],
        *,
        tool_results: Mapping[str, ToolResultFacts] | None = None,
        seen_skills: SeenSkillsUpdate | None = None,
        subagent_reply_target: str | None = None,
        since: SessionReadCursor | None = None,
        accessor_input_ids: Sequence[str] = (),
        steering_source: RunContinuationSource | None = None,
        metadata_update: JsonObject | None = None,
        assistant_message_id: str | None = None,
        expected_generation_id: str | None = None,
    ) -> SessionReadBatch | None:
        return await self._store.write_async(
            lambda: self.append_many(
                list(messages),
                tool_results=tool_results,
                seen_skills=seen_skills,
                subagent_reply_target=subagent_reply_target,
                since=since,
                accessor_input_ids=accessor_input_ids,
                steering_source=steering_source,
                metadata_update=metadata_update,
                assistant_message_id=assistant_message_id,
                expected_generation_id=expected_generation_id,
            ),
            patience_s=TRANSCRIPT_WRITE_PATIENCE_S,
        )

    async def record_change_stats_async(self, change_stats: JsonObject) -> None:
        """Store the bound running Run's change statistics so far."""
        run_id = self._require_run_id("Change statistics")
        await self._store.write_async(
            lambda: self._store.execution.record_run_changes(
                self.address, run_id, change_stats, expected_generation_id=self.generation_id
            )
        )

    async def append_stream_draft_async(
        self,
        *,
        model: str,
        reasoning_delta: str,
        content_delta: str,
        tool_calls: Sequence[JsonObject] = (),
    ) -> None:
        """Append streamed output of the bound running Run's current Model step to its draft.

        *tool_calls* are the canonical Tool Calls that started since the last
        chunk. Restart recovery turns the draft into the Run's interrupted
        Assistant entry; appending the Run's next Assistant entry deletes it.
        """
        run_id = self._require_run_id("A stream draft")
        await self._store.write_async(
            lambda: self._store.execution.append_stream_draft(
                self.address,
                run_id,
                expected_generation_id=self.generation_id,
                model=model,
                reasoning_delta=reasoning_delta,
                content_delta=content_delta,
                tool_calls=tool_calls,
            )
        )

    async def discard_stream_draft_async(self) -> None:
        """Delete the bound running Run's stream draft, whose Model step starts over."""
        run_id = self._require_run_id("A stream draft")
        await self._store.write_async(
            lambda: self._store.execution.discard_stream_draft(
                self.address, run_id, expected_generation_id=self.generation_id
            )
        )

    def _require_run_id(self, subject: str) -> str:
        if self.run_id is None:
            raise ChatSessionError(f"{subject} needs a Run-bound Session")
        return self.run_id

    def begin_defer_notes(self) -> None:
        with self._buffers.lock:
            self._buffers.defer_notes = True

    @property
    def has_deferred_notes(self) -> bool:
        with self._buffers.lock:
            return bool(self._buffers.deferred_note_messages)

    def _take_deferred_notes(self) -> list[ChatMessage]:
        with self._buffers.lock:
            notes = list(self._buffers.deferred_note_messages)
            self._buffers.defer_notes = False
            return notes

    def take_deferred_notes(self) -> list[ChatMessage]:
        """Snapshot the retry batch; a successful write removes only committed Notes."""
        return self._take_deferred_notes()

    def acknowledge_deferred_notes(self, messages: Sequence[ChatMessage]) -> None:
        """Retire Notes proven committed, including writes through owned delivery receipts."""
        note_ids = {message.id for message in messages if message.role == "note"}
        if note_ids:
            with self._buffers.lock:
                self._buffers.deferred_note_messages = [
                    note for note in self._buffers.deferred_note_messages if note.id not in note_ids
                ]

    def flush_deferred_notes(self) -> None:
        if notes := self._take_deferred_notes():
            self.append_many(notes)

    async def flush_deferred_notes_async(self) -> None:
        if notes := self._take_deferred_notes():
            await self.append_many_async(notes)

    def add_note(
        self,
        content: str,
        *,
        model_fallback: ModelFallback | None = None,
        goal_event: GoalEvent | None = None,
        subagent_messages: Sequence[SubAgentMessage] | None = None,
    ) -> None:
        from core.chat.messages import ChatMessage

        self.add_note_message(
            ChatMessage.note(
                content,
                model_fallback=model_fallback,
                goal_event=goal_event,
                subagent_messages=subagent_messages,
            )
        )

    def add_note_message(self, note: ChatMessage) -> None:
        """Add a prepared note, such as one that carries a display record."""
        if note.role != "note":
            raise ValueError("add_note_message requires a note")
        with self._buffers.lock:
            deferred = self._buffers.defer_notes
            if deferred:
                self._buffers.deferred_note_messages.append(note)
            self._buffers.pending_notes.append(note)
        if not deferred:
            self.append(note)

    async def add_note_async(
        self,
        content: str,
        *,
        model_fallback: ModelFallback | None = None,
        goal_event: GoalEvent | None = None,
        subagent_messages: Sequence[SubAgentMessage] | None = None,
    ) -> None:
        await self._store.write_async(
            lambda: self.add_note(
                content,
                model_fallback=model_fallback,
                goal_event=goal_event,
                subagent_messages=subagent_messages,
            ),
            patience_s=TRANSCRIPT_WRITE_PATIENCE_S,
        )

    def drain_pending_notes(self) -> list[ChatMessage]:
        with self._buffers.lock:
            notes = list(self._buffers.pending_notes)
            self._buffers.pending_notes.clear()
            return notes

    def _ensure_skill_cache_locked(self) -> None:
        if not self._buffers.activated_skill_cache_loaded:
            messages = self._store.current_skill_activation_messages(
                self.address, self.generation_id
            )
            contents = skill_activation_contents(messages)
            packages = skill_activation_packages(messages)
            # A Tool can register a Skill before its Result reaches history.
            for name in self._buffers.registered_skills:
                contents[name] = self._buffers.activated_skill_contents[name]
                packages[name] = self._buffers.activated_skill_packages[name]
            self._buffers.activated_skill_contents = contents
            self._buffers.activated_skill_packages = packages
            self._buffers.activated_skill_cache_loaded = True

    def activated_skill_packages(self) -> dict[str, SkillPackageRef | None]:
        """Return the active Skill names and the package recorded at each activation."""
        with self._buffers.lock:
            self._ensure_skill_cache_locked()
            return dict(self._buffers.activated_skill_packages)

    def _skill_active_locked(
        self, name: str, content: str, package: SkillPackageRef | None
    ) -> bool:
        self._ensure_skill_cache_locked()
        return (
            self._buffers.activated_skill_contents.get(name) == content
            and self._buffers.activated_skill_packages.get(name) == package
        )

    def register_skill_activation(
        self, name: str, content: str, package: SkillPackageRef | None = None
    ) -> bool:
        with self._buffers.lock:
            if self._skill_active_locked(name, content, package):
                return False
            self._buffers.activated_skill_contents[name] = content
            self._buffers.activated_skill_packages[name] = package
            self._buffers.registered_skills.add(name)
            return True

    def activate_skill_context(
        self, name: str, data: JsonObject, *, package: SkillPackageRef | None = None
    ) -> bool:
        from core.chat.messages import ChatMessage

        content = data.get("activation_content")
        if not isinstance(content, str) or not content:
            raise ChatSessionError("skill activation context must be a non-empty string")
        # Deduplicate against the same values a cold cache sees after storage.
        name = replace_lone_surrogates(name)
        content = replace_lone_surrogates(content)
        if package is not None:
            package = SkillPackageRef.from_dict(without_lone_surrogates(package.to_dict()))
        note = replace(
            ChatMessage.note(_skill_context_note_content(name, content)), skill_package=package
        )
        # Serialize triggered activations without blocking other buffer users.
        # In-flight Notes cannot grant a package or suppress another registration.
        with self._buffers.activation_write_lock:
            with self._buffers.lock:
                if self._skill_active_locked(name, content, package):
                    return False
                contents = self._buffers.activated_skill_contents
                packages = self._buffers.activated_skill_packages
                previous = contents.get(name), packages.get(name)
            self.append(note)
            with self._buffers.lock:
                if contents is not self._buffers.activated_skill_contents:
                    # A refresh, checkpoint or edit can land on either side of
                    # the commit. Only the current view proves the Note survived.
                    self._buffers.activated_skill_cache_loaded = False
                elif (contents.get(name), packages.get(name)) == previous:
                    # Preserve a newer explicit registration in the same cache.
                    contents[name], packages[name] = content, package
                    self._buffers.registered_skills.discard(name)
        return True

    def activated_skill_contents(self, messages: list[ChatMessage] | None = None) -> dict[str, str]:
        if messages is None:
            with self._buffers.lock:
                self._ensure_skill_cache_locked()
                return dict(self._buffers.activated_skill_contents)
        current = current_skill_activation_contents(messages)
        with self._buffers.lock:
            self._buffers.activated_skill_contents = dict(current)
            self._buffers.activated_skill_packages = skill_activation_packages(messages)
            self._buffers.activated_skill_cache_loaded = True
            self._buffers.registered_skills.clear()
        return dict(current)

    def load(self) -> list[ChatMessage]:
        """The Session's own audit: every entry it wrote, superseded ones included."""
        return self._store.messages(self.address)

    def load_active(self) -> list[ChatMessage]:
        """The Session's current view, inherited history included."""
        return self._store.active_messages(self.address)

    async def load_active_async(self) -> list[ChatMessage]:
        return await self._store.run_async(self.load_active)

    def active_user_message_count(self, *, limit: int = 2) -> int:
        return self._store.active_user_message_count(self.address, limit=limit)

    def title_user_messages(self, *, before: int | None = None) -> list[tuple[int, ChatMessage]]:
        """The first two current User entries eligible for this conversation's title."""
        return self._store.title_user_messages(self.address, before, self.generation_id)

    def latest_note(self, content_prefix: str) -> ChatMessage | None:
        return self._store.latest_note(self.address, content_prefix=content_prefix)

    async def latest_note_async(self, content_prefix: str) -> ChatMessage | None:
        return await self._store.run_async(self.latest_note, content_prefix)

    def recent_tool_results(
        self, *, started_after: str | None = None, limit: int = 500, max_characters: int = 4_000_000
    ) -> Iterator[SessionToolResultText]:
        """The Tool Results the Model received, newest first, also from before a Compaction.

        *started_after*, a canonical timestamp, keeps only calls that started later.
        """
        return self._store.recent_tool_results(
            self.address,
            self.generation_id,
            started_after=started_after,
            limit=limit,
            max_characters=max_characters,
        )

    def read_chat_history_snapshot(
        self,
        *,
        limit: int | None,
        before: str | None = None,
        after: str | None = None,
        excluded_roles: Sequence[str] = (),
        complete_run_segment: bool = False,
        complete_runs: bool = False,
        child_limit: int | None = None,
        live_run_id: str | None = None,
        include_command_statuses: bool = False,
        skip_unchanged: bool = False,
        include_inherited: bool = True,
        include_summary_state: bool = True,
    ) -> SessionChatHistorySnapshot:
        """Read one History page with whole-Session facts from one snapshot.

        With ``include_command_statuses``, read only this Session's own command
        outcomes, limited to the appended range for an incremental page. With
        ``skip_unchanged``, an ``after`` cursor at the Session's end returns an
        empty ``unchanged`` snapshot without reading those facts. Setting
        ``include_inherited=False`` pages only the history since the fork point;
        usage and Model context still describe the full Session. A page with
        ``include_summary_state=False`` skips usage, context and background reads.
        """
        decoded_cursor = None if before is None else _decode_chat_history_cursor(before)
        if before is not None and after is not None:
            raise ChatSessionError("before and after cannot be combined")
        after_cursor = None if after is None else _decode_chat_history_cursor(after)
        if after is not None and after_cursor is None:
            raise ChatSessionError("after must be a history cursor")
        before_message_id = before if decoded_cursor is None else None
        expected_generation_id = None if decoded_cursor is None else decoded_cursor[0]
        before_sequence = None if decoded_cursor is None else decoded_cursor[1]
        return self._store.chat_history_snapshot(
            self.address,
            limit=limit,
            before_message_id=before_message_id,
            before_sequence=before_sequence,
            expected_generation_id=expected_generation_id,
            excluded_roles=excluded_roles,
            complete_run_segment=complete_run_segment,
            complete_runs=complete_runs,
            child_limit=child_limit,
            live_run_id=live_run_id,
            include_command_statuses=include_command_statuses,
            after=after_cursor,
            skip_unchanged=skip_unchanged,
            include_inherited=include_inherited,
            include_summary_state=include_summary_state,
        )

    def status_snapshot(self) -> SessionStatusSnapshot:
        first_message_at, user_count, latest_usage, usage, context = self._store.status_snapshot(
            self.address
        )
        return SessionStatusSnapshot(
            first_message_at=first_message_at,
            user_message_count=user_count,
            latest_assistant_usage=latest_usage,
            session_usage=usage,
            context_messages=tuple(context),
        )

    async def status_snapshot_async(self) -> SessionStatusSnapshot:
        return await self._store.run_async(self.status_snapshot)

    def run_records(
        self, expected_generation_id: str | None = None
    ) -> tuple[SessionRunRecord, ...]:
        """Read the Runs this Session admitted itself, in start order.

        Raises ``SessionNotFoundError`` when the Session is gone or, with
        *expected_generation_id*, when another generation is live.
        """
        return self._store.run_records(self.address, expected_generation_id)

    def tool_invocations_since(
        self, after_revision: int = 0, *, expected_generation_id: str | None = None
    ) -> SessionToolInvocationBatch:
        """Read changed own Tool lifecycle facts, including starts without Results."""
        return self._store.execution.tool_invocations_since(
            self.address, after_revision, expected_generation_id=expected_generation_id
        )

    async def start_tool_invocation_async(self, *, call_id: str, name: str, started_at: str) -> int:
        run_id = self._require_run_id("A Tool invocation")
        return await self._store.execution.start_tool_invocation(
            self.address,
            run_id,
            self.generation_id,
            call_id=call_id,
            name=name,
            started_at=started_at,
        )

    def reflection_runs(self) -> list[JsonObject]:
        return self._store.reflection_runs(self.address, self.generation_id)

    async def load_run_messages_async(self, run_id: str) -> list[ChatMessage]:
        """Load one Run's messages from this Session generation."""
        return await self._store.run_async(
            self._store.run_messages,
            self.address,
            run_id,
            expected_generation_id=self.generation_id,
        )

    async def load_run_page_async(
        self, run_id: str, *, child_limit: int | None = None, before_child: str | None = None
    ) -> SessionMessagePage:
        """Load a Run with the same positions and editable occurrences as a History page."""
        return await self._store.run_async(
            self._store.run_page,
            self.address,
            run_id,
            expected_generation_id=self.generation_id,
            child_limit=child_limit,
            before_child=before_child,
        )

    async def load_run_tool_call_async(self, run_id: str, tool_id: str) -> JsonObject | None:
        """Read one Tool timeline row's full call from this Session generation."""
        return await self._store.run_async(
            self._store.run_tool_call,
            self.address,
            run_id,
            tool_id,
            expected_generation_id=self.generation_id,
        )

    def find_run_summary(
        self,
        *,
        run_id: str | None = None,
        work_id: str | None = None,
    ) -> ChatMessage | None:
        return self._store.run_summary(self.address, run_id=run_id, work_id=work_id)

    def load_run_result(
        self,
        *,
        run_id: str | None = None,
        work_id: str | None = None,
        require_latest: bool = False,
    ) -> SessionRunResult | None:
        """Read a finished Run in this Session generation."""
        return self._store.run_result(
            self.address,
            run_id=run_id,
            work_id=work_id,
            require_latest=require_latest,
            expected_generation_id=self.generation_id,
        )

    async def load_run_result_async(
        self,
        *,
        run_id: str | None = None,
        work_id: str | None = None,
        require_latest: bool = False,
    ) -> SessionRunResult | None:
        return await self._store.run_async(
            lambda: self.load_run_result(
                run_id=run_id, work_id=work_id, require_latest=require_latest
            )
        )

    def load_since(self, cursor: SessionReadCursor | None = None) -> SessionReadBatch | None:
        return self._store.messages_since(self.address, cursor)

    async def load_since_async(
        self, cursor: SessionReadCursor | None = None
    ) -> SessionReadBatch | None:
        return await self._store.run_async(self.load_since, cursor)

    async def load_run_history_async(self, *, full: bool = False) -> SessionRunHistory:
        """Read a cold Run snapshot, including the entire current view for an edit."""
        return await self._store.run_async(
            self._store.run_history, self.address, self.generation_id, full=full
        )

    def delete(self) -> None:
        self._store.delete(self.address, expected_generation_id=self.generation_id)
