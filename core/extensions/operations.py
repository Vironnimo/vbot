"""Managed Extension operations and ownership-safe live Tool catalogs."""

from __future__ import annotations

import copy
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol
from weakref import WeakKeyDictionary

from core.extensions._service_exports import detached_json
from core.extensions.notifications import Notify
from core.extensions.oauth_redirects import OAuthRedirects
from core.permissions import PermissionBoundary
from core.tools.availability import activation_sources
from core.tools.tools import Tool, ToolContext, ToolRegistry
from core.utils.json_schema import check_schema, validator_for_schema
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger
from core.utils.surrogates import replace_lone_surrogates

JsonObject = dict[str, Any]

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator

    from core.computers.computers import ExtensionComputers
    from core.extensions.databases import ExtensionDataProtection
    from core.extensions.services import ExtensionServices

# The ``resource`` of the change an Extension that declares
# ``ExtensionOperations.pending_inputs`` publishes through its owner-bound
# ``host.publish_change`` whenever that list gains or loses an entry, naming
# the added or removed request ids. Accessors read ``extensions.requests``
# again on exactly these changes instead of polling it.
PENDING_INPUTS_RESOURCE = "pending_inputs"
_PENDING_INPUT_TIMEOUT_SECONDS = 5.0
_PENDING_INPUT_FAILURES = LoggedConditions()
_LOGGER = get_logger("extensions")
# Different Extensions can publish from workers into the same ToolRegistry.
# Serialize their read/validate/replace step, without coupling separate Runtimes.
_CATALOG_LOCKS: WeakKeyDictionary[ToolRegistry, threading.RLock] = WeakKeyDictionary()
_CATALOG_LOCKS_GUARD = threading.Lock()


class ExtensionOperationError(ValueError):
    """An expected management refusal with an Extension-owned accessor code."""

    code: str

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ExecutionUsage(Protocol):
    """Owner-scoped consumption, with an optional exact Run selection."""

    def __call__(
        self, group_id: str, run_ids: list[str] | None = None
    ) -> Awaitable[JsonObject]: ...


class ExecutionUsageChanges(Protocol):
    def __call__(
        self,
        after: int = 0,
        *,
        ledger_id: str | None = None,
        limit: int = 1000,
    ) -> Awaitable[JsonObject]: ...


class IdentityAgentProfiles(Protocol):
    async def get(self, agent_id: str) -> JsonObject: ...
    async def profiles(self, agent_ids: list[str]) -> dict[str, JsonObject]: ...
    async def create(
        self, agent_id: str, *, request_id: str | None = None, **config: Any
    ) -> JsonObject: ...
    async def update(
        self, agent_id: str, *, expected_incarnation: str, **changes: Any
    ) -> JsonObject: ...


class CredentialWriter(Protocol):
    """Write a credential, optionally requiring its stored value (empty means absent)."""

    async def __call__(self, key: str, value: str, /, *, expected: str | None = None) -> bool: ...


async def _credential_write_unavailable(
    key: str, value: str, *, expected: str | None = None
) -> bool:
    raise RuntimeError("Async credential writes require a Runtime host")


