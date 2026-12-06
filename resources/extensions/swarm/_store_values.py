"""Store values."""

# ruff: noqa: E501
# mypy: disable-error-code=no-any-return

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from core.permissions import normalize_permission_profile_name
from core.sessions import DeliveryReceipt, SessionAddress
from core.settings.agent_defaults import validate_fallback_chain
from core.settings.normalizers import normalize_compaction_policy
from core.settings.settings import (
    SettingsValidationError,
    validate_temperature,
    validate_thinking_effort,
    validate_top_p,
)
from core.tools.availability import normalize_tool_access
from core.utils.errors import StorageError
from core.utils.ids import new_id

Json = dict[str, Any]

# Participants refer to a post by its Board number ("#42"), to a discussion by its
# number ("d2") and to a Wiki page by its number ("w3"); each is exact within one
# Swarm. Stored IDs stay valid too.
_POST_NUMBER = re.compile(r"#?(\d+)")
_DISCUSSION_NUMBER = re.compile(r"[dD]?(\d+)")
_WIKI_NUMBER = re.compile(r"[wW]?(\d+)")


def post_ref(sequence: int) -> str:
    return f"#{sequence}"


def discussion_ref(sequence: int) -> str:
    return f"d{sequence}"


def wiki_ref(number: int) -> str:
    return f"w{number}"


def post_number(value: str) -> int | None:
    """Return the Board number ``value`` names ("#42" or "42"), or None."""
    match = _POST_NUMBER.fullmatch(value.strip())
    return int(match.group(1)) if match else None


def discussion_number(value: str) -> int | None:
    """Return the discussion number ``value`` names ("d2" or "2"), or None."""
    match = _DISCUSSION_NUMBER.fullmatch(value.strip())
    return int(match.group(1)) if match else None


def wiki_number(value: str) -> int | None:
    """Return the Wiki page number ``value`` names ("w3" or "3"), or None."""
    match = _WIKI_NUMBER.fullmatch(value.strip())
    return int(match.group(1)) if match else None


_PROFILE_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]*\Z")

_MAX_LIMIT = 100

_DELIVERY_ROUTES = frozenset({"main", "discussion", "ping"})

_DELIVERY_MODES = frozenset({"all", "idle", "pull"})

_MUTABLE_SWARM_STATES = frozenset({"preparing", "running", "idle", "needs_attention"})

_PARTICIPANT_STATES = frozenset({"idle", "running", "failed", "cancelled", "interrupted"})

_DELIVERY_DEFAULTS: Json = {
    "main": {"mode": "all", "wake_idle": True},
    "discussion": {"mode": "all", "wake_idle": True},
    "ping": {"mode": "all", "wake_idle": True},
    "coalesce_ms": 250,
    "batch_messages": 20,
    "batch_chars": 24_000,
}

DeliveryReceiptLookup = Callable[[SessionAddress, str, str, str], Awaitable[DeliveryReceipt | None]]


def _permission_selections(profile: Json) -> list[tuple[str, Any]]:
    selections = [("permission_ceiling_profile", profile.get("permission_ceiling_profile"))]
    rows = profile.get("participants")
    if isinstance(rows, list):
        selections.extend(
            ("permission_profile", row.get("permission_profile"))
            for row in rows
            if isinstance(row, dict)
        )
    return [(field, name) for field, name in selections if name is not None]


