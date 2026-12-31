"""Shared RPC response payload mappers."""

from __future__ import annotations

import copy
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import cache, partial
from typing import Any, cast

from core.chat import ChatMessage
from core.chat.model_resolution import resolve_agent_context_window
from core.chat.output_files import history_file_references
from core.compaction import effective_compaction_policy
from core.models.models import Model
from core.permissions import PermissionRules, permission_rules_to_dict
from core.providers.providers import (
    model_has_zdr,
    model_is_local,
    resolve_effective_context_window,
)
from core.providers.wire_observations import EXCLUSIVE_GROUP_SEPARATOR
from core.runs import QueuedRunItem, Run
from core.sessions import SessionMessagePage
from core.settings import AgentDefaults
from core.tools import is_tool_result_envelope
from core.utils.workers import OwnerWorkerPools

JsonObject = dict[str, Any]
RUN_PROJECTION_WORKERS = OwnerWorkerPools[str](name="run-projection", max_workers=2)
_FILE_URL_PATTERN = re.compile(r"/api/files/[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_LOGGER = logging.getLogger("vbot.server.rpc.payloads")


def projected_file_urls(value: Any, delivery: Any) -> list[str]:
    """List verified file capabilities in an already-sanitized public payload."""
    return verified_file_urls(file_url_candidates(value), delivery)


def file_url_candidates(value: Any) -> list[str]:
    """List distinct file capability URLs in a public payload, unverified.

    Pure text scanning without filesystem access, so the Event Loop can decide
    whether a payload needs :func:`verified_file_urls` at all.
    """
    urls: dict[str, None] = {}

    def visit(item: Any) -> None:
        if isinstance(item, dict):
            for child in item.values():
                visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)
        elif isinstance(item, str):
            for url in _FILE_URL_PATTERN.findall(item):
                urls[url] = None

    visit(value)
    return list(urls)


def verified_file_urls(urls: list[str], delivery: Any) -> list[str]:
    """Keep verified local files and signed remote grants without opening SSH here.

    Verification reads the filesystem, so async callers run it on a worker pool.
    """
    return [
        url
        for url in urls
        if delivery.resolve_token(token := url.removeprefix("/api/files/")) is not None
        or delivery.ssh_claims(token) is not None
    ]


async def _run_response(
    run: Run,
    *,
    final_message: ChatMessage | None = None,
    sse_url: str | None = None,
    file_delivery: Any | None = None,
    include_events: bool = True,
) -> JsonObject:
    response: JsonObject = {
        "run_id": run.id,
        "agent_id": run.agent_id,
        "session_id": run.session_id,
        "run_kind": run.run_kind.value,
        "status": run.status.value,
        "started_at": run.created_at,
        "iteration_count": run.iteration_count,
        "controls": run.controls(),
        "controls_sequence": run.last_sequence,
        "timeline_url": f"/api/runs/{run.id}/timeline",
    }
    if include_events:
        response["events"] = [event.to_dict() for event in run.events]
    if final_message is not None:
        response["message"] = final_message.to_dict()
    if sse_url is not None:
        response["sse_url"] = sse_url
    # Read Run-owned fields before yielding; a worker projects this snapshot,
    # never a Run that can finish or admit more events while projection waits.
    return cast(
        JsonObject,
        await remove_opaque_provider_metadata_async(
            response, run_id=run.id, file_delivery=file_delivery
        ),
    )


def _queued_response(item: QueuedRunItem, session_id: str) -> JsonObject:
    return {
        "queued": True,
        "session_id": session_id,
        "item": item.to_dict(),
    }


def _history_record(message: ChatMessage) -> JsonObject:
    record = message.display_fields()
    if message.role == "assistant" and isinstance(message.content, str):
        files = history_file_references(message.content, message.output_files or [])
        if files and files is not message.output_files:
            record["output_files"] = [file.to_dict() for file in files]
    return record


def _visible_message(message: ChatMessage, *, file_delivery: Any | None = None) -> JsonObject:
    return cast(
        JsonObject,
        remove_opaque_provider_metadata(_history_record(message), file_delivery=file_delivery),
    )


# Session records a History page may carry that no client shows.
_INTERNAL_HISTORY_ROLES = frozenset({"note", "history_edit"})


