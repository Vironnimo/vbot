"""Shell preflight, review and resolution of authorized Secret sources."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal, Protocol

from core.permissions import CommandChecker, PermissionDenied
from core.secrets.agent_secrets import (
    AgentSecrets,
    SecretEnvironmentTargets,
    SecretUse,
)
from core.sessions import SessionAddress
from core.tools._permission_preflight import authorize_command
from core.tools._shell_arguments import _ShellCall, validate_workdir
from core.tools._shell_env_arguments import environment_name
from core.tools._shell_hint_common import _DEV_NULL_HINT
from core.tools._shell_results import SHELL_TOOL_NAME
from core.tools._tool_workers import run_tool_worker
from core.tools.contracts import ToolContractError
from core.tools.model_names import SHELL_MODEL_NAME
from core.tools.shell_environment import CommandEnvironment
from core.tools.tools import (
    JsonObject,
    ToolContext,
)

if TYPE_CHECKING:
    from core.permissions.commands.commands import CommandPlan
    from core.tools.shell_cli import ShellCliAccess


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


async def _revalidate_preparation(
    context: ToolContext, confined: bool, *, force_refresh: bool = False
) -> None:
    """After waiting, the prepared command still needs the authority it was built for."""
    await context.revalidate_permissions(force_refresh=force_refresh)
    if context.permissions.restricted != confined:
        raise ToolContractError(
            "Permission Rules changed while the command was prepared. Call it again."
        )


@dataclass(frozen=True, slots=True)
class ShellAuthorization:
    """Keep authorization services separate from the resources acquired at launch."""

    checker: CommandChecker | None
    shell_cli: ShellCliAccess | None
    review_shell: ShellReviewer | None
    has_shell_reviewers: Callable[[], bool] | None
    secrets: AgentSecrets | None

    async def check_permissions(
        self,
        context: ToolContext,
        call: _ShellCall,
        arguments: JsonObject,
        visible_env: dict[str, str],
        host_shell: Literal["powershell", "bash"],
    ) -> bool:
        """Authorize the whole command and identify an invocation of the reviewed CLI."""
        boundary = context.permissions
        if self.checker is None:
            raise PermissionDenied(
                boundary.refusal(
                    "command",
                    call.command,
                    "unanalyzable",
                    detail="this vBot cannot analyze commands to check them",
                )
            )
        cli = self.shell_cli
        live_call = context._weak_call()
        plan = await authorize_command(
            context,
            self.checker,
            arguments=arguments,
            command=call.command,
            shell=host_shell,
            cwd=call.local_workdir,
            env=visible_env,
            workdir_parameter=True,
            validate_plan=_check_powershell_redirects if host_shell == "powershell" else None,
            allows_instance_cli=(lambda: cli.allows(live_call())) if cli else None,
        )
        return plan is not None and plan.instance_cli_only

    async def review(
        self,
        context: ToolContext,
        arguments: JsonObject,
        call: _ShellCall,
        confined: bool,
        host_shell: Literal["powershell", "bash"],
    ) -> bool | None:
        """Review a valid workdir, then confirm the same paths and authority after the wait."""
        target = context.ssh_directory
        check_workdir = partial(validate_workdir, context, arguments)
        if target is None:
            await run_tool_worker(check_workdir, call.local_workdir)
        if self.review_shell is None or (
            self.has_shell_reviewers is not None and not self.has_shell_reviewers()
        ):
            return None
        reviewed_cwd = (
            call.workdir
            if target is not None
            else await run_tool_worker(call.local_workdir.resolve)
        )
        approved = await self.review_shell(
            context,
            arguments,
            command=call.command,
            shell=target.shell_name if target is not None else host_shell,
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

    async def secret_environment(
        self, context: ToolContext, call: _ShellCall, targets: SecretEnvironmentTargets
    ) -> tuple[dict[str, str], list[SecretUse]]:
        """Resolve Secret variables without spending them; blocking sources run off-loop."""
        shell_name = context.model_tool_name(SHELL_TOOL_NAME)
        secrets = self.secrets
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
