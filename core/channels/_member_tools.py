"""Member Tool ceilings owned by Channels, independent of Agent permissions."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from core.channels.config import ChannelConfigError
from core.tools.availability import ToolAccess, activation_sources, normalize_tool_access

if TYPE_CHECKING:
    from core.tools import Tool, ToolRegistry

DEFAULT_MEMBER_TOOLS = ToolAccess(mode="selected", allowed=("web_search", "web_fetch"))


def normalize_member_tools(value: Any) -> ToolAccess:
    """Read an explicit ceiling; absence/inheritance is handled by the caller."""
    if not isinstance(value, dict) or set(value) - {"mode", "allowed"}:
        raise ChannelConfigError("member_tools must contain only mode and allowed")
    try:
        return normalize_tool_access(value)
    except ValueError as error:
        raise ChannelConfigError(str(error)) from error


def member_tool_catalog(registry: ToolRegistry) -> Callable[[], tuple[Tool, ...]]:
    """Share one immutable registration snapshot until the registry changes."""

    @lru_cache(maxsize=1)
    def snapshot(_revision: int) -> tuple[Tool, ...]:
        return tuple(registry.list_tools())

    return lambda: snapshot(registry.revision)


def member_tool_names(policy: ToolAccess, catalog: Sequence[Any] = ()) -> tuple[str, ...] | None:
    """Expand selected capabilities to their followers, without granting Agent access."""
    if policy.mode == "all":
        return None
    if policy.mode == "none":
        return ()
    names = set(policy.allowed)
    # Followers can themselves have followers (including an MCP connection's
    # remote Tools). This only expands the ceiling; Agent policy still decides
    # whether each Tool, including an opt-in Tool, is actually allowed.
    while True:
        added = {
            tool.name
            for tool in catalog
            if tool.activation == "follows"
            and names.intersection(activation_sources(tool, catalog=catalog))
        } - names
        if not added:
            break
        names.update(added)
    return tuple(sorted(names))
