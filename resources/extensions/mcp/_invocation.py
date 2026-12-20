"""Canonical Session identity across the MCP connection Tool's delegated dispatch."""

from contextvars import ContextVar
from typing import Any

from core.tools.tools import ToolContext

CANONICAL_CONTEXT: ContextVar[ToolContext | None] = ContextVar(
    "mcp_canonical_context", default=None
)
RETAIN_CALL: ContextVar[bool] = ContextVar("mcp_retain_call", default=False)


class ScopedReply(dict[str, Any]):
    """A server reply with local access requirements kept outside its JSON."""

    def __init__(self, payload: dict[str, Any], required_tools: tuple[str, ...]) -> None:
        super().__init__(payload)
        self.required_tools = required_tools
