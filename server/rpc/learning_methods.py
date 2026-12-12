"""RPC handlers for the Memory and Skill changes of one Run and their undo."""

from __future__ import annotations

from collections.abc import Iterable
from functools import partial
from pathlib import Path
from typing import Any

from core.automation import (
    LearningRunActiveError,
    LearningUndoConflictError,
    LearningUndoFailedError,
)
from core.utils.workers import BoundedWorkerPool
from server.events import RESOURCE_KIND_MEMORIES, RESOURCE_KIND_SKILLS
from server.extension_services import is_extension_service_call
from server.rpc._mutations import MutationHandler, serialized_mutation
from server.rpc.agent_refs import _agent_reference_lock
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import (
    RPC_ERROR_ACTIVE_RUN,
    RPC_ERROR_INVALID_REQUEST,
    RPC_ERROR_LEARNING_UNDO_CONFLICT,
    RpcError,
)
from server.rpc.event_bridge import publish_resource_changed
from server.rpc.validation import _reject_unsupported, _required_string, rpc_request_fields

JsonObject = dict[str, Any]
# Both histories are read, and an undo rewrites Memory files and Skill packages,
# here, never on the Event Loop.
_LEARNING_RPC_WORKERS = BoundedWorkerPool(name="learning-rpc", max_workers=2)


def _guard_learning_mutation(handler: MutationHandler) -> MutationHandler:
    mutate = serialized_mutation(handler, lock_attribute="_learning_mutation_lock")

    async def guarded(state: Any, params: JsonObject) -> JsonObject:
        # Keep the Agent and its Workspace in place from the check through the
        # writes and their publication, even if the caller cancels.
        async with _agent_reference_lock(state):
            return await mutate(state, params)

    return guarded


async def _learning_changes(state: Any, params: JsonObject) -> JsonObject:
    """Return every Memory and Skill change one Run of an Identity Agent made."""
    _reject_unsupported(params, rpc_request_fields("learning.changes"), "learning.changes")
    agent_id = _required_string(params, "agent_id")
    run_id = _required_string(params, "run_id")
    async with _agent_reference_lock(state):
        await _agent_workspace(state, agent_id)
        try:
            changes = await _LEARNING_RPC_WORKERS.run(
                state.runtime.learning_changes.of_run, agent_id, run_id
            )
        except Exception as exc:
            raise _map_expected_error(exc) from exc
    result: JsonObject = changes.to_dict()
    return result


@_guard_learning_mutation
async def _learning_undo(state: Any, params: JsonObject) -> JsonObject:
    """Take back every change of one Run with the caller's provenance, all or none."""
    _reject_unsupported(params, rpc_request_fields("learning.undo"), "learning.undo")
    return await _undo(state, params)


@_guard_learning_mutation
async def _learning_undo_skills(state: Any, params: JsonObject) -> JsonObject:
    """Undo only the Skill revisions in a Reflection group shown in Recent activity."""
    _reject_unsupported(params, {"agent_id", "run_id", "expected"}, "learning.undo_skills")
    return await _undo(
        state, params, expected_reflection_skills=_required_string(params, "expected")
    )


async def _undo(
    state: Any, params: JsonObject, *, expected_reflection_skills: str | None = None
) -> JsonObject:
    agent_id = _required_string(params, "agent_id")
    run_id = _required_string(params, "run_id")
    workspace = await _agent_workspace(state, agent_id)
    actor = "extension" if is_extension_service_call() else "rpc"
    try:
        result = await _LEARNING_RPC_WORKERS.run(
            partial(
                state.runtime.learning_changes.undo,
                agent_id,
                run_id,
                workspace=workspace,
                actor=actor,
                expected_reflection_skills=expected_reflection_skills,
            )
        )
    except LearningRunActiveError as exc:
        raise RpcError(RPC_ERROR_ACTIVE_RUN, str(exc), data={"run_id": exc.run_id}) from exc
    except LearningUndoConflictError as exc:
        raise RpcError(RPC_ERROR_LEARNING_UNDO_CONFLICT, str(exc), data=exc.to_dict()) from exc
    except LearningUndoFailedError as exc:
        # It may have written before it failed, so open views refresh.
        includes_memory = expected_reflection_skills is None
        _announce(state, agent_id, memory=includes_memory, skills=True, skill_owner_ids=None)
        if includes_memory:
            publish_resource_changed(state, RESOURCE_KIND_MEMORIES)
        raise _map_expected_error(exc) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    _announce(
        state,
        agent_id,
        memory=result.memory_changed,
        skills=result.skills_changed,
        project_ids={
            change.project_id for change in result.changes.changes if change.project_id is not None
        },
        skill_owner_ids={
            change.skill_owner_id or agent_id
            for change in result.changes.changes
            if change.store == "skill"
        },
    )
    response: JsonObject = result.changes.to_dict()
    return response


async def _agent_workspace(state: Any, agent_id: str) -> Path:
    try:
        agent = await state.runtime.agents.get_async(agent_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if not agent.workspace:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"Agent '{agent_id}' has no Workspace")
    return Path(agent.workspace)


def _announce(
    state: Any,
    agent_id: str,
    *,
    memory: bool,
    skills: bool,
    project_ids: Iterable[str] = (),
    skill_owner_ids: Iterable[str] | None = (),
) -> None:
    if memory:
        publish_resource_changed(state, RESOURCE_KIND_MEMORIES, scope={"agent_id": agent_id})
        for project_id in sorted(project_ids):
            publish_resource_changed(
                state, RESOURCE_KIND_MEMORIES, scope={"project_id": project_id}
            )
    if skills:
        if skill_owner_ids is None:
            state.runtime.invalidate_agent_skills(None)
        else:
            for owner_id in sorted(set(skill_owner_ids) | {agent_id}):
                state.runtime.invalidate_agent_skills(owner_id)
        publish_resource_changed(state, RESOURCE_KIND_SKILLS)


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return the learning-change RPC handlers."""
    return {
        "learning.changes": _learning_changes,
        "learning.undo": _learning_undo,
        "learning.undo_skills": _learning_undo_skills,
    }
