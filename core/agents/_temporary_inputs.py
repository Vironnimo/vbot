"""Operator Chat input reservations, publication and Queue revalidation for temporary Agents."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from typing import TYPE_CHECKING

from core.runs import Run, RunAdmission, RunAdmissionBlockedError, RunExecutionOwner
from core.sessions import SessionAddress, TemporarySessionBinding
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from .temporary_execution import TemporaryExecutionGroups, _Group

_LOGGER = get_logger("agents")


def owner_for_input(
    groups: TemporaryExecutionGroups, binding: TemporarySessionBinding
) -> RunExecutionOwner:
    state = groups._groups.get(binding.group_id)
    if (
        groups._input_policy is None
        or binding.owner_name != groups._identity.name
        or state is None
        or state.bindings.get(binding.participant_id) != binding
        or binding.config.get("app_chat_profile")
    ):
        raise RunAdmissionBlockedError("This Session does not accept Chat input.")
    owner = RunExecutionOwner(
        binding.owner_name,
        binding.group_id,
        binding.participant_id,
        binding.generation_id,
        state.epoch,
    )
    groups.validate(binding.address, RunAdmission(owner=owner))
    return owner


async def _preflight_input(
    groups: TemporaryExecutionGroups, binding: TemporarySessionBinding
) -> None:
    if groups._validate_binding is not None:
        try:
            await groups._validate_binding(binding)
        except RuntimeError as error:
            raise RunAdmissionBlockedError("This Session is unavailable for Chat.") from error


async def chat_owner(
    groups: TemporaryExecutionGroups, binding: TemporarySessionBinding
) -> RunExecutionOwner:
    """Check the live participant, its preflight and its owner's current consent."""
    owner = owner_for_input(groups, binding)
    assert groups._input_policy is not None
    await _preflight_input(groups, binding)
    try:
        decision = await groups._input_policy(binding, owner, "check", "", None)
    except Exception as error:
        raise RunAdmissionBlockedError("Chat input is temporarily unavailable.") from error
    if decision != "allow":
        raise RunAdmissionBlockedError("This Session does not accept Chat input.")
    groups.validate(binding.address, RunAdmission(owner=owner))
    return owner


async def publish(
    groups: TemporaryExecutionGroups, binding: TemporarySessionBinding, owner: RunExecutionOwner
) -> None:
    state = groups._groups[owner.group_id]
    pending = state.unpublished.get(owner.participant_id)
    if pending is None:
        return
    assert groups._input_policy is not None
    original, input_id, run_id = pending
    if original != owner:
        raise RunAdmissionBlockedError("The Session owner has changed.")
    if await groups._input_policy(binding, owner, "admitted", input_id, run_id) != "allow":
        raise RunAdmissionBlockedError("The Extension could not confirm the admitted Run.")
    if state.unpublished.get(owner.participant_id) == pending:
        del state.unpublished[owner.participant_id]


async def reserve_input(
    groups: TemporaryExecutionGroups,
    binding: TemporarySessionBinding,
    owner: RunExecutionOwner,
    input_id: str,
) -> Callable[[Run | None], Awaitable[None]] | None:
    """Reserve one start, then transfer it to a committed Run or release it."""
    try:
        if owner_for_input(groups, binding) != owner:
            return None
    except RunAdmissionBlockedError:
        return None
    assert groups._input_policy is not None
    policy = groups._input_policy
    state = groups._groups[owner.group_id]
    if state.unadmitted.get(owner.participant_id):
        return None
    await _preflight_input(groups, binding)
    if owner.participant_id in state.unpublished:
        try:
            await publish(groups, binding, owner)
        except Exception:
            _LOGGER.warning(
                "Owned Chat admission still pending (session=%s)", binding.address.session_id
            )
            return None
    if not state.open or state.epoch != owner.epoch:
        return None

    async def release() -> None:
        try:
            await policy(binding, owner, "release", input_id, None)
        except Exception:
            _LOGGER.exception(
                "Owned Chat reservation release failed (session=%s)", binding.address.session_id
            )

    try:
        decision = await policy(binding, owner, "reserve", input_id, None)
    except Exception, asyncio.CancelledError:
        # The owner may have reserved the slot before losing the response.
        await release()
        raise
    if decision in {"defer", "suspend"}:
        return None
    if decision != "allow":
        raise RunAdmissionBlockedError("Chat input has been revoked for this Session.")
    if not state.open or state.epoch != owner.epoch or not groups._is_current(groups._identity):
        await release()
        return None

    async def settle(run: Run | None) -> None:
        if run is None:
            await release()
            return
        state.unpublished[owner.participant_id] = (owner, input_id, run.id)
        try:
            await publish(groups, binding, owner)
        except Exception:
            # The receipt is already committed. Retry publication of the
            # same Run; never free its reservation or execute unpublished.
            await publish(groups, binding, owner)
        groups.validate(binding.address, RunAdmission(owner=owner))

    return settle


def queued(groups: TemporaryExecutionGroups) -> Iterator[tuple[SessionAddress, RunExecutionOwner]]:
    for address, item in groups._manager.all_queued():
        owner = item.admission.owner
        if (
            item.admission.reserve_start is not None
            and owner is not None
            and owner.extension == groups._identity.name
        ):
            yield address, owner


async def wake_inputs(groups: TemporaryExecutionGroups, group_id: str | None = None) -> None:
    """Schedule revalidation without invoking the owner under its own scheduling lock."""
    groups._require_current()
    group_ids = {
        owner.group_id for _, owner in queued(groups) if group_id in (None, owner.group_id)
    }
    for key in group_ids:
        state = groups._groups.get(key)
        if state is None or not state.open:
            continue
        if state.wake is not None and not state.wake.done():
            state.wake_again = True
            continue
        state.wake = asyncio.create_task(_wake_inputs(groups, state), name="owned-chat-wake")


async def _wake_inputs(groups: TemporaryExecutionGroups, state: _Group) -> None:
    try:
        while state.open:
            state.wake_again = False
            for binding in tuple(state.bindings.values()):
                if not state.open:
                    return
                await groups._manager.bind_owned_inputs(
                    binding.address, owner_for_input(groups, binding)
                )
            if not state.wake_again:
                break
    except RunAdmissionBlockedError:
        # Closed or retired while the wake was scheduled.
        return
    except Exception:
        _LOGGER.exception("Owned Chat wake failed")
