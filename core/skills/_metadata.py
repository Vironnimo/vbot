"""Skill document parsing and process-wide caching of settled metadata."""

from __future__ import annotations

import copy
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from core.skills.policy import SkillPackageRef
from core.skills.requirements import (
    RequirementParseError,
    SkillRequirements,
    parse_vbot_requirements,
)
from core.skills.skill_validator import (
    ValidationResult,
    metadata_field_text,
    normalize_and_validate_skill_metadata,
    parse_skill_front_matter,
    split_skill_document,
)


@dataclass(frozen=True)
class SkillMetadata:
    """Metadata for a loadable local skill."""

    name: str
    description: str
    path: Path
    license: str | None = None
    compatibility: Any = None
    metadata: dict[str, Any] = field(default_factory=dict)
    allowed_tools: list[str] = field(default_factory=list)
    requirements: SkillRequirements = field(default_factory=SkillRequirements)
    # The scope this skill was scanned from (see the ``SKILL_ORIGIN_*`` tags), set
    # at load by the registry from its scan-root origins. ``None`` when the loader
    # was given no origins (e.g. a single-directory scan), which renders ungrouped.
    origin: str | None = None
    package_ref: SkillPackageRef | None = None
    resource_directory: str | None = None
    # Original package entry. A scan root may be a package itself and the
    # resolved document can belong to a different folder through a link.
    scanned_directory: Path | None = None


def _read_skill_metadata(skill_file: Path) -> tuple[SkillMetadata | None, ValidationResult]:
    return _parse_skill_metadata(skill_file, skill_file.read_text(encoding="utf-8"))


def _parse_skill_metadata(
    skill_file: Path, content: str
) -> tuple[SkillMetadata | None, ValidationResult]:
    front_matter, body, document_warnings = split_skill_document(content)
    fields, parse_warnings = parse_skill_front_matter(front_matter)
    fields, result = normalize_and_validate_skill_metadata(
        fields,
        directory_name=skill_file.parent.name,
        skill_file=skill_file,
        body=body,
        parse_warnings=[*document_warnings, *parse_warnings],
    )
    name = metadata_field_text(fields.get("name"))
    description = metadata_field_text(fields.get("description"))
    metadata = _optional_mapping(fields.get("metadata"))
    try:
        requirements = parse_vbot_requirements(metadata)
    except RequirementParseError as exc:
        return None, ValidationResult(valid=False, warnings=[*result.warnings, str(exc)])

    return (
        SkillMetadata(
            name=name,
            description=description,
            path=skill_file.resolve(),
            license=_optional_string(fields.get("license")),
            compatibility=fields.get("compatibility"),
            metadata=metadata,
            allowed_tools=_optional_string_list(fields.get("allowed-tools")),
            requirements=requirements,
        ),
        result,
    )


# A second write within one timestamp tick of the filesystem (up to two seconds
# on FAT) can keep a file's size and modification time, so a parse is reused
# only for a file that has been left alone at least that long.
_SETTLED_FILE_AGE_NS = 2_000_000_000
_PARSED_FILE_LIMIT = 4096


class _ParsedSkillFiles:
    """Parsed ``SKILL.md`` files of this process, reused while the file is unchanged.

    Reading a file is a pure function of its input path (the fallback name and
    diagnostics name it), its resolved path and its content. An entry is
    therefore keyed by the input path and reused only while the resolved path,
    the file's identity, size and modification time are still the same; every
    reader gets its own copies of the mutable fields. Only loadable packages
    are kept, and only once their modification time is a few seconds old: a
    write within the same timestamp tick could otherwise go unnoticed.
    Registries reload on every Project open, inventory and explicit refresh,
    so this spares re-parsing YAML that has not changed.
    """

    def __init__(self, *, clock: Callable[[], int] = time.time_ns) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[
            str, tuple[tuple[object, ...], SkillMetadata | None, ValidationResult]
        ] = {}

    def read(
        self,
        skill_file: Path,
        resolved: Path,
        reader: Callable[
            [Path], tuple[SkillMetadata | None, ValidationResult]
        ] = _read_skill_metadata,
    ) -> tuple[SkillMetadata | None, ValidationResult]:
        from core.projects._source_cache import SnapshotPath

        # Process-wide memoization must not pin retired repository snapshots.
        if isinstance(resolved, SnapshotPath):
            return reader(skill_file)
        try:
            status = os.stat(resolved)
        except OSError:
            # The read reports why the file is unavailable.
            return reader(skill_file)
        signature = (resolved, status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)
        key = str(skill_file)
        with self._lock:
            entry = self._entries.get(key)
        if entry is not None and entry[0] == signature:
            copied = _copied_skill_file(entry[1], entry[2])
            if copied is not None:
                return copied
        skill, result = reader(skill_file)
        settled = self._clock() - status.st_mtime_ns >= _SETTLED_FILE_AGE_NS
        if not settled or skill is None or skill.path != resolved:
            return skill, result
        copied = _copied_skill_file(skill, result)
        if copied is None:
            return skill, result
        with self._lock:
            self._entries.pop(key, None)
            self._entries[key] = (signature, skill, result)
            while len(self._entries) > _PARSED_FILE_LIMIT:
                del self._entries[next(iter(self._entries))]
        return copied


def _copied_skill_file(
    skill: SkillMetadata | None, result: ValidationResult
) -> tuple[SkillMetadata | None, ValidationResult] | None:
    """Copy the mutable parts of one read; ``None`` when they nest too deeply to copy."""
    copied_result = ValidationResult(valid=result.valid, warnings=list(result.warnings))
    if skill is None:
        return None, copied_result
    try:
        return (
            replace(
                skill,
                metadata=copy.deepcopy(skill.metadata),
                compatibility=copy.deepcopy(skill.compatibility),
                allowed_tools=list(skill.allowed_tools),
            ),
            copied_result,
        )
    except RecursionError:
        return None


def _optional_string(value: Any) -> str | None:
    text = metadata_field_text(value)
    return text or None


def _optional_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    return {}


def _optional_string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]