def history_message(message: ChatMessage, *, file_delivery: Any | None = None) -> JsonObject | None:
    """Project one History record for clients, or ``None`` for an internal record.

    Notes are internal. A note that records a Model fallback switch appears as
    its display notice, role ``model_fallback`` with both Models; one that
    records a goal change appears as role ``goal_event`` with its fields; one
    that delivers ``message_parent`` messages appears as role
    ``subagent_message`` with those ``messages``; one that delivers widget
    states the user sent appears as role ``widget_state`` with those
    ``widgets``. None carries the note's Model-facing text.
    """
    if message.role == "note" and message.model_fallback is not None:
        return {
            "id": message.id,
            "timestamp": message.timestamp,
            "role": "model_fallback",
            **({"run_id": message.run_id} if message.run_id is not None else {}),
            **message.model_fallback.to_dict(),
        }
    if message.role == "note" and message.goal_event is not None:
        return {
            "id": message.id,
            "timestamp": message.timestamp,
            "role": "goal_event",
            **({"run_id": message.run_id} if message.run_id is not None else {}),
            **message.goal_event.to_dict(),
        }
    if message.role == "note" and message.subagent_messages:
        return {
            "id": message.id,
            "timestamp": message.timestamp,
            "role": "subagent_message",
            **({"run_id": message.run_id} if message.run_id is not None else {}),
            "messages": [entry.to_dict() for entry in message.subagent_messages],
        }
    if message.role == "note" and message.widget_states:
        return {
            "id": message.id,
            "timestamp": message.timestamp,
            "role": "widget_state",
            **({"run_id": message.run_id} if message.run_id is not None else {}),
            "widgets": [entry.to_dict() for entry in message.widget_states],
        }
    if message.role in _INTERNAL_HISTORY_ROLES:
        return None
    return _visible_message(message, file_delivery=file_delivery)


@dataclass(frozen=True)
class _WindowFiles:
    fields: JsonObject


def windowed_history_message(
    message: ChatMessage, *, file_delivery: Any | None
) -> JsonObject | None:
    """A private fold input; project the window's items before delivering them."""
    if file_delivery is not None:
        # These fields stay attached to their Message or Tool display through
        # the semantic fold. Sign only the rows the window will deliver.
        if message.role == "assistant" and message.output_files:
            record = _history_record(message)
            references = record.pop("output_files")
            return {
                **remove_opaque_provider_metadata(record, file_delivery=file_delivery),
                "widget_reference": _WindowFiles({"output_files": references}),
            }
        if message.role == "tool" and isinstance(message.tool_display, dict):
            fields = _FILE_PROJECTION_FIELDS.intersection(message.tool_display)
            if fields:
                record = message.to_dict()
                display = dict(record["tool_display"])
                references = {key: display.pop(key) for key in fields}
                record["tool_display"] = display
                projected = remove_opaque_provider_metadata(record, file_delivery=file_delivery)
                projected["tool_display"]["widget_reference"] = _WindowFiles(references)
                return cast(JsonObject, projected)
    return history_message(message, file_delivery=file_delivery)


def history_records(
    page: SessionMessagePage, *, file_delivery: Any | None, defer_files: bool
) -> list[JsonObject]:
    """Keep exact record positions through filtering, including on Run-only reads."""
    project = windowed_history_message if defer_files else history_message
    records = []
    for index, message in enumerate(page.messages):
        record = project(message, file_delivery=file_delivery)
        if record is None:
            continue
        if page.record_sequences:
            sequence = page.record_sequences[index]
            record["history_sequence"] = sequence
            if sequence in page.editable_sequences:
                record["editable"] = True
        if page.record_run_ids:
            record["history_run_id"] = page.record_run_ids[index]
        records.append(record)
    if page.timeline_structure:
        if not defer_files:
            raise ValueError("A windowed History read requires a windowed projection")
        records.extend(page.timeline_structure)
        records.sort(key=lambda record: record["history_sequence"])
    return records


