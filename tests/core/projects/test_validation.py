"""Tests for Projects-owned ``project.json`` validation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from core.projects import (
    PROJECT_FORMAT_VERSION,
    ProjectError,
    load_validated_project_json,
    validate_project_data,
    validate_project_file,
)
from core.settings import is_valid_project_id

_THINKING_EFFORTS = "'high', 'low', 'max', 'medium', 'minimal', 'none', 'xhigh'"


def _valid_project_data() -> dict[str, object]:
    return {
        "format_version": PROJECT_FORMAT_VERSION,
        "project_id": "vbot",
        "display_name": "vBot",
        "cwd": "/srv/repos/vbot",
        "default_agent": "orchestrator",
        "default_model": "openai/gpt-5",
        "sources": [],
        "model_mappings": {},
        "auto_load": ["AGENTS.md", "PROJECT.md"],
        "created_at": "2026-06-18T10:00:00Z",
        "updated_at": "2026-06-18T10:00:00Z",
    }


def _diagnostics(data: object) -> list[tuple[str, str, str]]:
    return [
        (diagnostic.severity, diagnostic.path, diagnostic.message)
        for diagnostic in validate_project_data(data)
    ]


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({}, id="full"),
        pytest.param({"ssh_directory": {"host": "build", "path": "/srv/repos/vbot"}}, id="ssh"),
        pytest.param(
            {
                "display_name": None,
                "default_agent": "",
                "default_model": "",
                "default_temperature": None,
                # "" (the retired Provider default of older files) reads as unset.
                "default_thinking_effort": "",
                "auto_load": [],
            },
            id="empty-optional-values",
        ),
        pytest.param({"display_name": "   "}, id="blank-display-name"),
        pytest.param(
            {
                "default_temperature": 0.4,
                "default_thinking_effort": "high",
                "sources": [
                    {"id": "claude.agents", "enabled": True},
                    {"id": "claude.skills", "enabled": True},
                ],
                "model_mappings": {},
                "auto_instructions": False,
                "folder_instructions": True,
                "skills_project_disabled": ["debugging"],
                "disabled_skill_packages": [["shared.skills", "review"], ["folder:guide", "."]],
                "overrides": {
                    "builder": {
                        "model": "openai/gpt-5",
                        "temperature": 0.4,
                        "thinking_effort": "high",
                        "project_memory_enabled": False,
                    },
                    "planner": {"model": "anthropic/claude-sonnet-4"},
                    # 0.0 is a real sampling floor; "" (the retired Provider default
                    # of older files) loads as no override.
                    "floor": {"temperature": 0.0, "thinking_effort": ""},
                },
            },
            id="every-optional-field",
        ),
    ],
)
def test_validate_project_data_accepts_valid_configs(changes: dict[str, Any]) -> None:
    assert validate_project_data({**_valid_project_data(), **changes}) == []


def test_validate_project_data_accepts_only_identity_and_cwd() -> None:
    data = {
        "format_version": PROJECT_FORMAT_VERSION,
        "project_id": "scratch",
        "cwd": "/srv/repos/scratch",
    }

    assert validate_project_data(data) == []


@pytest.mark.parametrize(
    ("changes", "diagnostics"),
    [
        pytest.param(
            {"ssh_directory": {"host": "build", "path": "/srv/repos/vbot", "future": 1}},
            [("warning", "$.ssh_directory.future", "unknown SSH directory field: future")],
            id="unknown-ssh-field",
        ),
        pytest.param(
            {"ssh_directory": {"host": "build", "path": "/other"}},
            [("error", "$.ssh_directory", "cwd must match the SSH directory path")],
            id="mismatched-ssh-directory",
        ),
        pytest.param(
            {"project_id": "bad/slug"},
            [
                (
                    "error",
                    "$.project_id",
                    "must be 1-64 characters using only letters, numbers, hyphen, or underscore",
                )
            ],
            id="project-id",
        ),
        pytest.param(
            {"cwd": ""}, [("error", "$.cwd", "must be a non-empty string")], id="empty-cwd"
        ),
        pytest.param(
            {"default_agent": 7},
            [("error", "$.default_agent", "must be a string or null")],
            id="default-pointer",
        ),
        pytest.param(
            {"default_temperature": 3.0},
            [("error", "$.default_temperature", "must be between 0 and 2")],
            id="default-temperature",
        ),
        pytest.param(
            {"default_thinking_effort": "ultra"},
            [("error", "$.default_thinking_effort", f"must be one of: {_THINKING_EFFORTS}")],
            id="default-thinking-effort",
        ),
        pytest.param(
            {"sources": "cursor"},
            [("error", "$.sources", "sources must be an ordered list.")],
            id="sources",
        ),
        pytest.param(
            {"sources": [{"id": "claude.agents", "future": True}]},
            [("warning", "$.sources[0].future", "unknown Source field: future")],
            id="unknown-source-field",
        ),
        pytest.param(
            {"auto_load": "AGENTS.md"},
            [("error", "$.auto_load", "must be a list of strings")],
            id="auto-load-not-a-list",
        ),
        pytest.param(
            {"auto_load": ["AGENTS.md", "  "]},
            [("error", "$.auto_load[1]", "must be a non-empty string")],
            id="empty-auto-load-entry",
        ),
        pytest.param(
            {"context_commands": ["git status", "  "]},
            [("error", "$.context_commands", "must not contain an empty command")],
            id="empty-context-command",
        ),
        pytest.param(
            {"context_commands": ["git status\ngit log -3"]},
            [
                (
                    "error",
                    "$.context_commands",
                    "commands must be single lines; join steps with ; or && instead",
                )
            ],
            id="multi-line-context-command",
        ),
        pytest.param(
            {"folder_instructions": "off"},
            [("error", "$.folder_instructions", "must be true or false")],
            id="switch-not-a-bool",
        ),
        pytest.param(
            {"skills_project_disabled": ["debugging", "  "]},
            [("error", "$.skills_project_disabled[1]", "must be a non-empty string")],
            id="empty-disabled-project-skill",
        ),
        pytest.param(
            {
                "disabled_skill_packages": [
                    ["shared.skills", "review"],
                    ["shared.skills", "../other"],
                ]
            },
            [
                (
                    "error",
                    "$.disabled_skill_packages[1]",
                    "must be a pair of Source id and package directory",
                )
            ],
            id="invalid-disabled-project-package",
        ),
        pytest.param(
            {"overrides": ["builder"]},
            [("error", "$.overrides", "must be an object")],
            id="overrides-not-an-object",
        ),
        pytest.param(
            {"overrides": {"": {"model": "openai/gpt-5"}}},
            [("error", "$.overrides", "keys must be non-empty agent id strings")],
            id="empty-override-key",
        ),
        pytest.param(
            {"overrides": {"builder": "openai/gpt-5"}},
            [("error", "$.overrides.builder", "must be an object")],
            id="override-not-an-object",
        ),
        pytest.param(
            {"overrides": {"builder": {}}},
            [("error", "$.overrides.builder", "must set at least one field")],
            id="empty-override",
        ),
        pytest.param(
            {"overrides": {"builder": {"model": "  "}}},
            [("error", "$.overrides.builder.model", "must be a non-empty string")],
            id="override-model",
        ),
        pytest.param(
            {"overrides": {"builder": {"project_memory_enabled": "false"}}},
            [("error", "$.overrides.builder.project_memory_enabled", "must be true or false")],
            id="override-project-memory",
        ),
        pytest.param(
            {"overrides": {"builder": {"temperature": 3.0}}},
            [("error", "$.overrides.builder.temperature", "must be between 0 and 2")],
            id="override-temperature",
        ),
        pytest.param(
            {"overrides": {"builder": {"thinking_effort": "ultra"}}},
            [
                (
                    "error",
                    "$.overrides.builder.thinking_effort",
                    f"must be one of: {_THINKING_EFFORTS}",
                )
            ],
            id="override-thinking-effort",
        ),
        # Unknown fields warn for forward compatibility.
        pytest.param(
            {"team": ["builder"]},
            [("warning", "$.team", "unknown project field: team")],
            id="unknown-field",
        ),
        pytest.param(
            {
                "overrides": {
                    "builder": {"nope": "x", "tool_access": {"mode": "all", "future": 1}},
                    "future_only": {"future": True},
                }
            },
            [
                ("warning", "$.overrides.builder.nope", "unknown override field: nope"),
                (
                    "warning",
                    "$.overrides.builder.tool_access.future",
                    "unknown override field: future",
                ),
                ("warning", "$.overrides.future_only.future", "unknown override field: future"),
            ],
            id="unknown-override-fields",
        ),
    ],
)
def test_validate_project_data_reports_each_invalid_field(
    changes: dict[str, Any], diagnostics: list[tuple[str, str, str]]
) -> None:
    assert _diagnostics({**_valid_project_data(), **changes}) == diagnostics


def test_validate_project_data_rejects_non_object_root() -> None:
    assert _diagnostics([1, 2, 3]) == [("error", "$", "Expected a JSON object, got list")]


def test_validate_project_data_requires_only_cwd() -> None:
    assert _diagnostics({"format_version": PROJECT_FORMAT_VERSION, "project_id": "vbot"}) == [
        ("error", "$.cwd", "is required"),
    ]


def test_validate_project_data_requires_the_current_format_version() -> None:
    data = _valid_project_data()
    del data["format_version"]

    assert [(severity, path) for severity, path, _ in _diagnostics(data)] == [
        ("error", "$.format_version")
    ]
    data["format_version"] = PROJECT_FORMAT_VERSION + 1
    assert "written by a newer vBot" in _diagnostics(data)[0][2]
    data["format_version"] = PROJECT_FORMAT_VERSION - 1
    assert "vbot data-store convert --yes" in _diagnostics(data)[0][2]


@pytest.mark.parametrize("exists", [False, True])
def test_validate_project_file_reports_the_document(tmp_path: Path, exists: bool) -> None:
    config_path = tmp_path / "project.json"
    if exists:
        config_path.write_text(json.dumps(_valid_project_data()), encoding="utf-8")

    report = validate_project_file(config_path)

    assert (report.ok, report.exists) == (exists, exists)


def test_load_validated_project_json_returns_mapping_or_raises(tmp_path: Path) -> None:
    valid_path = tmp_path / "valid.json"
    valid_path.write_text(json.dumps(_valid_project_data()), encoding="utf-8")
    invalid_path = tmp_path / "invalid.json"
    invalid_path.write_text(
        json.dumps({"format_version": PROJECT_FORMAT_VERSION, "project_id": "x"}), encoding="utf-8"
    )

    assert load_validated_project_json(valid_path) == _valid_project_data()
    with pytest.raises(ProjectError):
        load_validated_project_json(invalid_path)


@pytest.mark.parametrize(
    ("project_id", "valid"),
    [
        *[(value, True) for value in ("vbot", "a", "Project_1", "x-y_z", "0", "a" * 64)],
        *[
            (value, False)
            for value in (
                "",
                ".hidden",
                "../escape",
                "with space",
                "slash/name",
                "_leading",
                "-leading",
                "a" * 65,
                123,
                None,
            )
        ],
    ],
)
def test_is_valid_project_id_accepts_only_filesystem_safe_slugs(
    project_id: object, valid: bool
) -> None:
    assert is_valid_project_id(project_id) is valid
