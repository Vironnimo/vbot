"""Model, reasoning and context controls follow the roster and Session RPCs."""

from __future__ import annotations

import asyncio
from typing import Any, override

import pytest
from textual.content import Content
from textual.widgets import Static, TextArea

from cli.tui.app import ConversationApp
from cli.tui.dialogs import Picker
from cli.tui.models import model_reference
from tests.cli.test_tui import Server

type JsonObject = dict[str, Any]


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [80, 115])
async def test_context_meter_distinguishes_compaction_from_window_pressure(width: int) -> None:
    class ContextServer(ModelServer):
        used = 40_000
        policy: JsonObject = {}
        window: int | None = 100_000
        previous: tuple[int, int | None] | None = None

        @override
        async def rpc(self, method: str, params: JsonObject | None = None) -> JsonObject:
            response = await super().rpc(method, params)
            if method == "chat.timeline":
                incremental = bool(params and params.get("after"))
                response.update(next_after="cursor", incremental=incremental)
                unchanged = incremental and self.previous == (self.used, self.window)
                if not unchanged:
                    response["context_usage"] = {"tokens": self.used}
                    if self.window is not None:
                        response["context_usage"]["context_window"] = self.window
                if not unchanged or (params and params.get("refresh_compaction_policy")):
                    response["compaction_policy"] = self.policy
                self.previous = self.used, self.window
            return response

    server = ContextServer()
    server.effective_model = "test/" + "very-long-name-" * 8
    app = ConversationApp(server, agent_id="main", session_id="session-one")
    async with app.run_test(size=(width, 30)) as pilot:
        await pilot.pause()
        meter = app.query_one("#settings-model", Static)
        assert app.conversation is not None
        ratio = {"type": "context_ratio", "threshold": 0.4}
        late = {**ratio, "threshold": 0.95}
        fractional = {**ratio, "threshold": 0.801}
        cap = {**ratio, "threshold": 0.8, "tokens": 20_000}
        absolute = {"type": "input_tokens", "tokens": 30_000}
        for used, trigger, style, marker in [
            (29_999, ratio, "$text-muted", "40%"),
            (30_000, ratio, "$warning", "40%"),
            (40_000, ratio, "$warning", "met"),
            (20_000, cap, "$warning", "met"),
            (20_000, absolute, "$warning", "30,000"),
            (30_000, absolute, "$warning", "met"),
            # Even the wide format shows 70k and 70% in both cases.
            (70_099, fractional, "$text-muted", "80.1%"),
            (70_100, fractional, "$warning", "80.1%"),
            (69_999, None, "$text-muted", "off"),
            (70_000, None, "$warning", "off"),
            (75_000, late, "$text-muted", "95%"),
            (75_000, None, "$warning", "off"),
            (92_000, ratio, "$error", "met"),
            (92_000, late, "$error", "95%"),
            (92_000, None, "$error", "off"),
        ]:
            server.used = used
            server.policy = {"enabled": trigger is not None, "trigger": trigger}
            await app.navigation.refresh(app.conversation)
            content = meter.content
            assert isinstance(content, Content)
            assert f"{used // 1000}%" in content.plain
            assert marker in content.plain.rpartition(" · ")[2]
            assert content.spans[-1].style == style
        server.window = None
        for used, trigger, style, marker in [
            (20_000, absolute, "$text-muted", "30,000"),
            (20_000, cap, "$warning", "met"),
            (30_000, absolute, "$warning", "met"),
            (30_000, None, "$text-muted", "off"),
        ]:
            server.used = used
            server.policy = {"enabled": trigger is not None, "trigger": trigger}
            await app.navigation.refresh(app.conversation)
            content = meter.content
            assert isinstance(content, Content)
            assert "%" not in content.plain and marker in content.plain
            assert content.spans[-1].style == style
        await pilot.pause()
        assert meter.region.right <= width


