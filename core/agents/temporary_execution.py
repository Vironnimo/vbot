"""Execution groups of temporary Agents: owner-bound Runs, their admission and release."""

from __future__ import annotations

import asyncio
import builtins
import hashlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from core.agents import _temporary_close, _temporary_inputs
from core.agents._temporary_close import SessionWorkCloser as SessionWorkCloser
from core.agents._temporary_close import release_temporary_group as release_temporary_group
from core.agents.temporary import TemporaryAgentConfig, TemporaryAgentRegistry
from core.chat.messages import ChatMessage
from core.runs import (
    ActiveRunError,
    ChatRunManager,
    Run,
    RunAdmission,
    RunAdmissionBlockedError,
    RunExecutionOwner,
    RunNotFoundError,
)
from core.sessions import (
    DeliveryReceipt,
    OwnedRunRecord,
    SessionAddress,
    SessionChatHistorySnapshot,
    TemporarySessionBinding,
)
from core.sessions.errors import SessionNotFoundError
from core.utils.ids import new_id
from core.utils.logging import get_logger

_LOGGER = get_logger("agents")

type InputPolicy = Callable[
    [
        TemporarySessionBinding,
        RunExecutionOwner,
        Literal["check", "reserve", "release", "admitted"],
        str,
        str | None,
    ],
    Awaitable[str],
]

if TYPE_CHECKING:
    from core.tools.scratch_areas import ScratchAreas


@dataclass(frozen=True)
class TemporaryGroupHandle:
    owner_name: str
    group_id: str
    registration_epoch: str
    epoch: str


@dataclass(frozen=True)
class TemporaryRunInput:
    kind: Literal["initial", "continuation"]
    content: str
    request_id: str


@dataclass(frozen=True)
class TemporaryRunAdmission:
    run_id: str
    status: str
    existing: bool


@dataclass(frozen=True)
class OwnedRunInspection:
    record: OwnedRunRecord
    run: Run | None


class ExecutionResources(Protocol):
    """Group-owned resources closed after every Run of the group has settled.

    Because no owned Run can start more work by then, a resource may release
    its per-group admission state once its own drain completes.
    """

    async def close_execution_group(self, extension: str, group_id: str, epoch: str) -> None: ...
    def has_execution_work(self, owner: RunExecutionOwner) -> bool: ...


@dataclass
class _Group:
    epoch: str = ""
    open: bool = False
    bindings: dict[str, TemporarySessionBinding] = field(default_factory=dict)
    pending: set[asyncio.Future[None]] = field(default_factory=set)
    close_task: asyncio.Task[dict[str, Any]] | None = None
    close_reason: str | None = None
    withdraw_inputs: bool = False
    closing_runs: dict[str, None] = field(default_factory=dict)
    locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    inputs: dict[str, TemporaryRunAdmission] = field(default_factory=dict)
    unpublished: dict[str, tuple[RunExecutionOwner, str, str]] = field(default_factory=dict)
    unadmitted: dict[str, list[str]] = field(default_factory=dict)
    wake: asyncio.Task[None] | None = None
    wake_again: bool = False


