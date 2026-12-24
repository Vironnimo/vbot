"""The shell Tool: one command per call, without input or a terminal."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from collections.abc import Awaitable, Callable, Container, Coroutine, Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any, Literal, Protocol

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
from core.tools._permission_preflight import authorize_command
from core.tools._shell_arguments import (
    SHELL_UNADVERTISED_PARAMETERS,
    _parse_call,
    _ShellCall,
    argument_shell_name,
    environment_name,
    normalize_shell_arguments,
    shell_display_parts,
    validate_workdir,
)
from core.tools._shell_arguments import (
    shell_display_values as shell_display_values,
)
from core.tools._shell_call_result import (
    background_result,
    detached_result,
    shell_result,
    waited_hint,
)
from core.tools._shell_display import shell_detail_blocks
from core.tools._shell_hint_common import _DEV_NULL_HINT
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
    CommandNotFoundError,
    CommandOwner,
    CommandReport,
    CommandWaitOutcome,
    StopReason,
)
from core.tools.contracts import ToolContractError
from core.tools.model_names import SHELL_MODEL_NAME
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

if TYPE_CHECKING:
    from core.channels import ChannelConfig
    from core.permissions.commands.commands import CommandPlan
    from core.runs.run import ToolBackgroundReason
    from core.subagents import SubAgentTree
    from core.tools.shell_cli import ShellCliAccess, ShellCliGrant

_LOGGER = get_logger("tools.shell")

CredentialResolver = Callable[[str], str]
# The environment names vBot knows as credentials (``Runtime.environment_credential_names``).
CredentialNames = Callable[[], Container[str]]
# The folders a command's Remove-Item and Move-Item leave in place beyond those
# PowerShell's bootstrap knows itself (``_powershell.py``, Guards). Blocking.
ProtectedFolders = Callable[[], Iterable[str]]


class ShellReviewer(Protocol):
    def __call__(
        self,
        context: ToolContext,
        arguments: JsonObject,
        *,
        command: str,
        shell: str,
        cwd: Path | PurePosixPath,
        environment: Mapping[str, str],
    ) -> Awaitable[bool | Literal["no_reviewers"]]: ...


# A pending Steer leaves a command this long after its start before it moves it
# to the background: most commands end within it, and each moved one costs a
# delivery message.
_STEERING_GRACE_SECONDS = 2.0

# On Windows a command's processes have a hidden console whose input nothing
# writes: a program that reads it directly instead of stdin (Python's getpass,
# $Host.UI.RawUI.ReadKey()) waits silently until stopped instead of failing.
_CONSOLE_READS_WAIT = sys.platform == "win32"
# The language of the host shell, for command analysis under Permission Rules.
HOST_SHELL_KIND: Literal["powershell", "bash"] = "powershell" if sys.platform == "win32" else "bash"


@dataclass
class _ShellPermissionEnvironment:
    # This mapping is also used by the preflight's live permission recheck.
    environment: CommandEnvironment
    visible: dict[str, str]
    opaque: set[str]
    withheld: set[str]

    def update_visible(self, environment: CommandEnvironment) -> None:
        self.visible.clear()
        self.visible.update(
            (key, value)
            for key, value in environment.complete().items()
            if environment_name(key) not in self.opaque
        )


def _check_powershell_redirects(plan: CommandPlan) -> None:
    if "/dev/null" in plan.literal_output_redirects:
        raise ToolContractError(f"{SHELL_MODEL_NAME} was not run: {_DEV_NULL_HINT}")


def _check_environment_names(variables: Mapping[str, str], opaque_names: set[str]) -> None:
    from core.permissions.commands.commands import (
        controls_command_analysis,
        controls_command_execution,
    )

    blocked = sorted(
        {name for name in variables if controls_command_execution(name)}
        | {name for name in opaque_names if controls_command_analysis(name)}
    )
    if blocked:
        names = ", ".join(blocked)
        raise ToolContractError(
            f"{SHELL_MODEL_NAME} was not run: Permission Rules block these environment "
            f"overrides: {names}. Omit them from env and env_keys."
        )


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


async def _revalidate_preparation(
    context: ToolContext, confined: bool, *, force_refresh: bool = False
) -> None:
    """After waiting, the prepared command still needs the authority it was built for."""
    await context.revalidate_permissions(force_refresh=force_refresh)
    if context.permissions.restricted != confined:
        raise ToolContractError(
            "Permission Rules changed while the command was prepared. Call it again."
        )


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
        self._subagents = subagents
        self._checker = command_checker
        self._shell_cli = shell_cli
        self._review_shell = review_shell
        self._has_shell_reviewers = has_shell_reviewers
        self._resolve_credential = credential_resolver or (lambda _name: "")
        self._credential_names: CredentialNames = credential_names or frozenset
        self._mailboxes = mailboxes or (lambda _agent_id: ())
        self._secrets = secrets
        self._update_handoffs = update_handoffs
        self._projects = projects
        self._scratch_areas = scratch_areas
        # Tasks that outlive their call: releasing handoff tokens, stopping commands.
        self._tasks: set[asyncio.Task[Any]] = set()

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
            uses_cli = await self._check_permissions(
                context, call, arguments, checked_environment.visible
            )
            if uses_cli and call.detached:
                raise ToolContractError(
                    f"{shell_name} was not run. This vbot command needs the Run's temporary "
                    "CLI access. Omit detached for this call."
                )
        review = await self._review(context, arguments, call, confined)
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
            secret_environment, secret_uses = await self._secret_environment(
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
                self._keep(self._release_when_finished(command_id, grants.pop_all().aclose))
        if call.background:
            report = self._commands.to_background(command_id, deliver=True)
            result = await background_result(
                self._commands, call, report, names, context, reason="background"
            )
        else:
            result = await self._wait(context, call, command_id, names, cli_grant)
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

    async def _check_permissions(
        self,
        context: ToolContext,
        call: _ShellCall,
        arguments: JsonObject,
        visible_env: dict[str, str],
    ) -> bool:
        """Authorize the whole command and identify an invocation of the reviewed CLI."""
        boundary = context.permissions
        if self._checker is None:
            raise PermissionDenied(
                boundary.refusal(
                    "command",
                    call.command,
                    "unanalyzable",
                    detail="this vBot cannot analyze commands to check them",
                )
            )
        plan = await authorize_command(
            context,
            self._checker,
            arguments=arguments,
            command=call.command,
            shell=HOST_SHELL_KIND,
            cwd=call.local_workdir,
            env=visible_env,
            workdir_parameter=True,
            validate_plan=_check_powershell_redirects if HOST_SHELL_KIND == "powershell" else None,
            allows_instance_cli=partial(self._shell_cli.allows, context)
            if self._shell_cli
            else None,
        )
        return plan is not None and plan.instance_cli_only

    async def _review(
        self, context: ToolContext, arguments: JsonObject, call: _ShellCall, confined: bool
    ) -> bool | None:
        """Review a valid workdir, then confirm the same paths and authority after the wait."""
        target = context.ssh_directory
        check_workdir = partial(validate_workdir, context, arguments)
        if target is None:
            await run_tool_worker(check_workdir, call.local_workdir)
        if self._review_shell is None or (
            self._has_shell_reviewers is not None and not self._has_shell_reviewers()
        ):
            return None
        reviewed_cwd = (
            call.workdir
            if target is not None
            else await run_tool_worker(call.local_workdir.resolve)
        )
        approved = await self._review_shell(
            context,
            arguments,
            command=call.command,
            shell=target.shell_name if target is not None else HOST_SHELL_KIND,
            cwd=reviewed_cwd,
            environment={**call.variables, **dict(call.secret_variables)},
        )
        if approved == "no_reviewers":
            return None
        if approved:
            await _revalidate_preparation(context, confined)
            if target is None:
                if await run_tool_worker(call.local_workdir.resolve) != reviewed_cwd:
                    raise ToolContractError(
                        "The command's paths changed while the Tool was waiting. Call it again."
                    )
                await run_tool_worker(check_workdir, call.local_workdir)
        return bool(approved)

    async def _secret_environment(
        self, context: ToolContext, call: _ShellCall, targets: SecretEnvironmentTargets
    ) -> tuple[dict[str, str], list[SecretUse]]:
        """Resolve Secret variables without spending them; blocking sources run off-loop."""
        shell_name = context.model_tool_name(SHELL_TOOL_NAME)
        secrets = self._secrets
        if secrets is None or not (call.secret_keys or call.secret_variables):
            return {}, []

        passed_only = context.subagent_session

        variables: dict[str, str] = {}
        uses: list[SecretUse] = []
        for name in call.secret_keys:
            found = await secrets.environment_async(
                SessionAddress(context.project_id, context.agent_id, context.session_id),
                name,
                passed_only=passed_only,
            )
            expected = targets[name.upper()]
            if (
                found is None
                or found[0].keys() - expected.keys()
                or {use.label for use in found[1]} - {labels[0] for labels in expected.values()}
            ):
                raise ToolContractError(
                    f"{shell_name} was not run: the Secret's environment variables "
                    "changed while the call was prepared. Call it again."
                )
            variables.update(found[0])
            uses.extend(found[1])
        for name, reference in call.secret_variables:
            variables[name], found_uses = await secrets.substitute_async(
                SessionAddress(context.project_id, context.agent_id, context.session_id),
                reference,
                "environment",
                passed_only=passed_only,
            )
            uses.extend(found_uses)
        return variables, uses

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

    async def _wait(
        self,
        context: ToolContext,
        call: _ShellCall,
        command_id: str,
        names: ToolNames,
        cli_grant: ShellCliGrant | None,
    ) -> JsonObject:
        moved: asyncio.Future[tuple[CommandReport, ToolBackgroundReason]] = (
            asyncio.get_running_loop().create_future()
        )
        grace: asyncio.Task[None] | None = None

        async def end_grace(seconds: float) -> None:
            nonlocal grace
            outcome = await self._commands.wait(command_id, seconds=seconds)
            grace = None
            if outcome != "ended" and not moved.done():
                # The Run moves the command now if the Steer is still pending.
                context.register_background_wait(move_to_background)

        def move_to_background(reason: ToolBackgroundReason) -> bool:
            nonlocal grace
            # A script can depend on the result. A restricted CLI invocation
            # can still need the active Run for approval after launch.
            if reason == "steering" and (context.programmatic or cli_grant is not None):
                return False
            report = self._commands.report(command_id)
            if report.background or report.ended:
                return False
            remaining = _STEERING_GRACE_SECONDS - report.elapsed_seconds
            if reason == "steering" and remaining > 0:
                if grace is None:
                    grace = asyncio.ensure_future(end_grace(remaining))
                return False
            # Transfer ownership and arm delivery before acknowledging the move.
            moved.set_result((self._commands.to_background(command_id, deliver=True), reason))
            return True

        def cancel() -> asyncio.Task[Any] | None:
            if self._commands.report(command_id).background:
                return None
            reason: StopReason = "run_cancelled" if context.is_cancelled() else "user"
            return self._keep(self._stop(command_id, reason))

        context.register_background_wait(move_to_background)
        context.on_cancel(cancel)

        async def wait_for_command() -> CommandWaitOutcome:
            while True:
                outcome = await self._commands.wait(
                    command_id,
                    seconds=call.wait_seconds,
                    check_idle=_CONSOLE_READS_WAIT and context.ssh_directory is None,
                )
                if outcome == "ended" or cli_grant is None or not cli_grant.reviewing:
                    return outcome
                # Human review time is separate from the shell command's execution budget.
                await cli_grant.wait_for_reviews()

        waiting = asyncio.ensure_future(wait_for_command())
        try:
            try:
                await asyncio.wait((waiting, moved), return_when=asyncio.FIRST_COMPLETED)
            finally:
                waits = [waiting] if grace is None else [waiting, grace]
                for wait in waits:
                    wait.cancel()
                await asyncio.gather(*waits, return_exceptions=True)
        except asyncio.CancelledError:
            report = self._commands.report(command_id)
            if not report.background and not report.ended:
                self._keep(self._stop(command_id, "run_cancelled"))
            raise

        if moved.done():
            report, move_reason = moved.result()
            return await background_result(
                self._commands, call, report, names, context, reason=move_reason
            )
        idle = waiting.result() == "idle"
        report = self._commands.report(command_id)
        if report.ended and not report.still_running:
            waited = await waited_hint(self._commands, self._subagents, context, report)
            return await shell_result(call, report, names, context, waited=waited)
        # Listed from now on, so the user and the Agent can see and stop it; a
        # command that ended is delivered by this result, not later.
        report = self._commands.to_background(command_id, deliver=not report.ended)
        reason = "timeout" if call.timeout_given else "default"
        return await background_result(
            self._commands, call, report, names, context, reason=reason, idle=idle
        )

    async def _stop(self, command_id: str, reason: StopReason) -> None:
        try:
            await self._commands.stop(command_id, reason)
        except CommandManagerError:
            _LOGGER.warning("Stopping command %s failed", command_id, exc_info=True)

    # Background work

    def _keep(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._settled)
        return task

    def _settled(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            _LOGGER.warning("Shell background work failed", exc_info=task.exception())

    async def _release_when_finished(
        self, command_id: str, release: Callable[[], Awaitable[None]]
    ) -> None:
        """Keep the grants live exactly while the command's processes run."""
        try:
            await self._commands.wait_finished(command_id)
        except CommandNotFoundError:
            pass
        finally:
            await release()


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
