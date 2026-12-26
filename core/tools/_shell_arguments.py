"""Validate a normalized shell call against the Session and its workdir."""

from __future__ import annotations

import stat
import sys
from collections.abc import Container
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath, PureWindowsPath

from core.permissions import PermissionBoundary
from core.projects import ProjectStore
from core.secrets.agent_secrets import (
    SecretEnvironmentTargets,
    has_reference,
    unescape_references,
)
from core.tools._path_suggestions import similar_entries
from core.tools._tool_context import _path_argument, _windows_name_problem
from core.tools._workdir import (
    ProjectWorkdirError,
    is_project_workdir,
    project_workdir,
    validate_project_workdir,
)
from core.tools.arguments import invalid_unicode_arguments, optional_number, optional_string
from core.tools.availability import bash_allowed_env_keys, normalize_env_keys
from core.tools.contracts import ToolContractError
from core.tools.model_names import BASH_TOOL_NAME
from core.tools.scratch_areas import ScratchFolder
from core.tools.shell_environment import (
    inherited_value,
    scratch_environment,
)
from core.tools.tools import (
    JsonObject,
    ToolContext,
)
from core.utils.file_status import stat_or_none
from core.utils.paths import model_path
from core.utils.surrogates import without_lone_surrogates

from ._shell_definition import (
    SHELL_DEFAULT_WAIT_SECONDS,
    SHELL_MAX_WAIT_SECONDS,
)
from ._shell_dialects import (
    _NUL_COMMAND,
    NO_EFFECT_FIELDS,
    _call_error,
    no_effect_notes,
    resolve_timeout,
)
from ._shell_dialects import (
    normalize_shell_arguments as normalize_shell_arguments,
)
from ._shell_dialects import (
    shell_display_parts as shell_display_parts,
)
from ._shell_env_arguments import (
    _check_env_sources,
    _secret_in_text_message,
    environment_name,
    inherited_env_keys_note,
    split_env_object,
    unknown_env_keys_message,
)


@dataclass(frozen=True)
class _ShellCall:
    command: str
    description: str | None
    workdir: Path | PurePosixPath
    # How long the call waits; *timeout_given* when the Agent chose it.
    wait_seconds: float
    timeout_given: bool
    background: bool
    detached: bool
    variables: dict[str, str]
    credential_names: tuple[str, ...]
    notes: tuple[str, ...]
    # Agent Secrets: names from env_keys, and env variables set to a reference.
    secret_keys: tuple[str, ...] = ()
    secret_variables: tuple[tuple[str, str], ...] = ()
    inherited_variables: tuple[str, ...] = ()

    @property
    def local_workdir(self) -> Path:
        if not isinstance(self.workdir, Path):
            raise ValueError("This command runs on the SSH host.")
        return self.workdir

    def with_scratch(self, scratch: ScratchFolder, opaque_names: set[str]) -> _ShellCall:
        reserved = scratch_environment(scratch)
        for name in sorted(opaque_names):
            if environment_name(name) in reserved:
                raise _call_error(
                    f"the Session's Scratch folder sets {name}. "
                    "Use a different variable name for the credential or Secret."
                )
        overrides = {
            name: reserved[key]
            for name, value in self.variables.items()
            if (key := environment_name(name)) in reserved and value != reserved[key]
        }
        if not overrides:
            return self
        note = f"The Session's Scratch folder overrides env for {', '.join(overrides)}."
        return replace(self, variables=self.variables | overrides, notes=(*self.notes, note))


