"""Librarian RPC handlers.

``librarian.status`` returns an Identity Agent's Librarian settings, its recent
passes (when, what each did, the Librarian Session of each consolidation Run),
the next scheduled pass and the Skill revisions the last pass recorded;
``unscheduled_reason`` says why the Agent gets no scheduled pass.
``librarian.overview`` says whether the built-in Librarian is available and
lists the recent passes over all Agents. ``librarian.run`` starts a pass at
once regardless of the interval: it refuses with ``agent_busy`` while a pass
runs or the Agent or the Librarian has an active or queued Run, and with
``invalid_request`` when no pass can run for the Agent (the Librarian is
unavailable, the Agent's ``librarian_enabled`` is off, it has no Skills of its
own, or it is the Librarian).
``librarian.undo`` takes the Agent and a retained pass's id or unambiguous start time;
it undoes aging and consolidation across Skill owners together and returns
current status. It never accepts revision ids from the caller.
"""

from __future__ import annotations

from typing import Any

from core.automation import (
    LearningRunActiveError,
    LearningUndoConflictError,
    LibrarianBusyError,
    LibrarianService,
    LibrarianUnavailableError,
)
from server.extension_services import is_extension_service_call
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import (
    RPC_ERROR_ACTIVE_RUN,
    RPC_ERROR_AGENT_BUSY,
    RPC_ERROR_INVALID_REQUEST,
    RPC_ERROR_LEARNING_UNDO_CONFLICT,
    RpcError,
)
from server.rpc.learning_methods import _guard_learning_mutation
from server.rpc.validation import (
    _optional_bool,
    _reject_unsupported,
    _required_string,
    rpc_request_fields,
)

JsonObject = dict[str, Any]


def _librarian(state: Any) -> LibrarianService:
    service: LibrarianService = state.runtime.librarian
    return service


async def _librarian_status(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("librarian.status"), "librarian.status")
    agent_id = _required_string(params, "agent_id")
    try:
        return await _librarian(state).status(agent_id)
    except LibrarianUnavailableError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _librarian_overview(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("librarian.overview"), "librarian.overview")
    all_retained = _optional_bool(params, "all_retained", default=False)
    try:
        return await _librarian(state).overview(all_retained=all_retained)
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _librarian_run(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("librarian.run"), "librarian.run")
    agent_id = _required_string(params, "agent_id")
    try:
        return await _librarian(state).run(agent_id)
    except LibrarianBusyError as exc:
        raise RpcError(RPC_ERROR_AGENT_BUSY, str(exc)) from exc
    except LibrarianUnavailableError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc


@_guard_learning_mutation
async def _librarian_undo(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("librarian.undo"), "librarian.undo")
    agent_id = _required_string(params, "agent_id")
    if ("pass_id" in params) == ("started_at" in params):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Specify exactly one of pass_id or started_at.")
    started_at = _required_string(params, "started_at") if "started_at" in params else None
    pass_id = _required_string(params, "pass_id") if "pass_id" in params else None
    actor = "extension" if is_extension_service_call() else "rpc"
    try:
        return await _librarian(state).undo(agent_id, started_at, pass_id=pass_id, actor=actor)
    except LearningRunActiveError as exc:
        raise RpcError(RPC_ERROR_ACTIVE_RUN, str(exc), data={"run_id": exc.run_id}) from exc
    except LearningUndoConflictError as exc:
        raise RpcError(RPC_ERROR_LEARNING_UNDO_CONFLICT, str(exc), data=exc.to_dict()) from exc
    except LibrarianBusyError as exc:
        raise RpcError(RPC_ERROR_AGENT_BUSY, str(exc)) from exc
    except LibrarianUnavailableError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return the Librarian RPC handlers."""

    return {
        "librarian.status": _librarian_status,
        "librarian.overview": _librarian_overview,
        "librarian.run": _librarian_run,
        "librarian.undo": _librarian_undo,
    }