class ModelServer(Server):
    @override
    def __init__(
        self, *, address: str = "main", session_overrides: JsonObject | None = None
    ) -> None:
        super().__init__()
        self.address = address
        self.session_overrides = session_overrides or {}
        self.model_get_requests: list[str] = []
        self.model_list_requests = 0
        self.override_updates: list[JsonObject] = []
        self.effective_model = "openai/gpt-5.2::preferred:account-one"
        self.effective_effort = "high"
        self.models = [
            {
                "id": "openai/gpt-5.2",
                "provider_id": "openai",
                "model_id": "gpt-5.2",
                "name": "GPT-5.2",
            },
            {
                "id": "anthropic/claude-sonnet-4",
                "provider_id": "anthropic",
                "model_id": "claude-sonnet-4",
                "name": "Claude Sonnet 4",
            },
        ]

    def _agent_list(self) -> JsonObject:
        return {
            "agents": [
                {
                    "id": "main",
                    "name": "Main",
                    "effective": {
                        "model": {"value": self.effective_model, "source": "agent"},
                        "thinking_effort": {
                            "value": self.effective_effort,
                            "source": "agent",
                        },
                    },
                }
            ]
        }

    def _project_list(self) -> JsonObject:
        member: JsonObject = {
            "agent_id": "worker",
            "display_name": "Worker",
            "effective": {
                "model": {"value": self.effective_model, "source": "agent"},
                "thinking_effort": {"value": self.effective_effort, "source": "agent"},
            },
        }
        return {
            "projects": [
                {
                    "project_id": "project-one",
                    "display_name": "Project One",
                    "cwd": ".",
                    "scan": {"team": [member]},
                }
            ]
        }

    def _model_detail(self) -> JsonObject:
        return {
            "model": {
                "capabilities": {
                    "reasoning": {
                        "supported": True,
                        "control": "levels",
                        "mandatory": False,
                    }
                },
                "usable_connections": ["preferred", "first", "subscription"],
                "wire_profiles": {
                    "subscription": {
                        "reasoning_dialect": "none",
                        "reasoning_ladder": ["low", "max"],
                    },
                    "preferred": {"reasoning_ladder": ["minimal", "high", "ultra", "none"]},
                    "first": {"reasoning_ladder": ["low", "max"]},
                },
            }
        }

    @override
    async def rpc(self, method: str, params: JsonObject | None = None) -> JsonObject:
        params = params or {}
        if method == "agent.list":
            return self._agent_list()
        if method == "project.list":
            return self._project_list()
        if method == "model.list":
            self.model_list_requests += 1
            return {"models": self.models}
        if method == "model.get":
            self.model_get_requests.append(params["model"])
            return self._model_detail()
        if method == "session.get":
            return {
                "session": {
                    "id": params["session_id"],
                    "title": "Existing Session",
                    "working_project_id": "project-one",
                    "agent_overrides": self.session_overrides,
                }
            }
        if method == "session.set_agent_overrides":
            assert params["expected_model"] == self.session_overrides.get(
                "model", self.effective_model
            )
            if "thinking_effort" in params["agent_overrides"]:
                assert params["expected_thinking_effort"] == self.session_overrides.get(
                    "thinking_effort", self.effective_effort
                )
            else:
                assert "expected_thinking_effort" not in params
            self.override_updates.append(params["agent_overrides"])
            updated = dict(self.session_overrides)
            for field, value in params["agent_overrides"].items():
                if value is None:
                    updated.pop(field, None)
                else:
                    updated[field] = value
            return {"agent_overrides": updated}
        return await super().rpc(method, params)


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["main", "worker@project-one"])
async def test_thinking_choices_use_effective_connection_ladder(
    address: str,
) -> None:
    server = ModelServer(address=address)
    app = ConversationApp(server, agent_id=address)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        assert app.query_one("#composer", TextArea).text == ""

        await pilot.press("f4")
        await pilot.pause()
        assert isinstance(app.screen, Picker)
        assert "Model openai/gpt-5.2::preferred" in app.screen.heading
        assert "effort high" in app.screen.heading

        await pilot.press("down", "enter")
        await pilot.pause()
        assert isinstance(app.screen, Picker)
        assert server.model_get_requests == ["openai/gpt-5.2::preferred:account-one"]
        assert app.screen.choices == [
            ("minimal", "minimal"),
            ("high · current", "high"),
            ("none", "none"),
        ]

        await pilot.press("escape")
        await pilot.pause()
        assert app.conversation is not None
        assert app.conversation.overrides == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("connection", ["missing", "subscription"])
async def test_connection_without_effort_control_offers_no_levels(connection: str) -> None:
    server = ModelServer()
    server.effective_model = f"openai/gpt-5.2::{connection}:account-one"
    app = ConversationApp(server, agent_id="main")
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("f4")
        await pilot.pause()
        await pilot.press("down", "enter")
        await pilot.pause()

        assert not isinstance(app.screen, Picker)
        assert server.model_get_requests == [server.effective_model]
        assert connection in app.last_notice
        assert app.conversation is not None and not app.conversation.overrides


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", [None, "session-one"])
async def test_model_picker_marks_the_effective_model(session_id: str | None) -> None:
    server = ModelServer()
    server.models.extend(
        [
            {"provider_id": "groq", "model_id": "llama-4", "name": "Llama 4"},
            {"summary": "not a model"},
        ]
    )
    app = ConversationApp(server, agent_id="main", session_id=session_id)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("f4")
        await pilot.pause()
        assert isinstance(app.screen, Picker)

        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, Picker)
        assert server.model_list_requests == 1
        assert app.screen.choices == [
            (f"GPT-5.2 · {server.effective_model} · current", server.effective_model),
            ("GPT-5.2 · openai/gpt-5.2 · automatic connection", "openai/gpt-5.2"),
            ("Claude Sonnet 4 · anthropic/claude-sonnet-4", "anthropic/claude-sonnet-4"),
            ("Llama 4 · groq/llama-4", "groq/llama-4"),
        ]

        await pilot.press("enter")
        await pilot.pause()
        assert app.conversation is not None
        assert app.conversation.overrides == {"model": server.effective_model}
        if session_id:
            assert server.override_updates == [{"model": server.effective_model}]