def _parse_call(
    context: ToolContext,
    arguments: JsonObject,
    projects: ProjectStore | None,
    *,
    terminal_available: bool,
    secret_targets: SecretEnvironmentTargets,
    withheld: Container[str] = frozenset(),
) -> _ShellCall:
    """*secret_targets* maps each accepted Agent Secret name to its environment slots;
    *withheld* are the credentials a confined command does not inherit."""
    if without_lone_surrogates(arguments) is not arguments:
        raise ToolContractError(invalid_unicode_arguments(context.model_tool_name(BASH_TOOL_NAME)))
    notes: list[str] = []
    command = arguments.get("command")
    if not isinstance(command, str) or not command.strip():
        raise _call_error("command is required; pass the command line to run as a string.")
    # SSH and Bash reject NUL in the script. Local PowerShell receives
    # source on stdin and can use NUL inside its own strings.
    if "\0" in command and (context.ssh_directory is not None or sys.platform != "win32"):
        raise _call_error(_NUL_COMMAND)
    if has_reference(command):
        # Command lines reach process listings and shell history.
        raise ToolContractError(_secret_in_text_message("command"))
    # An escaped reference ({{!secret:NAME}}) runs as the reference text itself.
    command = unescape_references(command)
    description = optional_string(arguments.get("description"), field_name="description")
    background = arguments.get("run_in_background") is True
    detached = arguments.get("detached") is True
    if detached and context.ssh_directory is not None:
        raise _call_error(
            "vBot cannot detach a command on an SSH host. Use the remote host's service manager "
            "for an independent process."
        )
    timeout, note = resolve_timeout(
        optional_number(arguments.get("timeout"), field_name="timeout"),
        optional_number(arguments.get("timeout_ms"), field_name="timeout_ms"),
        tool_name=context.model_tool_name(BASH_TOOL_NAME),
        timeout_seconds=optional_number(
            arguments.get("timeout_seconds"), field_name="timeout_seconds"
        ),
    )
    if timeout is not None and timeout < 0:
        raise _call_error("timeout must be 0 or more seconds.")
    wait_seconds, timeout_given = SHELL_DEFAULT_WAIT_SECONDS, False
    # A call in the background does not wait: its timeout has nothing to bound.
    if timeout is not None and not background and not detached:
        if note is not None:
            notes.append(f"{note} Set timeout to {SHELL_MAX_WAIT_SECONDS:g} for the maximum wait.")
        if timeout == 0:
            notes.append(
                f"timeout 0 was read as omitted, so the call waits up to "
                f"{SHELL_DEFAULT_WAIT_SECONDS:g} seconds."
            )
        elif timeout > SHELL_MAX_WAIT_SECONDS:
            notes.append(
                f"timeout {timeout:g} is more than {SHELL_MAX_WAIT_SECONDS:g} seconds, the "
                f"longest a call waits, so it was read as {SHELL_MAX_WAIT_SECONDS:g}."
            )
            wait_seconds, timeout_given = SHELL_MAX_WAIT_SECONDS, True
        else:
            wait_seconds, timeout_given = timeout, True
    no_effect = arguments.get(NO_EFFECT_FIELDS)
    if isinstance(no_effect, dict):
        notes.extend(
            no_effect_notes(
                no_effect,
                terminal=terminal_available,
                shell_name=context.model_tool_name(BASH_TOOL_NAME),
            )
        )

    # The path owners interpret quoting and padding. Stripping the string
    # first can select a different local or remote directory.
    raw = arguments.get("workdir")
    workdir: Path | PurePosixPath
    if context.ssh_directory is None:
        workdir = _workdir(context, raw, projects)
        context.record_worked_paths(workdir)
    else:
        if raw and is_project_workdir(raw):
            raise _call_error("pass a directory on the selected SSH host as workdir.")
        if raw and context.ssh_directory.platform == "windows":
            raw = str(_path_argument(raw, windows=True))
        try:
            workdir = PurePosixPath(context.ssh_directory.resolve_workdir(raw or "."))
        except OSError as error:
            from core.tools._shell_start_errors import _ssh_preparation_failure

            raise _ssh_preparation_failure(
                context.ssh_directory, error, resolving_home=True
            ) from error
        except ValueError as error:
            raise _call_error(str(error)) from error
        if raw and context.ssh_directory.platform == "windows":
            native = context.ssh_directory.native_path(workdir.as_posix())
            problem = _windows_name_problem(native, PureWindowsPath(native), "write")
            if problem is not None:
                raise _call_error(f'cannot use path "{raw}": {problem}.')
        context.record_worked_paths(workdir)

    granted = frozenset(bash_allowed_env_keys(context.tool_settings)) | frozenset(
        context.skill_env_keys
    )
    env = arguments.get("env")
    if env is not None and not isinstance(env, dict):
        raise _call_error("env must be an object of variable names and values.")
    try:
        variables, env_names, secret_references = split_env_object(env, granted)
    except ValueError as error:
        raise ToolContractError(str(error)) from error
    raw_keys = arguments.get("env_keys")
    try:
        requested = normalize_env_keys(raw_keys, field_name="env_keys") if raw_keys else []
    except ValueError as error:
        raise _call_error(f"env_keys is invalid: {error}") from error
    # A granted credential keeps its name; Secret names never collide with one.
    secret_keys = [
        name for name in requested if name not in granted and name.upper() in secret_targets
    ]
    credential_names = [name for name in requested if name not in secret_keys]
    # Multiple spellings of a granted Windows variable resolve the same credential.
    # Keep the first requested spelling and resolve it only once, even during a reload.
    granted_requests: dict[str, str] = {}
    inherited_requests: list[str] = []
    for name in (*credential_names, *env_names):
        if name in granted:
            granted_requests.setdefault(environment_name(name), name)
        else:
            inherited_requests.append(name)
    _check_env_sources(
        variables,
        [*granted_requests.values(), *inherited_requests],
        secret_references,
        secret_keys,
        secret_targets,
    )
    ungranted = [name for name in credential_names if name not in granted]
    if ungranted:
        unknown = [name for name in ungranted if name in withheld or inherited_value(name) is None]
        if unknown:
            raise ToolContractError(unknown_env_keys_message(unknown, granted))
        notes.append(inherited_env_keys_note(ungranted))
    inherited_variables = tuple(name for name in env_names if name not in granted)
    for name in inherited_variables:
        notes.append(f"env uses the command's inherited value for {name}.")
    return _ShellCall(
        command=command,
        description=description.strip() if description and description.strip() else None,
        workdir=workdir,
        wait_seconds=wait_seconds,
        timeout_given=timeout_given,
        background=background,
        detached=detached,
        variables=variables,
        credential_names=tuple(granted_requests.values()),
        notes=tuple(notes),
        secret_keys=tuple(secret_keys),
        secret_variables=tuple(secret_references.items()),
        inherited_variables=inherited_variables,
    )


