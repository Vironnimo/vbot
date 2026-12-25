"""The Extension facade is a documented, audited entrance to canonical owners."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from core.calendar import CalendarService
from core.extensions import ExtensionRegistrationIdentity, ExtensionRegistry
from core.extensions.services import ExtensionServiceCatalog, ExtensionServiceError
from core.runtime.runtime import Runtime
from core.statistics import StatisticsIndex
from core.utils.config import Config
from server import extension_services
from server.events import ServerEventBus
from server.extension_services import (
    SERVICE_DEFINITIONS,
    SERVICE_EXCLUSIONS,
    audit_application_services,
    bind_application_services,
)
from server.rpc import client_methods
from server.rpc._contracts import PARAMETER_CONTRACTS, RpcParameterContract
from server.rpc._contracts.common import ServiceDefinition
from server.rpc.dispatcher import dispatch_method
from server.rpc.errors import RpcError
from server.rpc.methods import METHODS, _ParameterContractHandler, build_method_handlers
from tests.core.automation.cron_test_support import make_service
from tests.core.extensions.extension_test_support import write_extension
from tests.server.rpc_test_support import StubAdapter, make_state, resource_changes


def _bind(state: Any) -> tuple[Any, Any]:
    close = bind_application_services(state, METHODS)
    services = state.runtime.extension_services.for_owner(
        ExtensionRegistrationIdentity("catalog-test", "one"), lambda: None
    )
    return services, close


def test_every_rpc_has_an_explicit_public_contract_or_a_discoverable_exclusion() -> None:
    audit_application_services(METHODS)
    for _, _, schema, _ in SERVICE_DEFINITIONS:
        Draft202012Validator.check_schema(schema)
    with pytest.raises(ValueError):
        audit_application_services({**METHODS, "future.unreviewed": METHODS["agent.list"]})
    with pytest.raises(ValueError):
        audit_application_services(
            {name: handler for name, handler in METHODS.items() if name != "agent.list"}
        )
    with pytest.raises(ValueError):
        audit_application_services({**METHODS, "agent.list": lambda _state, _params: {}})

    @wraps(METHODS["agent.list"])
    def ungated(_state: Any, _params: Any) -> dict[str, Any]:
        return {}

    ungated.__rpc_parameter_contract__ = PARAMETER_CONTRACTS["agent.list"]  # type: ignore[attr-defined]
    test_registries: tuple[dict[str, Any], ...] = (
        {**METHODS, "agent.list": ungated},
        {name: handler for name, handler in METHODS.items() if name != "permissions.resolve"},
    )
    for handlers in test_registries:
        with pytest.raises(ValueError):
            bind_application_services(
                SimpleNamespace(
                    runtime=SimpleNamespace(extension_services=ExtensionServiceCatalog())
                ),
                handlers,
            )
    state = SimpleNamespace(runtime=SimpleNamespace(extension_services=ExtensionServiceCatalog()))
    services, close = _bind(state)
    try:
        described = services.describe()
        assert {entry["name"] for entry in described["services"]} == {
            row[0] for row in SERVICE_DEFINITIONS
        }
        assert {
            entry["name"]: entry["reason"] for entry in described["excluded_services"]
        } == SERVICE_EXCLUSIONS
        assert {
            "permissions.profiles",
            "permissions.save_profile",
            "permissions.delete_profile",
        } <= (SERVICE_EXCLUSIONS.keys())
        assert all(entry["reason"] for entry in described["excluded_services"])
        assert all(
            entry["parameters"]["additionalProperties"] is False
            and entry["parameters"]["description"]
            for entry in described["services"]
        )
    finally:
        close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "params"),
    [
        ("agent.create", {"id": "fixture", "permission_rules": None}),
        ("agent.update", {"id": "fixture", "permission_profile": "full_access"}),
        ("agent.update", {"id": "fixture", "tool_access": None}),
        ("settings.update", {"defaults": {"agent": {"permission_rules": None}}}),
        ("settings.update", {"providers": {"claude_agent": {"executable_path": "other.exe"}}}),
        (
            "project.set_override",
            {"project_id": "p", "agent_id": "a", "field": "permission_rules", "value": {}},
        ),
        ("project.clear_override", {"project_id": "p", "agent_id": "a", "field": "tool_access"}),
        *[
            ("settings.patch", {"operations": [{"op": "unset", "path": path}]})
            for path in (
                "defaults.agent.permission_rules",
                'permission_profiles["Shared"]',
                'defaults["agent"]["permission_rules"]',
                "providers.claude_agent.executable_path",
                'providers["claude_agent"].executable_path',
            )
        ],
    ],
)
async def test_services_refuse_operator_configuration_before_domain_admission(
    name: str, params: dict
) -> None:
    services, close = _bind(
        SimpleNamespace(runtime=SimpleNamespace(extension_services=ExtensionServiceCatalog()))
    )
    try:
        with pytest.raises(ExtensionServiceError) as refused:
            await services.execute(name, params)
        assert refused.value.code in {"invalid_request", "operator_required"}
    finally:
        close()


@pytest.mark.asyncio
async def test_every_exposed_rpc_rejects_undeclared_fields_before_domain_admission() -> None:
    # Exercise actual registered wrappers, including worker/lock/delegated
    # handlers. No partial signature/source inspection can establish this gate.
    for name, contract in PARAMETER_CONTRACTS.items():
        assert contract.service[2]["properties"].keys() | contract.rpc_only_fields.keys() == (
            contract.request_fields
        )
        assert all(reason.strip() for reason in contract.rpc_only_fields.values())
        with pytest.raises(RpcError) as error:
            await dispatch_method(object(), name, {"__undeclared_parameter": True}, METHODS)
        assert error.value.code == "invalid_request", name


@pytest.mark.asyncio
async def test_shared_parameter_additions_reach_rpc_and_services_with_explicit_rpc_only_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Model a future canonical parameter addition at its single owner. The
    # ordinary RPC and Extension publication must both pick it up, while an
    # intentionally narrower Service still refuses an explained operator field.
    name = "client.list"
    parameters = deepcopy(PARAMETER_CONTRACTS[name].service[2])
    parameters["properties"]["label"] = {"type": "string"}
    definition: ServiceDefinition = (name, "query", parameters, ("clients",))
    contract = RpcParameterContract(
        definition, {"operator_context": "This field belongs to the authenticated RPC accessor."}
    )
    monkeypatch.setitem(PARAMETER_CONTRACTS, name, contract)
    monkeypatch.setattr(
        extension_services,
        "SERVICE_DEFINITIONS",
        tuple(definition if row[0] == name else row for row in SERVICE_DEFINITIONS),
    )
    called = []

    def handler(_state: Any, params: dict[str, Any]) -> dict[str, Any]:
        called.append(params)
        return params

    monkeypatch.setattr(client_methods, "method_handlers", lambda: {name: handler})
    handlers = build_method_handlers()
    audit_application_services(handlers)
    catalog = ExtensionServiceCatalog()
    state = SimpleNamespace(runtime=SimpleNamespace(extension_services=catalog))
    close = bind_application_services(state, handlers)
    services = catalog.for_owner(ExtensionRegistrationIdentity("catalog-test", "one"), lambda: None)
    try:
        described = next(item for item in services.describe()["services"] if item["name"] == name)
        assert described["parameters"]["properties"] == {"label": {"type": "string"}}
        assert await dispatch_method(state, name, {"label": "rpc"}, handlers) == {"label": "rpc"}
        assert await services.query(name, {"label": "extension"}) == {"label": "extension"}
        assert await dispatch_method(state, name, {"operator_context": True}, handlers) == {
            "operator_context": True
        }
        with pytest.raises(ExtensionServiceError) as excluded:
            await services.query(name, {"operator_context": True})
        assert excluded.value.data["path"] == ["operator_context"]
        with pytest.raises(RpcError) as undeclared:
            await dispatch_method(state, name, {"future_unreviewed": True}, handlers)
        assert undeclared.value.code == "invalid_request"
        assert called == [{"label": "rpc"}, {"label": "extension"}, {"operator_context": True}]
    finally:
        close()


@pytest.mark.asyncio
async def test_custom_resources_refresh_browser_pages_without_exporting_private_scopes(
    tmp_path: Path,
) -> None:
    write_extension(
        tmp_path,
        "provider",
        "def register(api):\n"
        "    api.register_resource('items')\n"
        "    api.register_resource('other')\n"
        "    api.register_service('read', 'query', {'type': 'object'}, "
        "lambda params: {'items': [1]}, resources=['items'])\n"
        "    api.register_service('unrelated', 'query', {'type': 'object'}, "
        "lambda params: {}, resources=['other'])\n",
    )
    registry = await ExtensionRegistry.aload(tmp_path)
    catalog = ExtensionServiceCatalog()
    catalog.install_exports(registry)
    state = SimpleNamespace(
        runtime=SimpleNamespace(extension_services=catalog), event_bus=ServerEventBus()
    )
    consumer, close = _bind(state)
    publisher = catalog.for_owner(registry.registration_identity("provider"), lambda: None)
    observed = asyncio.Event()
    observations: list[dict[str, Any]] = []

    def observe(event: dict[str, Any]) -> None:
        observations.append(event)
        observed.set()

    subscription = consumer.subscribe(["extension:provider:items"], observe)
    try:
        # Installing the app binding preserves already registered Extension exports.
        assert await consumer.query("extension:provider:read") == {"items": [1]}
        publisher.publish("items", {"record": "private-record"})
        await asyncio.wait_for(observed.wait(), 1)
        assert observations == [
            {
                "kind": "extension:provider:items",
                "revision": 1,
                "scope": {"record": "private-record"},
            }
        ]
        publisher.publish("items")
        assert resource_changes(state) == []
        assert [(event["type"], event["payload"]) for event in state.event_bus.events] == [
            (
                "extension_resource_changed",
                {
                    "owner": "provider",
                    "epoch": registry.registration_identity("provider").epoch,
                    "resource": "extension:provider:items",
                    "local_resource": "items",
                    "revision": revision,
                    "services": ["extension:provider:read"],
                },
            )
            for revision in (1, 2)
        ]
    finally:
        subscription.close()
        close()
        catalog.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "arguments", "path"),
    [
        ("memory.add", {"agent_id": "coder", "scope": "agent"}, ["content"]),
        (
            "settings.patch",
            {
                "operations": [
                    {"op": "set", "path": "appearance.language", "value": "de", "typo": True}
                ]
            },
            ["operations", 0],
        ),
        (
            "settings.update",
            {"appearance": {"ui_layout": {"chat.composer": {"hidden": [4]}}}},
            ["appearance", "ui_layout"],
        ),
        (
            "provider.custom_save",
            {
                "provider": {
                    "id": "local-test",
                    "adapter": "openai_compatible",
                    "name": "Local",
                    "base_url": "http://localhost/v1",
                    "models": {"model": {"context_window": 0}},
                }
            },
            ["provider", "models", "model", "context_window"],
        ),
        ("statistics.report", {"sections": ["not-a-section"]}, ["sections"]),
        ("statistics.report", {"sparse_usage_series": True}, []),
        (
            "calendar.create",
            {"title": "Event", "start": "2026-11-15", "timeznoe": "UTC"},
            ["timeznoe"],
        ),
    ],
)
async def test_schema_errors_identify_fields_before_any_canonical_handler_runs(
    method: str, arguments: dict[str, Any], path: list[str | int]
) -> None:
    catalog = ExtensionServiceCatalog()
    state = SimpleNamespace(runtime=SimpleNamespace(extension_services=catalog))
    called: list[str] = []

    async def handler(_state: Any, _params: dict[str, Any]) -> dict[str, Any]:
        called.append("unexpected")
        return {}

    close = bind_application_services(
        state,
        {
            **METHODS,
            **{
                name: _ParameterContractHandler(handler, PARAMETER_CONTRACTS[name])
                for name, *_ in SERVICE_DEFINITIONS
            },
        },
    )
    services = catalog.for_owner(ExtensionRegistrationIdentity("catalog-test", "one"), lambda: None)
    kind = next(row[1] for row in SERVICE_DEFINITIONS if row[0] == method)
    try:
        with pytest.raises(ExtensionServiceError) as error:
            await getattr(services, kind)(method, arguments)
        assert error.value.code == "invalid_request"
        assert error.value.data["path"][: len(path)] == path
        assert error.value.data["validator"]
        assert called == []
    finally:
        close()


@pytest.mark.asyncio
async def test_session_list_service_can_continue_mixed_and_pinned_only_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.sessions import _store_queries

    monkeypatch.setattr(_store_queries, "_PINNED_READ_LIMIT", 1)
    state = make_state(tmp_path, StubAdapter())
    services, close = _bind(state)
    try:
        for i in range(5):
            address = {"agent_id": "coder", "session_id": f"s{i}"}
            await services.execute("session.create", address)
            if i < 3:
                await services.execute("session.set_pinned", {**address, "pinned": True})
        params = {"agent_id": "coder", "limit": 1, "split_pinned": True}
        first = await services.query("session.list", params)
        mixed = first["next_cursor"]
        assert "pinned" in mixed and "last_activity_at" in mixed
        second = await services.query("session.list", {**params, "cursor": mixed})
        pins = second["next_cursor"]
        assert set(pins) == {"pinned"}
        last = await services.query("session.list", {**params, "cursor": pins})
        assert last["next_cursor"] is None
        assert {page["pinned"][0]["id"] for page in (first, second, last)} == {"s0", "s1", "s2"}
        for invalid in (
            {"cursor": pins},
            {**params, "cursor": {**pins, "agent_id": "coder"}},
            {**params, "cursor": {"pinned": {**pins["pinned"], "unknown": True}}},
        ):
            with pytest.raises(ExtensionServiceError) as error:
                await services.query("session.list", invalid)
            assert error.value.data["validator"]
    finally:
        close()


@pytest.mark.asyncio
async def test_memory_services_preserve_canonical_content_and_validation(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    state.runtime.agents.update("coder", workspace=str(tmp_path / "workspace"))
    services, close = _bind(state)
    try:
        added = await services.execute(
            "memory.add",
            {"agent_id": "coder", "scope": "agent", "content": "Remember the contract."},
        )
        assert added["entry"]["content"] == "Remember the contract."
        assert (await services.query("memory.list", {"agent_id": "coder"}))["scopes"]["agent"] == [
            added["entry"]
        ]
        assert resource_changes(state)[-1] == {"kind": "memories", "scope": {"agent_id": "coder"}}
        # Semantic content validation still comes from the owner after schema validation.
        with pytest.raises(ExtensionServiceError) as unknown:
            await services.execute(
                "memory.add", {"agent_id": "coder", "scope": "agent", "content": "   "}
            )
        assert unknown.value.code == "domain_error"

    finally:
        close()


@pytest.mark.asyncio
async def test_calendar_and_cron_services_share_real_scheduling_and_event_owners(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    calendar = CalendarService(tmp_path, tz="UTC")
    cron, _trigger = make_service(
        tmp_path,
        agent_resolver=state.runtime.agent_resolver,
        sessions=state.runtime.chat_sessions,
        calendar=calendar,
        tz="UTC",
    )
    state.runtime.calendar_service = calendar
    state.runtime.cron_service = cron
    services, close = _bind(state)
    try:
        event = (
            await services.execute(
                "calendar.create", {"title": "Release", "start": "2099-11-15T12:00:00+00:00"}
            )
        )["event"]
        created = await services.execute(
            "automation.create",
            {
                "agent_id": "coder",
                "prompt": "Review release",
                "schedule_type": "event",
                "event_id": event["id"],
                "event_time": "start",
            },
        )
        job_id = created["id"]
        window = await services.query("calendar.window", {"from": "2099-11-15", "to": "2099-11-16"})
        assert [item["event_id"] for item in window["occurrences"]] == [event["id"]]
        assert [item["job_id"] for item in window["cron"]] == [job_id]
        deleted = await services.execute("calendar.delete", {"id": event["id"]})
        assert [item["id"] for item in deleted["cron_jobs"]] == [job_id]
        assert (await services.query("automation.list"))["jobs"] == []
    finally:
        close()
        cron.stop()


@pytest.mark.asyncio
async def test_service_settings_provider_and_channel_changes_keep_live_conflict_and_secret_rules(
    initialized_runtime_config: Config,
) -> None:
    runtime = Runtime(initialized_runtime_config, safe_startup_mode="test")
    runtime.start()
    state = SimpleNamespace(
        runtime=runtime,
        event_bus=ServerEventBus(),
        agent_delete_lock=asyncio.Lock(),
        server_bind={"listen_host": "127.0.0.1", "listen_port": 8420, "port_source": "default"},
    )
    services, close = _bind(state)
    try:
        provider = {
            "id": "service-local",
            "name": "Service local",
            "adapter": "openai_compatible",
            "base_url": "http://127.0.0.1:9999/v1",
            "auth": "none",
            "models": {"tiny": {"context_window": 4096}},
        }
        first = (await services.execute("provider.custom_save", {"provider": provider}))["provider"]
        updated = {**provider, "name": "Updated", "wire": None}
        await services.execute(
            "provider.custom_save", {"provider": updated, "expected_revision": first["revision"]}
        )
        with pytest.raises(ExtensionServiceError) as conflict:
            await services.execute(
                "provider.custom_save",
                {"provider": provider, "expected_revision": first["revision"]},
            )
        assert conflict.value.code == "settings_conflict"
        assert (await services.query("provider.custom_list"))["providers"][0]["name"] == "Updated"
        with pytest.raises(ExtensionServiceError) as secret:
            await services.execute(
                "provider.custom_save", {"provider": provider, "api_key": "must-not-write"}
            )
        assert secret.value.code == "invalid_request"

        layout = {
            "chat.composer": {
                "hidden": ["builtin:composer.context"],
                "replacements": {"context": ""},
            }
        }
        await services.execute(
            "settings.update",
            {"appearance": {"ui_layout": layout}, "base": {"appearance": {"ui_layout": None}}},
        )
        with pytest.raises(ExtensionServiceError) as stale_layout:
            await services.execute(
                "settings.update",
                {"appearance": {"ui_layout": {}}, "base": {"appearance": {"ui_layout": None}}},
            )
        assert stale_layout.value.code == "settings_conflict"
        assert (await services.query("settings.get_path", {"path": "appearance.ui_layout"}))[
            "setting"
        ]["value"] == layout

        runtime.agents.create("service-agent", "Service Agent")
        session = runtime.chat_sessions.create("service-agent", session_id="restorable")
        await runtime.archive.archive_session(session.address)
        [entry] = (await services.query("archive.list", {"kind": "session"}))["entries"]
        restored = await services.execute("archive.restore", {"entry_id": entry["entry_id"]})
        assert restored["restored"]["session_id"] == "restorable"
        assert runtime.chat_sessions.summary(session.address) is not None
        channel = await services.execute(
            "channel.create",
            {
                "id": "service-channel",
                "platform": "telegram",
                "agent_id": "service-agent",
                "enabled": False,
                "token": "test-owned-channel-credential",
            },
        )
        assert channel["id"] == "service-channel"
        assert channel["credential"]["saved"] is True
        assert runtime.storage.load_environment()[channel["token_env_var"]] == (
            "test-owned-channel-credential"
        )
        public_results = {
            "created": channel,
            "channels": await services.query("channel.list"),
            "settings": await services.query("settings.get"),
        }
        assert "test-owned-channel-credential" not in json.dumps(public_results)
        await services.execute("channel.update", {"id": "service-channel", "response_mode": "all"})
        assert (await runtime.channel_service.get_channel("service-channel")).response_mode == "all"
        await services.execute("channel.delete", {"id": "service-channel"})
        assert await runtime.channel_service.list_channels_async() == []
    finally:
        close()
        await runtime.aclose()


@pytest.mark.asyncio
async def test_permission_preview_and_statistics_period_use_canonical_services(
    tmp_path: Path,
) -> None:
    state = make_state(tmp_path, StubAdapter())
    index = StatisticsIndex(tmp_path)
    state.runtime.statistics_index = index
    services, close = _bind(state)
    try:
        checked = await services.query(
            "permissions.validate", {"permission_rules": {"read": "invalid-rule"}}
        )
        assert checked["valid"] is False
        assert checked["errors"]
        checked = await services.query("permissions.validate", {"permission_rules": None})
        assert checked["valid"] is True
        started = await services.execute("statistics.period.start")
        assert await services.query("statistics.period") == started
        cleared = await services.execute("statistics.period.clear")
        assert cleared != started
        assert resource_changes(state)[-1] == {"kind": "statistics"}
    finally:
        close()
        index.close()