@pytest.mark.asyncio
@pytest.mark.parametrize("later_choice", [None, "openai/gpt-5.2::other"])
async def test_draft_model_command_replaces_only_the_submitted_choice(
    later_choice: str | None,
) -> None:
    selected = "anthropic/claude-sonnet-4"

    class CommandServer(ModelServer):
        @override
        async def rpc(self, method: str, params: JsonObject | None = None) -> JsonObject:
            if method == "chat.stream":
                assert params is not None and params["content"] == f"/model {selected}"
                self.sent.set()
                await self.release_send.wait()
                self.effective_model = selected
                return {"command_handled": True, "data": {"command": "model", "model": selected}}
            return await super().rpc(method, params)

    server = CommandServer()
    server.release_send.clear()
    app = ConversationApp(server, agent_id="main")
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        view = app.conversation
        assert view is not None
        view.overrides = {"model": "openai/gpt-5.2", "thinking_effort": "minimal"}
        app.query_one("#composer", TextArea).insert("/model claude")
        await pilot.pause()
        await pilot.press("enter")
        await server.sent.wait()
        if later_choice:
            view.overrides["model"] = later_choice
        server.release_send.set()
        await pilot.pause()
        await app.navigation.refresh_scheduled()
        await pilot.pause()
        assert view.session is None
        assert view.overrides.get("model") == later_choice
        assert model_reference(app, view) == (later_choice or selected)
        assert view.overrides["thinking_effort"] == "minimal"


@pytest.mark.asyncio
@pytest.mark.parametrize("pin", ["first:account-one", "preferred:account-two"])
async def test_session_effort_rejects_choices_for_a_previous_pin(pin: str) -> None:
    server = ModelServer(session_overrides={"model": "openai/gpt-5.2::preferred:account-one"})
    app = ConversationApp(server, agent_id="main", session_id="session-one")
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("f4", "down", "enter")
        await pilot.pause()
        assert isinstance(app.screen, Picker) and app.screen.choices[0][1] == "minimal"
        assert app.conversation is not None
        server.session_overrides = {"model": f"openai/gpt-5.2::{pin}"}
        await app.navigation.refresh(app.conversation)
        await pilot.press("enter")
        await pilot.pause()
        assert not server.override_updates
        assert app.conversation.overrides == server.session_overrides


@pytest.mark.asyncio
async def test_session_effort_uses_captured_model_and_keeps_the_confirmed_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_model = "openai/gpt-5.2::preferred:account-one"
    server = ModelServer(
        address="worker@project-one",
        session_overrides={"model": captured_model, "thinking_effort": "high"},
    )
    app = ConversationApp(server, agent_id="worker@project-one", session_id="session-one")
    read_started, release_read = asyncio.Event(), asyncio.Event()
    refresh: asyncio.Task[None] | None = None
    rpc = server.rpc

    async def with_pending_read(method: str, params: JsonObject | None = None) -> JsonObject:
        nonlocal refresh
        if method == "session.set_agent_overrides":
            assert app.conversation is not None
            assert params and params["expected_generation_id"] == "one"
            refresh = asyncio.create_task(app.navigation.refresh(app.conversation))
            await read_started.wait()
        response = await rpc(method, params)
        if method == "session.get" and refresh is not None:
            read_started.set()
            await release_read.wait()
        return response

    monkeypatch.setattr(server, "rpc", with_pending_read)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("f4")
        await pilot.pause()
        assert isinstance(app.screen, Picker)
        assert f"Model {captured_model}" in app.screen.heading
        assert "effort high" in app.screen.heading

        await pilot.press("down", "enter")
        await pilot.pause()
        assert isinstance(app.screen, Picker)
        assert server.model_get_requests == [captured_model]
        assert app.screen.choices[0] == ("minimal", "minimal")

        await pilot.press("enter")
        await pilot.pause()
        assert server.override_updates == [{"thinking_effort": "minimal"}]
        release_read.set()
        assert refresh is not None
        await refresh
        assert app.conversation is not None
        assert app.conversation.overrides == {
            "model": captured_model,
            "thinking_effort": "minimal",
        }
