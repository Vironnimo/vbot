"""Application RPC handlers: the update check, and the private local update lifecycle."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from core.automation.cron import CronService, cron_change_result
from core.sessions import SessionAddress
from core.tools.update_handoff import (
    CONTINUATION_DIRECTORY,
    UPDATE_CONTINUATION_PROMPT,
    UpdateHandoffTicket,
    UpdateHandoffUnavailableError,
    read_update_handoff_ticket,
)
from core.utils.atomic import AtomicWriteSyncError, atomic_write_text, sync_directory
from core.utils.logging import get_logger
from core.utils.server_control import is_authorized_control_token
from core.utils.workers import BoundedWorkerPool, settle_before_cancelling
from server.rpc.agent_refs import _agent_reference_lock
from server.rpc.automation_methods import _cron_warning
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.errors import RPC_ERROR_DOMAIN, RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.validation import _reject_unsupported, _required_string, rpc_request_fields
from server.update_availability import UpdateAvailabilityWatch, bundled_changelog

JsonObject = dict[str, Any]
_LOGGER = get_logger("server.rpc.application")
_HANDOFF_WORKERS = BoundedWorkerPool(name="update-handoff", max_workers=1)
_OPERATION_ID_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def _authorize(state: Any, params: JsonObject, fields: set[str], method: str) -> str:
    _reject_unsupported(params, fields | {"control_token"}, method)
    provided = _required_string(params, "control_token")
    if not is_authorized_control_token(provided, getattr(state, "control_token", None)):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "application control authorization failed")
    return _operation_id(params)


def _operation_id(params: JsonObject) -> str:
    operation_id = _required_string(params, "operation_id")
    if len(operation_id) > 100 or any(c not in _OPERATION_ID_CHARS for c in operation_id):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.operation_id is invalid")
    return operation_id


async def _verified_ticket(state: Any, ticket_id: str) -> UpdateHandoffTicket:
    try:
        ticket = await _HANDOFF_WORKERS.run(
            read_update_handoff_ticket, state.runtime.storage.data_dir, ticket_id
        )
    except ValueError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    if not ticket.acknowledged:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "update handoff is not durably acknowledged")
    address = SessionAddress(
        project_id=ticket.project_id,
        agent_id=ticket.agent_id,
        session_id=ticket.session_id,
    )
    try:
        # One indexed probe off the loop: the call and its result, never the transcript.
        persisted = await state.runtime.chat_sessions.tool_result_persisted_async(
            address, ticket.run_id, ticket.tool_call_id
        )
    except Exception as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "update handoff Session is unavailable") from exc
    if not persisted:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "update handoff does not match a durable Tool call in its Session",
        )
    return ticket


async def _update_handoff_mint(state: Any, params: JsonObject) -> JsonObject:
    # The live Tool call token is the whole authorization; identity comes only from
    # the server-side record of the Tool call that received it.
    _reject_unsupported(params, {"handoff_token"}, "application.update_handoff_mint")
    token = _required_string(params, "handoff_token")
    try:
        ticket = state.runtime.update_handoffs.mint(token)
    except UpdateHandoffUnavailableError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except OSError as exc:
        # The error text names the ticket path, which is itself a capability.
        _LOGGER.warning("Update handoff ticket could not be saved (%s)", type(exc).__name__)
        raise RpcError(RPC_ERROR_DOMAIN, "update handoff ticket could not be saved") from exc
    return {"handoff_ticket": str(ticket.path)}


def _read_receipt(path: Path, ticket_id: str) -> JsonObject | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "update continuation receipt is invalid") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("schema") != 1
        or payload.get("ticket_id") != ticket_id
        or not isinstance(payload.get("bootstrap_job_id"), str)
    ):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "update continuation receipt does not match")
    return payload


def _write_receipt(path: Path, payload: JsonObject) -> bool:
    """Publish the receipt and report whether its directory flush was confirmed."""
    text = json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    try:
        atomic_write_text(path, text, mode=0o600)
    except AtomicWriteSyncError:
        try:
            sync_directory(path.parent)
        except OSError as error:
            _LOGGER.warning(
                "Update continuation receipt published with unconfirmed durability (cause=%s)",
                type(error).__name__,
            )
            return False
    return True


async def _update_continuation(state: Any, params: JsonObject) -> JsonObject:
    operation_id = _authorize(
        state,
        params,
        {"operation_id", "handoff_ticket_id"},
        "application.update_continuation",
    )
    ticket_id = _required_string(params, "handoff_ticket_id")
    # The job selects the ticket's Session: verify it exists and create the job
    # without a Session or Agent removal in between.
    async with _agent_reference_lock(state):
        ticket = await _verified_ticket(state, ticket_id)
        receipt_path = Path(ticket.data_dir) / CONTINUATION_DIRECTORY / f"{operation_id}.json"
        receipt = await _HANDOFF_WORKERS.run(_read_receipt, receipt_path, ticket_id)
        if receipt is not None:
            return {
                "operation_id": operation_id,
                "bootstrap_job_id": receipt["bootstrap_job_id"],
                "created": False,
            }

        return await settle_before_cancelling(
            _arm_continuation(state.runtime.cron_service, ticket, operation_id, receipt_path)
        )


async def _arm_continuation(
    service: CronService, ticket: UpdateHandoffTicket, operation_id: str, receipt_path: Path
) -> JsonObject:
    name = f"Update continuation {operation_id}"
    matching = [
        job
        for job in service.reference_jobs()
        if job.system_owned
        and job.name == name
        and job.agent_id == ticket.agent_id
        and job.project_id == ticket.project_id
        and job.session_id == ticket.session_id
        and job.schedule_type == "startup"
        and job.startup_mode == "once"
    ]
    uncertain = False
    if matching:
        job = matching[0]
    else:
        job, uncertain = await cron_change_result(
            service.create_job(
                agent_id=ticket.agent_id,
                project_id=ticket.project_id,
                session_id=ticket.session_id,
                name=name,
                prompt=UPDATE_CONTINUATION_PROMPT.format(operation_id=operation_id),
                schedule_type="startup",
                startup_mode="once",
                system_owned=True,
                allowed_ssh_directory="operator",
                actor="application",
            )
        )
    try:
        durable = await _HANDOFF_WORKERS.run(
            _write_receipt,
            receipt_path,
            {
                "schema": 1,
                "operation_id": operation_id,
                "ticket_id": ticket.ticket_id,
                "bootstrap_job_id": job.id,
            },
        )
    finally:
        # The job exists even if receipt publication fails. The worker can
        # finish with an error without restarting this server.
        service.startup.follow_system_job(job.id)
    return {
        "operation_id": operation_id,
        "bootstrap_job_id": job.id,
        "created": not matching,
        **_cron_warning(uncertain or not durable),
    }


async def _update_status(state: Any, params: JsonObject) -> JsonObject:
    # The published update and whether the installation has prepared it.
    _reject_unsupported(
        params, rpc_request_fields("application.update_status"), "application.update_status"
    )
    watch: UpdateAvailabilityWatch = state.update_availability
    return await watch.status()


async def _changelog(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params, rpc_request_fields("application.changelog"), "application.changelog"
    )
    return {"releases": await bundled_changelog()}


def method_handlers() -> dict[str, RpcMethodHandler]:
    return {
        "application.changelog": _changelog,
        "application.update_status": _update_status,
        "application.update_continuation": _update_continuation,
        "application.update_handoff_mint": _update_handoff_mint,
    }


__all__ = ["method_handlers"]
