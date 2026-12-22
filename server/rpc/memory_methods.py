"""Pinned Memory RPC handlers."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from itertools import pairwise
from pathlib import Path
from typing import Any, cast
from weakref import WeakValueDictionary

from core.agents import AgentNotFoundError
from core.external_history import ExternalHistory, ExternalHistoryError
from core.external_history.history import memory_entries
from core.memory import (
    MemoryEntry,
    MemoryFileError,
    MemoryRevertIncompleteError,
    MemoryRevision,
    MemoryScope,
    MemoryWriter,
    ambiguous_revision_ids,
)
from core.memory._file_backend import memory_source_path
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools, settle_before_cancelling
from server.events import RESOURCE_KIND_MEMORIES
from server.extension_services import is_extension_service_call
from server.rpc._mutations import MutationHandler, serialized_mutation
from server.rpc.agent_refs import _agent_reference_lock
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import (
    RPC_ERROR_AGENT_NOT_FOUND,
    RPC_ERROR_INVALID_REQUEST,
    RPC_ERROR_PROJECT_NOT_FOUND,
    RpcError,
)
from server.rpc.event_bridge import publish_resource_changed
from server.rpc.validation import (
    _reject_unsupported,
    _required_string,
    rpc_request_fields,
)

JsonObject = dict[str, Any]
_MEMORY_SCOPES: tuple[MemoryScope, ...] = ("agent", "user")
# Memory files are read and rewritten here, never on the Event Loop.
_MEMORY_RPC_WORKERS = OwnerWorkerPools[Path | tuple[int, str]](name="memory-rpc", max_workers=2)
_PROJECT_WRITES: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, int, str], asyncio.Lock] = (
    WeakValueDictionary()
)
_MEMORY_READS = OwnerWorkerPools[Path](name="memory-read", max_workers=1)


@dataclass(frozen=True)
class _MemoryOwner:
    workspace: Path
    workers: BoundedWorkerPool = field(compare=False, repr=False)
    agent_id: str | None = None
    project_id: str | None = None
    actor: str = "rpc"
    identity: str | tuple[int, int] | None = None
    expected_incarnation: str | None = None

    @property
    def fields(self) -> JsonObject:
        return (
            {"project_id": self.project_id}
            if self.project_id is not None
            else {"agent_id": self.agent_id}
        )

    @property
    def scopes(self) -> tuple[MemoryScope, ...]:
        return ("project",) if self.project_id is not None else _MEMORY_SCOPES

    @property
    def writer(self) -> MemoryWriter:
        return MemoryWriter(agent_id=self.agent_id, project_id=self.project_id, actor=self.actor)


def _guard_memory_mutation(handler: MutationHandler) -> MutationHandler:
    mutate = serialized_mutation(handler, lock_attribute="_memory_mutation_lock")

    async def guarded(state: Any, params: JsonObject) -> JsonObject:
        if "project_id" in params and "agent_id" not in params:
            project_id = _required_string(params, "project_id")
            key = (asyncio.get_running_loop(), id(state.runtime.projects), project_id)
            lock = _PROJECT_WRITES.setdefault(key, asyncio.Lock())
            async with lock:
                return await settle_before_cancelling(handler(state, params))
        # Resolve the Workspace only after admission, and keep it attached to
        # its Agent through the write and publication even if the caller cancels.
        async with _agent_reference_lock(state):
            return await mutate(state, params)

    return guarded


async def _list_memories(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("memory.list"), "memory.list")
    async with _read_owner(state, params) as owner:
        return await _MEMORY_READS.for_owner(owner.workspace).run(_memory_response, state, owner)


@_guard_memory_mutation
async def _add_memory(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("memory.add"), "memory.add")
    owner = await _memory_owner(state, params)
    scope = _memory_scope(params, owner)
    content = _required_string(params, "content")
    response = await _mutate_memory(
        state,
        owner,
        partial(
            state.runtime.memory.add_entry,
            owner.workspace,
            scope,
            content,
            writer=owner.writer,
        ),
    )
    return response


@_guard_memory_mutation
async def _import_memory(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("memory.import"), "memory.import")
    owner = await _memory_owner(state, params)
    scope = _memory_scope(params, owner)
    source = _required_string(params, "source")
    path = _required_string(params, "path")
    expected_digest = params.get("expected_digest")
    if "expected_digest" in params and (
        not isinstance(expected_digest, str) or not re.fullmatch("[0-9a-f]{64}", expected_digest)
    ):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "expected_digest must be a SHA-256 digest.")

    def import_entries(document: JsonObject) -> JsonObject:
        if expected_digest is not None and document["digest"] != expected_digest:
            raise RpcError(
                "external_memory_changed",
                "The source Memory changed after preview. Read it again and review the facts.",
            )
        entries = params.get("entries")
        if entries is None:
            entries = memory_entries(document["content"])
        if (
            not isinstance(entries, list)
            or not entries
            or not all(isinstance(entry, str) and entry.strip() for entry in entries)
        ):
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "entries must contain at least one non-empty fact. Nothing was imported.",
            )
        saved = state.runtime.memory.add_entries(
            owner.workspace,
            scope,
            entries,
            writer=owner.writer,
            source_document=(source, document["content"]),
        )
        return {
            **_memory_response(state, owner, after_write=True),
            "entries": [_entry_response(entry) for entry in saved],
            "source": source,
            "source_path": path,
            "saved_source_path": memory_source_path(
                owner.workspace, source, document["content"]
            ).as_posix(),
        }

    try:
        workers = owner.workers
        document = await workers.run(ExternalHistory().read_memory, source, path)
        result: JsonObject = await workers.run(
            _operate, state, owner, partial(import_entries, document)
        )
    except ExternalHistoryError as exc:
        raise RpcError("external_history_error", str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    _publish_memory_changed(state, owner)
    return result


@_guard_memory_mutation
async def _replace_memory(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params,
        rpc_request_fields("memory.replace"),
        "memory.replace",
    )
    owner = await _memory_owner(state, params)
    scope = _memory_scope(params, owner)
    entry_id = _positive_entry_id(params)
    content = _required_string(params, "content")
    response = await _mutate_memory(
        state,
        owner,
        partial(
            state.runtime.memory.replace_entry,
            owner.workspace,
            scope,
            entry_id,
            content,
            writer=owner.writer,
            expected_scope_version=_expected_scope_version(params),
        ),
    )
    return response


@_guard_memory_mutation
async def _remove_memory(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params,
        rpc_request_fields("memory.remove"),
        "memory.remove",
    )
    owner = await _memory_owner(state, params)
    scope = _memory_scope(params, owner)
    entry_id = _positive_entry_id(params)
    response = await _mutate_memory(
        state,
        owner,
        partial(
            state.runtime.memory.remove_entry,
            owner.workspace,
            scope,
            entry_id,
            writer=owner.writer,
            expected_scope_version=_expected_scope_version(params),
        ),
    )
    return response


async def _memory_history(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("memory.history"), "memory.history")
    limit = _optional_positive_int(params, "limit")
    before = _optional_positive_int(params, "before")
    before_position = _optional_positive_int(params, "before_position")
    if before is not None and before_position is not None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Choose either before or before_position.")
    async with _read_owner(state, params) as owner:
        scope = _memory_scope(params, owner) if params.get("scope") is not None else None

        def page() -> JsonObject:
            # History services may journal an external edit while reading the log.
            revisions = state.runtime.memory.history(
                owner.workspace, sync_scope=scope, **owner.fields
            )
            return _history_page(revisions, scope, limit, before, before_position)

        result = await _MEMORY_READS.for_owner(owner.workspace).run(_operate, state, owner, page)
    return {**owner.fields, **result}


def _history_page(
    revisions: list[MemoryRevision],
    scope: MemoryScope | None,
    limit: int | None,
    before: int | None,
    before_position: int | None,
) -> JsonObject:
    # A row's position is stable across appends and scope filters. Numbered
    # histories keep their original threshold semantics (including gaps).
    positional = before_position is not None or any(
        right.id <= left.id for left, right in pairwise(revisions)
    )
    duplicates = ambiguous_revision_ids(revisions) if positional else set()
    if positional and before is not None:
        if before in duplicates:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                f"Revision {before} occurs more than once. Read Memory history "
                "from the newest page and use its position to continue.",
            )
        before_position = next((i for i, row in enumerate(revisions, 1) if row.id == before), None)
        if before_position is None:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                f"Revision {before} is absent from this irregularly numbered Memory history. "
                "Read from the newest page and use its position to continue.",
            )
    total = len(revisions) if scope is None else sum(row.scope == scope for row in revisions)
    end = len(revisions) if before_position is None else min(before_position - 1, len(revisions))
    items: list[JsonObject] = []
    result: JsonObject = {"total": total, "revisions": items, "next_before": None}
    if positional:
        result["next_before_position"] = None
    for position in range(end, 0, -1):
        row = revisions[position - 1]
        if scope is not None and row.scope != scope:
            continue
        if not positional and before is not None and row.id >= before:
            continue
        if limit is not None and len(items) == limit:
            if positional:
                # Older clients treat an explicit null revision cursor as the end.
                del result["next_before"]
                result["next_before_position"] = items[-1]["position"]
            else:
                result["next_before"] = items[-1]["id"]
            break
        item = _revision_response(row)
        if positional:
            item["position"] = position
            if row.id in duplicates:
                item["ambiguous_id"] = True
        items.append(item)
    return result


async def _memory_show(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("memory.show"), "memory.show")
    revision = _optional_positive_int(params, "revision")
    async with _read_owner(state, params) as owner:
        scopes = await _MEMORY_READS.for_owner(owner.workspace).run(
            _operate,
            state,
            owner,
            partial(
                state.runtime.memory.entries_at,
                owner.workspace,
                revision_id=revision,
                **owner.fields,
            ),
        )
    return {**owner.fields, "revision": revision, "scopes": scopes}


async def _memory_diff(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("memory.diff"), "memory.diff")
    from_id = _optional_positive_int(params, "from")
    if from_id is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.from must be a positive integer")
    to_id = _optional_positive_int(params, "to")
    async with _read_owner(state, params) as owner:
        changes = await _MEMORY_READS.for_owner(owner.workspace).run(
            _operate,
            state,
            owner,
            partial(
                state.runtime.memory.compare,
                owner.workspace,
                owner.agent_id,
                from_id,
                to_id,
                project_id=owner.project_id,
            ),
        )
    return {
        **owner.fields,
        "from": from_id,
        "to": to_id,
        "changes": {
            scope: [change.to_dict() for change in scope_changes]
            for scope, scope_changes in changes.items()
        },
    }


@_guard_memory_mutation
async def _memory_revert(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("memory.revert"), "memory.revert")
    revision_ids = params.get("revisions")
    if (
        not isinstance(revision_ids, list)
        or not revision_ids
        or any(
            isinstance(item, bool) or not isinstance(item, int) or item <= 0
            for item in revision_ids
        )
    ):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.revisions must be a non-empty list of positive integers",
        )
    owner = await _memory_owner(state, params)
    changed = False

    def revert() -> JsonObject:
        nonlocal changed
        result = state.runtime.memory.revert(owner.workspace, revision_ids, writer=owner.writer)
        changed = result.changed
        response = _memory_response(state, owner, after_write=True)
        response["revisions"] = [_revision_response(revision) for revision in result.revisions]
        return response

    try:
        return await owner.workers.run(_operate, state, owner, revert)
    except MemoryRevertIncompleteError as exc:
        changed = True
        raise _map_expected_error(exc) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    finally:
        # Refresh even if file or history settlement prevented a complete response.
        if changed:
            _publish_memory_changed(state, owner)


def _operate[Result](state: Any, owner: _MemoryOwner, operation: Callable[[], Result]) -> Result:
    """Keep Project lookup and file work inside its lifecycle/snapshot guard."""
    try:
        if owner.project_id is not None:
            with state.runtime.projects.memory_guard(owner.project_id) as (workspace, _enabled):
                if workspace != owner.workspace or _directory_identity(workspace) != owner.identity:
                    raise RpcError(
                        RPC_ERROR_PROJECT_NOT_FOUND,
                        "The original Project Memory owner no longer exists.",
                    )
                return operation()
        if owner.agent_id is not None and owner.expected_incarnation is not None:
            with state.runtime.agents.incarnation_guard(owner.agent_id, owner.expected_incarnation):
                return operation()
        return operation()
    except MemoryRevertIncompleteError:
        # Revert publishes the files left changed before mapping this error.
        raise
    except Exception as exc:
        raise _map_expected_error(exc) from exc


def _optional_positive_int(params: JsonObject, name: str) -> int | None:
    value = params.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.{name} must be a positive integer")
    return value


def _revision_response(revision: MemoryRevision) -> JsonObject:
    data = revision.to_dict()
    data.pop("entries", None)
    return data


@asynccontextmanager
async def _read_owner(state: Any, params: JsonObject) -> AsyncIterator[_MemoryOwner]:
    """Publish a read only if the same owner still occupies the same Workspace."""
    try:
        owner = await _memory_owner(state, params, reading=True)
        yield owner
        if owner != await _memory_owner(state, params, reading=True):
            code = RPC_ERROR_PROJECT_NOT_FOUND if owner.project_id else RPC_ERROR_AGENT_NOT_FOUND
            raise RpcError(
                code, "The original Memory owner or its Workspace changed during this read."
            )
    except RpcError:
        raise
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _memory_owner(state: Any, params: JsonObject, *, reading: bool = False) -> _MemoryOwner:
    actor = "extension" if is_extension_service_call() else "rpc"
    if ("agent_id" in params) == ("project_id" in params):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params must name exactly one of agent_id or project_id",
        )
    if "project_id" in params:
        if "expected_incarnation" in params:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "expected_incarnation requires an agent_id")
        project_id = _required_string(params, "project_id")
        try:
            workers = _MEMORY_RPC_WORKERS.for_owner((id(state.runtime.projects), project_id))
            return await workers.run(
                _project_owner, state, project_id, actor, workers, reading=reading
            )
        except Exception as exc:
            raise _map_expected_error(exc) from exc
    agent_id = _required_string(params, "agent_id")
    expected_incarnation = (
        _required_string(params, "expected_incarnation")
        if "expected_incarnation" in params
        else None
    )
    try:
        agent = await state.runtime.agents.get_async(agent_id)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    incarnation = agent.created_at if getattr(agent, "creation_time_persisted", True) else None
    if reading and expected_incarnation is not None and expected_incarnation != incarnation:
        raise _map_expected_error(
            AgentNotFoundError(f"The original Agent at {agent_id} no longer exists")
        )
    workspace = Path(agent.workspace)
    return _MemoryOwner(
        workspace=workspace,
        workers=_MEMORY_RPC_WORKERS.for_owner(workspace),
        identity=incarnation,
        agent_id=agent_id,
        actor=actor,
        expected_incarnation=expected_incarnation,
    )


def _directory_identity(workspace: Path) -> tuple[int, int]:
    status = workspace.stat()
    return status.st_dev, status.st_ino


def _project_owner(
    state: Any, project_id: str, actor: str, workers: BoundedWorkerPool, *, reading: bool
) -> _MemoryOwner:
    projects = state.runtime.projects

    def capture(workspace: Path) -> _MemoryOwner:
        return _MemoryOwner(
            workspace=workspace,
            workers=workers,
            identity=_directory_identity(workspace),
            project_id=project_id,
            actor=actor,
        )

    if reading:
        return capture(projects.memory_workspace(project_id))
    with projects.memory_guard(project_id) as (workspace, _enabled):
        return capture(workspace)


async def _mutate_memory(
    state: Any,
    owner: _MemoryOwner,
    mutation: Callable[[], MemoryEntry],
) -> JsonObject:
    """Apply one memory file mutation off the Event Loop, then announce it."""
    response: JsonObject = await owner.workers.run(
        _operate, state, owner, partial(_apply_mutation, state, owner, mutation)
    )
    _publish_memory_changed(state, owner)
    return response


def _apply_mutation(
    state: Any,
    owner: _MemoryOwner,
    mutation: Callable[[], MemoryEntry],
) -> JsonObject:
    try:
        entry = mutation()
        response = _memory_response(state, owner, after_write=True)
        response["entry"] = _entry_response(entry)
        if entry.revision is not None:
            response["revision"] = entry.revision
        if entry.merged_from is not None:
            response["merged_from"] = entry.merged_from
        return response
    except Exception as exc:
        raise _map_expected_error(exc) from exc


def _memory_scope(params: JsonObject, owner: _MemoryOwner) -> MemoryScope:
    scope = params.get("scope")
    if not isinstance(scope, str) or scope not in owner.scopes:
        allowed = ", ".join(repr(item) for item in owner.scopes)
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.scope must be one of: {allowed}",
        )
    return cast(MemoryScope, scope)


def _expected_scope_version(params: JsonObject) -> str | None:
    return (
        _required_string(params, "expected_scope_version")
        if "expected_scope_version" in params
        else None
    )


def _positive_entry_id(params: JsonObject) -> int:
    entry_id = params.get("entry_id")
    if isinstance(entry_id, bool) or not isinstance(entry_id, int) or entry_id <= 0:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.entry_id must be a positive integer",
        )
    return entry_id


def _memory_response(
    state: Any,
    owner: _MemoryOwner,
    *,
    after_write: bool = False,
) -> JsonObject:
    try:
        scopes = {}
        versions = {}
        for scope in owner.scopes:
            entries, version = state.runtime.memory.list_entries_with_version(
                owner.workspace, scope, owner.project_id or owner.agent_id
            )
            scopes[scope] = [_entry_response(item) for item in entries]
            versions[scope] = version
    except (MemoryFileError, OSError) as exc:
        if after_write:
            # The write already settled. A stale position is unsafe to retry.
            return {
                **owner.fields,
                "refresh_required": True,
                "warning": "Memory was saved. Reload the list before making another change.",
            }
        raise _map_expected_error(exc) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {**owner.fields, "scopes": scopes, "scope_versions": versions}


def _entry_response(entry: MemoryEntry) -> JsonObject:
    return {"id": entry.id, "scope": entry.scope, "content": entry.content}


def _publish_memory_changed(state: Any, owner: _MemoryOwner) -> None:
    publish_resource_changed(
        state,
        RESOURCE_KIND_MEMORIES,
        scope=owner.fields,
    )


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return pinned Memory RPC handlers."""
    return {
        "memory.list": _list_memories,
        "memory.add": _add_memory,
        "memory.import": _import_memory,
        "memory.replace": _replace_memory,
        "memory.remove": _remove_memory,
        "memory.history": _memory_history,
        "memory.show": _memory_show,
        "memory.diff": _memory_diff,
        "memory.revert": _memory_revert,
    }
