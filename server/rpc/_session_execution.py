"""Operator-owned computer selection for a Session's native Tools."""

from __future__ import annotations

from typing import Any, cast

from core.computers import ComputerError, normalize_execution
from core.computers.policy import working_directory_execution
from core.computers.ssh import SshDirectory, SshSetupError
from core.projects import Project, ProjectNotFoundError
from core.projects.projects import SshProjectAccessError
from core.runs import RunAdmissionBlockedError
from core.sessions import (
    AGENT_DEFAULT_PROJECT,
    SUBAGENT_PARENT_META_KEY,
    SessionAddress,
    WorkingProjectChoice,
)
from core.subagents.links import read_link
from core.tools.shell import check_ssh_workdir
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools, settle_before_cancelling
from server.access import current_principal
from server.extension_services import is_extension_service_call
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST, RPC_ERROR_SESSION_BUSY, RpcError
from server.rpc.event_bridge import publish_session_changed
from server.rpc.validation import _reject_unsupported, _required_session_address

FILE_ACCESS_WORKERS = OwnerWorkerPools[tuple[str, str]](name="chat-file-access", max_workers=2)


def is_ssh_operator() -> bool:
    principal = current_principal()
    return principal is not None and not principal.agent_cli and not is_extension_service_call()


async def require_user_managed_session(state: Any, address: SessionAddress) -> None:
    """A writable Extension conversation grants messages only, never reconfiguration."""
    sessions = state.runtime.chat_sessions
    try:
        binding = await sessions.run_async(sessions.temporary_binding, address)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if binding is not None and not binding.config.get("app_chat_profile"):
        raise RpcError("access_denied", "This Session is managed by its Extension.")


def require_ssh_operator() -> None:
    if not is_ssh_operator():
        raise RpcError("access_denied", "Only the user can select an SSH working directory.")


def optional_ssh_directory(
    params: dict[str, Any], project_id: str | None, *, label: str = "params"
) -> SshDirectory | None:
    if "ssh_directory" not in params:
        return None
    require_ssh_operator()
    if project_id is not None or "working_project_id" in params or "execution" in params:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Choose one working directory for this Session.")
    raw = params["ssh_directory"]
    if not isinstance(raw, dict):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"{label}.ssh_directory must be an object.")
    _reject_unsupported(raw, {"host", "path"}, f"{label}.ssh_directory")
    try:
        return SshDirectory.from_dict(raw)
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error


def read_project_anchor(state: Any, project_id: str) -> Project | None:
    """Read the Anchor on a worker before checking authority to use its repository."""
    try:
        return cast(Project, state.runtime.projects.get(project_id))
    except ProjectNotFoundError:
        # A Session remains readable after its Project was removed. Operations
        # requiring a repository resolve it again under the Run's SSH ceiling.
        return None


async def checked_project(
    state: Any, project_id: str | None, *, workers: BoundedWorkerPool | None = None
) -> Project | None:
    """Snapshot the addressed Project under the caller's current SSH authority."""
    if project_id is None:
        return None
    pool = (
        workers if workers is not None else FILE_ACCESS_WORKERS.for_owner(("project", project_id))
    )
    project = await pool.run(read_project_anchor, state, project_id)
    if project is not None and project.ssh_directory is not None:
        require_ssh_operator()
    return project


async def check_project_ssh_selection(
    state: Any, project_id: str | None, *, execution: dict[str, Any] | None = None
) -> SshDirectory | None:
    project = await checked_project(state, project_id)
    directory = None if project is None else project.ssh_directory
    if directory is not None and execution is not None:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "The SSH Project already selects its working computer."
        )
    return directory


async def check_existing_ssh_selection(state: Any, address: SessionAddress) -> str | None:
    """Pin an unprivileged caller to the checked Session while admitting its work."""
    if is_ssh_operator():
        return None
    binding = await state.runtime.chat_sessions.working_project_async(address)
    if binding.ssh_directory is not None:
        require_ssh_operator()
    await check_project_ssh_selection(state, binding.project_id)
    return cast(str | None, binding.generation_id)


async def check_new_ssh_selection(
    state: Any,
    agent_id: str,
    project_id: str | None,
    requested: WorkingProjectChoice,
    execution: dict[str, Any] | None,
) -> WorkingProjectChoice:
    """Freeze the checked Project choice before an unprivileged draft is created."""
    if is_ssh_operator() and execution is None:
        return requested
    selected = requested
    if project_id is None and requested is AGENT_DEFAULT_PROJECT:
        agent = await state.runtime.chat_sessions.run_async(state.runtime.agents.get_raw, agent_id)
        project_id = agent.root_project_id
        selected = project_id
    elif project_id is None and isinstance(requested, str):
        project_id = requested
    await check_project_ssh_selection(state, project_id, execution=execution)
    return selected