@dataclass(frozen=True)
class ExtensionHost:
    """Narrow, injected host capabilities; never exposes the Runtime itself."""

    data_dir: Path
    sample: Callable[[ToolContext, JsonObject], Awaitable[JsonObject]]
    resolve_agent: Callable[[str | None, str], Any]
    resolve_tool_agent: Callable[[ToolContext], Any]
    store_attachment: Callable[[str, bytes], Any]
    resolve_credential: Callable[[str], str]
    set_credential: Callable[[str, str], None]
    resolve_cwd: Callable[[str | None, str], Path] | None = None
    for_owner: Callable[[Any], ExtensionHost] | None = None
    # Owner-bound hosts: this Extension's ``TemporaryExecutionGroups``
    # (``core/agents/temporary_execution.py``). API v10 adds ``groups()``, which pages the
    # owner's group ids with live participant Sessions, and ``archive_group()``.
    temporary_agents: Any | None = None
    # API32: actual durable identities; updates are limited to owner-created Agents.
    identity_agents: IdentityAgentProfiles | None = None
    state_dir: Path | None = None
    catalog: Callable[[], Awaitable[dict[str, Any]]] | None = None
    publish_change: Callable[[str, Sequence[str], int], None] | None = None
    inspect_prompt: Callable[[Any, str | None], Awaitable[dict[str, Any]]] | None = None
    # Owner-bound hosts: open one ``ext.<owner>.<name>`` kernel database
    # (``core/extensions/databases.py``). The root host instead carries
    # ``release_owner``, which closes a retired registration's databases.
    open_database: Callable[..., Awaitable[Any]] | None = None
    release_owner: Callable[[Any], Awaitable[None]] | None = None
    # Owner-bound hosts: load a payload this Extension attached with
    # ``ToolContext.attach_result_payload``. Returns ``None`` unless the calling
    # Tool call's Session currently shows the Tool Result that payload belongs to.
    load_result_payload: Callable[[ToolContext, str], Awaitable[Any]] | None = None
    # API v11: browser redirects the server receives for OAuth sign-ins
    # (``core/extensions/oauth_redirects.py``); ``None`` without a Runtime.
    oauth_redirects: OAuthRedirects | None = None
    # API v15: Agent and Session resolution can perform storage I/O.
    resolve_tool_agent_async: Callable[[ToolContext], Awaitable[Any]] | None = None
    # API v15: durable original-call ownership for deferred Extension outcomes.
    capture_tool_call: Callable[[ToolContext], Awaitable[str | None]] | None = None
    restore_tool_call: Callable[[str], Awaitable[ToolContext | None]] | None = None
    deliver_tool_outcome: Callable[[str, str], Awaitable[bool]] | None = None
    # API v26: continue an invocation after returning a pending Tool Result.
    defer_tool_call: Callable[[ToolContext], Awaitable[str | None]] | None = None
    # API v18: the Permission Boundary a new Session of the addressed Agent
    # (project id, Agent id) works under, for a Tool call an Extension makes as
    # that Agent outside any Session (MCP management ``invoke``).
    resolve_permissions: Callable[[str | None, str], Awaitable[PermissionBoundary]] | None = None
    # API v21: shared native capability routing; no Runtime or transport access.
    computers: ExtensionComputers | None = None
    # API v23: one native judgment through the configured Decision Model.
    # The owner-bound implementation records Usage and rejects retired hosts.
    decide: Callable[[ToolContext | None, JsonObject], Awaitable[JsonObject]] | None = None
    review_context: Callable[[ToolContext], Awaitable[JsonObject]] | None = None
    # API v24: transient user attention and registration-local navigation badges.
    notify: Notify | None = None
    set_page_badge: Callable[[str, int], None] | None = None
    pending_approvals: Callable[[str, Sequence[str]], Awaitable[JsonObject]] | None = None
    # API v27: durable settled Model usage at recorded prices for this owner.
    execution_usage: ExecutionUsage | None = None
    input_authority: (
        Callable[[ToolContext], Awaitable[Literal["user", "authorized_task", "none"]]] | None
    ) = None
    # API v28 owner-bound hosts: this Extension's triggers, Cron jobs whose fires
    # call it (``core/runtime/_extension_triggers.py``); ``None`` without Cron.
    triggers: Any | None = None
    services: ExtensionServices | None = None
    # API v34: revisioned settled group totals for incremental owner projections.
    execution_usage_changes: ExecutionUsageChanges | None = None
    protected_data: ExtensionDataProtection | None = None
    # API v48. Appended to preserve existing positional host construction.
    set_credential_async: CredentialWriter = _credential_write_unavailable


@dataclass(frozen=True)
class ManagementOperation:
    name: str
    description: str
    parameters: JsonObject
    handler: Callable[[JsonObject], Awaitable[JsonObject]]
    secret: bool = False
    operator_only: bool = False

    @cached_property
    def validator(self) -> Draft202012Validator:
        return validator_for_schema(self.parameters)


