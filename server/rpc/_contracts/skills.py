"""Skill authoring, management and history contracts."""

from __future__ import annotations

from .agents import _EXPECTED_INCARNATION, _ID, _NAMES
from .common import (
    ServiceDefinition,
    array,
    boolean,
    integer,
    nonempty,
    nullable,
    params,
    service,
    string,
)

_SKILL_SCOPE = {
    **string("Writable Skill home: global or agent:<Identity Agent id>."),
    "pattern": r"^(global|agent:[^@/\\]+)$",
}
_SKILL = {"scope": _SKILL_SCOPE, "name": nonempty("Skill package name.")}
_SKILL_REQUIRED = ("scope", "name")

SERVICE_DEFINITIONS: tuple[ServiceDefinition, ...] = (
    service(
        "skill.list",
        "query",
        params(),
        ("skills",),
        "List active global Skills and invalid-package diagnostics.",
    ),
    service(
        "skill.read",
        "query",
        params({"scope": _SKILL_SCOPE}, ("scope",)),
        ("skills",),
        "Read editable Skill documents in a writable home.",
    ),
    service(
        "skill.inspect",
        "query",
        params({"id": _ID, "expected_incarnation": _EXPECTED_INCARNATION}, ("id",)),
        ("skills",),
        "Inspect an exact Skill package id from the inventory.",
    ),
    service(
        "skill.inventory",
        "query",
        params({"include_usage": boolean()}),
        ("skills", "statistics"),
        "Inventory every Skill source, including disabled packages and optional usage.",
    ),
    service(
        "skill.usage",
        "query",
        params(),
        ("skills", "statistics"),
        "Read activation use aggregated by current Skill package.",
    ),
    service(
        "skill.history",
        "query",
        params(
            {
                "scope": _SKILL_SCOPE,
                "name": nullable(_ID),
                "limit": integer(1, 500),
                "before": integer(1),
            },
            ("scope",),
        ),
        ("skills",),
        "List revisions of a writable Skill home or one package.",
    ),
    service(
        "skill.archived",
        "query",
        params({"scope": _SKILL_SCOPE}, ("scope",)),
        ("skills",),
        "List archived packages in a writable Skill home.",
    ),
    service(
        "skill.create",
        "execute",
        params(
            {**_SKILL, "content": nonempty("Full SKILL.md document."), "source": nullable(_ID)},
            (*_SKILL_REQUIRED, "content"),
        ),
        ("skills",),
        "Create a validated Skill package with nonhuman Extension provenance.",
    ),
    service(
        "skill.update",
        "execute",
        params(
            {
                **_SKILL,
                "content": nonempty("Full SKILL.md document."),
                "source": nullable(_ID),
                "expected_incarnation": _EXPECTED_INCARNATION,
            },
            (*_SKILL_REQUIRED, "content"),
        ),
        ("skills",),
        "Replace a Skill document with nonhuman Extension provenance.",
    ),
    service(
        "skill.delete",
        "execute",
        params({**_SKILL, "expected_incarnation": _EXPECTED_INCARNATION}, _SKILL_REQUIRED),
        ("skills",),
        "Archive a Skill package through the canonical authoring service.",
    ),
    service(
        "skill.revert",
        "execute",
        params(
            {"scope": _SKILL_SCOPE, "revisions": {**array(integer(1)), "minItems": 1}},
            ("scope", "revisions"),
        ),
        ("skills",),
        "Revert selected Skill revisions atomically, rejecting conflicting later changes.",
    ),
    service(
        "skill.restore",
        "execute",
        params({"scope": _SKILL_SCOPE, "archive_id": _ID}, ("scope", "archive_id")),
        ("skills",),
        "Restore a Skill package from its writable home's archive.",
    ),
    service(
        "skill.purge",
        "execute",
        params({"scope": _SKILL_SCOPE, "archive_id": _ID}, ("scope", "archive_id")),
        ("skills",),
        "Permanently remove an archived Skill package.",
    ),
    service(
        "skill.install",
        "execute",
        params(
            {
                "scope": _SKILL_SCOPE,
                "source": nonempty("Package URL or local source path."),
                "path": _ID,
                "ref": _ID,
                "replace": boolean(),
                "dry_run": boolean(),
                "return_choices": boolean(),
                "expected_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
            },
            ("scope", "source"),
        ),
        ("skills",),
        "Inspect or install a Skill package while preserving its source document.",
    ),
    service(
        "skill.write_file",
        "execute",
        params(
            {
                **_SKILL,
                "path": nonempty("Safe package-relative supporting-file path."),
                "content": string(),
            },
            (*_SKILL_REQUIRED, "path", "content"),
        ),
        ("skills",),
        "Write a UTF-8 supporting file in a Skill package.",
    ),
    service(
        "skill.remove_file",
        "execute",
        params(
            {**_SKILL, "path": nonempty("Safe package-relative supporting-file path.")},
            (*_SKILL_REQUIRED, "path"),
        ),
        ("skills",),
        "Remove a supporting file from a Skill package.",
    ),
    service(
        "skill.set_disabled",
        "execute",
        params(
            {"id": _ID, "disabled": boolean(), "expected_incarnation": _EXPECTED_INCARNATION},
            ("id", "disabled"),
        ),
        ("skills", "projects"),
        "Enable or disable an exact inventoried Skill package.",
    ),
    service(
        "skill.share",
        "execute",
        {
            **params(
                {
                    "agent_id": _ID,
                    "name": _ID,
                    "shared": boolean(),
                    "receivers": _NAMES,
                    "expected_incarnations": {
                        "type": "object",
                        "additionalProperties": _EXPECTED_INCARNATION,
                    },
                },
                ("agent_id", "name", "shared"),
            ),
            "if": {"properties": {"shared": {"const": True}}},
            "then": {"required": ["receivers"], "properties": {"receivers": {"minItems": 1}}},
        },
        ("skills",),
        "Share or unshare an Identity Agent's private Skill with selected Identity Agents.",
    ),
)

RPC_ONLY_FIELDS = {
    "skill.update": {
        "expected_content_revision": "The Skill editor binds a save to the inspected document."
    },
    "skill.usage": {
        "include_overview": "The Skill manager combines recent use with operator learning history."
    },
    "skill.create": {
        "expected_incarnation": "Binds the operator's selected private Skill home to its Agent."
    },
    "skill.install": {
        "expected_incarnation": "Keeps the operator's package choices on the selected Agent."
    },
    "skill.revert": {
        "expected_incarnation": "Binds the operator's Skill activity revision to its owner."
    },
}

SERVICE_EXCLUSIONS = {
    "skill.set_pinned": "Only a human writer may change Skill pin protection.",
    "skill.activity": "The Skill manager lists operator actions and their undo bindings.",
}