def _agent_context_window(state: Any, agent: Any) -> int | None:
    """Return the effective Context window of the route the Agent's Model resolves to.

    The Connection resolves as a Run's does, so a Model whose window differs per
    Connection reports the window of the Connection it runs on, through the
    shared effective chain (:func:`resolve_agent_context_window`). ``None`` only
    when the Model string is unusable or the Model is unknown. Blocking: reads
    credential state.
    """
    return resolve_agent_context_window(
        state.runtime, agent, local_context_windows=partial(_local_context_windows, state)
    )


def _local_context_windows(state: Any) -> Mapping[str, Any]:
    """Return the Runtime's live local-model window map, or empty."""
    try:
        return cast(Mapping[str, Any], state.runtime.local_context_windows())
    except AttributeError:
        return {}


def _provider_config(state: Any, provider_id: str) -> Any:
    """Return the ProviderConfig for the read-side window default, or None."""
    try:
        return state.runtime.providers.get(provider_id)
    except KeyError, AttributeError:
        return None


def _global_compaction_policy_loader(state: Any) -> Callable[[], JsonObject]:
    """Return a loader for the global Compaction Policy, read at most once."""
    storage = state.runtime.storage
    loaded: list[JsonObject] = []

    def load() -> JsonObject:
        if not loaded:
            loaded.append(storage.load_compaction_settings())
        return loaded[0]

    return load


@dataclass(frozen=True)
class AgentResponseDefaults:
    agent: AgentDefaults
    tool_loading: JsonObject
    permission_rules: JsonObject | None
    compaction: Callable[[], JsonObject]
    local_windows: Callable[[], Mapping[str, Any]]

    @classmethod
    def read(cls, state: Any) -> AgentResponseDefaults:
        resolver = state.runtime.agent_resolver
        defaults = resolver.agent_defaults()
        return cls(
            defaults,
            resolver.inherited_tool_loading(defaults=defaults),
            resolver.inherited_permission_rules(defaults=defaults),
            _global_compaction_policy_loader(state),
            cache(partial(_local_context_windows, state)),
        )

    def inherited_payload(self) -> JsonObject:
        """The settings an operator sees while the Agent inherits them."""
        return {
            "tool_loading_default": self.tool_loading,
            "permission_rules_default": self.permission_rules,
        }


def _agent_response(
    state: Any,
    agent: Any,
    persisted: Any = None,
    *,
    placement: Any = None,
    defaults: AgentResponseDefaults | None = None,
    include_shared_defaults: bool = True,
) -> JsonObject:
    """Build an Identity Agent's payload.

    *persisted* is the Agent's ``get_raw`` view when the caller already holds
    it, as a roster read does; otherwise it is read here, once.
    """
    if persisted is None:
        persisted = state.runtime.agents.get_raw(agent.id)
    defaults = defaults or AgentResponseDefaults.read(state)
    effective = state.runtime.agent_resolver.effective_config_for_identity(
        persisted, defaults=defaults.agent
    )
    agent_policy = getattr(agent, "compaction_policy", None)
    if not isinstance(agent_policy, dict):
        agent_policy = None
    return {
        "id": agent.id,
        "name": agent.name,
        "placement": placement
        if placement is not None
        else state.runtime.agents.resolved_placement(agent),
        "extension_owner": agent.extension_owner,
        # What the Agent is for, written by the user; empty when none is set.
        "description": getattr(agent, "description", ""),
        "model": agent.model,
        "fallback_models": list(getattr(agent, "fallback_models", ()) or ()),
        "workspace": agent.workspace,
        "root_project_id": getattr(agent, "root_project_id", None),
        # The location a fresh agent's workspace is seeded to
        # (``agents/<id>/workspace/``), resolved to the same string form as
        # ``workspace`` above. The editor shows a "set to default" action when
        # ``workspace`` differs from this (a custom identity/Memory home).
        "default_workspace": state.runtime.agents.default_workspace(agent.id),
        "temperature": agent.temperature,
        "top_p": agent.top_p,
        "thinking_effort": agent.thinking_effort,
        "memory_prompt_mode": agent.memory_prompt_mode,
        "project_memory_enabled": getattr(
            agent, "project_memory_enabled", agent.memory_prompt_mode != "off"
        ),
        "tool_access": agent.tool_access.to_dict(),
        "allowed_skills": list(agent.allowed_skills),
        **(defaults.inherited_payload() if include_shared_defaults else {}),
        "excluded_skills": list(getattr(agent, "excluded_skills", ()) or ()),
        "context_commands": list(getattr(agent, "context_commands", ()) or ()),
        "tools": dict(getattr(agent, "tools", {})),
        "custom_system_prompt_enabled": bool(agent.custom_system_prompt_enabled),
        "librarian_enabled": getattr(agent, "librarian_enabled", True) is not False,
        # Which built-in Agent this is (``librarian``, ``live_voice``, ``live_backend``),
        # ``None`` for the user's Agents.
        "builtin": getattr(agent, "builtin", None),
        "compaction_policy": dict(agent_policy) if agent_policy is not None else None,
        "effective_compaction_policy": effective_compaction_policy(
            None, agent_policy, defaults.compaction
        ),
        # On-demand Tools the Agent runs with, its own parts filled in from the shared
        # default (``config.tool_loading`` holds its own); ``None`` while neither sets one.
        "tool_loading": _tool_loading_payload(agent),
        # The Permission Rules the Agent runs with, its own parts filled in from the
        # shared default (``config.permission_rules`` holds its own); ``None`` is full
        # access. Built-in Agents always have full access.
        "permission_profile": getattr(persisted, "permission_profile", None),
        "permission_rules": effective["permission_rules"]["value"],
        # ``None`` while the Agent has no current Session (a new conversation).
        "current_session_id": agent.current_session_id or None,
        "context_window": resolve_agent_context_window(
            state.runtime, agent, local_context_windows=defaults.local_windows
        ),
        # Raw own values (pre-default-bake), so the editor can distinguish an
        # explicit per-agent value from an inherited global default. Top-level keys
        # above keep today's baked semantics unchanged.
        "config": _agent_raw_config(persisted),
        # Per-field effective value + winning tier ("agent"/"global_default"/null),
        # the provenance seam shared with the resolver.
        "effective": effective,
        "created_at": agent.created_at,
        "updated_at": agent.updated_at,
    }


