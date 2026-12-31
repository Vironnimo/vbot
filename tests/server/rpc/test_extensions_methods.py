"""Extension RPCs: the catalog, reload, secret fields, operations and page-scoped Run access.

The ``settings.update`` ``extensions`` section tests at the end route the
disabled-set delta to a live reload or live disable.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override
from unittest.mock import Mock

import pytest

from core.chat import ChatMessage, ToolCall
from core.chat.messages import ModelFallback
from core.chat.output_files import AssistantFileReference
from core.extensions import _callbacks as extension_callbacks
from core.extensions.extensions import (
    CommandDeclaration,
    ExtensionDeclarations,
    ExtensionManifest,
    ExtensionRecord,
    ExtensionRegistrationIdentity,
    ExtensionStatus,
    ExtensionUnavailableError,
    RecallBackendDeclaration,
    SessionCapabilityExpiredError,
    ToolDeclaration,
)
from core.extensions.interactions import InteractionHandlerDeclaration
from core.extensions.operations import ExtensionOperationError, ExtensionOperations
from core.extensions.settings_schema import parse_settings_fields
from core.runs import ChatRunManager, Run, RunExecutionOwner
from core.sessions import SessionAddress, SessionMessagePage
from core.tools.tools import tool_success
from core.utils.errors import ConfigError
from server.events import ServerEventBus
from tests.server.rpc_test_support import (
    JsonObject,
    call,
    resource_changes,
    rpc_error,
    rpc_result,
)

_PAGE = {"id": "main", "epoch": "epoch-a"}
_UNAVAILABLE = "Extension page is unavailable; refresh the page"


def _noop_handler(*_args: Any, **_kwargs: Any) -> None:
    return None


class _Registry:
    """Minimal stand-in for the Extension catalog projection interface."""

    def __init__(self, records: list[ExtensionRecord]) -> None:
        self._records = records
        self.complete = True

    def installed_names(self) -> frozenset[str] | None:
        return frozenset(item.name for item in self._records) if self.complete else None

    def records(self) -> list[ExtensionRecord]:
        return list(self._records)

    def page_declarations(self) -> list[Any]:
        return []


class _Storage:
    def __init__(self, config: dict[str, dict[str, Any]], disabled: list[str]) -> None:
        self._config = config
        self._disabled = disabled
        self.credentials: dict[str, str] = {}

    def load_extensions_settings(self) -> JsonObject:
        return {"disabled": self._disabled, "config": self._config}

    def load_environment(self) -> dict[str, str]:
        return dict(self.credentials)

    def set_data_dir_credential(self, key: str, value: str) -> None:
        self.credentials[key] = value

    def remove_data_dir_credential(self, key: str) -> bool:
        return self.credentials.pop(key, None) is not None


class _ToolRegistry:
    """Minimal ``ToolRegistry`` stand-in with per-name readiness predicates.

    ``ready`` maps a tool name to its predicate; ``None`` is always ready. A name
    never added raises on ``get``: the "declared but unregistered" case.
    """

    def __init__(
        self, ready: dict[str, Any] | None = None, *, owner: str = "homeassistant"
    ) -> None:
        self._tools = {
            name: SimpleNamespace(name=name, ready=predicate, extension=owner)
            for name, predicate in (ready or {}).items()
        }

    def get(self, name: str) -> Any:
        return self._tools[name]


class _CommandDispatcher:
    def __init__(self, owners: dict[str, str] | None = None) -> None:
        self._owners = owners or {}

    def extension_command_owner(self, name: str) -> str | None:
        return self._owners.get(name)


class _Runtime(SimpleNamespace):
    """Runtime stub: live credential resolution sees saved values only after a reload."""

    def __init__(self, credentials: dict[str, str] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.storage.credentials.update(credentials or {})
        self._live: dict[str, str] = dict(self.storage.credentials)
        self.extension_reloads = 0
        self.reload_error: Exception | None = None

    def resolve_environment_credential(self, key: str) -> str:
        return self._live.get(key, "")

    def reload_environment_credentials(self) -> None:
        self._live = dict(self.storage.credentials)

    async def reload_environment_credentials_async(self) -> None:
        self.reload_environment_credentials()

    async def reload_extensions(self) -> None:
        if self.reload_error is not None:
            raise self.reload_error
        self.extension_reloads += 1


def _state_with_records(
    records: list[ExtensionRecord],
    *,
    config: dict[str, dict[str, Any]] | None = None,
    disabled: list[str] | None = None,
    tools: _ToolRegistry | None = None,
    command_dispatcher: _CommandDispatcher | None = None,
    credentials: dict[str, str] | None = None,
) -> SimpleNamespace:
    runtime = _Runtime(
        credentials,
        extensions=_Registry(records),
        storage=_Storage(config or {}, disabled or []),
        tools=tools if tools is not None else _ToolRegistry(),
    )
    return SimpleNamespace(
        runtime=runtime,
        event_bus=ServerEventBus(),
        command_dispatcher=command_dispatcher or _CommandDispatcher(),
    )


def _record(name: str, status: ExtensionStatus = "loaded", **fields: Any) -> ExtensionRecord:
    return ExtensionRecord(
        name=name,
        root_path=Path(f"/ext/{name}"),
        entry_path=Path(f"/ext/{name}/__init__.py"),
        status=status,
        **fields,
    )


def _loaded_record() -> ExtensionRecord:
    declarations = ExtensionDeclarations()
    declarations.hooks["tool_call"].append(_noop_handler)
    declarations.hooks["run_end"].append(_noop_handler)
    declarations.tools.append(
        ToolDeclaration("word_count", "Count words", {"type": "object"}, _noop_handler)
    )
    declarations.commands.append(CommandDeclaration("workflow", "Run workflow", _noop_handler))
    declarations.recall_backends.append(RecallBackendDeclaration("my_backend", _noop_handler))
    declarations.interaction_handlers.append(InteractionHandlerDeclaration("chk", _noop_handler))
    declarations.startup.append(_noop_handler)
    return _record(
        "guard_bash",
        manifest=ExtensionManifest(
            version="1.2.0",
            description="Guards dangerous bash",
            api_version=1,
            display_name="Bash Guard",
        ),
        declarations=declarations,
    )


def _schemed_record(
    name: str = "homeassistant", status: ExtensionStatus = "loaded"
) -> ExtensionRecord:
    declarations = ExtensionDeclarations()
    declarations.settings_schema = parse_settings_fields(
        [
            {
                "key": "url",
                "type": "text",
                "label": "URL",
                "description": "Server URL",
                "default": "http://homeassistant.local:8123",
            },
            {"key": "token", "type": "secret", "label": "Token", "env_key": "HASS_TOKEN"},
        ]
    )
    return _record(name, status, declarations=declarations)


def _tooled_record() -> ExtensionRecord:
    declarations = ExtensionDeclarations()
    declarations.tools.append(
        ToolDeclaration("ha_call_service", "Call a service", {"type": "object"}, _noop_handler)
    )
    return _record("homeassistant", declarations=declarations)


# ---------------------------------------------------------------------------
# extensions.list / extensions.reload
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extensions_list_projects_every_record_state() -> None:
    # A registration can fail after collecting a schema and other declarations.
    failed = _schemed_record("broken", status="failed")
    failed.declarations.startup.append(_noop_handler)
    failed.declarations.shutdown.append(_noop_handler)
    failed.declarations.commands.append(CommandDeclaration("partial", "Partial", _noop_handler))
    failed.error = "register() raised: boom"
    overridden_by = str(Path("/data/extensions/homeassistant/__init__.py"))
    state = _state_with_records(
        [
            _loaded_record(),
            failed,
            _record("off", status="disabled"),
            _record("homeassistant", status="overridden", overridden_by=overridden_by),
            _record(" guard_bash ", status="failed", error="invalid name"),
        ],
        # The saved section keeps its own order and entries without a record.
        config={"guard_bash": {"deny": ["rm -rf"]}, "removed": {"level": 1}},
        disabled=["removed", "off"],
        tools=_ToolRegistry({"word_count": None}, owner="guard_bash"),
        command_dispatcher=_CommandDispatcher({"workflow": "guard_bash"}),
    )

    result = await rpc_result(state, "extensions.list")

    assert "incomplete" not in result
    state.runtime.extensions.complete = False
    assert await rpc_result(state, "extensions.list") == {**result, "incomplete": True}
    loaded, failed_item, disabled_item, overridden_item, invalid = result["extensions"]
    assert loaded == {
        "name": "guard_bash",
        "status": "loaded",
        "disabled": False,
        "root": str(Path("/ext/guard_bash")),
        "entry": str(Path("/ext/guard_bash/__init__.py")),
        "error": None,
        "overridden_by": None,
        "capability_errors": [],
        "version": "1.2.0",
        "description": "Guards dangerous bash",
        "display_name": "Bash Guard",
        "api_version": 1,
        "config": {"deny": ["rm -rf"]},
        "settings_schema": None,
        "ready_state": "ready",
        "capabilities": {
            "hooks": {"tool_call": 1, "run_end": 1},
            "tools": [{"name": "word_count", "ready": True}],
            "commands": [{"name": "workflow", "registered": True}],
            "recall_backends": ["my_backend"],
            "interaction_handlers": ["chk"],
            "startup": True,
            "shutdown": False,
        },
    }
    assert failed_item["status"] == "failed"
    assert failed_item["error"] == "register() raised: boom"
    assert failed_item["config"] == {}
    assert failed_item["settings_schema"] is None
    assert failed_item["capabilities"]["tools"] == []
    assert failed_item["capabilities"]["commands"] == []
    assert failed_item["capabilities"]["startup"] is False
    assert failed_item["capabilities"]["shutdown"] is False
    assert (disabled_item["status"], disabled_item["disabled"]) == ("disabled", True)
    assert overridden_item["status"] == "overridden"
    assert overridden_item["disabled"] is False
    assert overridden_item["overridden_by"] == overridden_by
    assert invalid["name"] == " guard_bash " and invalid["invalid_name"] is True
    assert invalid["error"] == "invalid name"
    assert invalid["config"] == {} and invalid["settings_schema"] is None
    assert result["settings"] == {
        "disabled": ["removed", "off"],
        "config": {"guard_bash": {"deny": ["rm -rf"]}, "removed": {"level": 1}},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tools", "record", "ready_state", "tool_states"),
    [
        (_ToolRegistry({"ha_call_service": lambda: False}), _tooled_record(), "waiting", [False]),
        (_ToolRegistry({"ha_call_service": lambda: True}), _tooled_record(), "ready", [True]),
        # A declared name that never registered (e.g. skipped on a collision) is not ready.
        (_ToolRegistry(), _tooled_record(), "waiting", [False]),
        (
            _ToolRegistry({"ha_call_service": None}, owner="other"),
            _tooled_record(),
            "waiting",
            [False],
        ),
        (_ToolRegistry(), _record("hooks_only"), "ready", []),
    ],
    ids=["tool-not-ready", "tool-ready", "tool-unregistered", "tool-collision", "no-tools"],
)
async def test_extension_ready_state_follows_declared_tool_readiness(
    tools: _ToolRegistry,
    record: ExtensionRecord,
    ready_state: str,
    tool_states: list[bool],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _state_with_records([record], tools=tools)
    loop_thread = threading.get_ident()
    load_settings = state.runtime.storage.load_extensions_settings
    get_tool = tools.get

    def worker_settings() -> JsonObject:
        assert threading.get_ident() != loop_thread
        return dict(load_settings())

    def live_tool(name: str) -> Any:
        assert threading.get_ident() == loop_thread
        return get_tool(name)

    monkeypatch.setattr(state.runtime.storage, "load_extensions_settings", worker_settings)
    monkeypatch.setattr(tools, "get", live_tool)
    result = await rpc_result(state, "extensions.list")

    [item] = result["extensions"]
    assert item["ready_state"] == ready_state
    assert [tool["ready"] for tool in item["capabilities"]["tools"]] == tool_states


@pytest.mark.asyncio
@pytest.mark.parametrize("waiting", ["page", "readiness", "in_place_publication"])
async def test_catalog_io_leaves_settings_available_and_follows_replacement(
    monkeypatch: pytest.MonkeyPatch,
    waiting: str,
) -> None:
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    resume = threading.Event()
    calls: list[int] = []

    def pause() -> bool:
        calls.append(threading.get_ident())
        loop.call_soon_threadsafe(entered.set)
        assert resume.wait(3)
        return True

    tools = _ToolRegistry({"ha_call_service": pause if waiting != "page" else None})
    state = _state_with_records([_tooled_record()], tools=tools)
    monkeypatch.setattr(state.runtime.storage, "load_settings", lambda: {}, raising=False)
    if waiting == "page":
        monkeypatch.setattr(state.runtime.extensions, "page_declarations", pause)
    captured: asyncio.Queue[None] = asyncio.Queue()
    get = tools.get

    def capture(name: str) -> Any:
        captured.put_nowait(None)
        return get(name)

    monkeypatch.setattr(tools, "get", capture)
    catalogs = [
        asyncio.create_task(rpc_result(state, "extensions.list"))
        for _ in range(4 if waiting == "readiness" else 1)
    ]
    try:
        async with asyncio.timeout(2):
            await entered.wait()
            if waiting == "readiness":
                for _ in catalogs:
                    await captured.get()
            assert await rpc_result(state, "settings.get_raw") == {"settings": {}}
            if waiting == "in_place_publication":

                async def publish() -> None:
                    state.runtime.extensions._records = [_record("replacement")]

                monkeypatch.setattr(state.runtime, "reload_extensions", publish)
                await rpc_result(state, "extensions.reload")
            elif waiting == "readiness":
                state.runtime.extensions = _Registry([_tooled_record()])
                state.runtime.tools = _ToolRegistry({"ha_call_service": lambda: False})
                fresh = await rpc_result(state, "extensions.list")
                assert fresh["extensions"][0]["ready_state"] == "waiting"
            else:
                state.runtime.extensions = _Registry([_record("replacement")])
    finally:
        resume.set()
        results = await asyncio.gather(*catalogs)
    if waiting == "readiness":
        assert len(calls) == 1  # All four readers shared the old predicate.
        assert all(result["extensions"][0]["ready_state"] == "waiting" for result in results)
    else:
        assert [item["name"] for item in results[0]["extensions"]] == ["replacement"]


@pytest.mark.asyncio
async def test_extensions_list_is_empty_without_registry() -> None:
    state = _state_with_records([])
    state.runtime.extensions = None

    assert await rpc_result(state, "extensions.list") == {
        "extensions": [],
        "settings": {"disabled": [], "config": {}},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("credential_set", [True, False])
async def test_extensions_list_carries_settings_schema_and_secret_state(
    credential_set: bool,
) -> None:
    state = _state_with_records(
        [_schemed_record()], credentials={"HASS_TOKEN": "abc"} if credential_set else None
    )

    result = await rpc_result(state, "extensions.list")

    [item] = result["extensions"]
    assert item["settings_schema"] == [
        {
            "key": "url",
            "type": "text",
            "label": "URL",
            "description": "Server URL",
            "required": False,
            "default": "http://homeassistant.local:8123",
        },
        {
            "key": "token",
            "type": "secret",
            "label": "Token",
            "description": None,
            "required": False,
            "default": None,
            "env_key": "HASS_TOKEN",
            "set": credential_set,
        },
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["reload", "closing", "error_after_publication", "replaced_during_projection"]
)
async def test_extensions_reload_rebuilds_then_returns_the_catalog(
    scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _state_with_records([_loaded_record()])
    if scenario == "closing":
        state.runtime.reload_error = ExtensionUnavailableError("Extension runtime is closing")
    elif scenario == "error_after_publication":

        async def fail_after_swap() -> None:
            state.runtime.extensions = _Registry([_record("replacement")])
            raise ConfigError("Skill refresh failed")

        monkeypatch.setattr(state.runtime, "reload_extensions", fail_after_swap)
    elif scenario == "replaced_during_projection":
        replacement = _record("replacement")
        registry = _Registry([replacement])

        def diagnose() -> list[Any]:
            replacement.capability_errors.append("Unavailable page")
            return []

        monkeypatch.setattr(registry, "page_declarations", diagnose)

        def replace_during_projection() -> list[Any]:
            state.runtime.extensions = registry
            return []

        monkeypatch.setattr(
            state.runtime.extensions, "page_declarations", replace_during_projection
        )

    response = await call(state, "extensions.reload")

    if scenario == "closing":
        assert response["error"]["code"] == "domain_error"
        assert resource_changes(state) == []
        return
    if scenario == "error_after_publication":
        assert response["error"]["code"] == "domain_error"
        assert response["error"]["message"] == "Skill refresh failed"
    else:
        assert state.runtime.extension_reloads == 1
        expected = "replacement" if scenario == "replaced_during_projection" else "guard_bash"
        assert [item["name"] for item in response["result"]["extensions"]] == [expected]
        if scenario == "replaced_during_projection":
            assert response["result"]["extensions"][0]["capability_errors"] == ["Unavailable page"]
    # The rebuild also rescans Extension Skill folders.
    assert resource_changes(state) == [
        {"kind": "commands"},
        {"kind": "extensions"},
        {"kind": "skills"},
    ]


# ---------------------------------------------------------------------------
# extensions.set_secret
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous", "value", "is_set", "logged"),
    [
        (None, "super-secret-value", True, ["saved"]),
        ("old-secret-value", "", False, ["removed"]),
        # Saving the same value again changes nothing worth logging.
        ("same-secret-value", "same-secret-value", True, []),
    ],
    ids=["save", "clear", "unchanged"],
)
async def test_set_secret_saves_or_clears_the_credential_without_logging_it(
    caplog: pytest.LogCaptureFixture,
    previous: str | None,
    value: str,
    is_set: bool,
    logged: list[str],
) -> None:
    state = _state_with_records(
        [_schemed_record()], credentials={"HASS_TOKEN": previous} if previous else None
    )
    caplog.set_level(logging.DEBUG)

    result = await rpc_result(
        state, "extensions.set_secret", name="homeassistant", key="token", value=value
    )
    listed = await rpc_result(state, "extensions.list")

    assert result == {"name": "homeassistant", "key": "token", "set": is_set}
    assert state.runtime.storage.credentials == ({"HASS_TOKEN": value} if value else {})
    # A change reaches the Secret Store's part of the data store status.
    assert resource_changes(state, "data_store") == [{"kind": "data_store"}] * len(logged)
    # Live credential resolution sees the change without a restart.
    assert listed["extensions"][0]["settings_schema"][1]["set"] is is_set
    messages = [record.getMessage() for record in caplog.records]
    assert [message for message in messages if message.startswith("Extension secret")] == [
        f"Extension secret {action} (extension=homeassistant field=token)" for action in logged
    ]
    secrets = [secret for secret in (previous, value) if secret]
    assert not [message for message in messages if any(secret in message for secret in secrets)]


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params", "named"),
    [
        ("extensions.list", {"name": "x"}, "name"),
        ("extensions.reload", {"name": "guard_bash"}, "name"),
        (
            "extensions.page_run",
            {"name": "alpha", "group_id": "group", "run_id": "run"},
            "page must be an object",
        ),
        (
            "extensions.page_run",
            {
                "name": "alpha",
                "page": _PAGE,
                "group_id": "group",
                "run_id": "run",
                "after_sequence": -1,
            },
            "after_sequence",
        ),
        (
            "extensions.page_run",
            {
                "name": "alpha",
                "page": _PAGE,
                "group_id": "group",
                "run_id": "run",
                "timeline": "true",
            },
            "timeline",
        ),
        (
            "extensions.page_run",
            {
                "name": "alpha",
                "page": _PAGE,
                "group_id": "group",
                "run_id": "run",
                "child_limit": 100,
            },
            "child_limit requires timeline",
        ),
        (
            "extensions.page_history",
            {
                "name": "alpha",
                "page": _PAGE,
                "group_id": "group",
                "participant_id": "participant",
                "query": {"child_limit": 201},
            },
            "child_limit must be an integer from 1 to 200",
        ),
        (
            "extensions.set_secret",
            {"name": " homeassistant ", "key": "token", "value": "x"},
            "unknown extension",
        ),
        (
            "extensions.set_secret",
            {"name": "homeassistant", "key": "missing", "value": "x"},
            "unknown settings field",
        ),
        (
            "extensions.set_secret",
            {"name": "homeassistant", "key": "url", "value": "x"},
            "is not a secret",
        ),
        (
            "extensions.set_secret",
            {"name": "broken", "key": "token", "value": "x"},
            "is not loaded",
        ),
        (
            "extensions.set_secret",
            {"name": "plain", "key": "token", "value": "x"},
            "declares no settings schema",
        ),
    ],
)
async def test_extension_refusals_change_nothing(
    method: str, params: JsonObject, named: str
) -> None:
    state = _state_with_records(
        [_schemed_record(), _schemed_record("broken", status="failed"), _record("plain")]
    )

    error = await rpc_error(state, method, **params)

    assert error["code"] == "invalid_request"
    assert named in error["message"]
    assert state.runtime.storage.credentials == {}
    assert state.runtime.extension_reloads == 0
    assert resource_changes(state) == []


# ---------------------------------------------------------------------------
# extensions.operation
# ---------------------------------------------------------------------------


class _PageRegistry:
    def __init__(self, host: Any) -> None:
        self.identity = ExtensionRegistrationIdentity("alpha", "epoch-a")
        self._host = host
        self.current = True

    def is_registration_current(self, identity: Any) -> bool:
        return self.current and identity == self.identity

    def current_page(self, identity: Any, page_id: str) -> tuple[Any, Path] | None:
        if not self.is_registration_current(identity) or page_id != "main":
            return None
        return SimpleNamespace(page_id="main"), Path("/page/index.html")

    def host_for(self, identity: Any) -> Any:
        if not self.is_registration_current(identity):
            raise ValueError("stale owner")
        return self._host


def _page_state(temporary_agents: Any, registry: _PageRegistry | None = None) -> SimpleNamespace:
    state = _state_with_records([])
    state.runtime.extensions = registry or _PageRegistry(
        SimpleNamespace(temporary_agents=temporary_agents)
    )
    state.chat_runs = ChatRunManager()
    return state


@pytest.mark.asyncio
async def test_extension_catalog_never_invokes_an_operation_named_describe_implicitly() -> None:
    management = ExtensionOperations("test")
    calls = []

    async def describe(arguments: JsonObject) -> JsonObject:
        calls.append(arguments)
        return {"count": len(calls)}

    management.register("describe", "Demo", {"type": "object"}, describe)
    registry = SimpleNamespace(management=lambda _name: management)
    state = SimpleNamespace(runtime=SimpleNamespace(extensions=registry))
    params = {"name": "test", "operation": "describe", "arguments": {}}
    assert await rpc_result(state, "extensions.operation", **params) == {
        "operations": management.describe()
    }
    assert await rpc_result(state, "extensions.operation", **params, invoke=True) == {"count": 1}


@pytest.mark.asyncio
async def test_extension_page_operation_rechecks_registration_after_await() -> None:
    registry = _PageRegistry(SimpleNamespace(temporary_agents=None))

    class Management:
        async def invoke_from_rpc(
            self, name: str, arguments: JsonObject, *, operator: bool
        ) -> JsonObject:
            assert (name, arguments) == ("refresh", {})
            registry.current = False
            return {"stale": True}

    registry.management = lambda name: Management()  # type: ignore[attr-defined]

    error = await rpc_error(
        _page_state(None, registry),
        "extensions.operation",
        name="alpha",
        operation="refresh",
        arguments={},
        page=_PAGE,
    )

    assert error == {"code": "invalid_request", "message": _UNAVAILABLE}


@pytest.mark.asyncio
async def test_pending_input_failures_preserve_sibling_requests_and_recover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    one, two = _record("one"), _record("two")
    first = one.declarations.operations = ExtensionOperations("one")
    second = two.declarations.operations = ExtensionOperations("two")
    loop_thread = threading.get_ident()

    def fail() -> list[JsonObject]:
        raise SystemExit(74)

    def partial() -> list[JsonObject]:
        assert threading.get_ident() != loop_thread
        return [{"id": "a", "extension": "wrong"}, {"bad": object()}, {"id": "b"}]

    first.pending_inputs = fail
    second.pending_inputs = partial
    second.input_response_operation = "reply"
    state = _state_with_records([one, two])
    expected = [
        {"id": identifier, "extension": "two", "response_operation": "reply"}
        for identifier in ("a", "b")
    ]
    assert (await rpc_result(state, "extensions.requests"))["requests"] == expected
    first.pending_inputs = lambda: [{"id": "recovered"}]
    assert (await rpc_result(state, "extensions.requests"))["requests"] == [
        {"id": "recovered", "extension": "one", "response_operation": None},
        *expected,
    ]

    loop = asyncio.get_running_loop()
    entered, finish = asyncio.Event(), threading.Event()
    expired = False
    real_wait = extension_callbacks._wait

    def stalled() -> list[JsonObject]:
        loop.call_soon_threadsafe(entered.set)
        assert finish.wait(5)
        return []

    async def expire_first(tasks: set[asyncio.Task[Any]], *, timeout: float | None = None) -> Any:
        nonlocal expired
        if not expired:
            expired = True
            assert timeout is not None
            await entered.wait()
            return set(), tasks
        return await real_wait(tasks, timeout=timeout)

    first.pending_inputs = stalled
    monkeypatch.setattr(extension_callbacks, "_wait", expire_first)
    try:
        assert (await rpc_result(state, "extensions.requests"))["requests"] == expected
    finally:
        finish.set()
        await extension_callbacks.wait_for_extension_callbacks("one")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind", ["expired", "domain", "operation", "untyped", "unexpected", "cancelled"]
)
async def test_extension_operation_error_boundary(kind: str) -> None:
    untyped = ValueError("ordinary-invalid-arguments")
    untyped.code = "must-not-escape"  # type: ignore[attr-defined]
    errors: dict[str, BaseException] = {
        "expired": SessionCapabilityExpiredError("test-owned-expiry"),
        "domain": ConfigError("test-owned-domain"),
        "operation": ExtensionOperationError("revision_conflict", "Card changed; read it again"),
        "untyped": untyped,
        "unexpected": RuntimeError("test-owned-bug"),
        "cancelled": asyncio.CancelledError(),
    }
    error = errors[kind]

    async def invoke(_operation: str, _arguments: JsonObject, *, operator: bool) -> JsonObject:
        raise error

    registry = SimpleNamespace(management=lambda _name: SimpleNamespace(invoke_from_rpc=invoke))
    state = SimpleNamespace(runtime=SimpleNamespace(extensions=registry))
    if kind in {"unexpected", "cancelled"}:
        # A bug or a cancellation is not an expected domain outcome: it propagates.
        with pytest.raises(type(error)):
            await call(state, "extensions.operation", name="test", operation="run")
        return
    response = await rpc_error(state, "extensions.operation", name="test", operation="run")
    assert (
        response["code"]
        == {
            "expired": "session_capability_expired",
            "domain": "domain_error",
            "operation": "revision_conflict",
            "untyped": "invalid_request",
        }[kind]
    )
    if kind == "operation":
        assert response["message"] == str(error)


# ---------------------------------------------------------------------------
# extensions.page_history
# ---------------------------------------------------------------------------


class _HistoryDelivery:
    def project_message(self, message: JsonObject) -> JsonObject:
        if message.get("role") != "assistant" or not message.get("output_files"):
            return dict(message)
        return {**message, "content": "[report](/api/files/capability.signature)"}

    def resolve_token(self, token: str) -> object | None:
        return object() if token == "capability.signature" else None

    def bind_payload(self, payload: Any, _actor: str | None, **_kwargs: Any) -> Any:
        return payload


_CONTEXT_USAGE = {
    "tokens": 150,
    "estimated": True,
    "provider_input_tokens": 120,
    "provider_output_tokens": 30,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("before_cursor", [None, "older"])
async def test_extension_page_history_projects_only_bound_visible_history(
    before_cursor: str | None,
) -> None:
    marker = "file:report.txt"
    snapshot = SimpleNamespace(
        runs=(),
        generation_id="generation",
        after_cursor="after",
        incremental=False,
        has_newer=False,
        page=SessionMessagePage(
            record_sequences=(0, 1, 2),
            record_run_ids=("run", "run", "run"),
            messages=(
                ChatMessage(
                    id="answer",
                    timestamp="2026-09-08T09:00:00+00:00",
                    role="assistant",
                    model="provider/model",
                    content=marker,
                    output_files=[AssistantFileReference(0, "/private/report.txt", 0, len(marker))],
                    reasoning_meta={"secret": True},
                ),
                ChatMessage.note("private"),
                ChatMessage(
                    id="fallback-note",
                    timestamp="2026-09-08T09:00:00+00:00",
                    role="note",
                    content="private switch",
                    model_fallback=ModelFallback(from_model="primary", to_model="fallback"),
                ),
            ),
            has_more=before_cursor is not None,
            before_cursor=before_cursor,
        ),
        session_usage={"input_tokens": 5000},
        run_usage={"input_tokens": 300},
        # Context usage comes from the canonical tail, outside the visible page.
        context_messages=(
            ChatMessage(
                id="context-anchor",
                timestamp="2026-09-08T09:00:00+00:00",
                role="assistant",
                content="measured",
                usage={"input_tokens": 120, "output_tokens": 30, "context_usage": _CONTEXT_USAGE},
            ),
        ),
    )

    class Groups:
        async def inspect(self, group_id: str, participant_id: str, query: JsonObject) -> Any:
            assert (group_id, participant_id, query) == ("group-a", "participant-a", {"limit": 1})
            return snapshot

    state = _page_state(Groups())
    state.file_delivery = _HistoryDelivery()

    result = await rpc_result(
        state,
        "extensions.page_history",
        name="alpha",
        page=_PAGE,
        group_id="group-a",
        participant_id="participant-a",
        query={"limit": 1},
    )

    # Only an older page to read adds the ``next_before`` cursor.
    older = {"next_before": before_cursor} if before_cursor is not None else {}
    items = result.pop("items")
    assert result.pop("timeline_version") == 1
    assert "timeline_sequence" not in result
    projected = json.dumps(items)
    assert "/api/files/capability.signature" in projected
    assert "reasoning_meta" not in projected
    assert "output_files" not in projected
    assert "/private/report.txt" not in projected
    assert "private switch" not in projected
    assert result == {
        "messages": [
            {
                "id": "answer",
                "timestamp": "2026-09-08T09:00:00+00:00",
                "role": "assistant",
                "model": "provider/model",
                "content": "[report](/api/files/capability.signature)",
                "history_sequence": 0,
                "history_run_id": "run",
            },
            # A Model fallback note shows only its display notice.
            {
                "id": "fallback-note",
                "timestamp": "2026-09-08T09:00:00+00:00",
                "role": "model_fallback",
                "from_model": "primary",
                "to_model": "fallback",
                "history_sequence": 2,
                "history_run_id": "run",
            },
        ],
        "runs": [],
        "replace_run_ids": ["run"],
        "history_generation": "generation",
        "next_after": "after",
        **older,
        "incremental": False,
        "has_newer": False,
        "has_more": before_cursor is not None,
        "session_usage": {"input_tokens": 5000},
        "context_usage": _CONTEXT_USAGE,
        "last_usage": {"input_tokens": 120, "output_tokens": 30, "context_usage": _CONTEXT_USAGE},
        "run_usage": {"input_tokens": 300},
        "file_urls": ["/api/files/capability.signature"],
    }


@pytest.mark.asyncio
async def test_extension_page_session_resolves_only_its_registered_participant() -> None:
    state = _page_state(None)
    address = SessionAddress(None, "tmp_alpha", "ses_one")
    registry = state.runtime.extensions

    def binding(*, owner_name: str, group_id: str, participant_id: str) -> Any:
        if (owner_name, group_id, participant_id) == ("alpha", "group-a", "participant-a"):
            return SimpleNamespace(address=address)
        return None

    async def run_async(fn: Any, **kwargs: Any) -> Any:
        return fn(**kwargs)

    state.runtime.chat_sessions = SimpleNamespace(
        run_async=run_async, temporary_binding_by_participant=binding
    )
    params = {"name": "alpha", "page": _PAGE, "group_id": "group-a"}
    method = "extensions.page_session"
    assert await rpc_result(state, method, **params, participant_id="participant-a") == {
        "agent_id": "tmp_alpha",
        "project_id": None,
        "session_id": "ses_one",
    }
    assert (await rpc_error(state, method, **params, participant_id="other"))[
        "code"
    ] == "invalid_request"

    async def retire_during_read(fn: Any, **kwargs: Any) -> Any:
        registry.current = False
        return fn(**kwargs)

    state.runtime.chat_sessions.run_async = retire_during_read
    assert (await rpc_error(state, method, **params, participant_id="participant-a"))[
        "code"
    ] == "invalid_request"


@pytest.mark.asyncio
async def test_extension_page_history_rejects_stale_page_and_foreign_participant() -> None:
    class Groups:
        async def inspect(self, group_id: str, participant_id: str, query: JsonObject) -> Any:
            if participant_id != "participant-a":
                raise ValueError("participant is not owned")
            return SimpleNamespace(
                page=SimpleNamespace(messages=(), has_more=False, before_cursor=None),
                session_usage={},
                run_usage=None,
            )

    state = _page_state(Groups())
    state.file_delivery = _HistoryDelivery()
    params: JsonObject = {"name": "alpha", "page": _PAGE, "group_id": "group-a", "query": {}}

    foreign = await rpc_error(state, "extensions.page_history", participant_id="foreign", **params)
    state.runtime.extensions.current = False
    stale = await rpc_error(
        state, "extensions.page_history", participant_id="participant-a", **params
    )

    assert foreign == {"code": "invalid_request", "message": "participant is not owned"}
    assert stale == {"code": "invalid_request", "message": _UNAVAILABLE}


@pytest.mark.asyncio
@pytest.mark.parametrize("older_page", [False, True])
async def test_extension_page_history_projects_only_its_canonical_live_run(
    older_page: bool,
) -> None:
    owner = RunExecutionOwner("alpha", "group-a", "participant-a", "generation", "work-epoch")
    active = Run(
        run_id="run-a", agent_id="participant-a", session_id="session-a", execution_owner=owner
    )
    descendant = Run(
        run_id="descendant", agent_id="child", session_id="child-session", execution_owner=owner
    )
    active.emit("assistant_output_delta", {"content_delta": "test-owned live content"})
    descendant.emit("assistant_output_delta", {"content_delta": "test-owned descendant content"})
    snapshot = SimpleNamespace(
        runs=({"run_id": active.id, "status": "running"},),
        generation_id="generation",
        after_cursor="after",
        incremental=False,
        has_newer=False,
        page=SimpleNamespace(
            record_sequences=(0,),
            record_run_ids=(active.id,),
            messages=(
                ChatMessage(
                    id="saved",
                    timestamp="2026-09-08T09:00:00+00:00",
                    role="assistant",
                    content="test-owned saved content",
                    model="test/model",
                ),
            ),
            has_more=False,
            before_cursor=None,
        ),
        session_usage={},
        run_usage=None,
        context_messages=(),
    )

    class Groups:
        async def inspect(self, *_args: Any) -> Any:
            return snapshot

    state = _page_state(Groups())
    state.chat_runs = SimpleNamespace(active_runs=lambda: [descendant, active])
    state.file_delivery = _HistoryDelivery()
    result = await rpc_result(
        state,
        "extensions.page_history",
        name="alpha",
        page=_PAGE,
        group_id="group-a",
        participant_id="participant-a",
        query={"before": "older"} if older_page else {},
    )

    items = json.dumps(result["items"])
    assert "test-owned descendant content" not in items
    assert ("test-owned live content" in items) is not older_page
    if not older_page:
        assert result["timeline_sequence"] == active.last_sequence
        assert result["active_run"] == {
            "run_id": active.id,
            "status": "running",
            "started_at": result["items"][0]["startTimestamp"],
        }
        assert result["items"][0]["status"] == "running"
    else:
        assert "timeline_sequence" not in result
        assert "active_run" not in result


@pytest.mark.asyncio
async def test_extension_page_history_windows_runs_and_pages_their_earlier_steps() -> None:
    """A long Run reaches the page as its latest steps; earlier ones load by gap."""
    question = ChatMessage.user("Question")
    steps = [
        ChatMessage.assistant(
            model="test/model",
            content=f"[step {index}](/api/files/capability.signature)",
        )
        for index in range(4)
    ]
    steps.append(
        ChatMessage.assistant(
            model="test/model",
            content=None,
            tool_calls=[ToolCall(id="call-a", name="read", arguments={"path": "a.txt"})],
        )
    )
    tool = ChatMessage.tool(
        tool_call_id="call-a",
        name="read",
        content=json.dumps(tool_success({"path": "a.txt", "content": "x" * 5_000})),
    )
    history_page = SessionMessagePage(
        record_sequences=tuple(range(7)),
        record_run_ids=("run-a",) * 7,
        messages=(question, *steps, tool),
        has_more=False,
    )
    snapshot = SimpleNamespace(
        runs=(),
        generation_id="generation",
        after_cursor="after",
        incremental=False,
        has_newer=False,
        page=history_page,
        session_usage={},
        run_usage=None,
        context_messages=(),
    )
    address = SessionAddress(None, "participant-agent", "participant-session")

    class Groups:
        async def inspect(self, group_id: str, participant_id: str, query: JsonObject) -> Any:
            # The step window is the projection's, not the History query's.
            assert query == {"limit": 100}
            return snapshot

        async def owned_run(self, group_id: str, run_id: str) -> Any:
            assert (group_id, run_id) == ("group-a", "run-a")
            return SimpleNamespace(
                run=None,
                record=SimpleNamespace(
                    address=address, owner=SimpleNamespace(participant_id="participant-a")
                ),
            )

    class Session:
        generation_id = "generation"

        async def load_run_page_async(self, run_id: str, **_window: Any) -> SessionMessagePage:
            assert run_id == "run-a"
            return history_page

        async def load_run_tool_call_async(self, run_id: str, tool_id: str) -> JsonObject:
            assert (run_id, tool_id) == ("run-a", "assistant-run-run-a-tool_call-0")
            return {"name": "read", "arguments": {"path": "a.txt"}, "result": tool.content}

    class Sessions:
        async def get_async(self, requested: SessionAddress) -> Session:
            assert requested == address
            return Session()

    state = _page_state(Groups())
    state.runtime.chat_sessions = Sessions()
    state.file_delivery = _HistoryDelivery()
    params: JsonObject = {"name": "alpha", "page": _PAGE, "group_id": "group-a"}

    history = await rpc_result(
        state,
        "extensions.page_history",
        participant_id="participant-a",
        query={"limit": 100, "child_limit": 2},
        **params,
    )
    run = next(item for item in history["items"] if item["type"] == "assistant_run")
    gap, *latest = run["items"]
    assert gap["type"] == "history_gap"
    # Four answer rows and one Tool row; its Assistant declaration has no text.
    assert [(child["type"], child["position"]) for child in latest] == [
        ("assistant_output", 3),
        ("tool_call", 4),
    ]
    assert latest[0]["content"] == steps[3].content
    assert [message["role"] for message in history["messages"]] == ["user"]
    assert history["file_urls"] == ["/api/files/capability.signature"]

    children = {
        "run_id": "run-a",
        "before": gap["before"],
        "history_generation": history["history_generation"],
        "limit": 2,
    }
    page = await rpc_result(
        state,
        "extensions.page_timeline_children",
        participant_id="participant-a",
        **children,
        **params,
    )
    assert [child["position"] for child in page["items"][1:]] == [1, 2]
    assert page["has_more"] is True
    assert page["file_urls"] == ["/api/files/capability.signature"]

    # Only the participant that owns the Run reads its steps.
    foreign = await rpc_error(
        state,
        "extensions.page_timeline_children",
        participant_id="participant-b",
        **children,
        **params,
    )
    assert foreign["code"] == "invalid_request"

    # A Tool row previews its call; the page reads the whole call on request.
    [row] = [child for child in latest if child["type"] == "tool_call"]
    assert row["rawTruncated"] is True
    raw_call = {
        "run_id": "run-a",
        "tool_id": row["id"],
        "history_generation": history["history_generation"],
    }
    raw = await rpc_result(
        state,
        "extensions.page_tool_call",
        participant_id="participant-a",
        **raw_call,
        **params,
    )
    assert raw["arguments"] == {"path": "a.txt"}
    assert json.loads(raw["result"])["data"]["content"] == "x" * 5_000
    foreign = await rpc_error(
        state,
        "extensions.page_tool_call",
        participant_id="participant-b",
        **raw_call,
        **params,
    )
    assert foreign["code"] == "invalid_request"


# ---------------------------------------------------------------------------
# extensions.page_cancel_tool / extensions.page_run
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["active", "foreign", "stale", "reloaded", "finished", "unknown"]
)
async def test_extension_page_cancel_tool_is_owner_scoped_and_call_local(scenario: str) -> None:
    run = Run(run_id="run-a", agent_id="agent-a", session_id="session-a")
    callback = Mock()
    run.begin_tool_call("call-a")
    run.register_tool_cancel("call-a", callback)

    class Groups:
        async def owned_run(self, group_id: str, run_id: str) -> Any:
            assert (group_id, run_id) == ("group-a", "run-a")
            if scenario == "foreign":
                raise ValueError("test-owned foreign Run")
            if scenario == "reloaded":
                registry.current = False
            return SimpleNamespace(run=None if scenario == "finished" else run)

    registry = _PageRegistry(SimpleNamespace(temporary_agents=Groups()))
    registry.current = scenario != "stale"

    response = await call(
        _page_state(None, registry),
        "extensions.page_cancel_tool",
        name="alpha",
        page=_PAGE,
        group_id="group-a",
        run_id="run-a",
        tool_call_id="missing" if scenario == "unknown" else "call-a",
    )

    assert response["ok"] is (scenario == "active")
    assert run.tool_call_cancelled("call-a") is (scenario == "active")
    assert not run.cancel_requested
    assert callback.call_count == (1 if scenario == "active" else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["live", "retired"])
@pytest.mark.parametrize("timeline", [False, True])
async def test_extension_page_run_reports_verified_replay_watermark(
    scenario: str, timeline: bool
) -> None:
    run = SimpleNamespace(last_sequence=7)

    class Groups:
        reads = 0

        async def owned_run(self, group_id: str, run_id: str) -> Any:
            assert (group_id, run_id) == ("group-a", "run-a")
            self.reads += 1
            if scenario == "retired":
                registry.current = False
            return SimpleNamespace(
                run=run,
                record=SimpleNamespace(owner=SimpleNamespace(participant_id="participant-a")),
            )

    class Registry(_PageRegistry):
        @override
        def current_page(self, identity: Any, page_id: str) -> tuple[Any, Path] | None:
            # Events the Run emits while ownership is re-verified belong to replay.
            if groups.reads:
                run.last_sequence = 14
            return super().current_page(identity, page_id)

    class Delivery:
        def open_extension_run(self, **kwargs: Any) -> Any:
            assert kwargs["after_sequence"] == 3
            assert kwargs["timeline"] is timeline
            assert kwargs["child_limit"] == (100 if timeline else 0)
            return {"url": "/api/extension-runs/test"}

    groups = Groups()
    registry = Registry(SimpleNamespace(temporary_agents=groups))
    state = _page_state(None, registry)
    state.file_delivery = Delivery()

    response = await call(
        state,
        "extensions.page_run",
        name="alpha",
        page=_PAGE,
        group_id="group-a",
        run_id="run-a",
        after_sequence=3,
        timeline=timeline,
        **({"child_limit": 100} if timeline else {}),
    )

    assert groups.reads == 1
    if scenario == "retired":
        assert response["error"]["message"] == _UNAVAILABLE
        return
    assert response == {
        "ok": True,
        "result": {
            "stream": {"url": "/api/extension-runs/test"},
            "replay_through_sequence": 14,
            "participant_id": "participant-a",
        },
    }
