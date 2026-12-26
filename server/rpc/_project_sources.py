"""Local and SSH repository selection, Source adoption and discovery."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from core.computers.ssh import SshDirectory, SshSetupError
from core.projects import normalize_cwd
from core.projects.sources import (
    adopt_folder_sources,
    detect_sources,
    normalize_sources,
)
from core.tools.shell import check_ssh_workdir
from core.utils.file_status import is_dir_strict
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools
from server.rpc._session_execution import require_ssh_operator, ssh_setup_rpc_error
from server.rpc.errors import (
    RPC_ERROR_INVALID_REQUEST,
    RpcError,
)
from server.rpc.validation import (
    _optional_string,
    _reject_unsupported,
    rpc_request_fields,
)

JsonObject = dict[str, Any]
_REPOSITORY_READS = OwnerWorkerPools[tuple[str, str]](name="project-repository-rpc", max_workers=1)


def _repository_workers(cwd: str, remote: SshDirectory | None) -> BoundedWorkerPool:
    # A raw detect path may precede registration. Key it without a filesystem
    # lookup on the Event Loop; registered local paths are already canonical.
    owner = (
        ("ssh", remote.host)
        if remote
        else ("local", os.path.normcase(os.path.normpath(os.path.join(os.getcwd(), cwd))))
    )
    return _REPOSITORY_READS.for_owner(owner)


def _validated_sources(
    value: Any, *, root: Path | None = None, known: set[str] | None = None
) -> list[dict[str, Any]]:
    """Validate a Source list; with ``root``, also adopt its newly added Skill folders."""
    try:
        sources = normalize_sources(value)
        if root is not None:
            sources = adopt_folder_sources(root, sources, known=known or set())
        return [item.to_dict() for item in sources]
    except OSError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"Cannot check Skill folder: {error}") from error
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error


async def _detect_project(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("project.detect"), "project.detect")
    if "ssh_directory" in params:
        try:
            directory = SshDirectory.from_dict(params["ssh_directory"])
        except ValueError as error:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, f"SSH working directory: {error}") from error
        return await _repository_workers(directory.path, directory).run(
            _detect_ssh_sources, state, params
        )
    cwd = _optional_string(params, "cwd")
    if not cwd:
        return {"cwd_exists": False, "sources": []}
    return await _repository_workers(cwd, None).run(_detect_project_sources, cwd)


def _guard_ssh_selection(params: JsonObject) -> None:
    if "ssh_directory" in params:
        require_ssh_operator()
        raw = params["ssh_directory"]
        if not isinstance(raw, dict):
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "ssh_directory must be an object.")
        _reject_unsupported(raw, {"host", "path"}, "ssh_directory")
        if "cwd" in params:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "Choose either cwd or ssh_directory.")


def _checked_ssh_directory(params: JsonObject) -> SshDirectory | None:
    if "ssh_directory" not in params:
        return None
    try:
        return check_ssh_workdir(SshDirectory.from_dict(params["ssh_directory"]))
    except SshSetupError as error:
        raise ssh_setup_rpc_error(error) from error
    except (ValueError, OSError) as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"SSH working directory: {error}") from error


def _project_sources(
    state: Any,
    raw: Any,
    remote: SshDirectory | None,
    cwd: str,
    auto_load: list[str],
    known: set[str],
) -> list[dict[str, Any]]:
    selections = _validated_sources(raw)
    if remote is None:
        root = normalize_cwd(cwd)
    else:
        try:
            root = state.runtime.projects.ssh_sources.root(
                remote, auto_load, normalize_sources(selections), refresh=True
            )
        except (OSError, ValueError) as error:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, f"SSH Project inputs: {error}") from error
    return _validated_sources(selections, root=root, known=known)


def _detect_ssh_sources(state: Any, params: JsonObject) -> JsonObject:
    remote = _checked_ssh_directory(params)
    assert remote is not None
    try:
        root = state.runtime.projects.ssh_sources.root(remote, [], [], refresh=True)
        return {"cwd_exists": True, "sources": [item.to_dict() for item in detect_sources(root)]}
    except (ValueError, OSError) as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"SSH Project inputs: {error}") from error


def _local_repository(cwd: str) -> Path | None:
    """Validate and scan the same server directory, including home-relative input."""
    try:
        root = normalize_cwd(cwd)
        return root if is_dir_strict(root) else None
    except ValueError:
        return None
    except OSError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"Cannot check params.cwd: {error}") from error


def _required_local_cwd(cwd: str) -> str:
    root = _local_repository(cwd)
    if root is None:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.cwd is not an existing directory: {cwd}",
        )
    return str(root)


def _detect_project_sources(cwd: str) -> JsonObject:
    root = _local_repository(cwd)
    if root is None:
        return {"cwd_exists": False, "sources": []}
    return {"cwd_exists": True, "sources": [item.to_dict() for item in detect_sources(root)]}
