"""A deleted Skill: what named it moves to the Skill that absorbed it, if any.

A ``skill_manage`` delete with ``absorbed_into`` says the deleted Skill's
instructions now live in another Skill of the same Identity Agent. Its shares
(Skill Policy) and the triggers in that Agent's live automations
(``AutomationReferences``) then name the other Skill, so receivers and scheduled
work keep getting those instructions. Runtime owns both, so it orders the
follow: under the automation reference lock it lists what names the Skill, lets
the delete record that list in the Skill history, and moves each reference once
the delete succeeded. Restoring the archived Skill moves nothing back.

A delete without ``absorbed_into`` moves nothing: it returns what still names
the deleted Skill, so the caller can say so.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from core.automation import AutomationReferences
from core.automation.cron import CronDurabilityError
from core.skills import SkillPolicyError, SkillPolicyService, SkillReference
from core.tools.tools import run_tool_worker
from core.utils.logging import get_logger
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.runtime.runtime import Runtime

_LOGGER = get_logger("runtime.skill_merge")


@dataclass(frozen=True)
class SkillMergeServices:
    """The owners a Skill merge changes, and how to name a receiver Agent."""

    policy: SkillPolicyService
    automation: AutomationReferences
    agent_name: Callable[[str], str]
    # Receivers see shared Skills through their registries, which a share move outdates.
    shares_changed: Callable[[], None]
    mutation_guard: Callable[[], AbstractContextManager[None]]
    prepare_access: Callable[[str, str, str], tuple[str, ...]]
    preserve_access: Callable[[str, str], None]


async def prepare_merge_services(
    runtime: Runtime, owner_id: str, name: str, target: str | None
) -> SkillMergeServices:
    """Verify remote sources before taking the locks that protect the merge."""
    if runtime._skill_policy is None:
        raise RuntimeError("Skill policy service not available")

    def agent_name(agent_id: str) -> str:
        agent = runtime.agents.find(agent_id)
        return agent.name if agent is not None and agent.name else agent_id

    operations = runtime._skill_operations()
    prepare_access = operations.prepare_skill_merge
    if target is not None:
        verified = await run_tool_worker(operations.verify_merge_projects, owner_id, name, target)
        if verified:
            prepare_access = partial(operations.prepare_skill_merge, verified=verified)
    return SkillMergeServices(
        policy=runtime._skill_policy,
        automation=runtime.automation_references,
        agent_name=agent_name,
        shares_changed=lambda: runtime.invalidate_agent_skills(None),
        mutation_guard=runtime._skill_operations().merge_guard,
        prepare_access=prepare_access,
        preserve_access=runtime._skill_operations().preserve_merged_skill_access,
    )


async def follow_skill_merge(
    services: SkillMergeServices,
    owner_id: str,
    name: str,
    target: str | None,
    delete: Callable[[tuple[SkillReference, ...]], bool],
) -> tuple[SkillReference, ...]:
    """Delete the Skill ``name`` of ``owner_id`` into ``target`` and move what named it there.

    ``delete(followed)`` deletes the Skill, recording ``followed``, and says
    whether it did. Returns the references that did not move; they still name
    ``name``. Without ``target`` nothing moves: every reference is returned.
    """
    automation = services.automation
    async with automation.lock:
        automations = automation.agent_skill_triggers(owner_id, name)
        triggers = tuple(
            SkillReference(reference.kind, reference.id, reference.name)
            for reference in automations
        )

        failed: list[SkillReference] = []
        unconfirmed: list[str] = []
        deleted = False

        def prepare_and_delete() -> tuple[tuple[SkillReference, ...], tuple[str, ...]]:
            nonlocal deleted
            with services.mutation_guard():
                receivers = sorted(services.policy.load().shared.get(owner_id, {}).get(name, ()))
                shares = tuple(
                    SkillReference("shared", receiver, services.agent_name(receiver))
                    for receiver in receivers
                )
                permitted = (
                    services.prepare_access(owner_id, name, target) if target is not None else ()
                )
                deleted = delete((*shares, *triggers) if target is not None else ())
                if deleted and target is not None:
                    failed.extend(_move_access(services, owner_id, name, target, shares, permitted))
                return shares, permitted

        async def move_triggers(successor: str) -> None:
            for reference, followed in zip(automations, triggers, strict=True):
                try:
                    await automation.rename_skill_triggers(owner_id, reference, name, successor)
                except CronDurabilityError:
                    # The trigger names the successor. Keep genuine refusals separate.
                    unconfirmed.append(reference.id)
                except Exception as error:
                    # Each automation owner refuses with its own error type.
                    _LOGGER.error(
                        "Automation did not follow a Skill merge (agent=%s skill=%s target=%s "
                        "automation=%s): %s",
                        owner_id,
                        name,
                        successor,
                        reference.label,
                        error,
                    )
                    failed.append(followed)

        try:
            shares, permitted = await run_tool_worker(prepare_and_delete)
        finally:
            # A cancelled worker wait settles an admitted delete before raising.
            # Only a completed delete commits us to moving the triggers.
            if deleted and target is not None and triggers:
                await settle_before_cancelling(move_triggers(target))
        if not deleted:
            return ()
        if target is None:
            return (*shares, *triggers)
    if shares or triggers or permitted:
        _LOGGER.info(
            "Skill merge moved references (agent=%s skill=%s target=%s shares=%d "
            "automations=%d access=%d failed=%d)",
            owner_id,
            name,
            target,
            len(shares),
            len(triggers),
            len(permitted),
            len(failed),
        )
    if unconfirmed:
        raise CronDurabilityError(*unconfirmed, result=tuple(failed))
    return tuple(failed)


def _move_access(
    services: SkillMergeServices,
    owner_id: str,
    name: str,
    target: str,
    shares: tuple[SkillReference, ...],
    permitted: tuple[str, ...],
) -> list[SkillReference]:
    """Keep both ends of a share on the identities checked before deletion."""
    failed: list[SkillReference] = []
    # The visible list omits archived receivers. Their stored grants must
    # follow the same merge before the old package name can be reused.
    try:
        if services.policy.move_shared(owner_id, name, target) is not None:
            services.shares_changed()
    except SkillPolicyError as error:
        _LOGGER.error(
            "Skill shares did not follow a merge (agent=%s skill=%s target=%s): %s",
            owner_id,
            name,
            target,
            error,
        )
        failed.extend(shares)
    for agent_id in permitted:
        # A failed share move has already been reported. Granting the name
        # then could select an unrelated package in the receiver's pool.
        if any(reference.id == agent_id for reference in failed):
            continue
        try:
            services.preserve_access(agent_id, target)
        except Exception as error:
            _LOGGER.error(
                "Agent Skill access did not follow a merge (agent=%s skill=%s target=%s): %s",
                agent_id,
                name,
                target,
                error,
                exc_info=True,
            )
            failed.append(SkillReference("agent", agent_id, services.agent_name(agent_id)))
    return failed