def _workdir(context: ToolContext, raw: str | None, projects: ProjectStore | None) -> Path:
    if not raw:
        workdir = context.path_target(context.effective_cwd, access="start_dir")
    elif is_project_workdir(raw):
        # Not advertised; the Projects block names each Project's directory path.
        try:
            return project_workdir(
                projects, raw, permissions=context.permissions, prepare_only=True
            )
        except ProjectWorkdirError as error:
            raise _call_error(str(error)) from error
    else:
        # A command can mutate this directory. Use the same literal path
        # grammar as a write, then authorize the command with start_dir.
        workdir = context.path_target(raw, access="write")
    return workdir


def validate_workdir(context: ToolContext, arguments: JsonObject, workdir: Path) -> None:
    raw = arguments.get("workdir")
    if raw and is_project_workdir(raw):
        try:
            validate_project_workdir(raw, workdir)
        except ProjectWorkdirError as error:
            raise _call_error(str(error)) from error
        return
    problem = _workdir_problem(
        workdir, given=bool(raw), cwd=context.effective_cwd, permissions=context.permissions
    )
    if problem:
        raise ToolContractError(f"{context.model_tool_name(BASH_TOOL_NAME)} was not run: {problem}")


def _workdir_problem(
    workdir: Path, *, given: bool, cwd: Path, permissions: PermissionBoundary
) -> str | None:
    """Explain a confirmed invalid workdir. Launch owns access and I/O failures."""
    try:
        status = stat_or_none(workdir)
    except OSError:
        return None
    if status is not None and stat.S_ISDIR(status.st_mode):
        return None
    if not given:
        return (
            f"the working directory {model_path(workdir)} is not an existing directory. Pass an "
            "existing directory as workdir."
        )
    fallback = f"omit workdir to use the working directory {model_path(cwd)}."
    if status is not None:
        return (
            f"workdir {model_path(workdir)} is a file, not a directory. Pass the directory it "
            f"is in, or {fallback}"
        )
    message = f"workdir {model_path(workdir)} is not an existing directory."
    nearby = similar_entries(workdir, permissions=permissions, kind="dirs")
    if nearby:
        message += f" Similar directories: {', '.join(model_path(path) for path in nearby)}."
    return f"{message} Pass an existing directory, or {fallback}"
