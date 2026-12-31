"""Shared setup contracts through Textual's mounted keyboard and button surface."""

from __future__ import annotations

import asyncio
import copy
import json
from contextlib import nullcontext
from pathlib import Path
from typing import Any, override
from unittest.mock import AsyncMock

import pytest
from textual.pilot import Pilot
from textual.widgets import (
    Button,
    Checkbox,
    Collapsible,
    Input,
    OptionList,
    Select,
    SelectionList,
    Static,
)

from cli._server_target import ServerInstance
from cli.tui.app import ConversationApp
from cli.tui.setup import SetupApp, SetupScreen
from cli.tui.setup_services import ServicePanel
from cli.tui.transport import ClientError, TerminalClient

type JsonObject = dict[str, Any]


@pytest.fixture(autouse=True)
def opened_pages(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Sign-in pages setup opens; no test may start a real browser."""
    pages: list[str] = []

    def open_page(url: str) -> bool:
        pages.append(url)
        return True

    monkeypatch.setattr("cli.tui.setup._open_page", open_page)
    monkeypatch.setattr("cli.tui.setup.LOGIN_POLL_SECONDS", 0.01)
    return pages


class SetupServer(TerminalClient):
    @override
    def __init__(self, step: str = "provider") -> None:
        self.state = {"status": "pending", "step": step, "agent_id": "first", "auto_show": True}
        self.target = ServerInstance(
            "127.0.0.1", 1234, Path("."), "http://127.0.0.1:1234", Path("log")
        )
        self.calls: list[tuple[str, JsonObject]] = []
        self.model = ""
        self.fail_method = ""
        self.connected = False
        self.extra_connected = False
        self.extra_providers: list[JsonObject] = []
        self.listed_connections: list[JsonObject] | None = None
        self.connection_type = "api_key"
        self.held_method = ""
        self.release = asyncio.Event()
        # What the running browser sign-in reports: pending, succeeded or failed.
        self.flow = "pending"
        self.models: list[JsonObject] | None = None
        self.extension_settings = {"disabled": ["kept-off"], "config": {"example": {"a": 1}}}
        self.service: JsonObject = {
            "state": "idle",
            "message": "Not installed",
            "installed": False,
            "plan": {
                "id": "plan-1",
                "steps": [{"id": "runtime", "label": "Install Podman"}],
                "requires_prerequisites": True,
                "can_install": True,
            },
            "actions": ["install"],
        }

    @override
    async def rpc(self, method: str, params: JsonObject | None = None) -> JsonObject:
        params = params or {}
        self.calls.append((method, copy.deepcopy(params)))
        if method == self.held_method:
            await self.release.wait()
        if method == self.fail_method:
            raise ClientError("Test refusal", code="test_refusal")
        if method == "setup.get":
            return dict(self.state)
        if method == "setup.update":
            self.state["step"] = params["step"]
            return dict(self.state)
        if method == "setup.finish":
            self.state.update(status="completed" if self.model else "skipped", auto_show=False)
            return dict(self.state)
        if method in {"settings.get", "connection.list"}:
            items: list[JsonObject] = [
                {
                    "id": "test",
                    "name": "Test Provider",
                    "connections": [
                        {
                            "id": "test:api",
                            "label": "Test API",
                            "type": self.connection_type,
                            "connectable": True,
                            "usable": self.connected or self.connection_type == "external",
                            **(
                                {"external_auth": {"connected": self.connected}}
                                if self.connection_type == "external"
                                else {}
                            ),
                        }
                    ],
                }
            ]
            items.extend(self.extra_providers)
            if method == "connection.list":
                if self.listed_connections is not None:
                    return {"connections": self.listed_connections}
                return {
                    "connections": [
                        {**row, "provider_id": provider["id"]}
                        for provider in items
                        for row in provider["connections"]
                    ]
                }
            return {"providers": {"items": items}}
        if method == "provider.connect":
            if self.connection_type == "external":
                return {"connected": False, "setup_command": "test login"}
            self.flow = "pending"
            return {
                "verification_uri": "https://login.test",
                "user_code": "TEST",
                "expires_in": 900,
            }
        if method == "provider.connection_status":
            if self.connection_type == "external":
                return {"type": "external", "connected": self.connected, "status": "missing"}
            self.connected = self.connected or self.flow == "succeeded"
            return {
                "connected": self.connected,
                "flow_active": self.flow == "pending",
                "flow_succeeded": {"pending": None}.get(self.flow, self.flow == "succeeded"),
            }
        if method == "provider.set_key":
            return {"connection_id": params["connection_id"]}
        if method == "connection.set_enabled":
            if params["provider_id"] == "test":
                self.connected = True
            else:
                self.extra_connected = True
                for provider in self.extra_providers:
                    if provider["id"] == params["provider_id"]:
                        for row in provider["connections"]:
                            if row["id"] == params["connection_id"]:
                                row["usable"] = True
            return {"enabled": True}
        if method == "model.refresh_db":
            return {"providers": [], "model_count": 0}
        if method == "model.list":
            if self.models is not None:
                return {"models": list(self.models)}
            return {
                "models": [{"id": "test/model", "name": "Test Model"}] if self.connected else []
            }
        if method == "agent.get":
            return {"id": "first", "model": self.model}
        if method == "agent.update":
            assert params["id"] == "first"
            self.model = params["model"]
            self.state.update(status="completed", auto_show=False)
            return {"id": "first", "model": self.model}
        if method == "skill.inventory":
            return {
                "skills": [
                    {
                        "id": "package",
                        "name": "Bundled",
                        "source_kind": "bundled",
                        "disabled": False,
                    }
                ]
            }
        if method == "skill.set_disabled":
            return params
        if method == "extensions.list":
            return {
                "extensions": [{"name": "example", "disabled": False}],
                "settings": copy.deepcopy(self.extension_settings),
            }
        if method == "settings.update":
            self.extension_settings = params["extensions"]
            return {}
        if method == "managed_service.get":
            return copy.deepcopy(self.service)
        if method == "managed_service.apply":
            self.service["state"] = "running"
            return copy.deepcopy(self.service)
        if method == "settings.patch":
            return {}
        raise AssertionError(f"Unexpected RPC: {method}")


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["provider", "model", "components", "services"])
async def test_setup_can_finish_each_step_without_changing_defaults(step: str) -> None:
    server = SetupServer(step)
    if step == "model":
        server.connection_type = "external"
        server.models = [{"id": "test/cached"}]
    app = SetupApp(server)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        if step == "model":
            assert app.screen.query_one("#setup-choices", OptionList).option_count == 0
        await pilot.click("#setup-skip")
        await pilot.pause()
    assert server.state["status"] == "skipped"
    assert server.state["auto_show"] is False
    assert not any(
        method in {"agent.update", "skill.set_disabled", "settings.update", "managed_service.apply"}
        for method, _ in server.calls
    )


@pytest.mark.asyncio
async def test_tui_setup_precedes_chat_and_reopen_keeps_terminal_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = SetupServer()
    app = ConversationApp(server, setup_state=dict(server.state))
    bootstrap = AsyncMock()
    monkeypatch.setattr(app.navigation, "events", AsyncMock())
    monkeypatch.setattr(app.navigation, "bootstrap", bootstrap)
    monkeypatch.setattr(app.navigation, "load_roster", AsyncMock())
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        assert isinstance(app.screen, SetupScreen)
        bootstrap.assert_not_awaited()
        search = app.screen.query_one("#setup-search", Input)
        search.value = "test"
        await pilot.press("escape")
        await pilot.pause()
        assert search.value == ""
        assert isinstance(app.screen, SetupScreen)
        assert server.state["status"] == "pending"
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, SetupScreen)
        await pilot.click("#setup-skip")
        await pilot.pause()
        bootstrap.assert_awaited_once()
        assert server.state["status"] == "skipped"
        app.action_setup()
        await pilot.pause()
        assert isinstance(app.screen, SetupScreen)
        assert server.state["status"] == "skipped"
        assert server.state["auto_show"] is False
        await pilot.click("#setup-skip")
        await pilot.pause()


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_enablement", [False, True])
async def test_setup_masks_key_and_finishes_after_assigning_first_agent_model(
    retry_enablement: bool,
) -> None:
    server = SetupServer()
    app = SetupApp(server)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        choices = app.screen.query_one("#setup-choices", OptionList)
        choices.focus()
        choices.highlighted = 0
        await pilot.press("enter")
        key = app.screen.query_one("#setup-key", Input)
        assert key.password
        key.value = "test-secret"
        if retry_enablement:
            server.fail_method = "connection.set_enabled"
            await pilot.pause()  # Apply the changed input and enable the button before clicking.
            assert await pilot.click("#setup-connect")
        else:
            key.focus()
            await pilot.press("enter")
        await pilot.pause()
        assert key.value == ""
        if retry_enablement:
            assert not server.connected
            server.fail_method = ""
            await pilot.click("#setup-retry")
            await pilot.pause()
        assert server.connected
        # Connecting the first Provider auto-advances to Model and preselects one.
        assert isinstance(app.screen, SetupScreen)
        assert app.screen.step == "model"
        assert app.screen.selected_model == "test/model"
        await pilot.click("#setup-finish")
        await pilot.pause()
    assert server.model == "test/model"
    assert server.state["status"] == "completed"
    assert ("agent.update", {"id": "first", "model": "test/model"}) in server.calls
    assert len([method for method, _ in server.calls if method == "provider.set_key"]) == 1
    assert not hasattr(app, "draft_store")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "saved", "selection", "expected", "action"),
    [
        ("model", "second/two::local", None, "second/two::local", "setup-next"),
        ("provider", "second/two", None, "second/two", "setup-finish"),
        ("provider", "second/two::local", "test", "test/one", "setup-finish"),
        ("provider", "test/one", "local", "second/two", "setup-finish"),
        ("provider", "second/two::local", "local", "second/two::local", "setup-finish"),
        ("provider", "test/one", "offline", "test/one", "setup-finish"),
        ("provider", "test/one", "pending", "test/one", "setup-finish"),
        ("provider", "second/two::expired:default", "expired", None, "setup-next"),
        ("provider", "second/two::expired:default", "test", "test/one", "setup-next"),
    ],
)
async def test_setup_keeps_the_saved_model_until_a_provider_is_chosen(
    step: str,
    saved: str,
    selection: str | None,
    expected: str | None,
    action: str,
) -> None:
    server = SetupServer(step)
    server.connected = True
    server.model = saved
    expired = {"id": "second:expired", "type": "external", "usable": True}
    server.extra_providers = [
        {
            "id": "second",
            "name": "Second Provider",
            "connections": [
                {"id": "offline", "type": "api_key", "connectable": True, "usable": False},
                {"id": "local", "type": "none", "connectable": True, "usable": True},
                {
                    "id": "pending",
                    "type": "external",
                    "usable": True,
                    "external_auth": {"connected": False},
                },
                {**expired, "external_auth": {"connected": True}},
            ],
        }
    ]
    server.listed_connections = [{**expired, "external_auth": {"connected": False}}]
    server.models = [
        {"id": "test/one"},
        {"id": "second/two", "wire_profiles": {"local": {}, "expired": {}}},
    ]
    app = SetupApp(server)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        if step == "provider":
            if selection:
                choices = app.screen.query_one("#setup-choices", OptionList)
                choices.focus()
                choices.highlighted = 1 if selection == "test" else 0
                await pilot.press("enter")
                if selection != "test":
                    methods = app.screen.query_one("#setup-methods", OptionList)
                    methods.highlighted = ["offline", "local", "pending", "expired"].index(
                        selection
                    )
                    await pilot.press("enter")
            await pilot.click("#setup-next")
            await pilot.pause()
        assert isinstance(app.screen, SetupScreen)
        assert (
            app.screen.query_one("#setup-provider-select", Select).value
            == (expected or saved).partition("/")[0]
        )
        assert app.screen.selected_model == expected
        if expected is None:
            assert app.screen.query_one("#setup-finish", Button).disabled
            assert app.screen.query_one("#setup-choices", OptionList).option_count == 1
        app.screen.query_one(f"#{action}", Button).press()
        await pilot.pause()
        if action == "setup-next":
            assert server.state["step"] == "components"
    assert [params["model"] for method, params in server.calls if method == "agent.update"] == (
        [expected] if expected and expected != saved else []
    )


def _mixed_provider_setup(*, settings_ready: bool, listed_ready: bool) -> SetupServer:
    server = SetupServer("model")
    local = {"id": "mixed:local", "type": "none", "usable": True}
    external = {"id": "mixed:external", "type": "external", "usable": True}
    server.extra_providers = [
        {
            "id": "mixed",
            "connections": [
                {**external, "external_auth": {"connected": settings_ready}},
                local,
            ],
        }
    ]
    server.listed_connections = [
        {**external, "external_auth": {"connected": listed_ready}},
        local,
    ]
    return server


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected", ["settings.get", "connection.list"])
async def test_setup_requires_external_models_to_be_ready_in_both_catalogs(rejected: str) -> None:
    server = _mixed_provider_setup(
        settings_ready=rejected != "settings.get", listed_ready=rejected != "connection.list"
    )
    server.models = [
        {"id": "mixed/cached", "connections": ["external"], "wire_profiles": {"external": {}}},
        {"id": "mixed/restricted", "connections": ["external"]},
        {"id": "mixed/eligible", "wire_profiles": {"external": {}}},
    ]
    app = SetupApp(server)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        assert app.screen.query_one("#setup-choices", OptionList).option_count == 0
        assert app.screen.query_one("#setup-finish", Button).disabled
        await pilot.click("#setup-next")
        await pilot.pause()
    assert server.state["step"] == "components"
    assert not any(method == "agent.update" for method, _ in server.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("signed_in", "saved", "expected"),
    [
        (False, "mixed/chat::external:default", None),
        (False, "mixed/chat::local", "mixed/chat::local"),
        (True, "mixed/chat::external:default", "mixed/chat::external:default"),
    ],
)
async def test_setup_preserves_only_ready_mixed_provider_pins(
    signed_in: bool, saved: str, expected: str | None
) -> None:
    server = _mixed_provider_setup(settings_ready=signed_in, listed_ready=signed_in)
    server.model = saved
    server.models = [{"id": "mixed/chat", "wire_profiles": {"external": {}, "local": {}}}]
    app = SetupApp(server)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        assert isinstance(app.screen, SetupScreen)
        assert app.screen.selected_model == expected
        if expected is None:
            assert app.screen.query_one("#setup-finish", Button).disabled
            choices = app.screen.query_one("#setup-choices", OptionList)
            assert choices.option_count == 1
            choices.focus()
            choices.highlighted = 0
            await pilot.press("enter")
            assert app.screen.selected_model == "mixed/chat::local"
        await pilot.click("#setup-finish")
        await pilot.pause()
    assert server.model == (expected or "mixed/chat::local")


@pytest.mark.asyncio
async def test_setup_add_another_provider_stays_on_provider_and_filters_models() -> None:
    server = SetupServer()
    server.extra_providers = [
        {
            "id": "second",
            "name": "Second Provider",
            "connections": [
                {"id": "second:api", "label": "API Key", "type": "api_key", "connectable": True},
                {"id": "second:oauth", "label": "Sign in", "type": "oauth", "connectable": True},
            ],
        }
    ]
    server.models = [
        {"id": "test/one", "provider_id": "test", "name": "Test One"},
        {"id": "second/two", "provider_id": "second", "name": "Second Two"},
    ]
    app = SetupApp(server)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        choices = app.screen.query_one("#setup-choices", OptionList)
        choices.focus()
        choices.highlighted = 1  # Test Provider (sorted alphabetically after Second Provider)
        await pilot.press("enter")
        key = app.screen.query_one("#setup-key", Input)
        key.value = "first-key"
        key.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, SetupScreen)
        assert app.screen.step == "model"
        assert app.screen.selected_model == "test/one"

        await pilot.click("#setup-back")
        await pilot.pause()
        assert app.screen.step == "provider"
        choices = app.screen.query_one("#setup-choices", OptionList)
        choices.focus()
        choices.highlighted = 0  # Second Provider
        await pilot.press("enter")
        methods = app.screen.query_one("#setup-methods", OptionList)
        assert methods.display is True
        methods.highlighted = 0
        await pilot.press("enter")
        key = app.screen.query_one("#setup-key", Input)
        key.value = "second-key"
        key.focus()
        await pilot.press("enter")
        await pilot.pause()
        # Subsequent Provider connections stay on Providers so more can be added.
        assert app.screen.step == "provider"
        assert server.extra_connected

        await pilot.click("#setup-next")
        await pilot.pause()
        assert app.screen.step == "model"
        assert app.screen.selected_model == "second/two"
        selector = app.screen.query_one("#setup-provider-select", Select)
        selector.value = "test"
        await pilot.pause()
        assert app.screen.selected_model == "test/one"
        await pilot.click("#setup-finish")
        await pilot.pause()
    assert server.model == "test/one"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("connection", "ready"),
    json.loads(
        (Path(__file__).parents[1] / "fixtures" / "setup_connections.json").read_text(
            encoding="utf-8"
        )
    ),
)
async def test_setup_requires_a_connected_provider_to_continue(
    connection: JsonObject,
    ready: bool,
) -> None:
    server = SetupServer()
    server.extra_providers = [{"id": "other", "connections": [{"id": "other:login", **connection}]}]
    app = SetupApp(server)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.screen.query_one("#setup-next", Button).disabled is not ready


@pytest.mark.asyncio
@pytest.mark.parametrize("connection_type", ["none", "oauth", "external"])
async def test_setup_connects_local_and_login_connections(connection_type: str) -> None:
    server = SetupServer()
    server.connection_type = connection_type
    app = SetupApp(server)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        choices = app.screen.query_one("#setup-choices", OptionList)
        choices.focus()
        choices.highlighted = 0
        await pilot.press("enter")
        app.screen.query_one("#setup-connect", Button).press()
        await pilot.pause()
        await _settled(app, pilot)
        if connection_type == "external":
            check = app.screen.query_one("#setup-login-check", Button)
            check.press()
            await pilot.pause()
            await _settled(app, pilot)
            assert "Not signed in yet" in _text(app, "#setup-error")
            server.connected = True
            check.press()
            await pilot.pause()
            await _settled(app, pilot)
        elif connection_type == "oauth":
            server.flow = "succeeded"
            await _settled(app, pilot, "setup-login")
        # The first connection mounts the Model step and moves the footer buttons.
        await _settled(app, pilot)
        assert server.state["step"] == "model"
        assert _text(app, "#setup-status") == "✓ Test Provider is connected."
        assert not app.screen.query_one("#setup-finish", Button).disabled
        assert await pilot.click("#setup-skip")
        await pilot.pause()
        await _settled(app, pilot)
    assert server.connected
    assert server.state["status"] == "skipped"
    assert not any(method == "provider.set_key" for method, _ in server.calls)


def _text(app: SetupApp, selector: str) -> str:
    """The text of a line as shown; empty while the line is hidden."""
    line = app.screen.query_one(selector, Static)
    return str(line.content) if line.display and line.size.height else ""


async def _settled(app: SetupApp, pilot: Pilot[int], group: str = "setup-action") -> None:
    """Let a pressed button start its worker, then wait for that worker."""
    await pilot.pause()
    await app.workers.wait_for_complete(w for w in app.workers if w.group == group)
    await pilot.pause()


async def _choose_provider(app: SetupApp, pilot: Pilot[int]) -> None:
    choices = app.screen.query_one("#setup-choices", OptionList)
    choices.focus()
    choices.highlighted = 0
    await pilot.press("enter")


@pytest.mark.asyncio
async def test_setup_repeated_continue_cannot_save_the_next_step() -> None:
    server = SetupServer()
    server.connected = True
    server.held_method = "setup.update"
    app = SetupApp(server)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        button = app.screen.query_one("#setup-next", Button)
        button.press()
        await pilot.pause()
        assert ("setup.update", {"step": "model"}) in server.calls
        button.press()
        await pilot.pause()
        server.release.set()
        await _settled(app, pilot)
        assert server.state["step"] == "model"
        assert not any(method == "agent.update" for method, _ in server.calls)
        button.press()
        await _settled(app, pilot)
        assert server.state["step"] == "components"
        assert server.model == "test/model"


@pytest.mark.asyncio
async def test_setup_shows_progress_and_locks_the_form_while_connecting() -> None:
    server = SetupServer()
    server.held_method = "provider.set_key"
    app = SetupApp(server)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        await _choose_provider(app, pilot)
        app.screen.query_one("#setup-key", Input).value = "key"
        await pilot.press("enter")
        await pilot.pause()
        assert _text(app, "#setup-status").endswith("Connecting to Test Provider…")
        assert app.screen.query_one("#setup-body").disabled
        server.fail_method = "provider.set_key"
        server.release.set()
        await _settled(app, pilot)
        # A failure ends the progress and returns to the key field.
        assert _text(app, "#setup-status") == ""
        assert _text(app, "#setup-error") == "Test refusal"
        assert app.focused is app.screen.query_one("#setup-key", Input)
    assert [name for name, _ in server.calls].count("provider.set_key") == 1


@pytest.mark.asyncio
async def test_setup_signs_in_again_and_tells_failure_from_success(
    opened_pages: list[str],
) -> None:
    # The Provider still has its previous login, so "connected" says nothing here.
    server = SetupServer()
    server.connection_type = "oauth"
    server.connected = True
    app = SetupApp(server)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        await _choose_provider(app, pilot)
        await pilot.press("enter")
        await _settled(app, pilot)
        assert opened_pages == ["https://login.test"]
        assert app.clipboard == _text(app, "#setup-login-code") == "TEST"
        assert _text(app, "#setup-status").endswith("Waiting for you to sign in to Test Provider…")
        assert not app.screen.query("#setup-connect")

        server.flow = "failed"
        await _settled(app, pilot, "setup-login")
        assert "did not work" in _text(app, "#setup-error")
        assert _text(app, "#setup-status") == ""

        await pilot.click("#setup-login-again")
        await _settled(app, pilot)
        assert _text(app, "#setup-error") == ""
        server.flow = "succeeded"
        await _settled(app, pilot, "setup-login")
        assert isinstance(app.screen, SetupScreen)
        assert app.screen.step == "provider"
        assert _text(app, "#setup-status") == "✓ Test Provider is connected."
        assert str(app.screen.query_one("#setup-skip", Button).label) == "Done"


@pytest.mark.asyncio
async def test_setup_cancelled_sign_in_returns_to_the_providers() -> None:
    server = SetupServer()
    server.connection_type = "oauth"
    app = SetupApp(server)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        await _choose_provider(app, pilot)
        await pilot.press("enter")
        await _settled(app, pilot)
        await pilot.press("escape")
        await _settled(app, pilot)
        await _settled(app, pilot, "setup-login")
        assert app.screen.query("#setup-choices")
        assert _text(app, "#setup-status") == ""


@pytest.mark.asyncio
async def test_setup_saves_component_choices_on_exit_without_overwriting_other_settings() -> None:
    server = SetupServer("components")
    app = SetupApp(server)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        selection = app.screen.query_one("#setup-components", SelectionList)
        selection.deselect_all()
        await pilot.click("#setup-finish")
        await pilot.pause()
    assert ("skill.set_disabled", {"id": "package", "disabled": True}) in server.calls
    assert server.extension_settings == {
        "disabled": ["example", "kept-off"],
        "config": {"example": {"a": 1}},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True])
async def test_setup_loading_failure_remains_visible_and_allows_finish(retry: bool) -> None:
    server = SetupServer()
    server.connected = True
    server.fail_method = "model.list"
    app = SetupApp(server)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        await pilot.click("#setup-next")
        await pilot.pause()
        assert _text(app, "#setup-error") == "Test refusal"
        if retry:
            server.fail_method = ""
            await pilot.click("#setup-retry")
            await pilot.pause()
            assert isinstance(app.screen, SetupScreen)
            assert app.screen.step == "model"
            assert server.state["step"] == "model"
        await pilot.click("#setup-skip")
        await pilot.pause()
    assert server.state["status"] == "skipped"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["setup.get", "setup.update", "setup.finish"])
async def test_setup_rpc_failure_can_retry_and_close_without_claiming_completion(
    method: str,
) -> None:
    server = SetupServer()
    if method == "setup.update":
        server.connected = True
    server.fail_method = method
    app = SetupApp(server)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        if method != "setup.get":
            app.screen.query_one(
                "#setup-next" if method == "setup.update" else "#setup-skip", Button
            ).press()
            await pilot.pause()
        assert _text(app, "#setup-error") == "Test refusal"
        app.screen.query_one("#setup-retry", Button).press()
        await pilot.pause()
        assert len([name for name, _ in server.calls if name == method]) == 2
        app.screen.query_one("#setup-close", Button).press()
        await pilot.pause()
    assert server.state["status"] == "pending"
    assert app.return_value == 1


@pytest.mark.asyncio
async def test_setup_failed_save_can_retry_or_finish_with_already_saved_choices() -> None:
    server = SetupServer("components")
    server.fail_method = "skill.set_disabled"
    app = SetupApp(server)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        app.screen.query_one("#setup-components", SelectionList).deselect_all()
        await pilot.click("#setup-finish")
        await pilot.pause()
        assert isinstance(app.screen, SetupScreen)
        assert server.state["status"] == "pending"
        await pilot.click("#setup-finish-saved")
        await pilot.pause()
    assert server.state["status"] == "skipped"
    assert server.extension_settings["disabled"] == ["kept-off"]


@pytest.mark.asyncio
async def test_service_plan_requires_explicit_prerequisite_selection() -> None:
    server = SetupServer("services")
    app = SetupApp(server)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        panel = app.screen.query_one(ServicePanel)
        assert panel.query_one("#service-existing-collapsible", Collapsible).collapsed is True
        await pilot.click("#service-install")
        await pilot.pause()
        assert not any(method == "managed_service.apply" for method, _ in server.calls)
        panel.query_one("#service-prerequisites", Checkbox).value = True
        panel.query_one("#service-install", Button).press()
        await pilot.pause()
        await pilot.click("#setup-finish")
        await pilot.pause()
    assert (
        "managed_service.apply",
        {"id": "searxng", "action": "install", "plan_id": "plan-1", "allow_prerequisites": True},
    ) in server.calls
    assert server.state["status"] == "skipped"


@pytest.mark.asyncio
async def test_service_authorizes_local_prerequisites_then_uses_fresh_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = SetupServer("services")
    server.service["plan"]["local_authorization"] = True
    app = SetupApp(server)
    authorized = []

    def install(target: ServerInstance, state: JsonObject, *, allow_prerequisites: bool) -> bool:
        authorized.append((target, allow_prerequisites))
        server.service["plan"].update(
            id="plan-2", requires_prerequisites=False, local_authorization=False
        )
        return True

    monkeypatch.setattr("cli.tui.setup_services.install_local_service_prerequisites", install)
    monkeypatch.setattr(app, "suspend", nullcontext)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete(w for w in app.workers if w.group == "service-read")
        app.screen.query_one("#service-prerequisites", Checkbox).value = True
        app.screen.query_one("#service-install", Button).press()
        await pilot.pause()
        await app.workers.wait_for_complete(w for w in app.workers if w.group == "service-write")
        await pilot.click("#setup-skip")
        await pilot.pause()
    assert authorized == [(server.target, True)]
    assert (
        "managed_service.apply",
        {"id": "searxng", "action": "install", "plan_id": "plan-2", "allow_prerequisites": True},
    ) in server.calls