def _tool_loading_payload(agent: Any) -> JsonObject | None:
    tool_loading = getattr(agent, "tool_loading", None)
    return copy.deepcopy(tool_loading) if isinstance(tool_loading, dict) else None


def _permission_rules_payload(agent: Any) -> JsonObject | None:
    rules = getattr(agent, "permission_rules", None)
    return permission_rules_to_dict(rules) if isinstance(rules, PermissionRules) else None


def _agent_raw_config(raw: Any) -> JsonObject:
    """Return an identity agent's raw own values (``""``/``None`` preserved)."""
    raw_policy = getattr(raw, "compaction_policy", None)
    if not isinstance(raw_policy, dict):
        raw_policy = None
    return {
        "model": raw.model,
        "fallback_models": list(getattr(raw, "fallback_models", ()) or ()),
        "temperature": raw.temperature,
        "top_p": raw.top_p,
        "thinking_effort": raw.thinking_effort,
        "compaction_policy": dict(raw_policy) if raw_policy is not None else None,
        "tool_loading": _tool_loading_payload(raw),
        "permission_rules": _permission_rules_payload(raw),
        "permission_profile": getattr(raw, "permission_profile", None),
        "tool_access": raw.tool_access.to_dict(),
        "allowed_skills": list(raw.allowed_skills),
    }


