"""SessionStore history writes and snapshot reads."""

from __future__ import annotations

import builtins
import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Literal

from core.chat.errors import ChatSessionError
from core.sessions import (
    _store_accessor_inputs,
    _store_context,
    _store_continuation,
    _store_conversation,
    _store_history,
    _store_inspection,
    _store_mutations,
    _store_operations,
    _store_prompts,
    _store_run_history,
    _store_timeline,
    _store_values,
)
from core.sessions._execution_store import TRANSCRIPT_WRITE_PATIENCE_S
from core.sessions._store_transactions import _StoreTransactions
from core.sessions._types import (
    JsonObject,
    SessionAddress,
    SessionChatHistorySnapshot,
    SessionConversationPage,
    SessionMessagePage,
)
from core.utils.surrogates import replace_lone_surrogates

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage
    from core.runs import RunContinuationSource
    from core.sessions._types import (
        PromptEpoch,
        SeenSkillsUpdate,
        SessionReadBatch,
        SessionReadCursor,
        SessionRunHistory,
        SessionRunRecord,
        SessionRunResult,
        SessionToolResultText,
        ToolResultFacts,
    )


class _HistoryTransactions(_StoreTransactions):
    """Commit history operations and reconstruct Messages outside read transactions."""

    def append_messages(
        self,
        address: SessionAddress,
        messages: Sequence[ChatMessage],
        *,
        run_id: str | None = None,
        assistant_message_id: str | None = None,
        tool_results: Mapping[str, ToolResultFacts] | None = None,
        seen_skills: SeenSkillsUpdate | None = None,
        subagent_reply_target: str | None = None,
        since: SessionReadCursor | None = None,
        accessor_input_ids: Sequence[str] = (),
        steering_source: RunContinuationSource | None = None,
        metadata_update: JsonObject | None = None,
        expected_generation_id: str | None = None,
        on_append: Callable[[], None] | None = None,
    ) -> SessionReadBatch | None:
        """Append Messages in one transaction.

        *tool_results* reports each appended Tool Result's outcome by Tool call
        id. *seen_skills* records the Skills a persisted announcement named in
        the same transaction. *subagent_reply_target* selects the destination of
        later answers in a linked Session, atomically with this input.
        *metadata_update* merges partial metadata in the same transaction,
        preserving other fields and applying the usual metadata validation.
        With *since*, the transaction also selects every entry after
        that cursor (this append and any concurrent writer's), so the caller
        needs no follow-up read; ``None`` then means the cursor cannot be
        continued. *on_append* acknowledges a committed append, never a
        replay of an already consumed Steer.
        """

        tool_results = self._seal_tool_results(tool_results)

        def _fn(connection: sqlite3.Connection) -> tuple[_store_history.HistoryDelta | None, bool]:
            if expected_generation_id is not None:
                _store_values._require_live(
                    connection,
                    address,
                    columns="s.generation_id",
                    expected_generation_id=expected_generation_id,
                )
            steering = None
            if not messages and (accessor_input_ids or steering_source is not None):
                raise ChatSessionError("Steered Accessor inputs require transcript messages")
            if accessor_input_ids:
                steering = _store_accessor_inputs.prepare_steering(
                    connection, address, accessor_input_ids, run_id
                )
                if steering is None:
                    return self._select_since(connection, address, since), False
            if subagent_reply_target is not None:
                _store_mutations.record_subagent_reply_target(
                    connection, address, subagent_reply_target
                )
            _store_mutations.append_messages(
                connection,
                address,
                messages,
                run_id=run_id,
                assistant_message_id=assistant_message_id,
                tool_results=tool_results,
            )
            if seen_skills is not None:
                state = _store_values._require_live(connection, address)
                _store_prompts.record_seen_skills(
                    connection, int(state["session_key"]), seen_skills
                )
            if steering_source is not None:
                _store_continuation.steer(connection, address, run_id, steering_source)
            if steering is not None:
                _store_accessor_inputs.commit_steering(connection, steering)
            if metadata_update:
                _store_mutations.mutate_metadata(
                    connection, address, lambda metadata: metadata.update(metadata_update)
                )
            return self._select_since(connection, address, since), bool(messages)

        delta, appended = self._execute_write(_fn, patience_s=TRANSCRIPT_WRITE_PATIENCE_S)
        if appended and on_append is not None:
            on_append()
        return None if delta is None else _store_history.read_batch(delta)

    @staticmethod
    def _select_since(
        connection: sqlite3.Connection,
        address: SessionAddress,
        since: SessionReadCursor | None,
    ) -> _store_history.HistoryDelta | None:
        if since is None:
            return None
        return _store_history.message_rows_since(connection, address, since)

    def commit_compaction(
        self,
        address: SessionAddress,
        checkpoint: ChatMessage,
        *,
        since: SessionReadCursor,
        epoch: PromptEpoch,
        run_id: str | None,
    ) -> SessionReadBatch | None:
        """Commit a Compaction checkpoint and its prompt epoch while *since* is current.

        Returns the entries after *since*, or ``None`` (nothing written) when
        another writer advanced first.
        """
        return self._execute_write(
            lambda connection: _store_operations.commit_compaction(
                connection, address, checkpoint, since=since, epoch=epoch, run_id=run_id
            ),
            patience_s=TRANSCRIPT_WRITE_PATIENCE_S,
        )

    def start_prompt_epoch(
        self,
        address: SessionAddress,
        epoch: PromptEpoch,
        *,
        expected_generation_id: str | None = None,
    ) -> None:
        """Start a prompt epoch without a checkpoint: replace pins and seen Skills.

        Soft compaction uses it (``compaction/soft-compaction.md``); history and
        the prompt-cache affinity id stay unchanged.
        """
        self._execute_write(
            lambda connection: _store_operations.start_prompt_epoch(
                connection, address, epoch, expected_generation_id=expected_generation_id
            ),
            patience_s=TRANSCRIPT_WRITE_PATIENCE_S,
        )

    def apply_edit(
        self,
        address: SessionAddress,
        *,
        target_message_id: str,
        messages: Sequence[ChatMessage],
        run_id: str | None,
        expected_generation_id: str | None = None,
        seen_skills: SeenSkillsUpdate | None = None,
        subagent_reply_target: str | None = None,
    ) -> SessionReadBatch:
        """Replace history from one User message on; see ``_store_operations.apply_edit``.

        *subagent_reply_target* records the answer destination in the same transaction, as in
        :meth:`append_messages`. Returns the Session's complete own audit and
        current view after the edit.
        """

        def _fn(connection: sqlite3.Connection) -> _store_history.HistoryDelta:
            if subagent_reply_target is not None:
                _store_mutations.record_subagent_reply_target(
                    connection, address, subagent_reply_target
                )
            delta = _store_operations.apply_edit(
                connection,
                address,
                expected_generation_id=expected_generation_id,
                target_message_id=target_message_id,
                messages=messages,
                run_id=run_id,
                seen_skills=seen_skills,
            )
            return delta

        delta = self._execute_write(_fn, patience_s=TRANSCRIPT_WRITE_PATIENCE_S)
        return _store_history.read_batch(delta)

    def messages(self, address: SessionAddress) -> list[ChatMessage]:
        """The Session's own audit: every entry it wrote, superseded ones included."""
        return self._read_decoded(lambda connection: _store_history.messages(connection, address))

    def active_messages(self, address: SessionAddress) -> list[ChatMessage]:
        """The Session's current view, inherited history included."""
        return self._read_decoded(
            lambda connection: _store_history.active_messages(connection, address)
        )

    def active_user_message_count(self, address: SessionAddress, *, limit: int) -> int:
        return self._read(
            lambda connection: _store_history.active_user_message_count(
                connection, address, limit=limit
            )
        )

    def title_user_messages(
        self,
        address: SessionAddress,
        before: int | None,
        expected_generation_id: str | None,
    ) -> list[tuple[int, ChatMessage]]:
        return self._read_decoded(
            lambda connection: _store_history.title_user_messages(
                connection, address, before, expected_generation_id
            )
        )

    def tool_result_persisted(
        self, address: SessionAddress, run_id: str, tool_call_id: str
    ) -> bool:
        return self._read(
            lambda connection: _store_history.tool_result_persisted(
                connection, address, run_id, tool_call_id
            )
        )

    def tool_result_payload(
        self, address: SessionAddress, payload_id: str, *, owner_name: str
    ) -> str | None:
        content = self._read(
            lambda connection: _store_history.tool_result_payload(
                connection, address, payload_id, owner_name
            )
        )
        return self._open_tool_payload(content, payload_id, owner_name)

    def tool_result_payload_by_id(self, payload_id: str, *, owner_name: str) -> str | None:
        content = self._read(
            lambda connection: _store_history.tool_result_payload_by_id(
                connection, payload_id, owner_name
            )
        )
        return self._open_tool_payload(content, payload_id, owner_name)

    def _seal_tool_results(
        self, tool_results: Mapping[str, ToolResultFacts] | None
    ) -> Mapping[str, ToolResultFacts] | None:
        """Prepare ordinary and receipt-bearing appends before their transaction."""
        if tool_results:
            tool_results = {
                call_id: replace(
                    facts,
                    payloads=tuple(
                        replace(
                            payload,
                            sealed_payload="sealed:1:"
                            + self._secrets.seal_data(
                                replace_lone_surrogates(payload.payload_json).encode("utf-8"),
                                purpose="session-tool-payload/1",
                                identity=f"{payload.owner_name}\0{payload.payload_id}",
                            ),
                        )
                        for payload in facts.payloads
                    ),
                )
                for call_id, facts in tool_results.items()
            }

        return tool_results

    def _open_tool_payload(
        self, content: str | None, payload_id: str, owner_name: str
    ) -> str | None:
        if content is None or not content.startswith("sealed:1:"):
            return content
        return self._secrets.open_data(
            content.removeprefix("sealed:1:"),
            purpose="session-tool-payload/1",
            identity=f"{owner_name}\0{payload_id}",
        ).decode("utf-8")

    def latest_note(self, address: SessionAddress, *, content_prefix: str) -> ChatMessage | None:
        return self._read_decoded(
            lambda connection: _store_history.latest_note(
                connection, address, content_prefix=content_prefix
            )
        )

    def recent_tool_results(
        self,
        address: SessionAddress,
        expected_generation_id: str | None,
        *,
        started_after: str | None,
        limit: int,
        max_characters: int,
    ) -> Iterator[SessionToolResultText]:
        return self._read_decoded(
            lambda connection: _store_history.recent_tool_results(
                connection,
                address,
                expected_generation_id,
                started_after=started_after,
                limit=limit,
                max_characters=max_characters,
            )
        )

    def current_skill_activation_messages(
        self, address: SessionAddress, expected_generation_id: str | None = None
    ) -> list[ChatMessage]:
        return self._read_decoded(
            lambda connection: _store_history.current_skill_activation_messages(
                connection, address, expected_generation_id
            )
        )

    def messages_since(
        self, address: SessionAddress, cursor: SessionReadCursor | None
    ) -> SessionReadBatch | None:
        delta = self._read(
            lambda connection: _store_history.message_rows_since(connection, address, cursor)
        )
        return None if delta is None else _store_history.read_batch(delta)

    def run_history(
        self, address: SessionAddress, expected_generation_id: str | None, *, full: bool = False
    ) -> SessionRunHistory:
        return self._read_decoded(
            lambda connection: _store_history.run_history(
                connection, address, expected_generation_id, full=full
            )
        )

    def chat_history_snapshot(
        self,
        address: SessionAddress,
        *,
        limit: int | None,
        before_message_id: str | None,
        before_sequence: int | None,
        expected_generation_id: str | None,
        excluded_roles: Sequence[str],
        complete_run_segment: bool,
        include_command_statuses: bool,
        complete_runs: bool = False,
        child_limit: int | None = None,
        live_run_id: str | None = None,
        after: tuple[str, int] | None = None,
        skip_unchanged: bool = False,
        include_inherited: bool = True,
        include_summary_state: bool = True,
    ) -> SessionChatHistorySnapshot:
        return self._read_decoded(
            lambda connection: _store_timeline.chat_history_snapshot(
                connection,
                address,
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
                after=after,
                skip_unchanged=skip_unchanged,
                include_inherited=include_inherited,
                include_summary_state=include_summary_state,
            )
        )

    def status_snapshot(
        self,
        address: SessionAddress,
    ) -> tuple[str | None, int, JsonObject | None, JsonObject, list[ChatMessage]]:
        return self._read_decoded(
            lambda connection: _store_context.status_snapshot(connection, address)
        )

    def running_run_records(self) -> dict[tuple[str, int], list[SessionRunRecord]]:
        return self._read(_store_run_history.running_run_records)

    def latest_finished_run_records(
        self, generation_ids: Sequence[str]
    ) -> dict[str, SessionRunRecord]:
        return self._read(
            lambda connection: _store_run_history.latest_finished_run_records(
                connection, generation_ids
            )
        )

    def run_records(
        self, address: SessionAddress, expected_generation_id: str | None = None
    ) -> tuple[SessionRunRecord, ...]:
        return self._read(
            lambda connection: _store_run_history.run_records(
                connection, address, expected_generation_id
            )
        )

    def reflection_runs(
        self, address: SessionAddress, expected_generation_id: str | None = None
    ) -> list[JsonObject]:
        return self._read(
            lambda connection: _store_run_history.reflection_runs(
                connection, address, expected_generation_id
            )
        )

    def run_messages(
        self, address: SessionAddress, run_id: str, *, expected_generation_id: str | None = None
    ) -> list[ChatMessage]:
        return self._read_decoded(
            lambda connection: _store_run_history.run_messages(
                connection, address, run_id, expected_generation_id=expected_generation_id
            )
        )

    def run_page(
        self,
        address: SessionAddress,
        run_id: str,
        *,
        expected_generation_id: str | None = None,
        child_limit: int | None = None,
        before_child: str | None = None,
    ) -> SessionMessagePage:
        return self._read_decoded(
            lambda connection: _store_timeline.run_page(
                connection,
                address,
                run_id,
                expected_generation_id,
                child_limit=child_limit,
                before_child=before_child,
            )
        )

    def run_tool_call(
        self,
        address: SessionAddress,
        run_id: str,
        tool_id: str,
        *,
        expected_generation_id: str | None = None,
    ) -> JsonObject | None:
        return self._read_decoded(
            lambda connection: _store_run_history.run_tool_call(
                connection, address, run_id, tool_id, expected_generation_id=expected_generation_id
            )
        )

    def run_summary(
        self,
        address: SessionAddress,
        *,
        run_id: str | None = None,
        work_id: str | None = None,
    ) -> ChatMessage | None:
        return self._read_decoded(
            lambda connection: _store_run_history.run_summary(
                connection, address, run_id=run_id, work_id=work_id
            )
        )

    def run_result(
        self,
        address: SessionAddress,
        *,
        run_id: str | None = None,
        work_id: str | None = None,
        require_latest: bool = False,
        expected_generation_id: str | None = None,
    ) -> SessionRunResult | None:
        return self._read_decoded(
            lambda connection: _store_run_history.run_result(
                connection,
                address,
                run_id=run_id,
                work_id=work_id,
                require_latest=require_latest,
                expected_generation_id=expected_generation_id,
            )
        )

    def recall_context(
        self,
        address: SessionAddress,
        message_id: str,
        *,
        expected_generation_id: str | None = None,
        message_index: int | None = None,
        include_source: bool | Literal["status"] = False,
        full_text_bytes: int | None = None,
    ) -> builtins.list[JsonObject]:
        """Return bounded conversation text beside a search anchor."""
        return self._read(
            lambda connection: _store_context.recall_context(
                connection,
                address,
                message_id,
                expected_generation_id=expected_generation_id,
                message_index=message_index,
                include_source=include_source,
                full_text_bytes=full_text_bytes,
            )
        )

    def inspection_page(
        self,
        address: SessionAddress,
        *,
        summary: bool = False,
        limit: int = 20,
        cursor: JsonObject | None = None,
        run_id: str | None = None,
        entry: int | None = None,
        offset: int = 0,
    ) -> JsonObject:
        """Read a bounded transcript or compact activity page in one transaction."""
        return self._read(
            lambda connection: _store_inspection.read(
                connection,
                address,
                summary=summary,
                limit=limit,
                cursor=cursor,
                run_id=run_id,
                entry=entry,
                offset=offset,
            )
        )

    def conversation_page(
        self,
        address: SessionAddress,
        *,
        expected_generation_id: str,
        limit: int = 8,
        before_sequence: int | None = None,
        after_sequence: int | None = None,
        max_text_chars: int = 2000,
        include_peer_messages: bool = True,
        full_text_bytes: int | None = None,
        include_latest_user: bool = True,
    ) -> SessionConversationPage:
        """Return bounded current User/Assistant text with generation checks."""
        return self._read(
            lambda connection: _store_conversation.conversation_page(
                connection,
                address,
                expected_generation_id=expected_generation_id,
                limit=limit,
                before_sequence=before_sequence,
                after_sequence=after_sequence,
                max_text_chars=max_text_chars,
                include_peer_messages=include_peer_messages,
                full_text_bytes=full_text_bytes,
                include_latest_user=include_latest_user,
            )
        )