async def checked_ssh_directory(directory: SshDirectory) -> SshDirectory:
    try:
        return await FILE_ACCESS_WORKERS.for_owner(("ssh", directory.host)).run(
            check_ssh_workdir, directory
        )
    except SshSetupError as error:
        raise ssh_setup_rpc_error(error) from error
    except (ValueError, OSError) as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error


def ssh_setup_rpc_error(error: SshSetupError) -> RpcError:
    return RpcError(RPC_ERROR_INVALID_REQUEST, str(error), data={"reason": error.reason})


def describe_session_execution(state: Any, summary: dict[str, Any]) -> dict[str, Any] | None:
    """Describe the usable Computer without opening a connection or changing stored grants."""
    directory = None
    project_id = summary.get("working_project_id")
    if project_id is not None:
        try:
            directory = state.runtime.projects.get(project_id).ssh_directory
        except ProjectNotFoundError, SshProjectAccessError:
            return None
    elif "ssh_directory" in summary:
        directory = SshDirectory.from_dict(summary["ssh_directory"])
    try:
        return working_directory_execution(summary.get("execution"), directory)
    except ValueError:
        # A changed Project can invalidate a stored laptop or delegated SSH grant.
        return None


def optional_execution(
    state: Any, params: dict[str, Any], *, label: str = "params"
) -> dict[str, Any] | None:
    """Validate explicit operator grants; omission leaves Session defaults alone."""
    if "execution" not in params:
        return None
    if current_principal() is None:
        raise RpcError("access_denied", "Only the user can choose a Session's computers.")
    value = params["execution"]
    if not isinstance(value, dict):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"{label}.execution must be an object")
    _reject_unsupported(value, {"computer_id", "allowed_computer_ids"}, f"{label}.execution")
    try:
        execution = normalize_execution(value)
        if execution["computer_id"] not in execution["allowed_computer_ids"]:
            raise ValueError("The default computer must be included in allowed_computer_ids.")
        for computer_id in execution["allowed_computer_ids"]:
            if state.runtime.computers.get(computer_id).platform == "android":
                raise ValueError("Grant phone access to an Agent in Settings.")
    except (ValueError, ComputerError) as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    return execution


async def set_session_execution(state: Any, params: dict[str, Any]) -> dict[str, Any]:
    """Change one idle Session's explicit computer authority atomically."""
    _reject_unsupported(params, {"agent_id", "session_id", "execution"}, "session.set_execution")
    execution = optional_execution(state, params)
    if execution is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.execution is required")
    address = _required_session_address(params)
    sessions = state.runtime.chat_sessions

    def apply() -> dict[str, Any]:
        # This edit may grant a linked child only computers its Parent grants
        # now. Parent edits alone do not rewrite the child's stored policy;
        # a later delegation send intersects it with the Parent's grants.
        if state.runtime.agent_resolver.session_ssh_directory(address) is not None:
            raise ValueError("This Session already has an SSH working directory.")
        if sessions.metadata_value(address, SUBAGENT_PARENT_META_KEY) is not None:
            link = read_link(sessions, address, strict=True)
            if link is None:
                raise ValueError("The Sub-Agent's Parent Session is unavailable.")
            parent = normalize_execution(sessions.metadata_value(link.parent, "execution"))
            if not set(execution["allowed_computer_ids"]).issubset(parent["allowed_computer_ids"]):
                raise ValueError("A Sub-Agent can use only its Parent Session's computers.")

        def update(metadata: dict[str, Any]) -> None:
            previous = metadata.get("execution")
            # Generation 1 writers preserve fields they do not understand.
            metadata["execution"] = {
                **(previous if isinstance(previous, dict) else {}),
                **execution,
            }

        return cast(dict[str, Any], sessions.mutate_metadata(address, update)["execution"])

    async def apply_and_publish() -> dict[str, Any]:
        updated = await sessions.run_async(apply)
        publish_session_changed(state, address)
        return {"execution": updated}

    try:
        async with (
            sessions.write_lock(address),
            state.runtime.chat_run_manager.session_admission_guard(address),
        ):
            await require_user_managed_session(state, address)
            return await settle_before_cancelling(apply_and_publish())
    except RunAdmissionBlockedError as error:
        raise RpcError(
            RPC_ERROR_SESSION_BUSY,
            "This Session has active or queued work. Finish or stop it before changing computers.",
        ) from error
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    except Exception as error:
        raise _map_expected_error(error) from error