def _model_response(
    provider_id: str,
    model: Model,
    *,
    provider_config: Any = None,
    local_context_windows: Any = None,
    connections: Sequence[str] = (),
    compact: bool = False,
) -> JsonObject:
    capabilities = model.capabilities
    response: JsonObject = {
        "id": f"{provider_id}/{model.model_id}",
        "provider_id": provider_id,
        "model_id": model.model_id,
        "name": model.name,
        "capabilities": {
            "vision": capabilities.vision,
            "tools": capabilities.tools,
            "reasoning": {
                "supported": capabilities.reasoning.supported,
                "control": capabilities.reasoning.control,
                "levels": list(capabilities.reasoning.levels),
                "mandatory": capabilities.reasoning.mandatory,
            },
            "input_modalities": list(capabilities.input_modalities),
            "task_types": list(capabilities.task_types),
        },
        "context_window": model.context_window,
        "max_output_tokens": model.max_output_tokens,
        "connections": list(model.connections),
    }
    if not compact:
        response["capabilities"].update(
            json_mode=capabilities.json_mode,
            output_modalities=list(capabilities.output_modalities),
            supported_parameters=list(capabilities.supported_parameters),
        )

    # Keep the Model-wide fact. The first Connection is the one the row
    # offers, and each other Connection carries only its differences.
    local = model_is_local(model.metadata)

    def window_for(connection: str | None) -> int | None:
        window = model.context_window_for(connection) if connection else model.context_window
        if not local:
            # Unknown remote limits stay unknown, even when Chat has a fallback.
            return window
        return resolve_effective_context_window(
            window,
            provider_config,
            model_metadata=model.metadata,
            model_key=f"{provider_id}/{model.model_id}",
            local_context_windows=local_context_windows,
        )

    effective_window = window_for(connections[0] if connections else None)
    if not compact or effective_window != model.context_window:
        response["effective_context_window"] = effective_window
    profiles: dict[str, JsonObject] = {connection: {} for connection in connections}
    for connection in connections[1:]:
        window = window_for(connection)
        if window != effective_window:
            profiles[connection]["effective_context_window"] = window
    response["wire_profiles"] = profiles
    if model_has_zdr(provider_config, model.metadata):
        response["zdr"] = True
    if not compact or local:
        response["local"] = local
    # Shown as hints next to the sampling settings; zero is a valid recommendation.
    if not compact or model.recommended_temperature is not None:
        response["recommended_temperature"] = model.recommended_temperature
    if not compact or model.recommended_top_p is not None:
        response["recommended_top_p"] = model.recommended_top_p
    return response


def _model_detail_response(
    provider_id: str,
    model: Model,
    *,
    provider_config: Any = None,
    local_context_windows: Any = None,
    connections: Sequence[str] = (),
) -> JsonObject:
    """Return the complete public projection of one loaded Model."""

    response = _model_response(
        provider_id,
        model,
        provider_config=provider_config,
        local_context_windows=local_context_windows,
        connections=connections,
    )
    capabilities = response["capabilities"]
    reasoning = capabilities["reasoning"]
    reasoning["budget_max"] = model.capabilities.reasoning.budget_max
    capabilities["supported_voices"] = list(model.capabilities.supported_voices)
    capabilities["task_options"] = _json_compatible(model.capabilities.task_options)
    response["family"] = model.family
    response["metadata"] = _json_compatible(model.metadata)
    return response


def _wire_status_response(status: str, verification: Any, *, compact: bool = False) -> JsonObject:
    """Return how far vBot trusts one Connection's wire profile of a Model."""

    result: JsonObject = {"wire_status": status}
    verified_at = verification.date if verification is not None else None
    if not compact or verified_at is not None:
        result["verified_at"] = verified_at
    return result


def _wire_profile_detail_response(profile: Any, learned: Any) -> JsonObject:
    """Return the compact wire profile of one Connection and its learned facts.

    ``learned`` names only facts live traffic showed, never request or
    response content.
    """

    return {
        **_wire_status_response(profile.status, profile.verification),
        **({"fast_mode": True} if profile.request.fast_mode else {}),
        "protocol": profile.protocol,
        "reasoning_dialect": profile.reasoning.dialect,
        "reasoning_ladder": list(profile.reasoning.ladder),
        "replay_fidelity": profile.replay.fidelity,
        "learned": {
            "reasoning_field": learned.reasoning_field,
            "rejected_parameters": list(learned.rejected_parameters),
            "exclusive_parameters": [
                group.split(EXCLUSIVE_GROUP_SEPARATOR) for group in learned.exclusive_parameters
            ],
            "rejected_efforts": list(learned.rejected_efforts),
            "reasoning_returned": learned.reasoning_returned,
            "max_output_tokens": learned.max_output_tokens,
            "context_window": learned.context_window,
        },
    }


def _json_compatible(value: Any) -> Any:
    """Convert frozen Model mappings and sequences into JSON-native values."""

    if isinstance(value, Mapping):
        return {str(key): _json_compatible(item) for key, item in value.items()}
    if isinstance(value, tuple | list):
        return [_json_compatible(item) for item in value]
    return value


