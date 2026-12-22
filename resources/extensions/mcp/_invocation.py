"""Canonical Session identity across the MCP connection Tool's delegated dispatch."""

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from core.tools.tools import ToolContext

CANONICAL_CONTEXT: ContextVar[ToolContext | None] = ContextVar(
    "mcp_canonical_context", default=None
)


@dataclass
class RetainedCall:
    """Shared by the foreground wait and its invocation, even across reconnects."""

    receipt_id: str | None = None


RETAINED_CALL: ContextVar[RetainedCall | None] = ContextVar("mcp_retained_call", default=None)


class ScopedReply(dict[str, Any]):
    """A server reply with local access requirements kept outside its JSON."""

    def __init__(self, payload: dict[str, Any], required_tools: tuple[str, ...]) -> None:
        super().__init__(payload)
        self.required_tools = required_tools
