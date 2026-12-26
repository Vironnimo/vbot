"""Project errors and field rules for creating and editing Projects and Team overrides."""

from __future__ import annotations

import os
from typing import Any, cast

from core.projects.paths import normalize_cwd
from core.settings import (
    SettingsValidationError,
    is_valid_project_id,
    validate_temperature,
    validate_thinking_effort,
    validate_top_p,
)


class ProjectError(ValueError):
    """Base error for expected project lifecycle failures."""


class SshProjectAccessError(ProjectError):
    """This caller lacks authority to select this SSH Project."""


class ProjectAlreadyExistsError(ProjectError):
    """Raised when creating a project whose id (or cwd) already exists."""


class ProjectNotFoundError(ProjectError):
    """Raised when a project cannot be found."""


class InvalidProjectIdError(ProjectError):
    """Raised when a project id is unsafe for filesystem use."""


def _normalize_project_display_name(project_id: str, value: Any) -> str:
    """Use the stable Project id when no display name is configured."""
    if value is None:
        return project_id
    if not isinstance(value, str):
        raise ProjectError("display_name must be a string or null")
    return value if value.strip() else project_id


def _normalize_cwd(cwd: str | os.PathLike[str]) -> Any:
    try:
        return normalize_cwd(cwd)
    except ValueError as exc:
        raise ProjectError(str(exc)) from exc


def _validate_project_id(project_id: Any) -> str:
    if not is_valid_project_id(project_id):
        raise InvalidProjectIdError(
            "Project id must be 1-64 characters using only letters, numbers, hyphen, or underscore"
        )
    return cast("str", project_id)


def _validate_optional_string(field_name: str, value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ProjectError(f"{field_name} must be a string")
    return value


def _validate_default_temperature(value: Any) -> float | None:
    """Validate the optional project-default temperature via the canonical rule.

    Delegates to ``core.settings.validate_temperature`` (the single sampling-range
    authority) so the project default obeys the same ``[0, 2]`` bounds as an
    agent's; ``None`` means "no project default". The settings error is rewrapped
    as a :class:`ProjectError`, mirroring how the agent store wraps it.
    """
    try:
        return validate_temperature(value, label="default_temperature", allow_none=True)
    except SettingsValidationError as exc:
        raise ProjectError(str(exc)) from exc


def _validate_default_top_p(value: Any) -> float | None:
    """Validate the optional project-default ``top_p`` via the canonical ``[0, 1]`` rule."""
    try:
        return validate_top_p(value, label="default_top_p", allow_none=True)
    except SettingsValidationError as exc:
        raise ProjectError(str(exc)) from exc


def _validate_default_thinking_effort(value: Any) -> str | None:
    """Validate the optional project-default thinking effort via the canonical rule.

    Delegates to ``core.settings.validate_thinking_effort`` so the project default
    accepts exactly the same effort ladder as an agent's; ``None`` means "no project
    default".
    """
    try:
        return validate_thinking_effort(value, label="default_thinking_effort", allow_none=True)
    except SettingsValidationError as exc:
        raise ProjectError(str(exc)) from exc


def _validate_model_mappings(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or any(
        not isinstance(key, str)
        or not key.strip()
        or not isinstance(model, str)
        or not model.strip()
        for key, model in value.items()
    ):
        raise ProjectError("model_mappings must map non-empty Model wishes to vBot Model ids")
    return dict(value)


def _validate_switch(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ProjectError(f"{name} must be true or false")
    return value


def _validate_string_list(field_name: str, values: list[str] | None) -> list[str]:
    """Validate an optional list-of-non-empty-strings field; ``None`` → ``[]``."""
    if values is None:
        return []
    if not isinstance(values, list):
        raise ProjectError(f"{field_name} must be a list of strings")
    for item in values:
        if not isinstance(item, str) or not item.strip():
            raise ProjectError(f"{field_name} entries must be non-empty strings")
    return list(values)