def _tool_response(tool: Any, *, ready: bool) -> JsonObject:
    return {
        "name": tool.name,
        "description": tool.description,
        # Whether the tool can run right now (its readiness predicate, a raising
        # predicate counting as false); the picker/whitelist editor styles a
        # not-ready tool instead of hiding it.
        "ready": ready,
        # Optional English hint explaining the readiness precondition, or null.
        "readiness_hint": getattr(tool, "readiness_hint", None),
        "family": getattr(tool, "family", None),
        "family_label": getattr(tool, "family_label", None),
        "activation": getattr(tool, "activation", "configurable"),
        # One source as its name, several as a list.
        "activation_source": _activation_source(tool),
        "constraints": list(getattr(tool, "constraints", ())),
        "session_scoped": bool(getattr(tool, "session_scoped", False)),
        # The owning extension name, or null for a built-in tool.
        "extension": getattr(tool, "extension", None),
        # Stable contract diagnostics. The fingerprint changes whenever the
        # Tool's input, result, or scheduling contract changes.
        "schema_fingerprint": tool.contract.schema_fingerprint,
        "parallel_safe": tool.parallel_safe,
    }


def _activation_source(tool: Any) -> str | list[str] | None:
    source = getattr(tool, "activation_source", None)
    return list(source) if isinstance(source, tuple) else source


def _skill_response(skill_registry: Any, skill: Any) -> JsonObject:
    warnings = skill_registry.warnings_for(skill.name)
    availability = _skill_availability(skill_registry, skill.name)
    return {
        "name": skill.name,
        "description": skill.description,
        "origin": getattr(skill, "origin", None),
        "valid": len(warnings) == 0,
        "warnings": warnings,
        "state": availability["state"],
        "requirements": {
            "missing": availability["missing"],
            "optional_missing": availability["optional_missing"],
        },
    }


def _skill_availability(skill_registry: Any, skill_name: str) -> JsonObject:
    availability_for = getattr(skill_registry, "availability_for", None)
    if not callable(availability_for):
        return {"state": "available", "missing": [], "optional_missing": []}

    availability = availability_for(skill_name)
    return {
        "state": getattr(availability, "state", "available"),
        "missing": list(getattr(availability, "missing", ())),
        "optional_missing": list(getattr(availability, "optional_missing", ())),
    }


def _invalid_skill_response(diagnostic: Any) -> JsonObject:
    return {
        "name": diagnostic.name,
        "path": str(diagnostic.path),
        "valid": False,
        "warnings": list(diagnostic.warnings),
    }


async def remove_opaque_provider_metadata_async(
    value: Any, *, run_id: str, file_delivery: Any | None = None
) -> Any:
    """Project public payloads without doing file I/O on the Event Loop.

    Most live events have no file references, so they stay on the direct path.
    A reference needs stat/sniffing on its Run's projection workers.
    Awaiting one projection at a time preserves each stream's event ordering.
    """
    if file_delivery is not None and _contains_file_references(value):
        return await RUN_PROJECTION_WORKERS.for_owner(run_id).run(
            remove_opaque_provider_metadata, value, file_delivery=file_delivery
        )
    return remove_opaque_provider_metadata(value, file_delivery=file_delivery)


def _contains_file_references(value: Any) -> bool:
    if isinstance(value, dict):
        return any(
            (
                key in {"output_files", "image_files", "media_files"}
                and isinstance(item, list)
                and bool(item)
            )
            or _contains_file_references(item)
            for key, item in value.items()
        )
    return isinstance(value, list) and any(_contains_file_references(item) for item in value)


_FILE_PROJECTION_FIELDS = frozenset(
    {"output_files", "image_files", "media_files", "widget_reference"}
)


_PRIVATE_FIELDS = _FILE_PROJECTION_FIELDS | {
    "reasoning_meta",
    "reasoning_scope",
    "subagent_reply_target",
    "skill_package",
}


def remove_opaque_provider_metadata(value: Any, *, file_delivery: Any | None = None) -> Any:
    """Project one internal value into the shared client-visible payload form.

    Opaque reasoning metadata and its Provider/Model/Connection/Account scope are
    adapter round-trip state, and Assistant output-file references contain raw
    server paths. Neither may reach a client as metadata. When the server's file
    delivery service is available it consumes those references to rewrite the
    corresponding content lines to signed URLs; without it, they are simply
    removed. Shared by RPC, SSE, and the event bridge so transports cannot drift.
    """
    return _project_tree(value, lambda record: _public_fields(record, file_delivery))


