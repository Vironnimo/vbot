"""The shell Tool: one command per call, without input or a terminal."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from collections.abc import Callable, Container, Iterable
from functools import partial
from pathlib import Path, PurePath, PureWindowsPath
from typing import TYPE_CHECKING, Literal

from core.channels import himalaya
from core.permissions import CommandChecker, PermissionDenied
from core.projects import ProjectStore
from core.runs import TOOL_CALL_OUTPUT_EVENT
from core.secrets.agent_secrets import (
    AgentSecrets,
    SecretEnvironmentTargets,
    SecretUse,
    SecretUseError,
    describe_uses,
)
from core.sessions import SessionAddress
from core.tools._shell_arguments import _parse_call, _ShellCall, validate_workdir
from core.tools._shell_call_result import detached_result
from core.tools._shell_dialects import (
    SHELL_UNADVERTISED_PARAMETERS,
    argument_shell_name,
    normalize_shell_arguments,
    shell_display_parts,
)
from core.tools._shell_dialects import (
    shell_display_values as shell_display_values,
)
from core.tools._shell_display import shell_detail_blocks
from core.tools._shell_env_arguments import environment_name
from core.tools._shell_launch import (
    HostShellMissingError,
    HostShellStart,
    PowerShellAccessError,
    host_shell_start,
    ssh_shell_start,
)
from core.tools._shell_launch import check_ssh_workdir as check_ssh_workdir
from core.tools._shell_launch import powershell_executable as powershell_executable
from core.tools._shell_results import (
    COMMAND_STATUS_NOTE_MARKER,
    COMMAND_STATUS_TOOL_NAMES,
    CONSUMED_SECRETS_NOTE,
    SHELL_TOOL_NAME,
    TERMINAL_TOOL_NAME,
    ToolNames,
    background_command_statuses,
    command_output_text,
    delivery_names,
    format_command_delivery,
    named_tools,
)
from core.tools._shell_start_errors import (
    _cannot_start,
    _NotStartedError,
    _ssh_preparation_failure,
    _start_failure,
)
from core.tools._tool_context import ToolApprovalCancelledError
from core.tools._tool_display import _builtin_display
from core.tools._tool_workers import run_tool_worker, run_tool_worker_guarded
from core.tools.command_manager import (
    CommandManager,
    CommandManagerError,
    CommandOwner,
)
from core.tools.contracts import ToolContractError
from core.tools.scratch_areas import ScratchAreas, ScratchFolder, ScratchUnavailableError
from core.tools.shell_environment import (
    NO_CLI_LAUNCHERS,
    CliLaunchers,
    CommandEnvironment,
    RunIdentity,
    command_environment,
)
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    ToolNotAllowedError,
    ToolPromptBlockRegistry,
    ToolRegistry,
    tool_failure,
)
from core.tools.update_handoff import UpdateHandoffGrant, UpdateHandoffs, issue_for_tool_context
from core.utils import himalaya_binary
from core.utils.logging import get_logger
from core.utils.surrogates import replace_lone_surrogates
from core.utils.workers import settle_before_cancelling

from ._shell_authorization import (
    ShellAuthorization,
    _check_environment_names,
    _revalidate_preparation,
    _ShellPermissionEnvironment,
)
from ._shell_authorization import ShellReviewer as ShellReviewer
from ._shell_definition import (
    SHELL_DEFAULT_WAIT_SECONDS,
    SHELL_MAX_WAIT_SECONDS,
    SHELL_TOOL_DESCRIPTION,
    SHELL_TOOL_PARAMETERS,
    _render_env_prompt_block,
)
from ._shell_definition import (
    format_shell_env_usage as format_shell_env_usage,
)
from ._shell_handoff import ShellHandoff

if TYPE_CHECKING:
    from core.channels import ChannelConfig
    from core.subagents import SubAgentTree
    from core.tools.shell_cli import ShellCliAccess, ShellCliGrant

_LOGGER = get_logger("tools.shell")

CredentialResolver = Callable[[str], str]
# The environment names vBot knows as credentials (``Runtime.environment_credential_names``).
CredentialNames = Callable[[], Container[str]]
# The folders a command's Remove-Item and Move-Item leave in place beyond those
# PowerShell's bootstrap knows itself (``_powershell.py``, Guards). Blocking.
ProtectedFolders = Callable[[], Iterable[str]]


# On Windows a command's processes have a hidden console whose input nothing
# writes: a program that reads it directly instead of stdin (Python's getpass,
# $Host.UI.RawUI.ReadKey()) waits silently until stopped instead of failing.
_CONSOLE_READS_WAIT = sys.platform == "win32"
# The language of the host shell, for command analysis under Permission Rules.
HOST_SHELL_KIND: Literal["powershell", "bash"] = "powershell" if sys.platform == "win32" else "bash"


def _shell_start(
    call: _ShellCall, environment: CommandEnvironment, protected: Iterable[str]
) -> HostShellStart:
    """The host shell for *call*; raises ``_NotStartedError`` when this host cannot run it."""
    try:
        return host_shell_start(call.command, call.local_workdir, environment, protected)
    except HostShellMissingError as error:
        raise _cannot_start(f"{error}. Ask the user to install it.") from error
    except PowerShellAccessError as error:
        raise _cannot_start(str(error)) from error
    except UnicodeEncodeError:
        raise _cannot_start(
            "The shell request contains an unpaired Unicode surrogate. "
            "Check the working directory and shell environment for invalid Unicode."
        ) from None


class _SshOutputAccess:
    """Fail closed on each output check and report the first operational fault."""

    def __init__(self, context: ToolContext) -> None:
        self._context = context
        self._reported_fault = False

    async def allows(self, command_id: str, *, final: bool = False) -> bool:
        try:
            await self._context.revalidate_permissions(enforce_cancel=False, force_refresh=final)
        except Exception as error:
            level = logging.DEBUG
            if not self._reported_fault and not isinstance(
                error, (PermissionDenied, ToolNotAllowedError, ToolContractError)
            ):
                self._reported_fault = True
                level = logging.WARNING if isinstance(error, OSError) else logging.ERROR
            # Refresh exceptions can carry paths and other private context.
            _LOGGER.log(
                level,
                "Withheld SSH command output (command=%s phase=%s error=%s)",
                command_id,
                "final" if final else "live",
                type(error).__name__,
            )
            return False
        return True


class ShellTool:
    """Runs shell commands for Agents through the ``CommandManager``."""

    def __init__(
        self,
        command_manager: CommandManager,
        *,
        cli_launchers: CliLaunchers = NO_CLI_LAUNCHERS,
        credential_resolver: CredentialResolver | None = None,
        credential_names: CredentialNames | None = None,
        mailboxes: himalaya.Mailboxes | None = None,
        update_handoffs: UpdateHandoffs | None = None,
        projects: ProjectStore | None = None,
        scratch_areas: ScratchAreas | None = None,
        secrets: AgentSecrets | None = None,
        command_checker: CommandChecker | None = None,
        shell_cli: ShellCliAccess | None = None,
        subagents: SubAgentTree | None = None,
        review_shell: ShellReviewer | None = None,
        has_shell_reviewers: Callable[[], bool] | None = None,
        protected_folders: ProtectedFolders | None = None,
    ) -> None:
        self._cli_launchers = cli_launchers
        self._commands = command_manager
        self._protected_folders: ProtectedFolders = protected_folders or tuple
        self._handoff = ShellHandoff(command_manager, subagents)
        self._authorization = ShellAuthorization(
            command_checker, shell_cli, review_shell, has_shell_reviewers, secrets
        )
        self._shell_cli = shell_cli
        self._resolve_credential = credential_resolver or (lambda _name: "")
        self._credential_names: CredentialNames = credential_names or frozenset
        self._mailboxes = mailboxes or (lambda _agent_id: ())
        self._secrets = secrets
        self._update_handoffs = update_handoffs
        self._projects = projects
        self._scratch_areas = scratch_areas

    async def __call__(self, context: ToolContext, arguments: JsonObject) -> JsonObject:
        shell_name = context.model_tool_name(SHELL_TOOL_NAME)
        names = named_tools(context)
        target = context.ssh_directory
        if target is not None:
            context.permissions.require_ssh_access()
            if arguments.get("env_keys") or arguments.get("env"):
                raise ToolContractError(
                    "An SSH command uses the remote account's environment. Set task-specific "
                    "variables in the remote command."
                )
        ssh_output = _SshOutputAccess(context) if target is not None else None
        secrets = self._secrets
        confined = context.permissions.restricted
        # A confined command gets a credential vBot knows only as a granted one.
        withheld = self._credential_names() if confined else frozenset[str]()
        secret_targets = (
            secrets.environment_targets(
                SessionAddress(context.project_id, context.agent_id, context.session_id),
                passed_only=context.subagent_session,
            )
            if secrets is not None
            else {}
        )

        try:
            call = await self._prepare_call(context, arguments, names, withheld, secret_targets)
        except _NotStartedError as failure:
            return failure.result
        mailboxes: tuple[ChannelConfig, ...] = ()
        binary_directory = None
        if himalaya.CONFIG_KEY in call.credential_names:
            if call.detached:
                raise ToolContractError(
                    f"{shell_name} was not run. Mailbox access needs a temporary configuration "
                    "that vBot removes when the command ends. Omit detached for this call."
                )
            if context.project_id is not None:
                return _cannot_start(
                    "Project Agents have no mailbox access. Use a local Session of an "
                    "Identity Agent with mailbox access.",
                    tool_name=shell_name,
                ).result
            mailboxes = self._mailboxes(context.agent_id)
            if not mailboxes:
                return _cannot_start(
                    "You have no enabled Email Channel with mailbox access.",
                    tool_name=shell_name,
                ).result
            try:
                binary_directory = (await run_tool_worker(himalaya_binary.require_binary)).parent
            except ValueError as error:
                return _cannot_start(str(error), tool_name=shell_name).result
        credential_sources = {name: name for name in call.credential_names}
        for key in call.secret_keys:
            for name, labels in secret_targets[key.upper()].items():
                credential_sources[name] = "{{secret:" + labels[0] + "}}"
        credential_sources.update(call.secret_variables)
        opaque_names = set(credential_sources)
        if confined:
            _check_environment_names(call.variables, opaque_names)
        scratch = await self._scratch(context) if target is None and not call.detached else None
        if scratch is not None:
            call = call.with_scratch(scratch, opaque_names)
        object.__setattr__(context, "shell_credential_sources", tuple(credential_sources.items()))
        uses_cli = False
        checked_environment = None
        if confined:
            # Check the command before any Agent Secret is used or CLI grant exists.
            environment = await run_tool_worker(
                partial(
                    command_environment,
                    None,
                    binary_directory=binary_directory,
                    cli_launchers=self._cli_launchers,
                    variables=call.variables,
                    scratch=scratch,
                    confined=True,
                    credential_names=withheld,
                )
            )
            checked_environment = _ShellPermissionEnvironment(
                environment,
                {},
                {environment_name(name) for name in opaque_names},
                {name for name in environment.base if name in withheld},
            )
            checked_environment.update_visible(environment)
            uses_cli = await self._authorization.check_permissions(
                context, call, arguments, checked_environment.visible, HOST_SHELL_KIND
            )
            if uses_cli and call.detached:
                raise ToolContractError(
                    f"{shell_name} was not run. This vbot command needs the Run's temporary "
                    "CLI access. Omit detached for this call."
                )
        review = await self._authorization.review(
            context, arguments, call, confined, HOST_SHELL_KIND
        )
        if review is False:
            return tool_failure(
                "command_not_approved",
                f"{shell_name} was not run: Shell review could not confirm this command, and "
                "nobody approves it during this Run. Continue with work that does not need it, "
                "and name this command and what it was for in your final reply."
                if context.approval_unavailable
                else f"{shell_name} was not run: the command was not approved.",
            )
        try:
            secret_environment, secret_uses = await self._authorization.secret_environment(
                context, call, secret_targets
            )
        except SecretUseError as error:
            return tool_failure(
                "secret_unavailable",
                f"{shell_name} was not run: {error}",
            )
        if secret_uses or uses_cli or not confined:
            await _revalidate_preparation(context, confined)
        cli_grant = None
        async with contextlib.AsyncExitStack() as grants:
            mailbox_files = contextlib.ExitStack()
            if mailboxes:
                # CLI grants cancel Tasks on the Event Loop. Release those
                # first, then remove the files on the Tool pool, even if startup failed.
                async def remove_mailbox_files() -> None:
                    await settle_before_cancelling(run_tool_worker(mailbox_files.close))

                grants.push_async_callback(remove_mailbox_files)
            handoff = None
            if target is None and not call.detached and (not confined or uses_cli):
                handoff = issue_for_tool_context(self._update_handoffs, context)
                if handoff is not None:
                    grants.callback(handoff.release)
            if uses_cli and self._shell_cli is not None:
                cli_grant = self._shell_cli.issue(
                    context, arguments, handoff_token=handoff.token if handoff else None
                )
                grants.callback(cli_grant.release)
            try:
                launch = await self._start(
                    context,
                    arguments,
                    call,
                    handoff,
                    names,
                    secret_environment,
                    secret_uses,
                    scratch,
                    withheld,
                    cli_grant,
                    checked_environment,
                    ssh_output=ssh_output,
                    mailbox_files=mailbox_files,
                    mailboxes=mailboxes,
                    binary_directory=binary_directory,
                    refresh_environment=context.approval_requested
                    or review is True
                    or bool(call.credential_names or call.secret_keys or call.secret_variables),
                )
            except _NotStartedError as failure:
                return failure.result
            if isinstance(launch, dict):
                return launch
            command_id = launch
            if handoff is not None or cli_grant is not None or mailboxes:
                self._handoff.release_when_finished(command_id, grants.pop_all().aclose)
        result = await self._handoff.result(
            context, call, command_id, names, cli_grant, console_reads_wait=_CONSOLE_READS_WAIT
        )
        if ssh_output is not None and not await ssh_output.allows(command_id, final=True):
            # The command was submitted. Retrying can repeat its effects.
            return tool_failure(
                "command_output_withheld",
                f"SSH command {command_id} was submitted. Its result is hidden because "
                "access could not be confirmed. Check its effects before retrying.",
                retryable=False,
            )
        return result

    async def _prepare_call(
        self,
        context: ToolContext,
        arguments: JsonObject,
        names: ToolNames,
        withheld: Container[str],
        secret_targets: SecretEnvironmentTargets,
    ) -> _ShellCall:
        shell_name = context.model_tool_name(SHELL_TOOL_NAME)
        target = context.ssh_directory

        def parse() -> _ShellCall:
            with argument_shell_name.set(shell_name):
                return _parse_call(
                    context,
                    arguments,
                    self._projects,
                    terminal_available=names(TERMINAL_TOOL_NAME),
                    withheld=withheld,
                    secret_targets=secret_targets,
                )

        if target is None:
            return await run_tool_worker(parse)
        # Home resolution can open SFTP after waiting for a worker slot.
        try:
            return await run_tool_worker_guarded(context.revalidate_permissions, parse)
        except OSError as error:
            raise _NotStartedError(
                tool_failure(
                    "command_not_started",
                    f"{shell_name} was not run: vBot could not finish checking the SSH command "
                    f"for {target.host}. Try again. If the check fails again, tell the user.",
                    retryable=True,
                )
            ) from error

    async def _scratch(self, context: ToolContext) -> ScratchFolder | None:
        if self._scratch_areas is None:
            return None
        # Scratch is optional; its owner logged an unavailable folder. The
        # command still runs with the host's normal temporary directories.
        with contextlib.suppress(ScratchUnavailableError):
            return await self._scratch_areas.folder_for(
                SessionAddress(context.project_id, context.agent_id, context.session_id)
            )
        return None

    async def _start(
        self,
        context: ToolContext,
        arguments: JsonObject,
        call: _ShellCall,
        handoff: UpdateHandoffGrant | None,
        names: ToolNames,
        secret_environment: dict[str, str],
        secret_uses: list[SecretUse],
        scratch: ScratchFolder | None,
        withheld: Container[str],
        cli_grant: ShellCliGrant | None,
        checked: _ShellPermissionEnvironment | None,
        *,
        ssh_output: _SshOutputAccess | None,
        mailbox_files: contextlib.ExitStack,
        mailboxes: tuple[ChannelConfig, ...],
        binary_directory: Path | None,
        refresh_environment: bool,
    ) -> str | JsonObject:
        shell_name = context.model_tool_name(SHELL_TOOL_NAME)
        target = context.ssh_directory

        if checked is not None:
            withheld = self._credential_names()
            if checked.withheld != {name for name in checked.environment.base if name in withheld}:
                refresh_environment = True
        public_environment: CommandEnvironment | None = None

        def prepare() -> HostShellStart:
            nonlocal public_environment
            if target is not None:
                try:
                    return ssh_shell_start(target, call.command, call.workdir.as_posix())
                except OSError as error:
                    raise _ssh_preparation_failure(target, error) from error
                except ValueError as error:
                    raise _cannot_start(
                        f"vBot could not prepare the command for {target.host}. "
                        "Check the command and pass a valid remote workdir.",
                        tool_name=target.shell_name,
                    ) from error
            credentials = {
                name: self._resolve_credential(name)
                for name in call.credential_names
                if name != himalaya.CONFIG_KEY
            }
            if mailboxes:
                try:
                    credentials.update(
                        mailbox_files.enter_context(
                            himalaya.command_accounts(mailboxes, self._resolve_credential)
                        )
                    )
                except (OSError, ValueError) as error:
                    raise _cannot_start(
                        "vBot could not create the temporary Himalaya configuration.",
                        tool_name=shell_name,
                    ) from error
            for name, value in (credentials | secret_environment).items():
                if "\0" in value:
                    raise ToolContractError(
                        f"{shell_name} was not run: the value supplied for {name} contains "
                        "a NUL character. Ask the user to correct its source."
                    )
                if replace_lone_surrogates(value) is not value:
                    raise ToolContractError(
                        f"{shell_name} was not run: the value supplied for {name} contains "
                        "an unpaired Unicode surrogate. Ask the user to correct its source."
                    )
            if self._secrets is not None:
                # A credential the process inherited is masked once a command got it.
                for name, value in credentials.items():
                    if name != himalaya.CONFIG_KEY:
                        self._secrets.remember_value(value)
            credentials.update(secret_environment)
            if checked is not None and not refresh_environment and cli_grant is None:
                environment = checked.environment
            else:
                environment = command_environment(
                    RunIdentity(
                        context.agent_id,
                        context.session_id,
                        context.project_id,
                        handoff.token if handoff is not None else None,
                    ),
                    base=checked.environment.base if checked and not refresh_environment else None,
                    cli_launchers=self._cli_launchers,
                    shell_cli=cli_grant.environment_value if cli_grant else None,
                    variables=call.variables,
                    credentials=credentials,
                    binary_directory=binary_directory,
                    scratch=scratch,
                    confined=context.permissions.restricted,
                    credential_names=withheld,
                )
            if checked is not None and refresh_environment:
                # Match the fresh launch base without revealing credential values
                # or the reviewed CLI token to the command analyzer.
                public_environment = command_environment(
                    None,
                    base=environment.base,
                    binary_directory=binary_directory,
                    cli_launchers=self._cli_launchers,
                    variables=call.variables,
                    scratch=scratch,
                    confined=True,
                    credential_names=withheld,
                )
            # PATH lookup probes the filesystem and uses this call's fresh environment.
            if call.inherited_variables:
                available = {environment_name(key) for key in environment.complete()}
                for key in call.inherited_variables:
                    if environment_name(key) not in available:
                        raise ToolContractError(
                            f"{shell_name} was not run: env requests the existing value of "
                            f"{key}, but this command has no such variable. Omit it from env "
                            "or ask the user to make it available."
                        )
            return _shell_start(call, environment, self._protected_folders())

        confined = context.permissions.restricted
        start = await run_tool_worker(prepare)
        if checked is not None and public_environment is not None:
            checked.update_visible(public_environment)

        async def authorize_launch() -> None:
            await _revalidate_preparation(context, confined, force_refresh=target is not None)
            if mailboxes and mailboxes != self._mailboxes(context.agent_id):
                raise _cannot_start(
                    "Mailbox access changed. List the available accounts again before continuing.",
                    tool_name=shell_name,
                )

        if target is None:
            await run_tool_worker_guarded(
                authorize_launch, validate_workdir, context, arguments, call.local_workdir
            )
        # Output can arrive before the launch returns the command's id.
        started: asyncio.Future[str] = asyncio.get_running_loop().create_future()

        async def progress(output: str) -> None:
            command_id = await started
            if self._secrets is not None:
                output = await self._secrets.protect_output_async(
                    SessionAddress(context.project_id, context.agent_id, context.session_id),
                    output,
                    passed_only=context.subagent_session,
                    growing=True,
                )
            if ssh_output is not None and not await ssh_output.allows(command_id):
                return
            await context.emit(
                TOOL_CALL_OUTPUT_EVENT,
                {"tool_call_id": context.tool_call_id, "command_id": command_id, "output": output},
            )

        spent = False

        async def authorize_execution() -> None:
            nonlocal spent
            secrets = self._secrets
            if secrets is None or not secret_uses:
                await authorize_launch()
                return

            def consume() -> None:
                if context.is_cancelled():
                    raise asyncio.CancelledError
                if context.was_cancelled_by_user():
                    raise ToolApprovalCancelledError
                secrets.consume(
                    SessionAddress(context.project_id, context.agent_id, context.session_id),
                    secret_uses,
                    passed_only=context.subagent_session,
                )

            try:
                await secrets.validate_prepared_values_async(secret_uses)
                await secrets.run_guarded(authorize_launch, consume)
            except SecretUseError as error:
                raise _NotStartedError(
                    tool_failure(
                        "secret_unavailable",
                        f"{shell_name} was not run: {error}",
                    )
                ) from error
            context.record_secret_uses(describe_uses(secret_uses))
            spent = any(
                use.secret is not None and use.secret.lifetime == "once" for use in secret_uses
            )

        try:
            owner = CommandOwner(context.project_id, context.agent_id, context.session_id)
            if call.detached:
                receipt = await self._commands.launch_detached(
                    owner,
                    start,
                    cwd=call.local_workdir,
                    origin_run_id=context.run_id,
                    execution_owner=context.execution_owner,
                    authorize=authorize_execution,
                )
                return await run_tool_worker(detached_result, call, receipt, spent, shell_name)
            await authorize_execution()
            report_directory: PurePath = call.workdir
            ssh_client_directory = None
            if target is not None:
                from core.computers.ssh import ssh_client_cwd

                ssh_client_directory = ssh_client_cwd()
                if target.platform == "windows":
                    report_directory = PureWindowsPath(target.native_path(call.workdir.as_posix()))
            handle = await self._commands.launch(
                owner,
                start.argv,
                command=call.command,
                description=call.description,
                cwd=report_directory,
                ssh_client_cwd=ssh_client_directory,
                ssh_host=target.host if target else None,
                env=start.env,
                origin_run_id=context.run_id,
                # The delivery names only Tools named now; it outlives this context.
                formatter=partial(
                    format_command_delivery,
                    names=delivery_names(names),
                    permissions=context.permissions,
                ),
                permissions=context.permissions,
                execution_owner=context.execution_owner,
                on_output=progress,
                request=start.request,
                warm=start.warm,
                consumed_once_secrets=spent,
            )
        except (OSError, CommandManagerError) as error:
            started.cancel()
            result = await run_tool_worker(_start_failure, error, call, context, names)
            if spent:
                result["error"]["message"] += f" {CONSUMED_SECRETS_NOTE}"
                result["error"]["retryable"] = False
            raise _NotStartedError(result) from error
        except BaseException:
            started.cancel()
            raise
        started.set_result(handle.command_id)
        return handle.command_id


def register_shell_tool(
    registry: ToolRegistry,
    command_manager: CommandManager,
    *,
    cli_launchers: CliLaunchers = NO_CLI_LAUNCHERS,
    credential_resolver: CredentialResolver | None = None,
    credential_names: CredentialNames | None = None,
    mailboxes: himalaya.Mailboxes | None = None,
    prompt_blocks: ToolPromptBlockRegistry | None = None,
    update_handoffs: UpdateHandoffs | None = None,
    projects: ProjectStore | None = None,
    scratch_areas: ScratchAreas | None = None,
    secrets: AgentSecrets | None = None,
    command_checker: CommandChecker | None = None,
    shell_cli: ShellCliAccess | None = None,
    subagents: SubAgentTree | None = None,
    review_shell: ShellReviewer | None = None,
    has_shell_reviewers: Callable[[], bool] | None = None,
    protected_folders: ProtectedFolders | None = None,
) -> ShellTool:
    """Register the shell Tool with a vBot Tool registry.

    *projects* resolves ``workdir: "project:<project-id>"``; without it that form fails.
    *command_checker* checks a restricted Session's commands before launch;
    without it such a Session cannot run commands. *credential_names* are the
    names a restricted Session's commands do not inherit (``shell_environment``).
    *subagents* lets a command that slept name the caller's working Sub-Agents.
    *protected_folders* names, for each command, the folders its ``Remove-Item``
    and ``Move-Item`` leave in place (``_powershell.py``, Guards).
    """
    tool = ShellTool(
        command_manager,
        cli_launchers=cli_launchers,
        credential_resolver=credential_resolver,
        credential_names=credential_names,
        mailboxes=mailboxes,
        update_handoffs=update_handoffs,
        projects=projects,
        scratch_areas=scratch_areas,
        secrets=secrets,
        command_checker=command_checker,
        shell_cli=shell_cli,
        subagents=subagents,
        review_shell=review_shell,
        has_shell_reviewers=has_shell_reviewers,
        protected_folders=protected_folders,
    )
    registry.register(
        SHELL_TOOL_NAME,
        SHELL_TOOL_DESCRIPTION,
        SHELL_TOOL_PARAMETERS,
        tool,
        summary="Run shell commands.",
        family="execution",
        announce_changes=("description", "parameters.detached"),
        open_input_schema=True,
        unadvertised_parameters=SHELL_UNADVERTISED_PARAMETERS,
        argument_normalizer=normalize_shell_arguments,
        contextual_argument_normalizer=lambda context, arguments: normalize_shell_arguments(
            arguments,
            windows=context.ssh_directory.platform == "windows" if context.ssh_directory else None,
        ),
        result_schema={"type": "object", "required": ["status"]},
        display=_builtin_display(
            ToolDisplay(
                parts_builder=shell_display_parts,
                detail_builder=shell_detail_blocks,
                hidden_argument_keys=("description",),
            ),
            "memory",
        ),
    )
    if prompt_blocks is not None:
        prompt_blocks.register(SHELL_TOOL_NAME, render=_render_env_prompt_block)
    return tool


__all__ = [
    "COMMAND_STATUS_NOTE_MARKER",
    "COMMAND_STATUS_TOOL_NAMES",
    "SHELL_DEFAULT_WAIT_SECONDS",
    "SHELL_MAX_WAIT_SECONDS",
    "SHELL_TOOL_DESCRIPTION",
    "SHELL_TOOL_NAME",
    "SHELL_TOOL_PARAMETERS",
    "ShellTool",
    "background_command_statuses",
    "command_output_text",
    "format_command_delivery",
    "format_shell_env_usage",
    "register_shell_tool",
    "shell_detail_blocks",
]
