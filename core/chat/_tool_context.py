"""Run-local Tool authority, staged payloads and result acknowledgements."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.agents import default_workspace_dir
from core.chat.messages import ChatMessage, JsonObject, ReplySurface
from core.computers import normalize_execution
from core.extensions import ExtensionRegistry
from core.permissions import PermissionBoundary
from core.runs import Run
from core.sessions import (
    ChatSession,
    DeliveryReceiptWrite,
    SessionAddress,
    ToolResultFacts,
    ToolResultPayload,
)
from core.tools import (
    TOOL_ALLOWLIST_WILDCARD,
    ChangeTracker,
    ToolContext,
    ToolContract,
    ToolNotFoundError,
    ToolRegistry,
    ToolResultPersistedCallback,
    builtin_payload_owner,
    edit_tool_siblings,
)
from core.tools._tool_context import WorkedPath
from core.tools.availability import (
    activation_sources,
    resolve_tool_access,
)
from core.tools.on_demand import CALL_TOOL_NAME, LOAD_TOOLS_TOOL_NAME, tool_group_names
from core.utils.ids import new_id
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.computers.ssh import SshDirectory
    from core.skills.skills import SkillRegistry


_LOGGER = get_logger("chat")

ActivityWriter = Callable[
    [
        str,
        list[ChatMessage],
        Mapping[str, ToolResultFacts],
        Sequence[DeliveryReceiptWrite],
        list[JsonObject],
    ],
    Awaitable[None],
]


@dataclass(frozen=True)
class ToolDispatchContext:
    """Run-local Tool execution inputs resolved by the Chat loop."""

    registry: ToolRegistry
    extension_registry: ExtensionRegistry | None
    agent: Any
    session: ChatSession
    run: Run
    vbot_root: Path
    data_root: Path
    # The Run's Permission Boundary, which every Tool Call checks its accesses
    # against. Required: a dispatch that forgets it must not run unrestricted.
    permissions: PermissionBoundary
    approval_refresh_hook: (
        Callable[[bool], Awaitable[tuple[PermissionBoundary, JsonObject]]] | None
    ) = None
    approval_manager: Any | None = None
    approval_ancestors: Callable[[SessionAddress], Awaitable[list[SessionAddress]]] | None = None
    execution: JsonObject = field(default_factory=lambda: normalize_execution(None))
    project_cwd: Path | None = None
    ssh_directory: SshDirectory | None = None
    project_id: str | None = None
    skill_project_id: str | None = None
    skill_registry: SkillRegistry | None = None
    reply_surface: ReplySurface | None = None
    subagent_session: bool = False
    direct_user_input: bool = False
    tool_restriction: Sequence[str] | None = None
    tool_denial_resolver: Callable[[str], str | None] | None = None
    owner_tool_guard: Callable[[ToolContext], Awaitable[str | None]] | None = None
    base_allowed_tools: Sequence[str] | None = None
    session_tool_grants: Sequence[str] = ()
    tool_contracts: Mapping[str, ToolContract] = field(default_factory=dict)
    # Tools announced as removed in this prompt epoch; calls to them fail with
    # ``tool_removed`` before any hook or handler runs.
    removed_tool_names: Collection[str] = frozenset()
    # On-demand Tools a ``load_tools`` call may load: registry name -> the
    # definition it returns (``RequestState.loadable_tools``).
    loadable_tools: Mapping[str, JsonObject] = field(default_factory=dict)
    # On-demand Tools the Model was told it can load that cannot be loaded now
    # (``RequestState.unloadable_tools``).
    unloadable_tools: Collection[str] = frozenset()
    change_tracker: ChangeTracker | None = None
    allow_owned_effects: bool = False
    activity_writer: ActivityWriter | None = field(default=None, repr=False, compare=False)
    # Sequential script calls can load another Project before their next call.
    # Read the owning Run's current scope instead of pinning the outer batch's copy.
    current_skill_context: Callable[[], tuple[str | None, SkillRegistry | None]] | None = field(
        default=None, repr=False, compare=False
    )
    tool_repetition_observer: Callable[[str, JsonObject], str | None] | None = field(
        default=None, repr=False, compare=False
    )
    programmatic_results: list[ChatMessage] = field(
        default_factory=list, init=False, repr=False, compare=False
    )
    _result_persisted_callbacks: dict[str, list[ToolResultPersistedCallback]] = field(
        default_factory=dict,
        init=False,
        repr=False,
        compare=False,
    )
    _delivery_receipts: list[tuple[str, str, str, str]] = field(
        default_factory=list, init=False, repr=False, compare=False
    )
    _turn_end_requested: bool = field(default=False, init=False, repr=False, compare=False)
    _result_payloads: dict[str, list[ToolResultPayload]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _closed_payload_calls: set[str] = field(
        default_factory=set, init=False, repr=False, compare=False
    )
    _tool_loads: list[tuple[str, tuple[str, ...]]] = field(
        default_factory=list, init=False, repr=False, compare=False
    )
    _worked_paths: list[tuple[str, tuple[WorkedPath, ...]]] = field(
        default_factory=list, init=False, repr=False, compare=False
    )
    _invocation_keys: dict[str, int] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    async def record_tool_started(self, call_id: str, name: str, started_at: str) -> None:
        """Admit a canonical invocation before publishing or running its call.

        Standalone dispatch helpers without a bound persisted Run still expose
        their process-local lifecycle; production Chat and ExternalRun bind one.
        """
        if self.session.run_id is not None:
            key = await self.session.start_tool_invocation_async(
                call_id=call_id, name=name, started_at=started_at
            )
            self._invocation_keys[call_id] = key

    async def persist_activity(
        self,
        assistant_message_id: str,
        messages: list[ChatMessage],
        facts: Mapping[str, ToolResultFacts],
        media: list[JsonObject] | None = None,
    ) -> None:
        """Commit internal activity through the Run's normal durable result boundary."""
        receipts = self.receipts_for(messages)
        if self.activity_writer is not None:
            await self.activity_writer(assistant_message_id, messages, facts, receipts, media or [])
        else:
            if receipts:
                raise RuntimeError("Owned Tool activity requires a receipt-aware writer")
            await self.session.append_many_async(
                messages, tool_results=facts, assistant_message_id=assistant_message_id
            )
        for message in messages:
            if message.role == "tool":
                assert message.tool_call_id is not None
                self.programmatic_results.append(message)
                self.notify_result_persisted(message.tool_call_id)

    def register_result_persisted(
        self,
        tool_call_id: str,
        callback: ToolResultPersistedCallback,
    ) -> None:
        """Register a side effect for the exact Tool Result persistence boundary."""
        self._result_persisted_callbacks.setdefault(tool_call_id, []).append(callback)

    def notify_result_persisted(self, tool_call_id: str) -> None:
        """Run and retire callbacks after one Tool Result was durably appended."""
        for callback in self._result_persisted_callbacks.pop(tool_call_id, []):
            try:
                callback()
            except Exception:
                _LOGGER.warning(
                    "Post-persistence callback failed for tool call %s",
                    tool_call_id,
                    exc_info=True,
                )

    def register_delivery_receipt(self, tool_call_id: str, receipt: tuple[str, str, str]) -> None:
        receipt_id, content_hash, effect_kind = receipt
        self._delivery_receipts.append((tool_call_id, receipt_id, content_hash, effect_kind))

    def receipts_for(self, messages: Sequence[ChatMessage]) -> list[DeliveryReceiptWrite]:
        """Bind only the receipts whose Tool Results are in this append.

        A stopped call may have no Result, and programmatic children commit
        separately from their parents. Reconciliation still sees all receipts.
        """
        if not self._delivery_receipts:
            return []
        indexes = {
            message.tool_call_id: index
            for index, message in enumerate(messages)
            if message.role == "tool"
        }
        return [
            DeliveryReceiptWrite(indexes[call_id], receipt_id, content_hash, kind, "tool")
            for call_id, receipt_id, content_hash, kind in self._delivery_receipts
            if call_id in indexes
        ]

    def request_turn_end(self, _tool_call_id: str) -> None:
        object.__setattr__(self, "_turn_end_requested", True)

    def stage_result_payload(self, tool_call_id: str, tool_name: str, payload: Any) -> str:
        """Keep one payload for this call's Tool Result; persisted with that result.

        The owner is the Extension that registered *tool_name*, or
        ``builtin_payload_owner(tool_name)`` for a built-in Tool. The payload is
        serialized now, so later changes to the handler's object have no effect.
        """
        if tool_call_id in self._closed_payload_calls:
            raise RuntimeError("Result payloads can be attached only while the Tool call runs")
        try:
            tool = self.registry.get(tool_name)
        except ToolNotFoundError:
            raise RuntimeError(f"Result payloads need a registered Tool: {tool_name}") from None
        owner_name = tool.extension or builtin_payload_owner(tool_name)
        payload_json = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
        payload_id = new_id("res")
        self._result_payloads.setdefault(tool_call_id, []).append(
            ToolResultPayload(payload_id, owner_name, payload_json)
        )
        return payload_id

    def discard_result_payloads(self, tool_call_id: str) -> None:
        """Drop the payloads of a call whose handler did not produce its result."""
        self._result_payloads.pop(tool_call_id, None)

    def close_result_payloads(self, tool_call_id: str, *, keep: bool) -> None:
        """Stop accepting payloads for a finished call; drop them unless *keep*."""
        self._closed_payload_calls.add(tool_call_id)
        if not keep:
            self.discard_result_payloads(tool_call_id)

    def with_result_payloads(
        self, facts: Mapping[str, ToolResultFacts]
    ) -> dict[str, ToolResultFacts]:
        """Return *facts* carrying each call's kept payloads, for one atomic append."""
        return {
            call_id: replace(
                fact,
                payloads=tuple(self._result_payloads.get(call_id, fact.payloads)),
                invocation_key=self._invocation_keys.get(call_id, fact.invocation_key),
            )
            for call_id, fact in facts.items()
        }

    def dispatch_allowed_tools(self) -> Sequence[str]:
        """Resolve this request's authority against the current registrations."""
        return _dispatch_allowed_tools(
            self.agent,
            self.registry,
            self.tool_restriction,
            base_allowed_tools=self.base_allowed_tools,
            session_tool_grants=self.session_tool_grants,
        )

    def catalog_allowed_tools(self) -> Sequence[str]:
        """Recheck the Run's grants and denials after discovery published new actions."""
        allowed = self.dispatch_allowed_tools()
        denial = self.dispatch_denial(allowed)
        return tuple(
            name
            for name in allowed
            if name not in self.removed_tool_names and (denial is None or denial(name) is None)
        )

    def dispatch_denial(self, allowed_tools: Sequence[str]) -> Callable[[str], str | None] | None:
        """Recheck a deferred Tool's admitted sources when the Run can revoke access."""
        resolve = self.tool_denial_resolver
        if resolve is None:
            return None
        allowed = set(allowed_tools)
        sources = {
            tool.name: tuple(name for name in activation_sources(tool) if name in allowed)
            for tool in self.registry.list_tools(allowed_tools)
            if tool.deferred
        }
        if not sources:
            return resolve

        def denial(name: str) -> str | None:
            reason = resolve(name)
            if reason is None:
                for source in sources.get(name, ()):
                    reason = resolve(source)
                    if reason is None:
                        break
            return reason

        return denial

    def record_tool_load(self, tool_call_id: str, names: Sequence[str]) -> None:
        """Keep the Tools a successful ``load_tools`` call loaded, for its Result's batch."""
        self._tool_loads.append((tool_call_id, tuple(names)))

    def record_worked_paths(self, tool_call_id: str, paths: Sequence[WorkedPath]) -> None:
        """Keep the paths a finished call worked in, for its Result's batch."""
        self._worked_paths.append((tool_call_id, tuple(paths)))

    @property
    def worked_paths(self) -> tuple[tuple[str, tuple[WorkedPath, ...]], ...]:
        """``(tool_call_id, absolute paths)`` of each call that recorded paths."""
        return tuple(self._worked_paths)

    @property
    def tool_loads(self) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """``(tool_call_id, registry names)`` of each successful ``load_tools`` call."""
        return tuple(self._tool_loads)

    @property
    def delivery_receipts(self) -> tuple[tuple[str, str, str, str], ...]:
        return tuple(self._delivery_receipts)

    @property
    def turn_end_requested(self) -> bool:
        return self._turn_end_requested