def project_window_files(items: list[JsonObject], file_delivery: Any) -> list[JsonObject]:
    """Sign only trusted references carried through the fold from canonical records."""

    def expand(record: JsonObject) -> JsonObject:
        pending = record.get("widget_reference")
        if not isinstance(pending, _WindowFiles):
            return record
        source = record.copy()
        del source["widget_reference"]
        source.update(pending.fields)
        return _public_fields(source, file_delivery)

    # The input Messages were already redacted. The fold also decoded Tool
    # results from JSON. Their keys are user data, never deferred references.
    return cast(list[JsonObject], _project_tree(items, expand, redact_data=False))


def _public_fields(record: JsonObject, file_delivery: Any | None) -> JsonObject:
    source = record
    if file_delivery is not None and not _FILE_PROJECTION_FIELDS.isdisjoint(record):
        try:
            source = file_delivery.project_message(record)
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            # A failed preview cannot expose its private metadata or end a bridge.
            _LOGGER.warning("Skipped unavailable file or widget preview (%s)", type(error).__name__)
    # Keep the window description on the capture. Only the server and native
    # Computer Use target need the proof bound to those particular pixels.
    if (
        source.get("type") == "media"
        and "attachment_id" in source
        and isinstance(capture := source.get("quick_chat"), dict)
        and "receipt" in capture
    ):
        source = {**source, "quick_chat": {k: v for k, v in capture.items() if k != "receipt"}}
    if not _PRIVATE_FIELDS.isdisjoint(source):
        return {key: item for key, item in source.items() if key not in _PRIVATE_FIELDS}
    return source


# Only server-owned envelopes can carry Messages and Tool displays. Arbitrary
# JSON must never grant file access, even if it imitates a Message.
_PROJECTION_CONTAINERS = frozenset(
    {
        "events",
        "payload",
        "message",
        "messages",
        "items",
        "children",
        "child_updates",
        "set",
        "tool_display",
        "display",
    }
)


def _redact(record: JsonObject) -> JsonObject:
    return _public_fields(record, None)


def _tool_result_position(path: tuple[str, ...], record: JsonObject) -> bool:
    """Only Run events, timeline rows/patches and a Tool detail own Tool results."""
    if path in {("payload",), ("events", "payload")}:
        return isinstance(record.get("tool_call"), dict)
    if path in {("items",), ("items", "items"), ("children",)}:
        return record.get("type") == "tool_call"
    if path == ("child_updates", "set"):
        return True
    return not path and {"run_id", "tool_id", "history_generation"} <= record.keys()


def _project_tree(
    value: Any,
    project: Callable[[JsonObject], JsonObject],
    *,
    redact_data: bool = True,
    path: tuple[str, ...] = (),
) -> Any:
    """Share unmodified containers with the source. Treat projections as read-only."""
    if isinstance(value, dict):
        source = project(value)
        mapping = source
        for key, item in source.items():
            if isinstance(item, (list, dict)):
                if key in _PROJECTION_CONTAINERS:
                    child = _project_tree(item, project, redact_data=redact_data, path=(*path, key))
                elif redact_data:
                    # A Tool Result carries application data, never display metadata.
                    # History decodes the same JSON after filtering its Message.
                    # Keep its keys without granting any links, including on live patches.
                    if (
                        key == "result"
                        and project is not _redact
                        and _tool_result_position(path, source)
                        and isinstance(item, dict)
                        and is_tool_result_envelope(item)
                    ):
                        continue
                    child = _project_tree(item, _redact)
                else:
                    continue
                if child is not item:
                    if mapping is source:
                        mapping = source.copy()
                    mapping[key] = child
        return mapping
    if isinstance(value, list):
        sequence = value
        for index, item in enumerate(value):
            if isinstance(item, (list, dict)):
                child = _project_tree(item, project, redact_data=redact_data, path=path)
                if child is not item:
                    if sequence is value:
                        sequence = value.copy()
                    sequence[index] = child
        return sequence
    return value