@dataclass
class ExtensionOperations:
    """Extension-owned management and dynamic catalogs with bounded authority.

    A catalog replacement validates the complete candidate before publishing any
    change. No await occurs during publication, so callers see one generation.
    Retired owners cannot republish after disable or reload.
    """

    name: str
    operations: dict[str, ManagementOperation] = field(default_factory=dict)
    startup: list[Callable[[ExtensionHost], Awaitable[None]]] = field(default_factory=list)
    _registry: ToolRegistry | None = field(default=None, repr=False)
    _catalogs: dict[str, tuple[Tool, ...]] = field(default_factory=dict, repr=False)
    _catalog_lock: threading.RLock = field(
        default_factory=threading.RLock, init=False, repr=False, compare=False
    )
    # Feeds ``extensions.requests``; its owner publishes a
    # ``PENDING_INPUTS_RESOURCE`` change whenever the list changes.
    pending_inputs: Callable[[], list[JsonObject]] | None = None
    input_response_operation: str | None = None
    # Internal to Chat and the bundled Computer Use owner. This is not an
    # Accessor-callable management operation and cannot grant desktop access.
    _quick_chat_screenshot: Callable[..., Awaitable[dict[str, str] | None]] | None = field(
        default=None, init=False, repr=False
    )
    _closed: bool = False

    def register(
        self,
        name: str,
        description: str,
        parameters: JsonObject,
        handler: Callable[[JsonObject], Awaitable[JsonObject]],
        *,
        secret: bool = False,
        operator_only: bool = False,
    ) -> None:
        if (
            not isinstance(name, str)
            or not name
            or name in self.operations
            or not callable(handler)
        ):
            raise ValueError("Management operation must have a unique name and callable handler")
        if not isinstance(description, str) or not isinstance(secret, bool):
            raise ValueError(
                "Management operation description must be text and secret must be boolean"
            )
        if not isinstance(operator_only, bool):
            raise ValueError("Management operation operator_only must be boolean")
        name.encode("utf-8")
        schema = detached_json(parameters, limit=None)
        check_schema(schema)
        self.operations[name] = ManagementOperation(
            name, replace_lone_surrogates(description), schema, handler, secret, operator_only
        )

    def describe(self) -> list[JsonObject]:
        return [
            {
                "name": operation.name,
                "description": operation.description,
                "parameters": copy.deepcopy(operation.parameters),
                "secret": operation.secret,
                **({"operator_only": True} if operation.operator_only else {}),
            }
            for operation in self.operations.values()
        ]

    async def invoke(self, name: str, arguments: JsonObject) -> JsonObject:
        """In-process callers have no operator authority."""
        return await self.invoke_from_rpc(name, arguments, operator=False)

    async def invoke_from_rpc(
        self, name: str, arguments: JsonObject, *, operator: bool
    ) -> JsonObject:
        """Check authority captured in the RPC task before starting any callback."""
        from core.extensions._callbacks import invoke_isolated_handler

        if self._closed:
            raise ValueError("Extension has been deactivated; refresh its operation catalog")
        operation = self.operations.get(name)
        if operation is None:
            raise ValueError(f"Unknown operation {name!r}; available: {', '.join(self.operations)}")
        if operation.operator_only and operator is not True:
            raise ExtensionOperationError("access_denied", "Only the user can use this operation.")
        errors = list(operation.validator.iter_errors(arguments))
        if errors:
            # Validation errors can contain credential values. Expose paths only.
            paths = ["/".join(map(str, error.absolute_path)) or "arguments" for error in errors]
            raise ValueError(f"Invalid operation arguments at: {', '.join(paths)}")

        async def call() -> JsonObject:
            if self._closed:
                raise ValueError("Extension has been deactivated; refresh its operation catalog")
            result = await operation.handler(copy.deepcopy(arguments))
            if not isinstance(result, dict):
                raise TypeError("Extension management result must be a JSON object")
            try:
                return dict(detached_json(result, limit=None))
            except ValueError as exc:
                raise TypeError("Extension management result must be a JSON object") from exc

        result: JsonObject = await invoke_isolated_handler(
            call,
            extension_name=self.name,
            description=f"management operation {name}",
            settle_on_cancel=True,
        )
        return result

    @property
    def tool_names(self) -> tuple[str, ...]:
        return tuple(tool.name for catalog in self._catalogs.values() for tool in catalog)

    async def list_pending_inputs(self, *, operator: bool = False) -> list[JsonObject]:
        """Read one owner's live, finite JSON requests under its callback deadline."""
        from core.extensions._callbacks import invoke_isolated_handler

        callback = self.pending_inputs
        if callback is None or self._closed:
            return []
        response = self.input_response_operation
        operation = self.operations.get(response) if isinstance(response, str) else None
        if operation is not None and operation.operator_only and operator is not True:
            return []

        def snapshot() -> tuple[list[JsonObject], bool]:
            if self._closed:
                return [], False
            entries = callback()
            if not isinstance(entries, list):
                raise TypeError("Pending inputs must be a list")
            if response is not None and not isinstance(response, str):
                raise TypeError("The input response operation must be a name")
            rows = []
            malformed = False
            for item in entries:
                if not isinstance(item, dict):
                    malformed = True
                    continue
                try:
                    rows.append(
                        detached_json(
                            {**item, "extension": self.name, "response_operation": response},
                            limit=None,
                        )
                    )
                except ValueError:
                    malformed = True
            return rows, malformed

        rows: list[JsonObject]
        try:
            rows, malformed = await invoke_isolated_handler(
                snapshot,
                extension_name=self.name,
                description="pending inputs",
                timeout_seconds=_PENDING_INPUT_TIMEOUT_SECONDS,
            )
        except Exception as error:
            if _PENDING_INPUT_FAILURES.started(self.name, type(error).__name__):
                _LOGGER.warning(
                    "Cannot list pending Extension inputs (extension=%s error=%s)",
                    self.name,
                    type(error).__name__,
                )
            return []
        if malformed:
            if _PENDING_INPUT_FAILURES.started(self.name, "invalid rows"):
                _LOGGER.warning("Skipped malformed pending inputs (extension=%s)", self.name)
        elif _PENDING_INPUT_FAILURES.ended(self.name):
            _LOGGER.info("Pending Extension inputs available again (extension=%s)", self.name)
        return rows if not self._closed else []

    @property
    def catalog_visible_tool_names(self) -> tuple[str, ...]:
        """Return only dynamic Tools intended for public catalog projections."""
        return tuple(
            tool.name
            for catalog in self._catalogs.values()
            for tool in catalog
            if tool.catalog_visible
        )

    @property
    def tool_registry(self) -> ToolRegistry | None:
        return self._registry

    def bind(self, registry: ToolRegistry) -> None:
        if self._registry is registry and not self._closed:
            return
        if self._closed or self._registry is not None:
            raise RuntimeError("Extension operation owner is already bound or retired")
        with _CATALOG_LOCKS_GUARD:
            self._catalog_lock = _CATALOG_LOCKS.setdefault(registry, self._catalog_lock)
        self._registry = registry

    def replace_tools(self, catalog: str, tools: Sequence[Mapping[str, Any]]) -> None:
        registry = self._registry
        if self._closed or registry is None:
            raise RuntimeError("Cannot publish Tools from an inactive Extension")
        staged = ToolRegistry()
        declarations = [dict(tool) for tool in tools]
        for declaration in declarations:
            # The opt-in marker of earlier API versions grants and withholds
            # nothing; it only informs the one-time migration (known_tools.py).
            if "requires_opt_in" in declaration:
                declaration["legacy_opt_in"] = declaration.pop("requires_opt_in")
            staged.register(**declaration, extension=self.name)
        candidates = tuple(staged.list_tools(include_internal=True))
        # A synchronous worker may still be staging when the owner retires
        # or another callback replaces one of its catalogs. Check the current
        # ownership only at publication, without locking declaration parsing.
        with self._catalog_lock:
            if self._closed:
                raise RuntimeError("Cannot publish Tools from an inactive Extension")
            self._publish_tools(registry, catalog, candidates)

    def _publish_tools(
        self, registry: ToolRegistry, catalog: str, candidates: tuple[Tool, ...]
    ) -> None:
        previous = self._catalogs.get(catalog, ())
        previous_by_name = {tool.name: tool for tool in previous}
        existing = {tool.name: tool for tool in registry.list_tools(include_internal=True)}
        for candidate in candidates:
            name = candidate.name
            if name in existing and existing[name] is not previous_by_name.get(name):
                raise ValueError(f"Tool name is already owned: {name}")
        next_tools = {name: tool for name, tool in existing.items() if name not in previous_by_name}
        next_tools.update((tool.name, tool) for tool in candidates)
        for tool in next_tools.values():
            if tool.extension != self.name:
                continue
            for source in activation_sources(tool):
                parent = next_tools.get(source)
                if parent is None or parent.extension != self.name:
                    raise ValueError(
                        f"Extension Tool {tool.name!r} must follow a Tool owned by {self.name!r}: "
                        f"{source!r}"
                    )
        # Synchronous registry listeners can retire this owner as soon as
        # the new Tools appear. They must see the matching catalog then.
        old_catalogs = self._catalogs
        self._catalogs = {**old_catalogs, catalog: candidates}
        try:
            registry.replace_owned_tools(previous, candidates)
        except BaseException:
            self._catalogs = old_catalogs
            raise

    def _close_admission(self) -> None:
        """Refuse new work and publication while the old Channels drain."""
        with self._catalog_lock:
            self._closed = True
            self.pending_inputs = None

    def retire(self) -> None:
        with self._catalog_lock:
            self._close_admission()
            catalogs, self._catalogs = self._catalogs, {}
            if self._registry is not None:
                for tools in catalogs.values():
                    self._registry.replace_owned_tools(tools, ())
