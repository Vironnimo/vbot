"""Drain a temporary group epoch before releasing participant Sessions and Scratch Areas."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any

from core.runs import ChatRunManager, RunExecutionOwner
from core.sessions import ChatSessionManager, SessionAddress

from ._temporary_inputs import queued

if TYPE_CHECKING:
    from core.tools.scratch_areas import ScratchAreas

    from .temporary_execution import TemporaryExecutionGroups, _Group

# Stops the terminals and commands of a Session that is about to be removed.
SessionWorkCloser = Callable[[SessionAddress], Awaitable[None]]


async def release_temporary_group(
    sessions: ChatSessionManager,
    run_manager: ChatRunManager,
    owner_name: str,
    group_id: str,
    *,
    delete: bool,
    close_session_work: SessionWorkCloser | None,
    scratch_areas: ScratchAreas | None,
    archive_reason: str = "extension",
) -> int:
    """Archive or delete one owner group's participant Sessions; return how many.

    Like an ordinary Session removal, it first closes the Terminal Sessions and
    commands of each live participant, all under one no-Run boundary. Raises
    :class:`RunAdmissionBlockedError` while any of them has active, queued or
    guarded work; nothing changes then. Archiving makes them one archive entry
    that records ``archive_reason``: ``extension`` when the owner asked,
    ``extension_removed`` when vBot cleans up after a removed Extension.
    Deleting also removes archived ones. Root Scratch Areas are captured before
    their live Sessions disappear and removed only after the mutation succeeds.
    """
    addresses: list[SessionAddress] = []
    after = ""
    while True:
        page = await sessions.temporary_bindings_async(
            owner_name=owner_name, group_id=group_id, after=after, limit=1000
        )
        addresses.extend(binding.address for binding in page)
        if len(page) < 1000:
            break
        after = page[-1].participant_id
    if addresses:
        await run_manager.clear_queued_many(addresses, parked_group=(owner_name, group_id))
    async with AsyncExitStack() as boundary:
        if addresses:
            await boundary.enter_async_context(run_manager.session_admission_guard(*addresses))
        if close_session_work is not None:
            for address in addresses:
                await close_session_work(address)
        scratch_roots = (
            await scratch_areas.roots_for_archive(addresses) if scratch_areas is not None else ()
        )
        if delete:
            count = await sessions.delete_temporary_group(owner_name=owner_name, group_id=group_id)
        elif not addresses:
            return 0
        else:
            count = await sessions.archive_temporary_group(
                owner_name=owner_name, group_id=group_id, reason=archive_reason
            )
        if scratch_areas is not None:
            await scratch_areas.remove_areas(scratch_roots)
        return count


async def _withdraw_inputs(groups: TemporaryExecutionGroups, group_id: str) -> None:
    addresses = {address for address, owner in queued(groups) if owner.group_id == group_id}
    if addresses:
        await groups._manager.clear_queued_many(
            tuple(addresses), parked_group=(groups._identity.name, group_id)
        )


async def drain(
    groups: TemporaryExecutionGroups, group_id: str, state: _Group, reason: str
) -> dict[str, Any]:
    if state.wake is not None:
        await state.wake
    if state.pending:
        await asyncio.gather(*state.pending)
    key = (groups._identity.name, group_id, state.epoch)

    def matches(owner: RunExecutionOwner | None) -> bool:
        return owner is not None and (owner.extension, owner.group_id, owner.epoch) == key

    if groups._input_policy is not None:
        for binding in state.bindings.values():
            await groups._manager.bind_owned_inputs(
                binding.address,
                RunExecutionOwner(
                    binding.owner_name,
                    binding.group_id,
                    binding.participant_id,
                    binding.generation_id,
                    "",
                ),
            )
    for address, item in groups._manager.all_queued():
        if matches(item.admission.owner) and item.admission.reserve_start is None:
            groups._manager.remove_queued(
                address.agent_id,
                address.session_id,
                item.item_id,
                project_id=address.project_id,
            )
    runs = [run for run in groups._manager.active_runs() if matches(run.execution_owner)]
    state.closing_runs.update(dict.fromkeys(run.id for run in runs))
    initiator = f"extension:{groups._identity.name}"
    await _settle_drains(
        *(groups._manager.cancel(run.id, reason=reason, initiator=initiator) for run in runs)
    )
    # Owned Runs are terminal here; resources rely on this ordering.
    await _settle_drains(*(resource.close_execution_group(*key) for resource in groups._resources))
    # No Run of this epoch can start or execute again. The durable owner
    # record remains available for reconciliation by the original input id.
    state.unpublished.clear()
    return await finish_close(groups, group_id, state)


async def finish_close(
    groups: TemporaryExecutionGroups, group_id: str, state: _Group
) -> dict[str, Any]:
    if state.withdraw_inputs:
        await _withdraw_inputs(groups, group_id)
    return {"closed": True, "run_ids": list(state.closing_runs)}


async def _settle_drains(*drains: Awaitable[object]) -> None:
    # A retry must not overlap cancellation or resource cleanup still
    # running from the previous attempt.
    results = await asyncio.gather(*drains, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
