"""Canonical execution storage within the Session database.

Run admission, completion, durable drafts and owner-bound deliveries share this
transactional boundary. History and metadata remain in SessionStore; the public
Session service chooses which operation to admit, and no second database or
transaction is introduced here.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING

from core.sessions import (
    _store_accessor_inputs,
    _store_auto_resume,
    _store_commands,
    _store_continuation,
    _store_extension_results,
    _store_external_notes,
    _store_history,
    _store_owned,
    _store_runs,
    _store_tool_invocations,
)
from core.sessions._archive_types import ArchiveEntryRef
from core.sessions._types import (
    AccessorInputRecord,
    AutoResumeRecoverySnapshot,
    JsonObject,
    OwnedRunRecord,
    RecoveredRun,
    RunRetryCandidate,
    SessionToolInvocationBatch,
    SubagentAnswerHandoff,
)
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage
    from core.runs import RunContinuationSource
    from core.sessions._types import (
        BootstrapRunReceipt,
        DeliveryReceipt,
        DeliveryReceiptFields,
        OwnedSessionSummary,
        SessionAddress,
        SessionReadBatch,
        SessionReadCursor,
        SessionRunAdmission,
        SessionRunCompletion,
        TemporarySessionBinding,
        ToolResultFacts,
    )
    from core.sessions.store import SessionStore

# Transcripts may wait for another writer.
TRANSCRIPT_WRITE_PATIENCE_S = 60.0


class SessionExecutionStore:
    """Run state and durable execution delivery, on the owning store's transactions."""

    def __init__(self, store: SessionStore) -> None:
        self._store = store
        self._tool_starts: dict[
            tuple[asyncio.AbstractEventLoop, SessionAddress, str, str | None],
            tuple[list[tuple[str, str, str]], asyncio.Task[list[int | Exception]]],
        ] = {}

    def accept_accessor_input(
        self,
        address: SessionAddress,
        input_id: str,
        *,
        request_hash: str,
        payload: JsonObject,
        queue_id: str,
        expected_generation_id: str | None,
        attachment_ids: Sequence[str],
        fallback_input: ChatMessage | None,
        fallback_notes: Sequence[ChatMessage],
        source: SessionAddress | None = None,
        expected_source_generation_id: str | None = None,
    ) -> tuple[AccessorInputRecord, bool]:
        row, created = self._store._execute_write(
            lambda connection: _store_accessor_inputs.accept(
                connection,
                address,
                input_id,
                request_hash=request_hash,
                payload=payload,
                queue_id=queue_id,
                expected_generation_id=expected_generation_id,
                attachment_ids=attachment_ids,
                fallback_input=fallback_input,
                fallback_notes=fallback_notes,
                source=source,
                expected_source_generation_id=expected_source_generation_id,
            )
        )
        return _store_accessor_inputs.decode(row), created

    def lookup_accessor_input(
        self, input_id: str, *, request_hash: str | None = None
    ) -> AccessorInputRecord | None:
        row = self._store._read(
            lambda connection: _store_accessor_inputs.lookup(
                connection, input_id, request_hash=request_hash
            )
        )
        return None if row is None else _store_accessor_inputs.decode(row)

    def program_task_progress(self, automation_id: str) -> tuple[bool, str | None, str | None]:
        """Open receipts and the latest settled Run, in one database snapshot."""

        def read(connection: sqlite3.Connection) -> tuple[bool, str | None, str | None]:
            # Auto-Resume continues the fire but leaves the program's receipt
            # on its original Run. Follow only those chains in the same Session
            # generation, excluding manual retries and scheduled follow-ups.
            row = connection.execute(
                "WITH RECURSIVE scheduled AS MATERIALIZED ("
                " SELECT r.run_key, r.session_key, r.run_id, r.status, r.completed_at,"
                " r.auto_resume_of"
                " FROM run_notifications n JOIN runs r ON r.run_key = n.run_key"
                " WHERE n.schedule_id = ? AND r.run_kind = 'cron'"
                "), started AS ("
                " SELECT s.run_key, s.session_key, s.run_id, s.status, s.completed_at"
                " FROM scheduled s"
                " JOIN session_accessor_inputs i ON i.run_key = s.run_key"
                " UNION ALL"
                " SELECT s.run_key, s.session_key, s.run_id, s.status, s.completed_at"
                " FROM scheduled s JOIN started p ON s.session_key = p.session_key"
                " AND s.auto_resume_of = p.run_id AND s.run_key > p.run_key"
                "), latest AS ("
                " SELECT run_id, status FROM started WHERE status != 'running'"
                " ORDER BY completed_at DESC, run_key DESC LIMIT 1"
                ") SELECT EXISTS(SELECT 1 FROM started WHERE status = 'running')"
                " OR EXISTS(SELECT 1 FROM session_accessor_inputs i"
                " JOIN session_accessor_input_payloads p USING(input_key)"
                " JOIN sessions s USING(session_key)"
                " WHERE i.state = 'queued' AND s.state = 'live'"
                " AND json_extract(p.payload_json, '$.automation_id') = ?),"
                " (SELECT run_id FROM latest), (SELECT status FROM latest)",
                (automation_id, automation_id),
            ).fetchone()
            return bool(row[0]), row[1], row[2]

        return self._store._read(read)

    def queued_accessor_inputs(self) -> tuple[AccessorInputRecord, ...]:
        rows = self._store._read(_store_accessor_inputs.queued)
        return tuple(_store_accessor_inputs.decode(row) for row in rows)

    def recover_accessor_inputs[T](
        self, prepare: Callable[[AccessorInputRecord], T]
    ) -> list[tuple[AccessorInputRecord, T]]:
        return self._store._execute_write(
            lambda conn: _store_accessor_inputs.recover(conn, prepare)
        )

    def update_accessor_input(
        self,
        address: SessionAddress,
        input_id: str,
        *,
        payload_patch: JsonObject,
        attachment_ids: Sequence[str] | None,
        fallback_input: ChatMessage | None,
        fallback_notes: Sequence[ChatMessage] | None,
    ) -> AccessorInputRecord:
        row = self._store._execute_write(
            lambda connection: _store_accessor_inputs.update(
                connection,
                address,
                input_id,
                payload_patch=payload_patch,
                attachment_ids=attachment_ids,
                fallback_input=fallback_input,
                fallback_notes=fallback_notes,
            )
        )
        return _store_accessor_inputs.decode(row)

    def remove_accessor_input(
        self, address: SessionAddress, input_id: str, *, admission_failed: bool = False
    ) -> bool:
        return self._store._execute_write(
            lambda connection: _store_accessor_inputs.remove(
                connection, address, input_id, admission_failed=admission_failed
            )
        )

    def continuation_source(
        self, address: SessionAddress, generation_id: str, run_id: str
    ) -> RunContinuationSource:
        return self._store._read(
            lambda connection: _store_continuation.read(connection, address, generation_id, run_id)
        )

    def admit_run(self, address: SessionAddress, admission: SessionRunAdmission) -> list[str]:
        """Admit one Run and return the earlier Run ids its input marked read."""
        return self._store._execute_write(
            lambda connection: _store_runs.admit_run(connection, address, admission)
        )

    def finish_run(self, address: SessionAddress, completion: SessionRunCompletion) -> JsonObject:
        return self._store._execute_write(
            lambda connection: _store_runs.finish_run(connection, address, completion),
            patience_s=TRANSCRIPT_WRITE_PATIENCE_S,
        )

    def record_run_changes(
        self,
        address: SessionAddress,
        run_id: str,
        change_stats: JsonObject,
        *,
        expected_generation_id: str | None = None,
    ) -> None:
        """Store a running Run's change statistics so far; its completion replaces them."""
        self._store._execute_write(
            lambda connection: _store_runs.record_run_changes(
                connection, address, run_id, change_stats, expected_generation_id
            )
        )

    def record_approval_wait(
        self,
        address: SessionAddress,
        run_id: str,
        request_id: str,
        wait: JsonObject | None,
        *,
        expected_generation_id: str | None = None,
    ) -> None:
        self._store._execute_write(
            lambda connection: _store_runs.record_approval_wait(
                connection, address, run_id, request_id, wait, expected_generation_id
            )
        )

    def record_refused_approval(
        self,
        address: SessionAddress,
        run_id: str,
        refused: JsonObject,
        *,
        expected_generation_id: str | None = None,
    ) -> None:
        self._store._execute_write(
            lambda connection: _store_runs.record_refused_approval(
                connection, address, run_id, refused, expected_generation_id
            )
        )

    async def start_tool_invocation(
        self,
        address: SessionAddress,
        run_id: str,
        expected_generation_id: str | None,
        *,
        call_id: str,
        name: str,
        started_at: str,
    ) -> int:
        # Each loop owns its batch until the next turn. Parallel dispatches await
        # the same durable commit before they publish or enter their handlers.
        loop = asyncio.get_running_loop()
        key = (loop, address, run_id, expected_generation_id)
        pending = self._tool_starts.get(key)
        if pending is None:
            calls: list[tuple[str, str, str]] = []

            async def commit() -> list[int | Exception]:
                del self._tool_starts[key]
                return await self._store.write_async(
                    self._store._execute_write,
                    lambda connection: _store_tool_invocations.start_many(
                        connection, address, run_id, calls, expected_generation_id
                    ),
                )

            task = loop.create_task(commit(), name="session-tool-starts", eager_start=False)
            self._tool_starts[key] = calls, task
        else:
            calls, task = pending
        index = len(calls)
        calls.append((call_id, name, started_at))
        result = (await settle_before_cancelling(task))[index]
        if isinstance(result, Exception):
            raise result
        return result

    def tool_invocations_since(
        self,
        address: SessionAddress,
        after_revision: int = 0,
        *,
        expected_generation_id: str | None = None,
    ) -> SessionToolInvocationBatch:
        return self._store._read(
            lambda connection: _store_tool_invocations.read_since(
                connection, address, after_revision, expected_generation_id
            )
        )

    def append_stream_draft(
        self,
        address: SessionAddress,
        run_id: str,
        *,
        expected_generation_id: str | None = None,
        model: str,
        reasoning_delta: str,
        content_delta: str,
        tool_calls: Sequence[JsonObject] = (),
    ) -> None:
        """Append streamed output of a running Run's current Model step to its draft."""
        self._store._execute_write(
            lambda connection: _store_runs.append_stream_draft(
                connection,
                address,
                run_id,
                expected_generation_id,
                model=model,
                reasoning_delta=reasoning_delta,
                content_delta=content_delta,
                tool_calls=tool_calls,
            )
        )

    def discard_stream_draft(
        self, address: SessionAddress, run_id: str, *, expected_generation_id: str | None = None
    ) -> None:
        """Delete a running Run's stream draft, whose Model step starts over."""
        self._store._execute_write(
            lambda connection: _store_runs.discard_stream_draft(
                connection, address, run_id, expected_generation_id
            )
        )

    def recover_interrupted_runs(self) -> tuple[RecoveredRun, ...]:
        return self._store._execute_write(_store_runs.recover_interrupted_runs)

    def bootstrap_run_receipt(self, work_id: str) -> BootstrapRunReceipt | None:
        return self._store._read(
            lambda connection: _store_runs.bootstrap_run_receipt(connection, work_id)
        )

    def create_bound_temporary_session(
        self,
        address: SessionAddress,
        *,
        owner_name: str,
        group_id: str,
        participant_id: str,
        config: JsonObject,
    ) -> str:
        return self._store._execute_write(
            lambda connection: _store_owned.create_bound_temporary_session(
                connection,
                address,
                owner_name=owner_name,
                group_id=group_id,
                participant_id=participant_id,
                config=config,
            )
        )

    def temporary_binding(self, address: SessionAddress) -> TemporarySessionBinding | None:
        return self._store._read_decoded(
            lambda connection: _store_owned.temporary_binding(connection, address)
        )

    def input_target(
        self, address: SessionAddress, expected_generation_id: str | None
    ) -> tuple[str, TemporarySessionBinding | None]:
        return self._store._read_decoded(
            lambda connection: _store_owned.input_target(
                connection, address, expected_generation_id=expected_generation_id
            )
        )

    def temporary_profile_references(self, name: str) -> list[str]:
        return self._store._read(
            lambda connection: [
                f"{owner} Session {session_id}"
                for owner, session_id in connection.execute(
                    "SELECT b.owner_name, s.session_id FROM temporary_session_bindings b "
                    "JOIN sessions s ON s.session_key = b.session_key WHERE s.state = 'live' "
                    "AND ? IN (json_extract(b.config_json, '$.permission_profile'), "
                    "json_extract(b.config_json, '$.permission_ceiling_profile')) "
                    "ORDER BY b.owner_name, s.session_id",
                    (name,),
                )
            ]
        )

    def temporary_agent_binding(
        self, project_id: str | None, agent_id: str
    ) -> TemporarySessionBinding | None:
        return self._store._read_decoded(
            lambda connection: _store_owned.temporary_agent_binding(
                connection, project_id, agent_id
            )
        )

    def temporary_binding_by_participant(
        self, *, owner_name: str, group_id: str, participant_id: str
    ) -> TemporarySessionBinding | None:
        return self._store._read_decoded(
            lambda connection: _store_owned.temporary_binding_by_participant(
                connection, owner_name=owner_name, group_id=group_id, participant_id=participant_id
            )
        )

    def delete_temporary_group(self, *, owner_name: str, group_id: str) -> int:
        return self._store._execute_write(
            lambda connection: _store_owned.delete_temporary_group(
                connection, owner_name=owner_name, group_id=group_id
            )
        )

    def archive_temporary_group(
        self, *, owner_name: str, group_id: str, reason: str
    ) -> tuple[int, ArchiveEntryRef | None]:
        return self._store._execute_write(
            lambda connection: _store_owned.archive_temporary_group(
                connection, owner_name=owner_name, group_id=group_id, reason=reason
            )
        )

    def temporary_groups(self, *, owner_name: str, after: str = "", limit: int = 100) -> list[str]:
        return self._store._read(
            lambda connection: _store_owned.temporary_groups(
                connection, owner_name=owner_name, after=after, limit=limit
            )
        )

    def temporary_owners(self) -> list[str]:
        return self._store._read(_store_owned.temporary_owners)

    def temporary_bindings(
        self,
        *,
        owner_name: str,
        group_id: str,
        after: str = "",
        limit: int = 100,
    ) -> list[TemporarySessionBinding]:
        return self._store._read_decoded(
            lambda connection: _store_owned.temporary_bindings(
                connection, owner_name=owner_name, group_id=group_id, after=after, limit=limit
            )
        )

    def set_temporary_group_title(
        self, *, owner_name: str, group_id: str, title: str, expected_revision: str | None = None
    ) -> str | None:
        return self._store._execute_write(
            lambda connection: _store_owned.set_temporary_group_title(
                connection,
                owner_name=owner_name,
                group_id=group_id,
                title=title,
                expected_revision=expected_revision,
            )
        )

    def temporary_group_titles(
        self, *, owner_name: str, group_ids: Sequence[str]
    ) -> dict[str, str]:
        return self._store._read(
            lambda connection: _store_owned.temporary_group_titles(
                connection, owner_name=owner_name, group_ids=group_ids
            )
        )

    def statistics_sessions(
        self, *, include_skills: bool, addresses: Sequence[SessionAddress] | None
    ) -> tuple[list[JsonObject], list[OwnedSessionSummary]]:
        return self._store._read_decoded(
            lambda connection: _store_owned.statistics_sessions(
                connection, include_skills=include_skills, addresses=addresses
            )
        )

    def owned_session_summaries(
        self,
        *,
        owner_name: str | None = None,
        group_id: str | None = None,
        metadata_keys: Sequence[str] = (),
    ) -> list[OwnedSessionSummary]:
        return self._store._read_decoded(
            lambda connection: _store_owned.owned_session_summaries(
                connection, owner_name=owner_name, group_id=group_id, metadata_keys=metadata_keys
            )
        )

    def append_messages_with_receipts(
        self,
        address: SessionAddress,
        *,
        generation_id: str,
        owner_name: str,
        messages: Sequence[ChatMessage],
        receipts: Sequence[DeliveryReceiptFields],
        deduplicate_carrier: bool = False,
        run_id: str | None = None,
        assistant_message_id: str | None = None,
        tool_results: Mapping[str, ToolResultFacts] | None = None,
        since: SessionReadCursor | None = None,
    ) -> SessionReadBatch | None:
        """Receipt-carrying variant of :meth:`append_messages` with the same options."""
        tool_results = self._store._seal_tool_results(tool_results)

        def _fn(connection: sqlite3.Connection) -> _store_history.HistoryDelta | None:
            _store_owned.append_messages_with_receipts(
                connection,
                address,
                generation_id=generation_id,
                owner_name=owner_name,
                messages=messages,
                receipts=receipts,
                deduplicate_carrier=deduplicate_carrier,
                run_id=run_id,
                assistant_message_id=assistant_message_id,
                tool_results=tool_results,
            )
            return self._store._select_since(connection, address, since)

        delta = self._store._execute_write(_fn, patience_s=TRANSCRIPT_WRITE_PATIENCE_S)
        return None if delta is None else _store_history.read_batch(delta)

    def unadmitted_carriers(self, owner_name: str, group_id: str) -> dict[str, list[str]]:
        return self._store._read(
            lambda connection: _store_owned.unadmitted_carriers(connection, owner_name, group_id)
        )

    def delivery_receipt(
        self, address: SessionAddress, *, generation_id: str, owner_name: str, receipt_id: str
    ) -> DeliveryReceipt | None:
        return self._store._read(
            lambda connection: _store_owned.delivery_receipt(
                connection,
                address,
                generation_id=generation_id,
                owner_name=owner_name,
                receipt_id=receipt_id,
            )
        )

    def owned_runs(
        self,
        *,
        owner_name: str,
        group_id: str,
        participant_id: str | None = None,
        after: int = 0,
        limit: int = 100,
    ) -> list[OwnedRunRecord]:
        return self._store._read(
            lambda connection: _store_owned.owned_runs(
                connection,
                owner_name=owner_name,
                group_id=group_id,
                participant_id=participant_id,
                after=after,
                limit=limit,
            )
        )

    def owned_runs_by_id(
        self, *, owner_name: str, group_id: str, run_ids: Sequence[str]
    ) -> dict[str, OwnedRunRecord]:
        return self._store._read(
            lambda connection: _store_owned.owned_runs_by_id(
                connection, owner_name=owner_name, group_id=group_id, run_ids=run_ids
            )
        )

    def owned_run_by_input(self, address: SessionAddress, input_id: str) -> OwnedRunRecord | None:
        return self._store._read(
            lambda connection: _store_owned.owned_run_by_input(connection, address, input_id)
        )

    def retry_candidate(
        self, address: SessionAddress, generation_id: str
    ) -> RunRetryCandidate | None:
        def read(connection: sqlite3.Connection) -> RunRetryCandidate | None:
            state, _ = _store_history.current_view(
                connection, address, expected_generation_id=generation_id
            )
            return _store_auto_resume.retry_candidate(connection, address, state["session_key"])

        return self._store._read(read)

    def pending_subagent_answers(self) -> list[SubagentAnswerHandoff]:
        from core.sessions._types import SessionAddress

        def read(connection: sqlite3.Connection) -> list[SubagentAnswerHandoff]:
            rows = connection.execute(
                "SELECT c.project_id, c.agent_id, c.session_id, c.generation_id, "
                "r.run_id, r.run_kind, r.status, r.completion_reason, "
                "EXISTS (SELECT 1 FROM runs successor WHERE successor.session_key = r.session_key "
                "AND successor.start_seq > r.start_seq AND successor.inherited = 0 "
                "AND successor.auto_resume_of = r.run_id) AS resumed, "
                "p.generation_id AS parent_generation FROM "
                "subagent_answer_handoffs h JOIN runs r ON r.run_key = h.run_key "
                "JOIN sessions c ON c.session_key = r.session_key "
                "JOIN sessions p ON p.session_key = h.parent_key "
                "WHERE c.state = 'live' AND p.state = 'live' "
                "AND c.subagent_parent_generation_id = p.generation_id ORDER BY h.run_key"
            )
            return [
                SubagentAnswerHandoff(
                    SessionAddress(row["project_id"] or None, row["agent_id"], row["session_id"]),
                    row["generation_id"],
                    row["run_id"],
                    row["run_kind"],
                    row["parent_generation"],
                    status=row["status"],
                    completion_reason=row["completion_reason"],
                    resumed=bool(row["resumed"]),
                )
                for row in rows
            ]

        return self._store._read(read)

    def discard_subagent_answer(self, generation_id: str, run_id: str) -> None:
        self._store._execute_write(
            lambda connection: connection.execute(
                "DELETE FROM subagent_answer_handoffs WHERE run_key IN "
                "(SELECT r.run_key FROM runs r JOIN sessions c ON c.session_key = r.session_key "
                "WHERE c.generation_id = ? AND r.run_id = ?)",
                (generation_id, run_id),
            )
        )

    def append_notes_once(
        self,
        address: SessionAddress,
        delivery_id: str,
        notes: Sequence[str],
        *,
        generation_id: str,
        completion_receipts: tuple[str, ...] = (),
    ) -> None:
        self._store._execute_write(
            lambda connection: _store_external_notes.append_notes_once(
                connection,
                address,
                delivery_id,
                notes,
                generation_id=generation_id,
                completion_receipts=completion_receipts,
            ),
            patience_s=TRANSCRIPT_WRITE_PATIENCE_S,
        )

    def background_command_put(
        self,
        address: SessionAddress,
        command_id: str,
        origin_run_id: str,
        checkpoint: JsonObject,
        *,
        generation_id: str,
    ) -> None:
        # A newly created encryption key must be durable before the database
        # transaction starts (the snapshot freeze owns the opposite lock order).
        secrets = self._store._secrets
        if secrets.status().state == "absent":
            secrets.update(lambda transaction: transaction.ensure_created())
        self._store._execute_write(
            lambda connection: _store_commands.put(
                connection,
                address,
                command_id,
                origin_run_id,
                checkpoint,
                generation_id=generation_id,
                secrets=secrets,
            )
        )

    def background_command_read(self) -> list[JsonObject]:
        return self._store._read(
            lambda connection: _store_commands.read(connection, secrets=self._store._secrets)
        )

    def background_command_delete(self, command_id: str) -> None:
        self._store._execute_write(
            lambda connection: _store_commands.delete(connection, command_id)
        )

    def background_command_delivered(self, command_id: str, body: str) -> bool:
        return self._store._read(
            lambda connection: _store_commands.delivered(connection, command_id, body)
        )

    def open_terminal_put(
        self,
        address: SessionAddress,
        *,
        terminal_id: str,
        call_name: str,
        program: str,
        computer_id: str,
        started_at: str,
    ) -> None:
        self._store._execute_write(
            lambda connection: _store_auto_resume.open_terminal_put(
                connection,
                address,
                terminal_id=terminal_id,
                call_name=call_name,
                program=program,
                computer_id=computer_id,
                started_at=started_at,
            )
        )

    def open_terminal_delete(self, terminal_id: str) -> None:
        self._store._execute_write(
            lambda connection: _store_auto_resume.open_terminal_delete(connection, terminal_id)
        )

    def claim_auto_resume_candidates(
        self,
        *,
        enabled: bool,
        max_age_seconds: float,
        now_iso: str | None = None,
    ) -> AutoResumeRecoverySnapshot:
        return self._store._execute_write(
            lambda connection: _store_auto_resume.claim_auto_resume_candidates(
                connection,
                enabled=enabled,
                max_age_seconds=max_age_seconds,
                now_iso=now_iso,
            )
        )

    def capture_tool_receipt(
        self,
        address: SessionAddress,
        *,
        owner_name: str,
        run_id: str,
        tool_call_id: str,
        tool_name: str,
        execution_owner: JsonObject | None,
        deferred: bool = False,
    ) -> str | None:
        return self._store._execute_write(
            lambda connection: _store_extension_results.capture_tool_receipt(
                connection,
                address,
                owner_name=owner_name,
                run_id=run_id,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                execution_owner=execution_owner,
                deferred=deferred,
            )
        )

    def resolve_tool_receipt(self, receipt_id: str, *, owner_name: str) -> JsonObject | None:
        return self._store._read(
            lambda connection: _store_extension_results.resolve_tool_receipt(
                connection, receipt_id, owner_name=owner_name
            )
        )

    def deliver_tool_outcome(
        self, receipt_id: str, content: str, *, owner_name: str, protected_content: str
    ) -> bool:
        return self._store._execute_write(
            lambda connection: _store_extension_results.deliver_tool_outcome(
                connection,
                receipt_id,
                content,
                owner_name=owner_name,
                protected_content=protected_content,
            ),
            patience_s=TRANSCRIPT_WRITE_PATIENCE_S,
        )

    def prepare_tool_outcome(
        self, receipt_id: str, content: str, *, owner_name: str
    ) -> JsonObject | None:
        secrets = self._store._secrets
        if secrets.status().state == "absent":
            secrets.update(lambda transaction: transaction.ensure_created())
        fingerprint = secrets.fingerprint(content.encode("utf-8"))
        return self._store._execute_write(
            lambda connection: _store_extension_results.prepare_tool_outcome(
                connection, receipt_id, content, owner_name=owner_name, fingerprint=fingerprint
            )
        )