class SwarmStoreError(Exception):
    """A stable structured persistence error with no runtime guidance text.

    ``details`` carries structured facts a caller may explain, such as the
    current revision or the locations of an ambiguous Wiki passage.
    """

    def __init__(self, code: str, *, field: str | None = None, details: Json | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.field = field
        self.details = details or {}


@dataclass(frozen=True)
class Page:
    entries: tuple[Json, ...]
    has_more: bool
    cursor: str | None


def _validate_profile(value: Mapping[str, Any]) -> Json:
    profile = _json_object(value)
    allowed = {
        "schema_version",
        "id",
        "revision",
        "slug",
        "name",
        "participants",
        "working_directory",
        "tool_access",
        "tools",
        "allowed_skills",
        "instructions",
        "prompt_blocks",
        "reminders",
        "delivery",
        "compaction_policy",
        "permission_ceiling_profile",
    }
    if set(profile) - allowed:
        raise SwarmStoreError("invalid_arguments")
    if type(profile.get("schema_version")) is not int or profile["schema_version"] != 1:
        raise SwarmStoreError("invalid_arguments", field="schema_version")
    if "id" not in profile:
        profile["id"] = new_id("prf")
    if not isinstance(profile["id"], str) or not profile["id"]:
        raise SwarmStoreError("invalid_arguments", field="id")
    profile.setdefault("slug", profile["id"])
    if not isinstance(profile.get("slug"), str) or _PROFILE_SLUG.fullmatch(profile["slug"]) is None:
        raise SwarmStoreError("invalid_arguments", field="slug")
    _text(profile.get("name"), "name", 120)
    participants = profile.get("participants")
    if not isinstance(participants, list) or not participants:
        raise SwarmStoreError("invalid_arguments", field="participants")
    normalized_participants: list[Json] = []
    for item in participants:
        normalized_participants.append(_formation(item))
    profile["participants"] = normalized_participants
    cwd = profile.get("working_directory")
    if not isinstance(cwd, dict) or cwd.get("kind") not in {"project", "directory"}:
        raise SwarmStoreError("invalid_arguments", field="working_directory")
    cwd_key = "project_id" if cwd["kind"] == "project" else "path"
    if set(cwd) != {"kind", cwd_key} or not isinstance(cwd.get(cwd_key), str) or not cwd[cwd_key]:
        raise SwarmStoreError("invalid_arguments", field="working_directory")
    # Every saved profile stores its own Tool access and Skills explicitly.
    raw_tool_access = profile.get("tool_access")
    if raw_tool_access is None:
        if "tool_access" in profile:
            raise SwarmStoreError("invalid_arguments", field="tool_access")
        profile["tool_access"] = {"mode": "selected", "allowed": []}
    else:
        try:
            normalized_access = normalize_tool_access(raw_tool_access)
        except ValueError as error:
            raise SwarmStoreError("invalid_arguments", field="tool_access") from error
        if normalized_access.mode != "selected":
            raise SwarmStoreError("invalid_arguments", field="tool_access")
        profile["tool_access"] = normalized_access.to_dict()
    tools = profile.get("tools", {})
    if not isinstance(tools, dict) or any(
        not isinstance(name, str) or not name or not isinstance(settings, dict)
        for name, settings in tools.items()
    ):
        raise SwarmStoreError("invalid_arguments", field="tools")
    allowed_skills = profile.get("allowed_skills", [])
    if not isinstance(allowed_skills, list) or any(
        not isinstance(skill, str) or not skill for skill in allowed_skills
    ):
        raise SwarmStoreError("invalid_arguments", field="allowed_skills")
    profile["allowed_skills"] = list(allowed_skills)
    instructions = profile.get("instructions", "")
    if not isinstance(instructions, str):
        raise SwarmStoreError("invalid_arguments", field="instructions")
    from .agent_text import DEFAULT_PROMPT_BLOCKS, DEFAULT_REMINDERS

    prompt_blocks = profile.get("prompt_blocks", DEFAULT_PROMPT_BLOCKS)
    if (
        not isinstance(prompt_blocks, list)
        or any(
            not isinstance(item, str) or ":" not in item or item == "core:agent_body"
            for item in prompt_blocks
        )
        or len(set(prompt_blocks)) != len(prompt_blocks)
    ):
        raise SwarmStoreError("invalid_arguments", field="prompt_blocks")
    reminders = profile.get("reminders", DEFAULT_REMINDERS)
    if (
        not isinstance(reminders, dict)
        or set(reminders) != set(DEFAULT_REMINDERS)
        or any(type(value) is not bool for value in reminders.values())
    ):
        raise SwarmStoreError("invalid_arguments", field="reminders")
    profile["prompt_blocks"] = list(prompt_blocks)
    profile["reminders"] = dict(reminders)
    profile["delivery"] = _delivery(profile.get("delivery", {}))
    profile["compaction_policy"] = _compaction_policy(profile.get("compaction_policy"))
    if profile.get("permission_ceiling_profile") is not None:
        _profile_name(profile["permission_ceiling_profile"], "permission_ceiling_profile")
    profile.setdefault("tools", {})
    profile.setdefault("instructions", "")
    if "revision" in profile:
        _revision(profile["revision"], "revision", allow_zero=True)
    else:
        profile["revision"] = 0
    return profile


def _profile_name(value: object, field: str) -> str:
    try:
        return normalize_permission_profile_name(value)
    except ValueError as error:
        raise SwarmStoreError("invalid_arguments", field=field) from error


def _formation(value: object) -> Json:
    if not isinstance(value, dict):
        raise SwarmStoreError("invalid_arguments", field="participants")
    allowed = {
        "model",
        "count",
        "thinking_effort",
        "temperature",
        "top_p",
        "fallback_models",
        "repository_profile",
        "permission_profile",
    }
    if set(value) - allowed or set(value) < {"model", "count"}:
        raise SwarmStoreError("invalid_arguments", field="participants")
    model = value.get("model")
    count = value.get("count")
    if not isinstance(model, str) or not model.strip() or type(count) is not int or count < 1:
        raise SwarmStoreError("invalid_arguments", field="participants")
    formation: Json = {"model": model, "count": count}
    if "repository_profile" in value:
        reference = value["repository_profile"]
        if not isinstance(reference, str) or not reference.strip():
            raise SwarmStoreError("invalid_arguments", field="repository_profile")
        formation["repository_profile"] = reference
    if value.get("permission_profile") is not None:
        if "repository_profile" in formation:
            raise SwarmStoreError("invalid_arguments", field="permission_profile")
        formation["permission_profile"] = _profile_name(
            value["permission_profile"], "permission_profile"
        )
    # "" is the retired Provider default: the participant uses the shared default.
    if value.get("thinking_effort") not in (None, ""):
        try:
            formation["thinking_effort"] = validate_thinking_effort(
                value["thinking_effort"], label="thinking_effort", allow_none=True
            )
        except SettingsValidationError as error:
            raise SwarmStoreError("invalid_arguments", field="participants") from error
    if "temperature" in value:
        try:
            formation["temperature"] = validate_temperature(
                value["temperature"], label="temperature", allow_none=True
            )
        except SettingsValidationError as error:
            raise SwarmStoreError("invalid_arguments", field="participants") from error
    if "top_p" in value:
        try:
            formation["top_p"] = validate_top_p(value["top_p"], label="top_p", allow_none=True)
        except SettingsValidationError as error:
            raise SwarmStoreError("invalid_arguments", field="participants") from error
    if "fallback_models" in value:
        try:
            formation["fallback_models"] = validate_fallback_chain(value["fallback_models"])
        except ValueError as error:
            raise SwarmStoreError("invalid_arguments", field="participants") from error
    return formation


def _compaction_policy(value: object) -> Json | None:
    """Return ``None`` (participants inherit) or one complete normalized Policy."""
    if value is None:
        return None
    try:
        return normalize_compaction_policy(value)
    except StorageError as error:
        raise SwarmStoreError("invalid_arguments", field="compaction_policy") from error


def _delivery(value: object) -> Json:
    if not isinstance(value, dict):
        raise SwarmStoreError("invalid_arguments", field="delivery")
    allowed = _DELIVERY_ROUTES | {"coalesce_ms", "batch_messages", "batch_chars"}
    if set(value) - allowed:
        raise SwarmStoreError("invalid_arguments", field="delivery")
    delivery = _copy(_DELIVERY_DEFAULTS)
    for route in _DELIVERY_ROUTES:
        route_value = value.get(route, {})
        if not isinstance(route_value, dict) or set(route_value) - {"mode", "wake_idle"}:
            raise SwarmStoreError("invalid_arguments", field="delivery")
        mode = route_value.get("mode", delivery[route]["mode"])
        wake_idle = route_value.get("wake_idle", delivery[route]["wake_idle"])
        if not isinstance(mode, str) or mode not in _DELIVERY_MODES or type(wake_idle) is not bool:
            raise SwarmStoreError("invalid_arguments", field="delivery")
        delivery[route] = {"mode": mode, "wake_idle": wake_idle}
    for key, minimum, maximum in (
        ("coalesce_ms", 0, 5_000),
        ("batch_messages", 1, 100),
        ("batch_chars", 16_000, 128_000),
    ):
        item = value.get(key, delivery[key])
        if type(item) is not int or not minimum <= item <= maximum:
            raise SwarmStoreError("invalid_arguments", field="delivery")
        delivery[key] = item
    return delivery


def _revision(value: object, field: str, *, allow_zero: bool = False) -> None:
    if type(value) is not int or value < (0 if allow_zero else 1):
        raise SwarmStoreError("invalid_arguments", field=field)


def _json_object(value: Mapping[str, Any]) -> Json:
    if not isinstance(value, Mapping):
        raise SwarmStoreError("invalid_arguments")
    try:
        return json.loads(json.dumps(dict(value), ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError) as error:
        raise SwarmStoreError("invalid_arguments") from error


def _text(value: object, field: str, maximum: int) -> None:
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise SwarmStoreError("invalid_arguments", field=field)


def _request_id(value: object) -> None:
    if not isinstance(value, str) or not 1 <= len(value) <= 128:
        raise SwarmStoreError("invalid_arguments", field="request_id")


def _recipient_ids(values: Sequence[str]) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or any(not isinstance(value, str) for value in values):
        raise SwarmStoreError("invalid_arguments", field="recipients")
    return tuple(sorted(set(values)))


def mentioned_participants(text: str, names: Mapping[str, str]) -> list[str]:
    """Return the IDs of participants ``text`` names with "@" before their display name or ID.

    Any case matches. A name without "@" is a mention, not an address: Agents name
    peers in credits and ownership notes far more often than they address them.
    Longer names match first, so "@Zoe12" is never read as "@Zoe".
    """

    by_name = {name: participant_id for participant_id, name in names.items()}
    if not by_name:
        return []
    by_name.update({participant_id: participant_id for participant_id in names})
    by_folded = {name.casefold(): participant_id for name, participant_id in by_name.items()}
    alternation = "|".join(re.escape(name) for name in sorted(by_name, key=len, reverse=True))
    found: list[str] = []
    for match in re.finditer(rf"(?<!\w)@({alternation})(?!\w)", text, re.IGNORECASE):
        participant_id = by_folded.get(match.group(1).casefold())
        if participant_id is not None and participant_id not in found:
            found.append(participant_id)
    return found


def _limit(value: int) -> int:
    if type(value) is not int or not 1 <= value <= _MAX_LIMIT:
        raise SwarmStoreError("invalid_arguments", field="limit")
    return value


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _load(value: str) -> Json:
    return json.loads(value)


def _copy(value: Json) -> Json:
    return _load(_dump(value))


def _hash(value: Any) -> str:
    return hashlib.sha256(_dump(value).encode()).hexdigest()


def _page(entries: list[Json], limit: int, cursor: str) -> Page:
    more = len(entries) > limit
    return Page(tuple(entries[:limit]), more, cursor if more else None)


def _post(row: sqlite3.Row) -> Json:
    value = {
        "id": row["id"],
        "sequence": row["sequence"],
        "created_at": row["created_at"],
        "discussion_id": row["discussion_id"],
        "author": {
            "kind": row["author_kind"],
            "id": row["author_id"],
            "name": row["author_name"],
        },
        "text": row["text"],
        "reply_to": row["reply_to"],
        "recipients": _load(row["recipients_json"]),
    }
    # sqlite3.Row membership checks values, not column names.
    columns = row.keys()
    if "route_class" in columns and row["route_class"] is not None:
        value["route_class"] = row["route_class"]
    # Pages of a discussion say whether a post in the reader's audience reached it yet.
    if "pending" in columns and row["pending"] is not None:
        value["pending"] = bool(row["pending"])
    for name in ("discussion_title", "discussion_sequence", "reply_sequence"):
        if name in columns:
            value[name] = row[name]
    return value