def _dispatch_allowed_tools(
    agent: Any,
    tool_registry: ToolRegistry,
    tool_restriction: Sequence[str] | None,
    *,
    base_allowed_tools: Sequence[str] | None = None,
    session_tool_grants: Sequence[str] = (),
) -> Sequence[str]:
    """Return the dispatch allowlist, narrowed by an optional per-run restriction.

    Start from the Tools the Model was told about or, outside a request, the
    Agent's effective policy. A deferred follower is absent from the Tool pin.
    It needs both its own permission and an admitted source in this request.
    Neither these additional dispatch names nor a Run restriction change the
    Provider request or the System Prompt.

    The file edit Tools (``apply_patch``, ``edit``, ``write``) count as one: a
    route offers one dialect of them, and a call to a sibling it did not offer
    runs as that Tool when the Agent's Tool policy allows it. A restriction that
    names one of them admits all three. The transports keep their own access
    under a restriction and check each target separately.
    """
    tools = tool_registry.list_tools()
    policy = resolve_tool_access(
        agent.tool_access,
        tools,
        getattr(agent, "memory_prompt_mode", "agent_user"),
        workspace=getattr(agent, "workspace", "") or "",
        project_memory_enabled=getattr(agent, "project_memory_enabled", False),
        session_tool_grants=session_tool_grants,
    ).allowed_tools
    permitted = set(policy)
    if base_allowed_tools is None or TOOL_ALLOWLIST_WILDCARD in base_allowed_tools:
        effective = list(policy)
    else:
        groups = tool_group_names(tools)
        effective = [name for name in base_allowed_tools if name not in groups or name in permitted]
        effective.extend(name for name in edit_tool_siblings(effective) if name in permitted)
    if tool_restriction is not None:
        restriction = {*tool_restriction, *edit_tool_siblings(tool_restriction)}
        permitted.intersection_update(restriction)
        admitted = set(effective)
        effective = [
            tool.name for tool in tools if tool.name in restriction and tool.name in admitted
        ]
        effective.extend(
            name for name in (LOAD_TOOLS_TOOL_NAME, CALL_TOOL_NAME) if name in admitted
        )
    deferred = {tool.name: activation_sources(tool) for tool in tools if tool.deferred}
    if deferred:
        effective = [name for name in effective if name not in deferred]
        sources = permitted.intersection(effective)
        effective.extend(
            name
            for name, parents in deferred.items()
            if name in permitted and not sources.isdisjoint(parents)
        )
    return effective


def _agent_workspace(agent: Any, data_root: Path) -> Path:
    workspace = getattr(agent, "workspace", None)
    if workspace is not None:
        return Path(workspace)

    return default_workspace_dir(data_root, agent.id)


def _resolve_tool_cwd(project_cwd: Path | None, workspace: Path) -> Path:
    """Choose the tool working directory: project cwd when set, else workspace.

    Chat supplies the admitted working Project's cwd for Project Agents and
    Identity Sessions working in a Project. Without a working Project, relative
    file/shell paths resolve against the Identity Agent's Workspace.
    """
    return project_cwd if project_cwd is not None else workspace
