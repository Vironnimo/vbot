"""Operation schemas."""

from __future__ import annotations

from ._extension_values import (
    Json,
)
from .wiki_text import WIKI_PARAMETERS

_PAGE = {
    "type": "object",
    "properties": {
        "cursor": {"type": "string"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
    },
    "additionalProperties": False,
}

_PROFILE_INPUT = {
    "type": "object",
    "description": (
        "Complete profile; get the current profile before replacement. Choose Model, Tool, "
        "Skill, and Project ids from catalog. For creation, replace the example's Model and "
        "absolute server directory. working_directory can instead be "
        "{kind: project, project_id: <id>}. Formation rows also accept thinking_effort, "
        "temperature, top_p, fallback_models, and repository_profile (a "
        "Team agent id from the selected Project in catalog; omit to use "
        "participant settings). A row without a Team agent can select its own permission_profile "
        "from catalog.permission_profiles. Optional profile fields: slug, tool_access "
        "({mode: selected, allowed: [...]}), tools (per-Tool settings), allowed_skills, "
        "instructions, prompt_blocks, reminders, delivery, and compaction_policy. When "
        "tool_access or allowed_skills is omitted on save, catalog.agent_defaults supplies "
        "the starting values stored in the profile. compaction_policy is "
        "null to use the global Compaction settings, or one complete Policy for every "
        "participant: {enabled (automatic Compaction), "
        "trigger: {type: context_ratio, threshold in (0, 1], optional tokens} or "
        "{type: input_tokens, tokens}, strategy: {type: summary_tail, tail_tokens, "
        "summary_model (null uses the participant's Model)} or {type: continuation}}. "
        "catalog returns prompt_defaults and reminder_texts; use those to compose instructions. "
        "Save returns the full normalized profile with defaults and revision. Updating "
        "preserves its id and uses that revision as expected_revision; creation uses null."
    ),
    "properties": {
        "permission_ceiling_profile": {
            "type": ["string", "null"],
            "description": "A name from catalog.permission_profiles that limits every participant.",
        },
    },
    "examples": [
        {
            "schema_version": 1,
            "name": "Review",
            "participants": [{"model": "<model-id-from-catalog>", "count": 2}],
            "working_directory": {"kind": "directory", "path": "<absolute-server-directory>"},
        }
    ],
}

_OPERATION_SCHEMAS: dict[str, Json] = {
    "profiles.preview": {
        "type": "object",
        "properties": {
            "profile": _PROFILE_INPUT,
            "formation_index": {"type": "integer", "minimum": 0},
        },
        "required": ["profile"],
        "additionalProperties": False,
    },
    "catalog": {"type": "object", "properties": {}, "additionalProperties": False},
    "profiles.list": _PAGE,
    "profiles.get": {
        "type": "object",
        "properties": {"profile_id": {"type": "string", "minLength": 1}},
        "required": ["profile_id"],
        "additionalProperties": False,
    },
    "profiles.save": {
        "type": "object",
        "properties": {
            "profile": _PROFILE_INPUT,
            "expected_revision": {"type": ["integer", "null"], "minimum": 1},
        },
        "required": ["profile", "expected_revision"],
        "additionalProperties": False,
    },
    "profiles.delete": {
        "type": "object",
        "properties": {
            "profile_id": {"type": "string", "minLength": 1},
            "expected_revision": {"type": "integer", "minimum": 1},
        },
        "required": ["profile_id", "expected_revision"],
        "additionalProperties": False,
    },
    "swarms.list": _PAGE,
    "swarms.get": {
        "type": "object",
        "properties": {
            "swarm_id": {"type": "string", "minLength": 1},
            "include_snapshot": {"type": "boolean"},
        },
        "required": ["swarm_id"],
        "additionalProperties": False,
    },
    "swarms.delete": {
        "type": "object",
        "properties": {"swarm_id": {"type": "string", "minLength": 1}},
        "required": ["swarm_id"],
        "additionalProperties": False,
    },
    "swarms.events": {
        "type": "object",
        "properties": {
            "cursor": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            "swarm_id": {"type": "string", "minLength": 1},
        },
        "required": ["swarm_id"],
        "additionalProperties": False,
    },
    "swarms.settings": {
        "type": "object",
        "properties": {
            "swarm_id": {"type": "string", "minLength": 1},
            "delivery": {"type": "object"},
            "expected_revision": {"type": "integer", "minimum": 1},
            "request_id": {"type": "string", "minLength": 1, "maxLength": 128},
        },
        "required": ["swarm_id", "delivery", "expected_revision", "request_id"],
        "additionalProperties": False,
    },
    "swarms.start": {
        "type": "object",
        "properties": {
            "profile_id": {"type": "string", "minLength": 1},
            "prompt": {"type": "string", "minLength": 1, "maxLength": 16000},
            "request_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "expected_profile_revision": {"type": "integer", "minimum": 1},
            "working_directory": {"type": "string", "minLength": 1},
        },
        "required": ["profile_id", "prompt", "request_id"],
        "additionalProperties": False,
    },
    "swarms.stop": {
        "type": "object",
        "properties": {
            "swarm_id": {"type": "string", "minLength": 1},
            "request_id": {"type": "string", "minLength": 1, "maxLength": 128},
        },
        "required": ["swarm_id", "request_id"],
        "additionalProperties": False,
    },
    "swarms.resume": {
        "type": "object",
        "properties": {
            "swarm_id": {"type": "string", "minLength": 1},
            "participant_id": {"type": "string", "minLength": 1},
            "request_id": {"type": "string", "minLength": 1, "maxLength": 128},
        },
        "required": ["swarm_id", "request_id"],
        "additionalProperties": False,
    },
    "swarms.usage": {
        "type": "object",
        "properties": {
            "swarm_id": {"type": "string", "minLength": 1},
            "participant_id": {"type": "string", "minLength": 1},
        },
        "required": ["swarm_id"],
        "additionalProperties": False,
    },
    "board.list": {
        "type": "object",
        "properties": {
            "swarm_id": {"type": "string", "minLength": 1},
            "cursor": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        },
        "required": ["swarm_id"],
        "additionalProperties": False,
    },
    "board.read": {
        "type": "object",
        "properties": {
            "swarm_id": {"type": "string", "minLength": 1},
            "discussion_id": {"type": "string", "minLength": 1},
            "message_id": {"type": "string", "minLength": 1},
            "cursor": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            "after": {
                "type": "integer",
                "minimum": 0,
                "description": (
                    "Post number; read only the discussion's posts numbered above it, oldest "
                    "first. When has_more is true, repeat with the last returned post's number."
                ),
            },
            "before": {
                "type": "integer",
                "minimum": 1,
                "description": (
                    "Post number; read the page of the discussion's posts that ends just "
                    "below it. Its cursor continues with earlier posts."
                ),
            },
        },
        "required": ["swarm_id"],
        "additionalProperties": False,
    },
    "board.post": {
        "type": "object",
        "properties": {
            "swarm_id": {"type": "string", "minLength": 1},
            "discussion_id": {"type": "string", "minLength": 1},
            "text": {"type": "string", "minLength": 1, "maxLength": 16000},
            "reply_to": {"type": "string", "minLength": 1},
            "recipients": {"type": "array", "items": {"type": "string", "minLength": 1}},
            "request_id": {"type": "string", "minLength": 1, "maxLength": 128},
        },
        "required": ["swarm_id", "text", "request_id"],
        "additionalProperties": False,
    },
}


_OPERATION_SCHEMAS["wiki"] = {
    **WIKI_PARAMETERS,
    "properties": {
        # since_revision is a swarm_wiki read option; the Store reads revisions as they are.
        **{
            name: value
            for name, value in WIKI_PARAMETERS["properties"].items()
            if name != "since_revision"
        },
        "swarm_id": {"type": "string"},
        "request_id": {"type": "string"},
    },
    "required": ["action", "swarm_id"],
    "additionalProperties": False,
}
