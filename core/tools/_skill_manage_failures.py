"""Explain Skill authoring refusals and suggest accessible package and file names."""

from __future__ import annotations

from pathlib import Path

from core.projects import ProjectNotFoundError
from core.skills.authoring import (
    SkillAuthoringError,
    SkillFileMissingError,
)
from core.skills.policy import SkillPolicyError
from core.skills.requirements import RequirementParseError
from core.skills.skills import (
    RESOURCE_DIRECTORIES,
    SKILL_FILENAME,
    SKILL_ORIGIN_AGENT,
    scan_skill_names,
    scan_skill_resources,
)
from core.tools._skill_manage_calls import (
    _LISTED_NAME_LIMIT,
    _SHARED_TARGET_ACTIONS,
    _Call,
)
from core.tools.skill import (
    SkillRegistryResolver,
    similar_skill_names,
    skill_writer,
)
from core.tools.tools import (
    JsonObject,
    ToolContext,
)


def _write_failure(arguments: JsonObject, error: OSError | SkillPolicyError) -> str:
    name = arguments.get("name")
    if getattr(error, "winerror", None) in (32, 33):
        detail = "A Skill file is locked. Close the program using it."
    elif isinstance(error, PermissionError):
        detail = "Access to a Skill file was denied. Ask the user to restore access."
    elif isinstance(error, FileNotFoundError):
        detail = "A file needed for the operation is missing."
    elif isinstance(error, IsADirectoryError):
        detail = "A directory occupies the requested file path."
    else:
        detail = "The filesystem could not complete the operation."
    return (
        f"The final state of Skill {name!r} is unconfirmed. {detail} "
        "Check the Skill before retrying."
    )


def _authoring_failure(error: SkillAuthoringError, call: _Call) -> str:
    detail = "; ".join(error.diagnostics)
    if isinstance(error, SkillFileMissingError):
        try:
            paths = [
                path
                for path in scan_skill_resources(error.package)
                if path.split("/", 1)[0] in RESOURCE_DIRECTORIES
            ]
        except OSError:
            paths = []
        suggestions = similar_skill_names(
            Path(error.relative_path).stem, [Path(p).stem for p in paths]
        )
        choices = [p for p in paths if Path(p).stem in suggestions] or paths
        next_step = (
            f"Available support files include {', '.join(choices[:8])}. Use the intended file_path."
            if choices
            else "No support files were found. Use write_file if you intend to add one."
        )
        return (
            f"Nothing was changed. Skill '{call.name}' has no file {error.relative_path!r}. "
            f"{next_step}"
        )
    if isinstance(error.__cause__, UnicodeDecodeError):
        action = "edit" if call.file_path in (None, SKILL_FILENAME) else "write_file"
        return (
            f"Nothing was changed. {detail}. To replace this file, "
            f"use {action} with its complete text."
        )
    if isinstance(error.__cause__, RequirementParseError):
        return (
            f"Nothing was changed. {detail}. Use one of all, any, binary, env or skill "
            "for each requirement, with optional at the root."
        )
    if call.action == "create" and detail == f"Skill '{call.name}' already exists.":
        return f"Nothing was changed. {detail} Use patch or edit, or choose another name."
    # Publication failures name the preserved source and the operator recovery
    # for a partially published destination. Keep that verified state intact.
    if detail.startswith(f"Skill '{call.name}' is still at its source.") or detail.startswith(
        "Nothing changed."
    ):
        return detail
    if isinstance(error.__cause__, OSError):
        return _write_failure({"name": call.name}, error.__cause__)
    return f"Nothing was changed. {detail.rstrip('.')}. Check the Skill and the requested change."


def _name_choices(name: str, names: list[str]) -> str:
    suggestions = similar_skill_names(name, names)
    if suggestions:
        quoted = ", ".join(f"'{candidate}'" for candidate in suggestions)
        return f" Did you mean {quoted}?"
    if names:
        return f" Available names include {', '.join(names[:_LISTED_NAME_LIMIT])}."
    return ""


def _unknown_skill_message(
    call: _Call,
    own_root: Path,
    global_root: Path | None,
    context: ToolContext,
    resolve_registry: SkillRegistryResolver | None,
) -> str:
    own_names = scan_skill_names(own_root)
    if call.scope == "global":
        lead = f"There is no global Skill named '{call.name}'; nothing changed."
        if call.name in own_names:
            return f"{lead} Omit scope to address your own Skill of that name."
        names = scan_skill_names(global_root) if global_root is not None else frozenset()
    else:
        lead = f"You have no Skill named '{call.name}'; nothing changed."
        names = own_names
        if (
            call.scope is None
            and call.action in _SHARED_TARGET_ACTIONS
            and resolve_registry is not None
            and not context.permissions.limits_writes
        ):
            try:
                registry = resolve_registry(context.skill_project_id, context.skill_subject_id)
            except ProjectNotFoundError:
                pass  # The missing Project has no visible packages to suggest.
            else:
                allowed = ["*"] if context.allowed_skills is None else list(context.allowed_skills)
                include_global = not skill_writer(context).background
                names |= {
                    skill.name
                    for skill in registry.filter_allowed(allowed)
                    if skill.origin == SKILL_ORIGIN_AGENT
                    or include_global
                    and skill.path.parent.parent == global_root
                }
    return lead + (
        _name_choices(call.name, sorted(names))
        or (
            " Check the intended name with the skill Tool."
            if call.can_read
            else " Check the intended name in your Skill list."
        )
    )


def _scope_rejection_message(name: str, scope: str, action: str = "delete") -> str:
    if action == "create":
        labels = {
            "shared": "a Skill shared with you",
            "global": "a global Skill",
            "bundled": "a bundled Skill",
            "project": "a Project Skill",
            "external": "a Skill from a configured folder or an Extension",
        }
        return (
            f"Nothing was changed. Skill '{name}' already exists as "
            f"{labels.get(scope, 'a Skill outside your own Skills')}. "
            "Use that Skill instead of creating a private copy."
        )
    if scope == "shared":
        if action in _SHARED_TARGET_ACTIONS:
            return (
                f"Nothing was changed. Skill '{name}' resolves outside your private Skills. "
                "Choose one of your own Skills."
            )
        if action == "publish":
            return (
                f"Nothing was changed. Skill '{name}' is shared with you. "
                "Only its owner can make it global."
            )
        return (
            f"Nothing was changed. Skill '{name}' is shared with you. "
            "Only its owner or the user can delete it."
        )
    if scope == "global":
        if action == "publish":
            return f"Skill '{name}' is already a global Skill; nothing changed."
        return (
            f"Skill '{name}' is a global Skill, which only the user can delete in the Skill "
            "controls; nothing changed."
        )
    if scope == "external":
        return (
            f"Skill '{name}' comes from a skill folder or an Extension and is read-only; "
            "nothing changed. Tell the user which change it needs; do not edit its files "
            "with file or shell Tools."
        )
    if scope == "project":
        return (
            f"Nothing was changed. Skill '{name}' is a Project Skill. "
            "Ask the user to update its Project source."
        )
    return (
        f"Nothing was changed. Skill '{name}' is a bundled Skill and is read-only here. "
        "Tell the user which change it needs."
    )
