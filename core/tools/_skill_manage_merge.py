"""Validate absorbing Skills, follow delete references and report which references moved."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

from core.automation.cron import cron_change_result
from core.skills.authoring import (
    SkillMergeAccessError,
    SkillReference,
)
from core.skills.skills import (
    find_skill_package_dir,
    scan_skill_names,
)
from core.tools._cron_results import cron_warning
from core.tools._skill_manage_calls import (
    _Call,
    _RefusalError,
)
from core.tools._skill_manage_failures import _name_choices, _write_failure
from core.tools.tools import (
    JsonObject,
    ToolContext,
    run_tool_worker,
    tool_failure,
)
from core.utils.ssh_authority import ssh_work_scope

# After a merge: the deleted Skill's shares and the automations that loaded it
# now use the Skill that absorbed it, so nobody has to change them by hand. One
# that could not be changed still names the deleted Skill and finds nothing, so
# the Agent passes it on to the user.
SKILL_MANAGE_FOLLOWED_NOTE = "These now use Skill '{target}' in place of '{name}': {items}."
SKILL_MANAGE_NOT_FOLLOWED_WARNING = (
    "These could not be changed and still name '{name}', which no longer exists: {items}. "
    "Name them in your reply so the user can change them to '{target}'."
)
# After a delete without absorbed_into: nothing holds the instructions, so what
# named the Skill now finds nothing, and the Agent passes it on to the user.
SKILL_MANAGE_ORPHANED_WARNING = (
    "These still name '{name}', which no longer exists: {items}. Name them in your reply so "
    "the user can change or remove them."
)
_REFERENCE_LABELS = {
    "automation": "Automation '{name}'",
    "agent": "Agent '{name}'",
    "shared": "the share with Agent '{name}'",
    "bootstrap": "Bootstrap job '{name}'",
    "cron": "Cron job '{name}'",
    "calendar": "Calendar event '{name}'",
}

SKILL_MANAGE_ABSORBED_INTO_SELF = (
    "absorbed_into names '{name}' itself; nothing changed. Name the other Skill that now holds "
    "its instructions."
)
SKILL_MANAGE_ABSORBED_INTO_UNKNOWN = (
    "absorbed_into names '{target}', which is not one of your own Skills; nothing changed. "
    "Name one of your own Skills that now holds the instructions of '{name}'."
)

SKILL_MANAGE_MERGE_ACCESS_REFUSAL = (
    "Nothing was changed. Skill '{target}' cannot replace '{name}' for {blocked}. "
    "Keep '{name}' and name the blocked merge in your reply so the user can resolve "
    "the Skill access."
)
_MERGE_ACCESS_REASONS = {
    "disabled": "the successor is disabled",
    "shadowed": "the name loads a different Skill",
    "unavailable": "the successor's requirements are not met",
    "unknown_project_access": "an SSH Project Skill catalog is unavailable to verify access",
}
# follow_merge(owner_id, name, target, delete) -> the references that could not move.
SkillMergeFollower = Callable[
    [str, str, str | None, Callable[[tuple[SkillReference, ...]], bool]],
    Awaitable[tuple[SkillReference, ...]],
]


def _check_absorbed_into(call: _Call, own_root: Path) -> None:
    """A delete's ``absorbed_into``, when given, names another own Skill."""
    target = call.absorbed_into
    if target is None:
        return
    if target == call.name:
        raise _RefusalError(
            "invalid_arguments", SKILL_MANAGE_ABSORBED_INTO_SELF.format(name=call.name)
        )
    if find_skill_package_dir(own_root, target) is None:
        names = sorted(scan_skill_names(own_root) - {call.name})
        raise _RefusalError(
            "invalid_arguments",
            SKILL_MANAGE_ABSORBED_INTO_UNKNOWN.format(target=target, name=call.name)
            + _name_choices(target, names),
        )


async def _follow_delete(
    context: ToolContext,
    arguments: JsonObject,
    merge: tuple[str, str | None],
    follow_merge: SkillMergeFollower,
    apply_delete: Callable[[tuple[SkillReference, ...], bool], JsonObject],
) -> JsonObject:
    """Check access before following a merge and report any references left behind."""

    name, target = merge
    results: list[JsonObject] = []
    planned: list[SkillReference] = []

    def delete(followed: tuple[SkillReference, ...]) -> bool:
        result = apply_delete(followed, False)
        results.append(result)
        planned.extend(followed)
        return result.get("ok") is True

    try:
        if context.ssh_directory is not None:
            context.permissions.require_ssh_access()
        with ssh_work_scope(context.ssh_directory or False):
            if target is not None:
                # Diagnose invalid or protected targets before the access simulation.
                # The delete checks again under the mutation lock.
                checked = await run_tool_worker(apply_delete, (), True)
                if not checked["ok"]:
                    return checked
            failed, uncertain = await cron_change_result(
                follow_merge(context.skill_subject_id, name, target, delete)
            )
    except SkillMergeAccessError as error:
        blocked = "; ".join(
            f"Agent '{agent}'"
            + (f" in Project '{project}'" if project is not None else "")
            + f" ({_MERGE_ACCESS_REASONS[reason]})"
            for agent, project, reason in error.blocked
        )
        return tool_failure(
            "skill_merge_blocked",
            SKILL_MANAGE_MERGE_ACCESS_REFUSAL.format(name=name, target=target, blocked=blocked),
            retryable=False,
        )
    except OSError as error:
        return tool_failure("skill_write_error", _write_failure(arguments, error))
    result = results[0]
    if result.get("ok") is True and target is None and failed:
        _note_orphaned(result, name, failed)
    elif result.get("ok") is True and (planned or failed):
        _note_followed(result, name, target or name, planned, failed)
        result["data"].update(cron_warning(uncertain))
    return result


def _merge(arguments: JsonObject) -> tuple[str, str | None] | None:
    """The Skill name and the absorbing Skill (``None`` without one) of a delete.

    ``None`` for another action, and for a delete the handler refuses anyway
    because ``absorbed_into`` names the Skill itself.
    """
    name, target = arguments.get("name"), arguments.get("absorbed_into")
    if arguments.get("action") != "delete" or not isinstance(name, str):
        return None
    if not isinstance(target, str) or not target:
        return name, None
    if target == name:
        return None
    return name, target


def _note_orphaned(result: JsonObject, name: str, references: tuple[SkillReference, ...]) -> None:
    """Add what still names the deleted Skill ``name`` (a warning)."""
    items = _reference_labels(references)
    warning = SKILL_MANAGE_ORPHANED_WARNING.format(name=name, items=items)
    result["data"]["content"] = "\n".join((result["data"]["content"], f"Warning: {warning}"))


def _note_followed(
    result: JsonObject,
    name: str,
    target: str,
    planned: list[SkillReference],
    failed: tuple[SkillReference, ...],
) -> None:
    """Add what now uses ``target`` (a note), and what still names ``name`` (a warning)."""
    lines = [result["data"]["content"]]
    moved = [reference for reference in planned if reference not in failed]
    if moved:
        items = _reference_labels(moved)
        note = SKILL_MANAGE_FOLLOWED_NOTE.format(target=target, name=name, items=items)
        lines.append(f"Note: {note}")
    if failed:
        items = _reference_labels(failed)
        warning = SKILL_MANAGE_NOT_FOLLOWED_WARNING.format(name=name, target=target, items=items)
        lines.append(f"Warning: {warning}")
    result["data"]["content"] = "\n".join(lines)


def _reference_labels(references: Sequence[SkillReference]) -> str:
    return "; ".join(_REFERENCE_LABELS[ref.kind].format(name=ref.name) for ref in references)
