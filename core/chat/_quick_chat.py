"""Window context for user attachments and optional live Computer Use references."""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.chat.content_blocks import quick_chat_labels
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.chat._run_state import ChatLoopDependencies, _RunExecutionContext, _RunRequest
    from core.permissions import PermissionBoundary
    from core.runs import Run
    from core.sessions import ChatSession

_LOGGER = get_logger("chat.quick_chat")

_FRESH_SCREENSHOT = "For input, take a fresh screenshot of the intended window first."


class QuickChatNote(str):
    """Keep the last line actionable only alongside the matching image."""

    screenshot_id: str

    def without_image(self) -> str:
        return self.rpartition("\n")[0] + "\n" + _FRESH_SCREENSHOT


def capture_note(source: dict[str, str], frame: dict[str, str] | None = None) -> str:
    """Keep window labels beside their image, including on a text-only route."""
    from core.chat.wire_shaping import quote_external_value

    note = (
        "The user opened Quick Chat in vBot Desktop from this window (Windows capture data).\n"
        + quote_external_value(quick_chat_labels(source))
    )
    if frame:
        prefix = (
            "For input based on this image, use "
            if "screenshot_id" in frame
            else "To select this window, use "
        )
        note += (
            "\n"
            + prefix
            + " ".join(
                f"{name}={quote_external_value(frame[name])}"
                for name in ("computer_id", "window_id", "screenshot_id")
                if name in frame
            )
            + "."
        )
    else:
        note += "\n" + _FRESH_SCREENSHOT
    return note


@dataclass(frozen=True)
class FrameSource:
    """Computer Use scope for a request. Only live input admits new captures."""

    run: Run
    session: ChatSession
    agent: Any
    permissions: PermissionBoundary
    execution: dict[str, Any]
    request: _RunRequest | None = None
    pending_quick_chat: set[int] = field(default_factory=set)

    @classmethod
    def from_context(cls, context: _RunExecutionContext) -> FrameSource | None:
        if context.ssh_directory or context.owner_binding:
            return None
        return cls(
            context.run,
            context.session,
            context.agent,
            context.permissions,
            context.execution,
            context.request,
            context.pending_quick_chat,
        )

    def __call__(
        self, dependencies: ChatLoopDependencies, allowed: Collection[str]
    ) -> FrameBinder | None:
        request = self.request
        for tool in ("computer", "computer_batch", "computer_apps"):
            if tool not in allowed:
                continue
            if request is not None:
                if request.tool_restriction is not None and tool not in request.tool_restriction:
                    continue
                if request.tool_denial_resolver and request.tool_denial_resolver(tool) is not None:
                    continue
            return FrameBinder(self, dependencies, tool)
        return None


@dataclass(frozen=True)
class FrameBinder:
    """Scope the optional native lookup to this Run and the Agent's available Tool."""

    context: FrameSource
    dependencies: ChatLoopDependencies
    tool: str

    async def bind(
        self, source: dict[str, str], image_reference: int, digest: bytes, size: tuple[int, int]
    ) -> dict[str, str] | None:
        from core.chat._tool_context import _agent_workspace
        from core.extensions import invoke_extension_handler
        from core.tools import ToolContext

        context, dependencies, tool = self.context, self.dependencies, self.tool
        registry = dependencies.get_extension_registry()
        if registry is None:
            return None
        try:
            operations = registry.management("computer_use")
        except ValueError:
            return None
        handler = operations._quick_chat_screenshot
        if handler is None:
            return None
        run = context.run
        # A history replay can look up an existing mapping but must never take
        # over the Session's latest screenshot or restore expired desktop state.
        pending = context.pending_quick_chat
        lookup_only = image_reference not in pending
        pending.discard(image_reference)
        root = Path(dependencies.storage.data_dir)
        identity = ToolContext(
            agent_id=run.agent_id,
            project_id=run.project_id,
            session_id=run.session_id,
            session_generation_id=context.session.generation_id,
            run_id=run.id,
            execution_owner=run.execution_owner,
            tool_name=tool,
            tool_call_id="",
            tool_call_index=0,
            workspace=_agent_workspace(context.agent, root),
            vbot_root=Path(dependencies.get_system_prompts().vbot_root),
            data_root=root,
            permissions=context.permissions,
            execution=context.execution,
            cancellation_hook=lambda: run.cancel_requested,
        )
        try:
            async with asyncio.timeout(5):
                frame: dict[str, str] | None = await invoke_extension_handler(
                    handler,
                    identity,
                    extension_name="computer_use",
                    computer_id=source["computer_id"],
                    receipt=source["receipt"],
                    digest=digest.hex(),
                    width=size[0],
                    height=size[1],
                    lookup_only=lookup_only,
                )
            if frame and registry.management("computer_use") is operations:
                required = ["computer_id", "window_id"]
                if tool != "computer_apps":
                    required.extend(("screenshot_id", "screenshot_target"))
                if frame.get("computer_id") == source["computer_id"] and all(
                    isinstance(frame.get(key), str) and frame[key] for key in required
                ):
                    return {key: frame[key] for key in required}
        except TimeoutError:
            _LOGGER.warning("Quick Chat window verification timed out")
        except Exception as exc:
            _LOGGER.error("Quick Chat window verification failed (error=%s)", type(exc).__name__)
        return None
