"""Private Tool grants and required callbacks for a live Session owner."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial
from typing import TYPE_CHECKING, Any

from core.extensions._callbacks import (
    _guard_current_handler,
    invoke_isolated_handler,
)
from core.extensions._declarations import (
    ExtensionRecord,
    ExtensionRegistrationIdentity,
    SessionCapability,
    SessionCapabilityExpiredError,
    SessionRuntimeDeclaration,
)
from core.extensions.app_chats import AppChatDeclaration

if TYPE_CHECKING:
    from core.agents.temporary_execution import InputPolicy
    from core.extensions.extensions import ExtensionRegistry
    from core.runs import RunExecutionOwner
    from core.sessions import TemporarySessionBinding
    from core.tools.availability import ToolAccess
    from core.tools.tools import ToolRegistry


def resolve_capability(
    registry: ExtensionRegistry, binding: Any, record: ExtensionRecord, tool_registry: ToolRegistry
) -> SessionCapability | None:
    owner_name = record.name
    config = getattr(binding, "config", None)
    if not isinstance(config, dict):
        return None
    profile_id = config.get("app_chat_profile")
    profile = None
    if profile_id is not None:
        profile = record.declarations.app_chat_profiles.get(profile_id)
        if profile is None or profile.revision != config.get("app_chat_revision"):
            return None
        if profile.unavailable_tool(owner_name, tool_registry) is not None:
            return None
    if (
        profile is None
        and record.declarations.session_runtime is None
        and not any(tool.session_scoped for tool in record.declarations.tools)
    ):
        return None
    from core.tools.availability import normalize_tool_access, normalize_tool_name_list

    try:
        names = session_tools(
            registry,
            record,
            tool_registry,
            normalize_tool_access(config.get("tool_access")),
            normalize_tool_name_list(config.get("private_tools", ()), "private_tools"),
            profile,
        )
    except AttributeError, TypeError, ValueError:
        return None
    return SessionCapability(
        tool_names=names,
        prompt_blocks=tuple(
            block
            for block in record.declarations.session_prompt_blocks
            if profile is None or f"extension_session:{block.slug}" in profile.prompt_blocks
        ),
        runtime=record.declarations.session_runtime if profile is None else None,
        identity=ExtensionRegistrationIdentity(owner_name, registry._epoch),
    )


def session_tools(
    registry: ExtensionRegistry,
    record: ExtensionRecord,
    tools: ToolRegistry,
    access: ToolAccess,
    required: tuple[str, ...],
    profile: AppChatDeclaration | None = None,
) -> tuple[str, ...]:
    from core.tools import ToolNotFoundError

    selected: list[str] = []
    for declaration in record.declarations.tools:
        if not declaration.session_scoped:
            continue
        name = declaration.name
        if profile is not None:
            if name not in profile.tools:
                continue
        elif declaration.explicit_grant and name not in required:
            continue
        try:
            registered = tools.get(name)
        except ToolNotFoundError as error:
            raise ValueError(f"Private Tool {name!r} is unavailable") from error
        if (
            registered is not registry._capabilities.registered_tool(declaration)
            or not registered.session_scoped
            or registered.catalog_visible
            or registered.extension != record.name
        ):
            raise ValueError(f"Private Tool {name!r} is unavailable")
        if name not in access.denied:
            selected.append(name)
    if missing := set(required).difference(selected):
        raise ValueError(f"Required private Tools are unavailable: {', '.join(sorted(missing))}")
    return tuple(selected)


def _input_runtime(
    registry: ExtensionRegistry, identity: ExtensionRegistrationIdentity
) -> SessionRuntimeDeclaration | None:
    if not registry.is_registration_current(identity) or identity.name in registry._closing_inputs:
        return None
    return next(
        item.declarations.session_runtime
        for item in registry._records
        if item.name == identity.name and item.status == "loaded"
    )


def session_input_policy(
    registry: ExtensionRegistry, identity: ExtensionRegistrationIdentity, tools: ToolRegistry
) -> InputPolicy | None:
    runtime = _input_runtime(registry, identity)
    if runtime is None or runtime.input_policy is None:
        return None
    handler = runtime.input_policy

    async def policy(
        binding: TemporarySessionBinding,
        owner: RunExecutionOwner,
        action: str,
        input_id: str,
        run_id: str | None,
    ) -> str:
        capability, invoke = bind_session_callback(registry, binding, tools)
        if (
            capability.identity != identity
            or capability.runtime is not runtime
            or owner.extension != binding.owner_name
            or owner.group_id != binding.group_id
            or owner.participant_id != binding.participant_id
            or owner.generation_id != binding.generation_id
        ):
            raise SessionCapabilityExpiredError("session capability expired")
        if action in ("check", "reserve") and identity.name in registry._closing_inputs:
            return "suspend"
        result = await invoke(handler, binding, owner, action, input_id, run_id)
        if action in ("release", "admitted") and result is None:
            return "allow"
        if not isinstance(result, str) or result not in ("allow", "defer", "suspend", "revoke"):
            raise TypeError("Invalid Session input policy decision")
        return result

    return policy


async def resolve_session_draft(
    registry: ExtensionRegistry,
    identity: ExtensionRegistrationIdentity,
    page_id: str,
    target: str,
    draft_key: str,
    request_id: str,
) -> dict[str, str]:
    runtime = _input_runtime(registry, identity)
    if (
        runtime is None
        or runtime.resolve_draft is None
        or registry.current_page(identity, page_id) is None
    ):
        raise ValueError("This page cannot prepare Session drafts")
    result = await invoke_isolated_handler(
        _guard_current_handler(
            runtime.resolve_draft, lambda: _input_runtime(registry, identity) is runtime
        ),
        page_id,
        target,
        draft_key,
        request_id,
        extension_name=identity.name,
        description="Session draft",
        settle_on_cancel=True,
    )
    if (
        _input_runtime(registry, identity) is not runtime
        or registry.current_page(identity, page_id) is None
    ):
        raise SessionCapabilityExpiredError("session capability expired")
    required = {"group_id", "participant_id", "generation_id"}
    # Pages may use a few opaque owner-local ids for navigation. Never let
    # those replace an address, which only canonical Sessions can resolve.
    if (
        not isinstance(result, dict)
        or not required.issubset(result)
        or len(result) > 8
        or not all(
            isinstance(key, str)
            and key.isidentifier()
            and key.endswith("_id")
            and len(key) <= 64
            and key not in {"project_id", "agent_id", "session_id"}
            and isinstance(value, str)
            and 0 < len(value) <= 1024
            and value.isprintable()
            for key, value in result.items()
        )
    ):
        raise ValueError("Invalid Session draft binding")
    return dict(result)


def _session_capability_current(
    registry: ExtensionRegistry,
    binding: Any,
    capability: SessionCapability,
    tool_registry: ToolRegistry,
) -> bool:
    """Recheck the original registration, runtime and private Tool grants."""
    if not registry.is_registration_current(capability.identity):
        return False
    return (
        any(
            record.name == capability.identity.name
            and record.status == "loaded"
            and record.declarations.session_runtime is capability.runtime
            for record in registry._records
        )
        and registry.session_capability(binding, tool_registry) is not None
    )


def bind_session_callback(
    registry: ExtensionRegistry, binding: Any, tool_registry: ToolRegistry
) -> tuple[SessionCapability, Callable[..., Awaitable[Any]]]:
    """Resolve one capability and keep its validity checks with the invocation."""
    capability = registry.session_capability(binding, tool_registry)
    if capability is None:
        raise SessionCapabilityExpiredError("session capability expired")

    async def invoke(handler: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        result = await invoke_isolated_handler(
            _guard_current_handler(
                handler, partial(registry.is_registration_current, capability.identity)
            ),
            *args,
            extension_name=capability.identity.name,
            description="Session callback",
            settle_on_cancel=True,
            **kwargs,
        )
        if not _session_capability_current(registry, binding, capability, tool_registry):
            raise SessionCapabilityExpiredError("session capability expired")
        return result

    return capability, invoke