class TemporaryExecutionGroups:
    """Owner-bound admission facade for temporary participant Sessions."""

    def __init__(
        self,
        registry: TemporaryAgentRegistry,
        chat: Any,
        is_current: Callable[[Any], bool],
        identity: Any,
        *,
        run_manager: ChatRunManager,
        resources: Sequence[ExecutionResources] = (),
        usage: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
        validate_binding: Callable[[TemporarySessionBinding], Awaitable[None]] | None = None,
        input_policy: InputPolicy | None = None,
        title: Callable[[str, str], Awaitable[str | None]] | None = None,
        close_session_work: SessionWorkCloser | None = None,
        scratch_areas: ScratchAreas | None = None,
    ) -> None:
        self._registry = registry
        self._chat = chat
        self._is_current = is_current
        self._identity = identity
        self._sessions = registry._sessions
        self._manager = run_manager
        self._resources = tuple(resources)
        self._usage = usage
        self._title = title
        self._validate_binding = validate_binding
        self._input_policy = input_policy
        self._close_session_work = close_session_work
        self._scratch_areas = scratch_areas
        self._groups: dict[str, _Group] = {}
        self._lifecycle = asyncio.Lock()
        self._retiring = False

    def _require_current(self) -> None:
        if self._retiring or not self._is_current(self._identity):
            raise RunAdmissionBlockedError(
                "This Session is no longer available. Check its state through its Extension."
            )

    def owns(self, owner: RunExecutionOwner) -> bool:
        state = self._groups.get(owner.group_id)
        return (
            owner.extension == self._identity.name
            and state is not None
            and state.epoch == owner.epoch
        )

    def validate(self, _address: SessionAddress, admission: RunAdmission) -> None:
        owner = admission.owner
        if owner is None:
            return
        state = self._groups.get(owner.group_id)
        binding = None if state is None else state.bindings.get(owner.participant_id)
        if (
            not self.owns(owner)
            or self._retiring
            or not self._is_current(self._identity)
            or state is None
            or not state.open
            or binding is None
            or binding.generation_id != owner.generation_id
        ):
            raise RunAdmissionBlockedError(
                "This Session is no longer available. Check its state through its Extension."
            )

    async def chat_owner(self, binding: TemporarySessionBinding) -> RunExecutionOwner:
        """Check the live participant, its preflight and its owner's current consent."""
        return await _temporary_inputs.chat_owner(self, binding)

    async def reserve_input(
        self, binding: TemporarySessionBinding, owner: RunExecutionOwner, input_id: str
    ) -> Callable[[Run | None], Awaitable[None]] | None:
        """Reserve one start, then transfer it to a committed Run or release it."""
        return await _temporary_inputs.reserve_input(self, binding, owner, input_id)

    async def wake_inputs(self, group_id: str | None = None) -> None:
        """Schedule revalidation without invoking the owner under its own scheduling lock."""
        await _temporary_inputs.wake_inputs(self, group_id)

    async def create(
        self,
        group_id: str,
        participant_id: str,
        config: TemporaryAgentConfig,
        *,
        project_id: str | None = None,
    ) -> TemporarySessionBinding:
        async with self._lifecycle:
            self._require_current()
            state = self._groups.setdefault(group_id, _Group())
            if state.open or state.close_task is not None and not state.close_task.done():
                raise RunAdmissionBlockedError(
                    "This Session is no longer available. Check its state through its Extension."
                )
            binding = await self._sessions.run_async(
                self._registry.create,
                owner_name=self._identity.name,
                group_id=group_id,
                participant_id=participant_id,
                config=config,
                project_id=project_id,
            )
            self._require_current()
            state.bindings[participant_id] = binding
            return binding

    async def list(
        self,
        group_id: str,
        *,
        after: str = "",
        limit: int = 100,
    ) -> list[TemporarySessionBinding]:
        self._require_current()
        bindings = await self._sessions.temporary_bindings_async(
            owner_name=self._identity.name,
            group_id=group_id,
            after=after,
            limit=limit,
        )
        self._require_current()
        self._groups.setdefault(group_id, _Group()).bindings.update(
            (binding.participant_id, binding) for binding in bindings
        )
        return bindings

    async def open_group(self, group_id: str) -> TemporaryGroupHandle:
        async with self._lifecycle:
            self._require_current()
            state = self._groups.setdefault(group_id, _Group())
            if state.close_task is not None:
                await self.close_group(group_id)
                state.close_task = None
                state.close_reason = None
                state.withdraw_inputs = False
                state.closing_runs.clear()
            if not state.open:
                after = ""
                while True:
                    page = await self.list(group_id, after=after, limit=100)
                    if len(page) < 100:
                        break
                    after = page[-1].participant_id
                if not state.bindings:
                    raise RunAdmissionBlockedError(
                        "This Session is no longer available. "
                        "Check its state through its Extension."
                    )
                if any(
                    binding.config.get("app_chat_profile") for binding in state.bindings.values()
                ):
                    raise RunAdmissionBlockedError("App chat Sessions accept input through Chat.")
                if self._validate_binding is not None:
                    for binding in state.bindings.values():
                        await self._validate_binding(binding)
                if self._input_policy is not None:
                    state.unadmitted = await self._sessions.unadmitted_carriers(
                        self._identity.name, group_id
                    )
                self._require_current()
                if state.close_task is not None:
                    raise RunAdmissionBlockedError("This Session closed while reopening.")
                state.epoch = new_id("grp")
                state.open = True
                if self._input_policy is not None:
                    await self.wake_inputs(group_id)
            return TemporaryGroupHandle(
                self._identity.name, group_id, self._identity.epoch, state.epoch
            )

    def _checked_binding(
        self, handle: TemporaryGroupHandle, participant_id: str
    ) -> TemporarySessionBinding:
        if (
            handle.owner_name != self._identity.name
            or handle.registration_epoch != self._identity.epoch
        ):
            raise RunAdmissionBlockedError(
                "This Session is no longer available. Check its state through its Extension."
            )
        state = self._groups.get(handle.group_id)
        binding = None if state is None else state.bindings.get(participant_id)
        if binding is None:
            raise RunAdmissionBlockedError(
                "This Session is no longer available. Check its state through its Extension."
            )
        self.validate(
            binding.address,
            RunAdmission(
                owner=RunExecutionOwner(
                    handle.owner_name,
                    handle.group_id,
                    participant_id,
                    binding.generation_id,
                    handle.epoch,
                )
            ),
        )
        return binding

    async def start(
        self,
        handle: TemporaryGroupHandle,
        participant_id: str,
        input: TemporaryRunInput,
        *,
        completion_receipts: tuple[str, ...] = (),
    ) -> TemporaryRunAdmission:
        binding = self._checked_binding(handle, participant_id)
        if (
            not isinstance(input, TemporaryRunInput)
            or input.kind not in {"initial", "continuation"}
            or not isinstance(input.content, str)
            or (input.kind == "initial" and not input.content.strip())
            or not isinstance(input.request_id, str)
            or not input.request_id
            or len(input.request_id) > 128
        ):
            raise ValueError("invalid temporary Run input")
        state = self._groups[handle.group_id]
        completion = asyncio.get_running_loop().create_future()
        state.pending.add(completion)
        try:
            async with state.locks.setdefault(participant_id, asyncio.Lock()):
                self._checked_binding(handle, participant_id)
                if self._validate_binding is not None:
                    await self._validate_binding(binding)
                    self._checked_binding(handle, participant_id)
                if participant_id in state.unpublished:
                    await _temporary_inputs.publish(
                        self, binding, _temporary_inputs.owner_for_input(self, binding)
                    )
                    self._checked_binding(handle, participant_id)
                input_id = (
                    f"initial:{binding.generation_id}"
                    if input.kind == "initial"
                    else f"continuation:{binding.generation_id}:{input.request_id}"
                )
                digest = hashlib.sha256(input.content.encode("utf-8")).hexdigest()
                receipt = await self._sessions.lookup_delivery_receipt(
                    binding.address,
                    binding.generation_id,
                    handle.owner_name,
                    input_id,
                )
                self._checked_binding(handle, participant_id)
                if receipt is not None and receipt.content_hash != digest:
                    raise RunAdmissionBlockedError(
                        "This Session no longer matches this Run. "
                        "Ask the user to resume it through its Extension."
                    )
                previous = state.inputs.get(input_id)
                if previous is None:
                    previous_record = await self._sessions.owned_run_by_input_async(
                        binding.address, input_id
                    )
                    if previous_record is not None and (
                        previous_record.owner.extension,
                        previous_record.owner.group_id,
                        previous_record.owner.participant_id,
                    ) == (handle.owner_name, handle.group_id, participant_id):
                        previous = TemporaryRunAdmission(
                            previous_record.run_id,
                            previous_record.terminal_status or "interrupted",
                            True,
                        )
                earlier = state.unadmitted.get(participant_id)
                if previous is not None:
                    if receipt is not None and earlier and earlier[0] == input_id:
                        # A cancelled waiter can miss the commit. This exact
                        # delivery and Run still resolve the legacy carrier.
                        earlier.pop(0)
                        if state.open:
                            await self.wake_inputs(handle.group_id)
                    try:
                        status = self._manager.get(previous.run_id).status.value
                    except RunNotFoundError:
                        status = previous.status
                    return TemporaryRunAdmission(previous.run_id, status, True)
                self._checked_binding(handle, participant_id)
                if earlier and (earlier[0] != input_id or receipt is None):
                    raise RunAdmissionBlockedError(
                        "An earlier Session input still needs reconciliation."
                    )
                if (
                    self._manager.active_run(
                        agent_id=binding.address.agent_id,
                        session_id=binding.address.session_id,
                        project_id=binding.address.project_id,
                    )
                    is not None
                ):
                    raise ActiveRunError(
                        "This Session is no longer available. "
                        "Check its state through its Extension."
                    )
                content = await self._chat.mask_user_input(binding.address, input.content)
                message = (
                    ChatMessage.user(content, input_origin="extension")
                    if input.kind == "initial"
                    else ChatMessage.note(content)
                )
                self._checked_binding(handle, participant_id)
                owner = RunExecutionOwner(
                    handle.owner_name,
                    handle.group_id,
                    participant_id,
                    binding.generation_id,
                    handle.epoch,
                )
                run = await self._chat.start_temporary_run(
                    binding,
                    input.content,
                    owner=owner,
                    resume_carrier=bool(earlier),
                    owner_carrier=(
                        replace(message, completion_receipts=completion_receipts),
                        digest,
                        input.kind,
                    ),
                    input_id=input_id,
                )
                try:
                    # The owner learns the Run only once its admission, which
                    # records this owner and input, has committed.
                    await run.wait_admitted()
                except BaseException:
                    await self._manager.cancel(
                        run.id, reason="extension", initiator=f"extension:{self._identity.name}"
                    )
                    raise
                result = TemporaryRunAdmission(run.id, run.status.value, False)
                state.inputs[input_id] = result
                if earlier:
                    earlier.pop(0)
                    if state.open:
                        await self.wake_inputs(handle.group_id)
                return result
        finally:
            completion.set_result(None)
            state.pending.discard(completion)

    async def delete_group(self, group_id: str) -> int:
        """Permanently remove a closed group's bound participant Sessions."""
        return await self._release_group(group_id, delete=True)

    async def archive_group(self, group_id: str) -> int:
        """Archive a closed group's live participant Sessions and keep their history.

        Archived participants leave this owner's listings and can no longer be
        opened or re-created; :meth:`delete_group` still removes them.
        """
        return await self._release_group(group_id, delete=False)

    async def _release_group(self, group_id: str, *, delete: bool) -> int:
        async with self._lifecycle:
            self._require_current()
            state = self._groups.get(group_id)
            if state is not None and state.open:
                raise ValueError("group_not_closed")
            await self.close_group(group_id)
            self._require_current()
            count = await release_temporary_group(
                self._sessions,
                self._manager,
                self._identity.name,
                group_id,
                delete=delete,
                close_session_work=self._close_session_work,
                scratch_areas=self._scratch_areas,
            )
            self._groups.pop(group_id, None)
            return count

    async def groups(self, *, after: str = "", limit: int = 100) -> builtins.list[str]:
        """Page the ids of this owner's groups that still have live participant Sessions."""
        self._require_current()
        group_ids = await self._sessions.temporary_groups_async(
            owner_name=self._identity.name, after=after, limit=limit
        )
        self._require_current()
        return group_ids

    async def close_group(
        self, group_id: str, reason: str = "extension", *, withdraw_inputs: bool = False
    ) -> dict[str, Any]:
        if withdraw_inputs:
            self._require_current()
        state = self._groups.setdefault(group_id, _Group())
        state.open = False
        pending = state.close_task
        upgrade = withdraw_inputs and not state.withdraw_inputs
        state.withdraw_inputs |= withdraw_inputs
        if pending is None or (
            pending.done() and (pending.cancelled() or pending.exception() is not None)
        ):
            if state.close_reason is None:
                state.close_reason = reason
            pending = state.close_task = asyncio.create_task(
                _temporary_close.drain(self, group_id, state, state.close_reason),
                name=f"extension-group-close:{self._identity.name}",
            )
        elif pending.done() and upgrade:
            # The reversible drain finished before this permanent close.
            pending = state.close_task = asyncio.create_task(
                _temporary_close.finish_close(self, group_id, state),
                name=f"extension-group-withdraw:{self._identity.name}",
            )
        while True:
            result = await asyncio.shield(pending)
            # A concurrent permanent close can upgrade a completed pause
            # while open_group is waiting to resume the same generation.
            if state.close_task is None or state.close_task is pending:
                return result
            pending = state.close_task

    async def quiesce(self, reason: str = "extension") -> None:
        self._retiring = True
        for state in self._groups.values():
            state.open = False
        # Wait for protected creation to return before declaring the owner drained.
        async with self._lifecycle:
            group_ids = tuple(self._groups)
        await asyncio.gather(*(self.close_group(group_id, reason) for group_id in group_ids))

    async def continue_completion(
        self,
        address: SessionAddress,
        owner: RunExecutionOwner,
        content: str,
        notice_ids: tuple[str, ...],
        on_persisted: Callable[[], None],
        *,
        expected_session_generation_id: str | None = None,
    ) -> Run:
        """Continue exact lifetime-owned work through the normal admission boundary."""
        self.validate(address, RunAdmission(owner=owner))
        state = self._groups[owner.group_id]
        binding = state.bindings[owner.participant_id]
        request_id = hashlib.sha256("\0".join(sorted(notice_ids)).encode()).hexdigest()
        receipts = tuple(identifier for identifier in notice_ids if identifier.startswith("video:"))
        if address == binding.address:
            if expected_session_generation_id not in (None, binding.generation_id):
                raise SessionNotFoundError("The completion's Session was replaced")
            handle = TemporaryGroupHandle(
                owner.extension, owner.group_id, self._identity.epoch, owner.epoch
            )
            result = await self.start(
                handle,
                owner.participant_id,
                TemporaryRunInput("continuation", content, request_id),
                completion_receipts=receipts,
            )
            on_persisted()
            return self._manager.get(result.run_id)
        return cast(
            Run,
            await self._chat.start_owned_continuation(
                address,
                owner,
                content,
                input_id=f"completion:{request_id}",
                completion_receipts=receipts,
                input_persisted_hook=on_persisted,
                expected_session_generation_id=expected_session_generation_id,
            ),
        )

    def has_descendants(self, group_id: str, participant_id: str, run_id: str, epoch: str) -> bool:
        state = self._groups.get(group_id)
        binding = None if state is None else state.bindings.get(participant_id)
        if binding is None:
            return False
        owner = RunExecutionOwner(
            self._identity.name, group_id, participant_id, binding.generation_id, epoch
        )
        return (
            any(
                run.id != run_id and run.execution_owner == owner
                for run in self._manager.active_runs()
            )
            or any(
                item.admission.owner == owner and item.admission.reserve_start is None
                for _, item in self._manager.all_queued()
            )
            or any(resource.has_execution_work(owner) for resource in self._resources)
        )

    async def owned_run_by_accessor_input(
        self, group_id: str, input_id: str
    ) -> OwnedRunInspection | None:
        """Recover the exact human start even if its admission callback was lost."""
        self._require_current()
        receipt = await self._sessions.lookup_accessor_input_async(input_id)
        self._require_current()
        if (
            receipt is None
            or receipt.state != "started"
            or receipt.run_id is None
            or receipt.owned_chat is None
            or receipt.owned_chat[:2] != (self._identity.name, group_id)
        ):
            return None
        return (await self.owned_runs(group_id, (receipt.run_id,))).get(receipt.run_id)

    async def owned_run(self, group_id: str, run_id: str) -> OwnedRunInspection:
        inspection = (await self.owned_runs(group_id, (run_id,))).get(run_id)
        if inspection is None:
            raise RunNotFoundError(
                "This Session is no longer available. Check its state through its Extension."
            )
        return inspection

    async def owned_runs(
        self, group_id: str, run_ids: Sequence[str]
    ) -> dict[str, OwnedRunInspection]:
        """Inspect exact Runs of one group with one indexed read.

        Ids this owner never recorded in the group are absent from the result.
        """
        self._require_current()
        records = await self._sessions.owned_runs_by_id_async(
            owner_name=self._identity.name, group_id=group_id, run_ids=run_ids
        )
        self._require_current()
        inspections: dict[str, OwnedRunInspection] = {}
        for run_id, record in records.items():
            try:
                run: Run | None = self._manager.get(run_id)
            except RunNotFoundError:
                run = None
            if run is not None and run.execution_owner != record.owner:
                run = None
            inspections[run_id] = OwnedRunInspection(record, run)
        return inspections

    async def inspect(
        self, group_id: str, participant_id: str, query: dict[str, Any]
    ) -> SessionChatHistorySnapshot:
        if (
            set(query) - {"limit", "before", "after"}
            or type(query.get("limit", 50)) is not int
            or not 1 <= query.get("limit", 50) <= 100
        ):
            raise ValueError("invalid temporary history query")
        self._require_current()
        binding = await self._sessions.run_async(
            self._sessions.temporary_binding_by_participant,
            owner_name=self._identity.name,
            group_id=group_id,
            participant_id=participant_id,
        )
        if binding is None:
            raise RunNotFoundError(
                "This Session is no longer available. Check its state through its Extension."
            )

        def read() -> SessionChatHistorySnapshot:
            return self._sessions.get(binding.address).read_chat_history_snapshot(
                limit=query.get("limit", 50),
                before=query.get("before"),
                after=query.get("after"),
                excluded_roles=("note", "history_edit"),
                complete_run_segment=True,
                complete_runs=True,
            )

        result = await self._sessions.run_async(read)
        self._require_current()
        return result

    async def usage(self, group_id: str, query: dict[str, Any]) -> dict[str, Any]:
        """Read the canonical Statistics projection within this registered owner."""
        self._require_current()
        if self._usage is None:
            raise RuntimeError("Extension Statistics are unavailable")
        result = await self._usage(group_id, query)
        self._require_current()
        return result

    async def title_group(self, group_id: str, source_text: str) -> str | None:
        """Name this group from its originating request and return the stored title.

        A local title is stored immediately; the shared title generator may
        replace it before this returns. Group titles are display metadata for
        this owner's page and for Statistics, which keeps showing them after
        the owner is disabled. They never authorize access.
        """
        self._require_current()
        if self._title is None:
            raise RuntimeError("Extension group titles are unavailable")
        return await self._title(group_id, source_text)

    async def group_titles(self, group_ids: Sequence[str]) -> dict[str, str]:
        """Read stored titles of this owner's groups, keyed by group id."""
        self._require_current()
        return await self._sessions.temporary_group_titles_async(
            owner_name=self._identity.name, group_ids=group_ids
        )

    async def delivery_receipt(
        self, address: SessionAddress, generation_id: str, receipt_id: str
    ) -> DeliveryReceipt | None:
        """Read one canonical receipt only within this owner's exact binding."""
        self._require_current()
        binding = await self._sessions.run_async(self._sessions.temporary_binding, address)
        self._require_current()
        if (
            binding is None
            or binding.owner_name != self._identity.name
            or binding.generation_id != generation_id
        ):
            raise RunNotFoundError(
                "This Session is no longer available. Check its state through its Extension."
            )
        result = await self._sessions.lookup_delivery_receipt(
            address, generation_id, self._identity.name, receipt_id
        )
        self._require_current()
        return result
