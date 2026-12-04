"""core.skills — local skill metadata registry."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from core.skills.authoring import (
        HUMAN_WRITER,
        SKILL_ARCHIVE_MAX_BYTES,
        ArchivedSkill,
        SkillAuthor,
        SkillAuthoringError,
        SkillAuthoringService,
        SkillProtectedError,
        SkillRecord,
        SkillReference,
        SkillRevertConflictError,
        SkillRevertIncompleteError,
        SkillRevision,
        SkillWriter,
        SkillWriteResult,
        normalize_skill_file_path,
    )
    from core.skills.policy import (
        POLICY_FORMAT_VERSION,
        SkillPolicy,
        SkillPolicyError,
        SkillPolicyService,
        validate_skill_policy_file,
    )
    from core.skills.requirements import SkillAvailability, SkillRequirements
    from core.skills.skill_validator import (
        FRONT_MATTER_DELIMITER,
        rename_skill_triggers,
        triggered_skill_names,
    )
    from core.skills.skills import (
        SKILL_ORIGIN_AGENT,
        SKILL_ORIGIN_BUNDLED,
        SKILL_ORIGIN_GLOBAL,
        SKILL_ORIGIN_PROJECT_PREFIX,
        WILDCARD_ALLOWLIST,
        SkillMetadata,
        SkillRegistry,
        find_skill_package_dir,
        load_project_skill_registry,
        project_skill_origin,
        resolve_package_resource,
        scan_project_skill_names,
        scan_skill_names,
        skill_origin_sort_key,
    )


_EXPORT_MODULES = {
    "ArchivedSkill": "core.skills.authoring",
    "FRONT_MATTER_DELIMITER": "core.skills.skill_validator",
    "HUMAN_WRITER": "core.skills.authoring",
    "POLICY_FORMAT_VERSION": "core.skills.policy",
    "SKILL_ARCHIVE_MAX_BYTES": "core.skills.authoring",
    "SKILL_ORIGIN_AGENT": "core.skills.skills",
    "SKILL_ORIGIN_BUNDLED": "core.skills.skills",
    "SKILL_ORIGIN_GLOBAL": "core.skills.skills",
    "SKILL_ORIGIN_PROJECT_PREFIX": "core.skills.skills",
    "SkillAuthor": "core.skills.authoring",
    "SkillAuthoringError": "core.skills.authoring",
    "SkillAuthoringService": "core.skills.authoring",
    "SkillAvailability": "core.skills.requirements",
    "SkillMetadata": "core.skills.skills",
    "SkillPolicy": "core.skills.policy",
    "SkillPolicyError": "core.skills.policy",
    "SkillPolicyService": "core.skills.policy",
    "SkillProtectedError": "core.skills.authoring",
    "SkillRecord": "core.skills.authoring",
    "SkillReference": "core.skills.authoring",
    "SkillRegistry": "core.skills.skills",
    "SkillRequirements": "core.skills.requirements",
    "SkillRevertConflictError": "core.skills.authoring",
    "SkillRevertIncompleteError": "core.skills.authoring",
    "SkillRevision": "core.skills.authoring",
    "SkillWriteResult": "core.skills.authoring",
    "SkillWriter": "core.skills.authoring",
    "WILDCARD_ALLOWLIST": "core.skills.skills",
    "find_skill_package_dir": "core.skills.skills",
    "load_project_skill_registry": "core.skills.skills",
    "normalize_skill_file_path": "core.skills.authoring",
    "project_skill_origin": "core.skills.skills",
    "rename_skill_triggers": "core.skills.skill_validator",
    "resolve_package_resource": "core.skills.skills",
    "scan_project_skill_names": "core.skills.skills",
    "scan_skill_names": "core.skills.skills",
    "skill_origin_sort_key": "core.skills.skills",
    "triggered_skill_names": "core.skills.skill_validator",
    "validate_skill_policy_file": "core.skills.policy",
}


def __getattr__(name: str) -> Any:
    module = _EXPORT_MODULES.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


__all__ = [
    "HUMAN_WRITER",
    "SKILL_ARCHIVE_MAX_BYTES",
    "FRONT_MATTER_DELIMITER",
    "POLICY_FORMAT_VERSION",
    "SKILL_ORIGIN_AGENT",
    "SKILL_ORIGIN_BUNDLED",
    "SKILL_ORIGIN_GLOBAL",
    "SKILL_ORIGIN_PROJECT_PREFIX",
    "ArchivedSkill",
    "SkillAuthor",
    "SkillAuthoringError",
    "SkillAuthoringService",
    "SkillProtectedError",
    "SkillRecord",
    "SkillReference",
    "SkillRevertConflictError",
    "SkillRevertIncompleteError",
    "SkillRevision",
    "SkillWriter",
    "SkillAvailability",
    "SkillMetadata",
    "SkillPolicy",
    "SkillPolicyError",
    "SkillPolicyService",
    "validate_skill_policy_file",
    "SkillRegistry",
    "SkillRequirements",
    "SkillWriteResult",
    "WILDCARD_ALLOWLIST",
    "find_skill_package_dir",
    "load_project_skill_registry",
    "normalize_skill_file_path",
    "project_skill_origin",
    "resolve_package_resource",
    "rename_skill_triggers",
    "scan_project_skill_names",
    "scan_skill_names",
    "skill_origin_sort_key",
    "triggered_skill_names",
]
