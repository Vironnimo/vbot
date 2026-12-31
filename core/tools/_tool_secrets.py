"""Prepare handler-only Secret arguments and guard immediate and deferred consumption."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import TYPE_CHECKING, cast

from core.secrets.agent_secrets import (
    SecretUse,
    SecretUseError,
    SinkClass,
    describe_uses,
    has_reference_or_escape,
)
from core.sessions import SessionAddress
from core.tools._tool_context import (
    ToolApprovalCancelledError,
    ToolAuthorityUnavailableError,
    ToolContext,
    ToolSecretCommitError,
)
from core.tools._tool_definitions import Tool
from core.tools.contracts import JsonObject

if TYPE_CHECKING:
    from core.tools.tools import ToolRegistry


async def substitute_secrets(
    registry: ToolRegistry,
    context: ToolContext,
    tool: Tool,
    arguments: JsonObject,
    allowed_tools: Sequence[str] | None,
) -> tuple[JsonObject, JsonObject | None]:
    """The handler's copy of ``arguments`` with sink references replaced by values.

    Only declared sink arguments change; the persisted call, its events and
    its display keep the references. A refusal leaves nothing done.
    """
    secrets = registry._secrets
    sinks = {
        name: cast(SinkClass, sink)
        for name, sink in tool.secret_sinks.items()
        if name in arguments and has_reference_or_escape(arguments[name])
    }
    if secrets is None or not sinks:
        return arguments, None

    address = SessionAddress(context.project_id, context.agent_id, context.session_id)
    external_literals: dict[str, str] = {}

    changed = dict(arguments)
    uses: list[SecretUse] = []
    for name, sink in sinks.items():
        literals: dict[str, str] = {}
        changed[name], found = await secrets.substitute_async(
            address,
            arguments[name],
            sink,
            passed_only=context.subagent_session,
            literals=literals,
        )
        if sink == "files":
            context.secret_literals.update(literals)
        elif sink == "external_tools":
            external_literals.update(literals)
        for use in found:
            field = use.secret.field_named(use.field) if use.secret else None
            if field is not None and field.concealed and use.value:
                context.prepared_secret_literals[use.value] = literals[use.value]
        uses.extend(use for use in found if use not in uses)

    def commit_preparation() -> None:
        # Refused preparation must not spend a one-time grant.
        registry._require_current(context, tool, arguments, allowed_tools)
        if context.is_cancelled():
            raise asyncio.CancelledError
        if context.was_cancelled_by_user():
            raise ToolApprovalCancelledError
        secrets.consume(address, uses, passed_only=context.subagent_session)

    unavailable: JsonObject | None = None
    if uses and not tool.defer_secret_consumption:
        try:
            await secrets.run_guarded(context.revalidate_permissions, commit_preparation)
        except ToolAuthorityUnavailableError as error:
            return changed, error.result
    else:
        unavailable = await registry._authorize_prepared(context, tool, arguments, allowed_tools)
    if unavailable is not None:
        return changed, unavailable
    if external_literals:
        # Dispatch adapters may have substituted references before resolving
        # the final external Tool. Keep those values on the descended call.
        values = context.external_secret_values | frozenset(external_literals)
        object.__setattr__(context, "external_secret_values", values)
    if uses and tool.defer_secret_consumption:
        live_call = context._weak_call()

        async def commit() -> None:
            context = live_call()

            def consume_deferred() -> None:
                # A user Stop may arrive after admission but before the
                # worker begins; never spend a Secret for that call.
                if context.is_cancelled():
                    raise asyncio.CancelledError
                if context.was_cancelled_by_user():
                    raise ToolApprovalCancelledError
                registry._require_current(context, tool, arguments, allowed_tools)
                secrets.consume(address, uses, passed_only=context.subagent_session)

            try:
                # Source I/O must never run while holding a Secret Store lock.
                await secrets.validate_prepared_values_async(uses)
                # Recheck after worker admission as well: Rules, Computer,
                # prompt state and cancellation may change during either wait.
                await secrets.run_guarded(context.revalidate_permissions, consume_deferred)
            except SecretUseError as error:
                raise ToolSecretCommitError(str(error)) from error
            context.record_secret_uses(describe_uses(uses))
            object.__setattr__(context, "secret_commit_hook", None)

        object.__setattr__(context, "secret_commit_hook", commit)
    elif uses:
        context.record_secret_uses(describe_uses(uses))
    return changed, unavailable
