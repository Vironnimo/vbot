"""Project the offered process Tools for a Session's SSH working directory."""

from __future__ import annotations

from core.tools._background_tasks_arguments import SSH_OUTPUT_PARAMETERS
from core.tools._shell_definition import _DEDICATED_TOOL
from core.tools.tools import JsonObject


def project_ssh_process_definitions(
    definitions: list[JsonObject], *, shell_name: str
) -> list[JsonObject]:
    """Describe command execution and output retrieval on this SSH host."""
    remote_shell = "PowerShell" if shell_name == "powershell" else "bash"
    shell_offered = any(tool.get("name") == "bash" for tool in definitions)
    projected = []
    for tool in definitions:
        name = tool.get("name")
        if name not in {"bash", "terminal", "background_tasks"}:
            projected.append(tool)
            continue
        parameters = tool["parameters"]
        properties = dict(parameters.get("properties", {}))
        if name == "background_tasks":
            description = tool["description"]
            properties.update(SSH_OUTPUT_PARAMETERS)
            if action := properties.get("action"):
                properties["action"] = {
                    **action,
                    "description": (
                        "list shows your commands and Sub-Agents. status shows one task. "
                        "stop ends a Sub-Agent and its work, or closes an SSH command's "
                        "connection. Remote processes can keep running."
                    ),
                }
        elif name == "bash":
            description = (
                f"Run a {remote_shell} command in the SSH working directory and return its "
                "output and exit code. Calls in one message run at the same time. "
                + (
                    "The host uses PowerShell 7 when installed or Windows PowerShell 5.1. "
                    "Use if ($?) { ... } for a step that needs the previous command to succeed."
                    if shell_name == "powershell"
                    else "Chain dependent commands in one call."
                )
                + f" {_DEDICATED_TOOL}"
            )
            properties.pop("env_keys", None)
            properties.pop("detached", None)
            if background := properties.get("run_in_background"):
                properties["run_in_background"] = {
                    **background,
                    "description": "Start a background command. Omit to wait for the command.",
                }
        else:
            from core.tools._terminal_definition import _terminal_description

            description = _terminal_description(
                shell=shell_name if shell_offered else None, ssh=True
            )
            properties.pop("computer_id", None)
            if workdir := properties.get("workdir"):
                properties["workdir"] = {
                    **workdir,
                    "description": (
                        "Directory on the SSH host, absolute or relative to the working directory. "
                        "Omit to use the working directory."
                    ),
                }
        projected.append(
            {
                **tool,
                "description": description,
                "parameters": {**parameters, "properties": properties}
                if "properties" in parameters or properties
                else parameters,
            }
        )
    return projected


# Granted credentials
