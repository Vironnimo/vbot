"""The operator's bounded, persisted choice of execution computers for a Session."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from core.utils.ids import is_safe_id
from core.utils.ssh_authority import ssh_work_allowed as ssh_work_allowed

if TYPE_CHECKING:
    from core.computers.ssh import SshDirectory

DEFAULT_EXECUTION = MappingProxyType({"computer_id": "server", "allowed_computer_ids": ("server",)})


def normalize_execution(value: Any) -> dict[str, Any]:
    """Return a fresh policy; never turn a malformed explicit target into the server."""
    if value is None:
        return {"computer_id": "server", "allowed_computer_ids": ["server"]}
    if not isinstance(value, Mapping):
        raise ValueError("execution needs computer_id and allowed_computer_ids")
    computer_id = value.get("computer_id")
    allowed = value.get("allowed_computer_ids", [computer_id])
    if not is_safe_id(computer_id):
        raise ValueError("computer_id must identify one computer")
    if not isinstance(allowed, (list, tuple)) or len(allowed) > 100:
        raise ValueError("allowed_computer_ids must contain at most 100 computer ids")
    if any(not is_safe_id(item) for item in allowed):
        raise ValueError("allowed_computer_ids contains an invalid computer id")
    return {"computer_id": computer_id, "allowed_computer_ids": list(dict.fromkeys(allowed))}


def delegated_ssh_authority(metadata: Mapping[str, Any]) -> bool | SshDirectory:
    """A linked Session keeps its Parent's exact working location across later Runs."""
    if metadata.get("subagent_parent") is None:
        return True
    execution = metadata.get("execution")
    if execution is None or (isinstance(execution, Mapping) and "ssh_directory" not in execution):
        return False
    if not isinstance(execution, Mapping):
        raise ValueError("The Sub-Agent's Computer grant is unreadable.")
    from core.computers.ssh import SshDirectory

    directory = SshDirectory.from_dict(execution["ssh_directory"])
    working_directory_execution(execution, directory)
    return directory


def working_directory_execution(
    execution: object, directory: SshDirectory | None
) -> dict[str, Any]:
    """Select only the operator-bound SSH Computer while working in its directory."""
    policy = normalize_execution(execution)
    if isinstance(execution, Mapping) and "ssh_directory" in execution:
        from core.computers.ssh import SshDirectory

        if directory is None or SshDirectory.from_dict(execution["ssh_directory"]) != directory:
            raise ValueError("The Sub-Agent's SSH working directory has changed.")
    if directory is None:
        return policy
    if execution is not None and directory.computer_id not in policy["allowed_computer_ids"]:
        raise ValueError(
            "This Session's Computer grant does not include the SSH working directory."
        )
    return {"computer_id": directory.computer_id, "allowed_computer_ids": [directory.computer_id]}
