"""Session service operations for Accessor inputs, Extension owners and delivery receipts."""

from __future__ import annotations

import builtins
import json
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from core.sessions._execution_store import TRANSCRIPT_WRITE_PATIENCE_S
from core.sessions._types import (
    AccessorInputRecord,
    DeliveryReceipt,
    DeliveryReceiptFields,
    JsonObject,
    OwnedRunRecord,
    OwnedSessionSummary,
    SessionAddress,
    SessionReadBatch,
    SessionReadCursor,
    SubagentAnswerHandoff,
    TemporarySessionBinding,
    ToolResultFacts,
)
from core.sessions.errors import SessionNotFoundError
from core.sessions.store import SessionStore

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage


class _SessionDeliveries:
    """Submit durable deliveries and read receipts on the Session database workers."""

    _store: SessionStore

    async def run_async[Result](
        self, function: Callable[..., Result], *arguments: Any, **keyword_arguments: Any
    ) -> Result:
        """Run blocking work that reads or writes Sessions on the Session database's pool.

        For a caller's own unit of Session work, such as several reads and their
        projection, that has no dedicated ``*_async`` method. A closed Session
        database raises :class:`~core.database.DatabaseUnavailableError`.
        """
        return await self._store.run_async(function, *arguments, **keyword_arguments)

    async def accept_accessor_input_async(
        self,
        address: SessionAddress,
        input_id: str,
        *,
        request_hash: str,
        payload: JsonObject,
        queue_id: str,
        expected_generation_id: str | None = None,
        attachment_ids: Sequence[str] = (),
        fallback_input: ChatMessage | None = None,
        fallback_notes: Sequence[ChatMessage] = (),
        source: SessionAddress | None = None,
        expected_source_generation_id: str | None = None,
    ) -> tuple[AccessorInputRecord, bool]:
        """Commit ordinary input acceptance; exact retries return its original receipt."""
        return await self._store.write_async(
            self._store.execution.accept_accessor_input,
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

    async def lookup_accessor_input_async(
        self, input_id: str, *, request_hash: str | None = None
    ) -> AccessorInputRecord | None:
        """Resolve an input before creating a new Session, including archived receipts."""
        return await self._store.run_async(
            self._store.execution.lookup_accessor_input, input_id, request_hash=request_hash
        )

    async def program_task_progress_async(
        self, automation_id: str
    ) -> tuple[bool, str | None, str | None]:
        """Return open work and the latest terminal Run id and status of a program Automation."""
        return await self._store.run_async(
            self._store.execution.program_task_progress, automation_id
        )

    def queued_accessor_inputs(self) -> tuple[AccessorInputRecord, ...]:
        """Read unclaimed inputs of live generations in acceptance order for restart."""
        return self._store.execution.queued_accessor_inputs()

    async def queued_accessor_inputs_async(self) -> tuple[AccessorInputRecord, ...]:
        return await self._store.run_async(self.queued_accessor_inputs)

    def recover_accessor_inputs[T](
        self, prepare: Callable[[AccessorInputRecord], T]
    ) -> list[tuple[AccessorInputRecord, T]]:
        """Recover executable inputs and hold unreadable receipts in the same transaction."""
        return self._store.execution.recover_accessor_inputs(prepare)

    async def update_accessor_input_async(
        self,
        address: SessionAddress,
        input_id: str,
        *,
        payload_patch: JsonObject,
        attachment_ids: Sequence[str] | None = None,
        fallback_input: ChatMessage | None = None,
        fallback_notes: Sequence[ChatMessage] | None = None,
    ) -> AccessorInputRecord:
        """Edit queued execution context, preserving unknown payload and the request hash."""
        return await self._store.write_async(
            self._store.execution.update_accessor_input,
            address,
            input_id,
            payload_patch=payload_patch,
            attachment_ids=attachment_ids,
            fallback_input=fallback_input,
            fallback_notes=fallback_notes,
        )

    async def remove_accessor_input_async(self, address: SessionAddress, input_id: str) -> bool:
        """Retire queued work while retaining its idempotency receipt."""
        return await self._store.write_async(
            self._store.execution.remove_accessor_input, address, input_id
        )

    async def withdraw_unadmitted_accessor_input(
        self, address: SessionAddress, input_id: str
    ) -> bool:
        """Withdraw failed admission while preserving a pending Takeover's retry."""
        return await self._store.write_async(
            self._store.execution.remove_accessor_input, address, input_id, admission_failed=True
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
        """Persist an opaque command checkpoint bound to its original Session."""
        self._store.execution.background_command_put(
            address, command_id, origin_run_id, checkpoint, generation_id=generation_id
        )

    def background_command_read(self) -> builtins.list[JsonObject]:
        """Read command checkpoints with their current live Session addresses."""
        return self._store.execution.background_command_read()

    def background_command_delete(self, command_id: str) -> None:
        self._store.execution.background_command_delete(command_id)

    def background_command_delivered(self, command_id: str, body: str) -> bool:
        return self._store.execution.background_command_delivered(command_id, body)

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
        """Record a live Agent-attached Terminal for restart recovery notices."""
        self._store.execution.open_terminal_put(
            address,
            terminal_id=terminal_id,
            call_name=call_name,
            program=program,
            computer_id=computer_id,
            started_at=started_at,
        )

    def open_terminal_delete(self, terminal_id: str) -> None:
        """Remove a closed or detached Terminal from restart recovery tracking."""
        self._store.execution.open_terminal_delete(terminal_id)

    async def capture_tool_receipt_async(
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
        """Bind deferred Extension work to its original admitted invocation."""
        return await self._store.write_async(
            self._store.execution.capture_tool_receipt,
            address,
            owner_name=owner_name,
            run_id=run_id,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            execution_owner=execution_owner,
            deferred=deferred,
        )

    async def resolve_tool_receipt_async(
        self,
        receipt_id: str,
        *,
        owner_name: str,
    ) -> JsonObject | None:
        return await self.run_async(
            self._store.execution.resolve_tool_receipt,
            receipt_id,
            owner_name=owner_name,
        )

    async def deliver_tool_outcome_async(
        self,
        receipt_id: str,
        content: str,
        *,
        owner_name: str,
        protected_content: str,
    ) -> bool:
        """Persist a late Extension outcome once, without rerunning the invocation."""
        return await self._store.write_async(
            self._store.execution.deliver_tool_outcome,
            receipt_id,
            content,
            owner_name=owner_name,
            protected_content=protected_content,
            patience_s=TRANSCRIPT_WRITE_PATIENCE_S,
        )

    async def prepare_tool_outcome_async(
        self, receipt_id: str, content: str, *, owner_name: str
    ) -> JsonObject | None:
        """Reserve a background outcome and check whether its Note already landed."""
        return await self.run_async(
            self._store.execution.prepare_tool_outcome,
            receipt_id,
            content,
            owner_name=owner_name,
        )

    def pending_subagent_answers(self) -> builtins.list[SubagentAnswerHandoff]:
        """Completed Parent-directed work awaiting acknowledgement; addresses follow moves."""
        return self._store.execution.pending_subagent_answers()

    def discard_subagent_answer(self, generation_id: str, run_id: str) -> None:
        self._store.execution.discard_subagent_answer(generation_id, run_id)

    def append_notes_once(
        self,
        address: SessionAddress,
        delivery_id: str,
        notes: Sequence[str],
        *,
        generation_id: str,
        completion_receipts: tuple[str, ...] = (),
    ) -> None:
        """Persist a complete external Note delivery once for its original generation."""
        self._store.execution.append_notes_once(
            address,
            delivery_id,
            notes,
            generation_id=generation_id,
            completion_receipts=completion_receipts,
        )

    def temporary_binding(self, address: SessionAddress) -> TemporarySessionBinding | None:
        return self._store.execution.temporary_binding(address)

    def temporary_profile_references(self, name: str) -> builtins.list[str]:
        """The live owner-managed Sessions that still resolve this named profile."""
        return self._store.execution.temporary_profile_references(name)

    def temporary_agent_binding(
        self, project_id: str | None, agent_id: str
    ) -> TemporarySessionBinding | None:
        """Return the live binding of the temporary Agent *agent_id*, or ``None``.

        Every Session under a temporary Agent's id runs as that Agent: its bound
        Session and the child Sessions it delegated to itself, which have no
        binding of their own. Bindings that share an id name no single Agent.
        """
        return self._store.execution.temporary_agent_binding(project_id, agent_id)

    def temporary_binding_by_participant(
        self, *, owner_name: str, group_id: str, participant_id: str
    ) -> TemporarySessionBinding | None:
        return self._store.execution.temporary_binding_by_participant(
            owner_name=owner_name, group_id=group_id, participant_id=participant_id
        )

    async def temporary_groups_async(
        self, *, owner_name: str, after: str = "", limit: int = 100
    ) -> builtins.list[str]:
        """Page the ids of one owner's groups that still have live bound Sessions."""
        return await self._store.run_async(
            lambda: self._store.execution.temporary_groups(
                owner_name=owner_name, after=after, limit=limit
            )
        )

    async def temporary_owners_async(self) -> builtins.list[str]:
        """Return the names of every owner that still has live bound Sessions."""
        return await self._store.run_async(self._store.execution.temporary_owners)

    async def temporary_bindings_async(
        self,
        *,
        owner_name: str,
        group_id: str,
        after: str = "",
        limit: int = 100,
    ) -> builtins.list[TemporarySessionBinding]:
        return await self._store.run_async(
            lambda: self._store.execution.temporary_bindings(
                owner_name=owner_name, group_id=group_id, after=after, limit=limit
            )
        )

    def set_temporary_group_title(
        self, *, owner_name: str, group_id: str, title: str, expected_revision: str | None = None
    ) -> str | None:
        """Return the new group title revision, or None if the expected one is gone."""
        return self._store.execution.set_temporary_group_title(
            owner_name=owner_name,
            group_id=group_id,
            title=title,
            expected_revision=expected_revision,
        )

    async def set_temporary_group_title_async(
        self, *, owner_name: str, group_id: str, title: str, expected_revision: str | None = None
    ) -> str | None:
        return await self._store.write_async(
            self.set_temporary_group_title,
            owner_name=owner_name,
            group_id=group_id,
            title=title,
            expected_revision=expected_revision,
        )

    def temporary_group_titles(
        self, *, owner_name: str, group_ids: Sequence[str]
    ) -> dict[str, str]:
        """Return stored display titles for this owner's groups, keyed by group id."""
        return self._store.execution.temporary_group_titles(
            owner_name=owner_name, group_ids=group_ids
        )

    async def temporary_group_titles_async(
        self, *, owner_name: str, group_ids: Sequence[str]
    ) -> dict[str, str]:
        return await self._store.run_async(
            lambda: self.temporary_group_titles(owner_name=owner_name, group_ids=group_ids)
        )

    def list_owned_session_summaries(
        self,
        *,
        owner_name: str | None = None,
        group_id: str | None = None,
        metadata_keys: Sequence[str] = (),
    ) -> builtins.list[OwnedSessionSummary]:
        """Return live owner-managed Sessions in creation order with binding labels.

        Derived projections use this set-oriented read instead of enumerating
        synthetic participant Agent ids. It exposes only display labels and the
        configured Model from the protected binding, never its complete
        configuration. ``group_id`` narrows one owner's group.
        """
        return self._store.execution.owned_session_summaries(
            owner_name=owner_name, group_id=group_id, metadata_keys=metadata_keys
        )

    async def list_owned_session_summaries_async(
        self,
        *,
        owner_name: str | None = None,
        group_id: str | None = None,
        metadata_keys: Sequence[str] = (),
    ) -> builtins.list[OwnedSessionSummary]:
        return await self._store.run_async(
            lambda: self.list_owned_session_summaries(
                owner_name=owner_name, group_id=group_id, metadata_keys=metadata_keys
            )
        )

    async def append_messages_with_receipts_async(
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
        return await self._store.write_async(
            lambda: self.append_messages_with_receipts(
                address,
                generation_id=generation_id,
                owner_name=owner_name,
                messages=messages,
                receipts=receipts,
                deduplicate_carrier=deduplicate_carrier,
                run_id=run_id,
                assistant_message_id=assistant_message_id,
                tool_results=tool_results,
                since=since,
            ),
            patience_s=TRANSCRIPT_WRITE_PATIENCE_S,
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
        """Append owned deliveries; see ``SessionStore.append_messages`` for the options."""
        return self._store.execution.append_messages_with_receipts(
            address,
            generation_id=generation_id,
            owner_name=owner_name,
            messages=messages,
            receipts=receipts,
            deduplicate_carrier=deduplicate_carrier,
            run_id=run_id,
            assistant_message_id=assistant_message_id,
            tool_results=tool_results,
            since=since,
        )

    async def unadmitted_carriers(
        self, owner_name: str, group_id: str
    ) -> dict[str, builtins.list[str]]:
        """Root deliveries without a Run, per participant in carrier order."""
        return await self._store.run_async(
            self._store.execution.unadmitted_carriers, owner_name, group_id
        )

    async def lookup_delivery_receipt(
        self,
        address: SessionAddress,
        generation_id: str,
        owner_name: str,
        receipt_id: str,
    ) -> DeliveryReceipt | None:
        return await self._store.run_async(
            lambda: self._store.execution.delivery_receipt(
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
    ) -> builtins.list[OwnedRunRecord]:
        return self._store.execution.owned_runs(
            owner_name=owner_name,
            group_id=group_id,
            participant_id=participant_id,
            after=after,
            limit=limit,
        )

    async def owned_runs_by_id_async(
        self, *, owner_name: str, group_id: str, run_ids: Sequence[str]
    ) -> dict[str, OwnedRunRecord]:
        """Read exact Run ids' execution records in one owner group (absent ids omitted)."""
        return await self._store.run_async(
            lambda: self._store.execution.owned_runs_by_id(
                owner_name=owner_name, group_id=group_id, run_ids=run_ids
            )
        )

    async def owned_run_by_input_async(
        self, address: SessionAddress, input_id: str
    ) -> OwnedRunRecord | None:
        """Read the execution record admitted for one input of a live Session."""
        return await self._store.run_async(
            self._store.execution.owned_run_by_input, address, input_id
        )

    async def tool_result_persisted_async(
        self, address: SessionAddress, run_id: str, tool_call_id: str
    ) -> bool:
        """Check for a persisted Tool Result in the live Session's own Run."""
        return await self._store.run_async(
            self._store.tool_result_persisted, address, run_id, tool_call_id
        )

    async def tool_result_payload_async(
        self, address: SessionAddress, payload_id: str, *, owner_name: str
    ) -> Any | None:
        """Load one payload *owner_name* attached to a Tool Result the Session's view shows.

        Returns ``None`` when the Session does not exist, the payload belongs to
        another owner, or its Tool Result is not in the current view.
        """
        try:
            payload_json = await self._store.run_async(
                lambda: self._store.tool_result_payload(address, payload_id, owner_name=owner_name)
            )
        except SessionNotFoundError:
            return None
        return None if payload_json is None else json.loads(payload_json)

    async def tool_result_payload_by_id_async(
        self, payload_id: str, *, owner_name: str
    ) -> Any | None:
        """Load payload *payload_id* of *owner_name* from whichever Session keeps it.

        For a holder of a capability over the payload id, such as a widget
        address the server issued; ``None`` once no Session keeps it.
        """
        payload_json = await self._store.run_async(
            lambda: self._store.tool_result_payload_by_id(payload_id, owner_name=owner_name)
        )
        return None if payload_json is None else json.loads(payload_json)
