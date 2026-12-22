"""Tests for the ``vbot model`` commands: catalog filters, refresh requests and output."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from cli import model_management
from cli._recovery import format_command, target_options
from cli.server_management import ServerInstance
from tests.cli.cli_test_support import FakeRpc, RunCli


def test_model_list_prints_one_row_per_model(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply(
        "model.list",
        {
            "models": [
                {"id": "openai/gpt-4o", "name": "GPT-4o", "context_window": 128000},
                {"id": "anthropic/claude-sonnet-4", "name": "Claude Sonnet 4"},
            ]
        },
    )

    code, out, _err = run_cli("model", "list", "--sort", "name")

    assert code == 0
    assert rpc.calls == [("model.list", {"sort": "name"})]
    assert out.splitlines()[1:] == [
        "- id: openai/gpt-4o  name: GPT-4o  context_window: 128000",
        # An unknown context window is shown as such, never guessed.
        "- id: anthropic/claude-sonnet-4  name: Claude Sonnet 4  context_window: ?",
    ]


@pytest.mark.parametrize("query", ["x" * 11_000, "one\nNext: injected"], ids=["large", "multiline"])
def test_model_page_continues_without_echoing_an_unsafe_filter(rpc, run_cli, query):
    rpc.reply("model.list", {"models": [{"id": "first"}, {"id": "second"}]})
    args = ("model", "list", "--sort", "name", "--query", query, "--limit", "1")
    code, page, _ = run_cli(*args)
    assert code == 0 and "id: first" in page and query not in page and len(page) <= 10_000
    token = page.splitlines()[-1].removeprefix("Continue this command with --cursor ")
    assert token.startswith("v1.")
    code, following, _ = run_cli(*args, "--cursor", token)
    assert code == 0 and "id: second" in following


def test_model_list_sends_the_filters_and_prints_effective_window_and_capabilities(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    rpc.reply(
        "model.list",
        {
            "models": [
                {
                    "id": "ollama/qwen3",
                    "name": "Qwen 3",
                    "context_window": 262144,
                    "effective_context_window": 32768,
                    "reachable": False,
                    "capabilities": {
                        "vision": False,
                        "tools": True,
                        "json_mode": False,
                        "reasoning": {"supported": True},
                        "task_types": ["chat", "text_output"],
                    },
                }
            ]
        },
    )

    code, out, _err = run_cli(
        "model", "list",
        "--provider", "openai",
        "--capability", "tools",
        "--capability", "reasoning",
        "--task", "chat",
        "--input-modality", "text",
        "--output-modality", "text",
        "--min-context-window", "128000",
        "--query", "Claude",
        "--search", "opus",
    )  # fmt: skip

    assert code == 0
    assert rpc.calls == [
        (
            "model.list",
            {
                "provider_id": "openai",
                "capabilities": ["tools", "reasoning"],
                "tasks": ["chat"],
                "input_modalities": ["text"],
                "output_modalities": ["text"],
                "min_context_window": 128000,
                "include_connection_matches": True,
                "query": ["Claude", "opus"],
                "sort": "usage",
            },
        )
    ]
    assert out.splitlines()[1:] == [
        "- id: ollama/qwen3  name: Qwen 3  context_window: 32768  reachable: no  "
        "capabilities: tools,reasoning  tasks: chat,text_output"
    ]


@pytest.mark.parametrize("available", [True, False])
def test_model_list_groups_models_by_usage(rpc: FakeRpc, run_cli: RunCli, available: bool) -> None:
    def model(model_id: str, group: str, preferred: str | None = None, **usage: Any) -> Any:
        return {
            "id": model_id,
            "preferred_id": preferred or model_id,
            "name": model_id,
            "context_window": 128000,
            "usage": {"group": group, "calls": 0, **usage},
        }

    used = model(
        "opencode-go/deepseek-v4.1-flash",
        "used",
        "opencode-go/deepseek-v4.1-flash::plan",
        calls=40,
        routes=[{"connection_id": "plan", "calls": 38}, {"connection_id": "api-key", "calls": 2}],
    )
    rpc.reply(
        "model.list",
        {
            "models": [
                used,
                model("opencode-go/glm-5.3", "provider_used", "opencode-go/glm-5.3::plan"),
                model("deepseek/deepseek-v4.1-flash", "other"),
            ],
            "sort": "usage",
            "usage_days": 30,
        }
        if available
        else {"models": [used], "sort": "name", "usage_unavailable": True},
    )

    code, out, _err = run_cli("model", "list", "--query", "deepseek flash")

    assert code == 0
    assert rpc.calls == [("model.list", {"query": ["deepseek flash"], "sort": "usage"})]
    lines = out.splitlines()
    if not available:
        assert lines[0].startswith("Note: Usage could not be read")
        return
    assert lines[0] == "3 usable Models, ordered by use in the last 30 days."
    assert lines[1].startswith("Note: An id ending in ::<connection>")
    assert lines[2:] == [
        "Used in the last 30 days, most requests first:",
        "- id: opencode-go/deepseek-v4.1-flash::plan  name: opencode-go/deepseek-v4.1-flash  "
        "context_window: 128000  requests: 40 (plan 38, api-key 2)",
        "Not used in that time, from the Providers used:",
        "- id: opencode-go/glm-5.3::plan  name: opencode-go/glm-5.3  context_window: 128000",
        "Other Models:",
        "- id: deepseek/deepseek-v4.1-flash  name: deepseek/deepseek-v4.1-flash  "
        "context_window: 128000",
    ]


def test_model_list_pages_explicit_matches_without_changing_model_usage(
    rpc: FakeRpc,
    run_cli: RunCli,
) -> None:
    rows = [
        {
            "id": "p/chat",
            "name": "Chat",
            "preferred_id": "p/chat::plan",
            "matched_id": f"p/chat::{connection}",
            "connection_label": label,
            "effective_context_window": 1050000,
            "usage": {
                "group": "used",
                "calls": 8,
                "routes": [{"connection_id": "plan", "calls": 8}],
            },
        }
        for connection, label in (("api-key", "API Key"), ("team", "Team"))
    ]
    rpc.reply("model.list", {"models": rows, "sort": "usage", "usage_days": 30})
    args = ("model", "list", "--min-context-window", "500000", "--limit", "1")
    code, out, _ = run_cli(*args)
    assert code == 0
    assert rpc.params("model.list")["include_connection_matches"] is True
    assert "1 usable Model" in out
    assert "Use the full id" in out and "keeps requests" not in out
    assert "id: p/chat::api-key  alternative connection: API Key" in out
    assert "model requests: 8 (plan 8)" in out
    assert "id: p/chat::team" not in out
    code, out, _ = run_cli(*args, "--json")
    first = json.loads(out)["result"]
    assert code == 0 and first["page"]["total"] == 2 and first["models"] == rows[:1]
    code, out, _ = run_cli(*args, "--json", "--cursor", first["page"]["next_cursor"])
    assert code == 0 and json.loads(out)["result"]["models"] == rows[1:]


def test_model_list_reports_an_empty_catalog(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("model.list", {"models": []})

    code, out, _err = run_cli("model", "list")

    assert code == 0
    assert out.strip()


def test_model_list_reports_a_server_error(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.fail("model.list", "internal_error", "refresh failed", status=500)

    code, out, _err = run_cli("model", "list")

    assert code == 1
    assert "internal_error: refresh failed" in out


def test_model_show_prints_the_complete_model_data(rpc: FakeRpc, run_cli: RunCli) -> None:
    model = {
        "id": "openrouter/microsoft/mai-voice-2",
        "capabilities": {
            "supported_voices": ["Harper", "Klaus", "Soleil", "Valeria"],
            "task_types": ["text_to_speech"],
        },
        "metadata": {"source": "openrouter"},
    }
    rpc.reply("model.get", {"model": model})

    code, out, _err = run_cli("model", "show", "openrouter/microsoft/mai-voice-2")

    assert code == 0
    assert rpc.calls == [("model.get", {"model": "openrouter/microsoft/mai-voice-2"})]
    assert json.loads(out) == model


@pytest.mark.parametrize(
    ("provider", "params", "result", "shown"),
    [
        pytest.param(
            (), {}, {"refreshed_count": 2, "model_count": 50}, ["2", "50"], id="all-providers"
        ),
        pytest.param(
            ("openai",),
            {"provider_id": "openai"},
            {"provider_id": "openai"},
            ["openai"],
            id="one-provider",
        ),
    ],
)
def test_model_refresh_refreshes_the_model_database(
    rpc: FakeRpc,
    run_cli: RunCli,
    provider: tuple[str, ...],
    params: dict[str, str],
    result: dict[str, Any],
    shown: list[str],
) -> None:
    count = 1 if provider else 2
    rpc.reply("model.refresh_db", {**result, "invalid_entry_count": count})

    code, out, _err = run_cli("model", "refresh", *provider)

    assert code == 0
    assert rpc.calls == [("model.refresh_db", params)]
    for text in shown:
        assert text in out
    code, payload, _ = run_cli("model", "refresh", *provider, "--json")
    report = json.loads(payload)
    assert code == 0 and report["result"]["invalid_entry_count"] == count
    assert report["warnings"][0] in out and str(count) in report["warnings"][0]


@pytest.mark.parametrize(
    ("arguments", "params", "forgotten", "shown"),
    [
        pytest.param(
            ("openai/gpt-5.2", "--connection", "oauth"),
            {"model": "openai/gpt-5.2", "connection": "oauth"},
            1,
            "forgot learned wire facts of 1 Model target(s) for openai/gpt-5.2 on oauth",
            id="one-model-on-one-connection",
        ),
        pytest.param(
            ("openai",),
            {"model": "openai"},
            0,
            "no learned wire facts for openai",
            id="whole-provider",
        ),
    ],
)
def test_model_forget_wire_facts(
    rpc: FakeRpc,
    run_cli: RunCli,
    arguments: tuple[str, ...],
    params: dict[str, str],
    forgotten: int,
    shown: str,
) -> None:
    rpc.reply("model.forget_wire_facts", {"forgotten": forgotten})

    code, out, _err = run_cli("model", "forget-wire-facts", *arguments)

    assert code == 0
    assert rpc.calls == [("model.forget_wire_facts", params)]
    assert out.splitlines() == [shown]


@pytest.mark.parametrize("selected", [(), ("openrouter",)])
def test_model_refresh_fails_and_names_the_providers_it_skipped(
    rpc: FakeRpc, run_cli: RunCli, instance: ServerInstance, selected: tuple[str, ...]
) -> None:
    failed = ["openrouter:api-key", "openrouter:second"]
    rpc.reply(
        "model.refresh_db",
        {
            "refreshed_count": 1,
            "model_count": 25,
            "errors": [
                {
                    "provider_id": "openrouter",
                    "connection_id": connection,
                    "error": "503 upstream down",
                }
                for connection in failed
            ],
        },
    )
    options = target_options(instance)
    code, out, _err = run_cli("model", "refresh", *selected)
    assert code == 1 and "25" in out
    for connection in failed:
        assert format_command(("vbot", "provider", "status", connection, *options)) in out
    assert format_command(("vbot", "model", "refresh", *selected, *options)) in out
    code, payload, _ = run_cli("model", "refresh", *selected, "--json")
    assert code == 1 and json.loads(payload)["error"]["message"] == out.strip()


def test_model_favorites_change_one_model_across_connections(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("model.favorites", {"models": ["fake/old"]})
    rpc.reply("model.set_favorite", {"models": ["fake/old", "fake/chat"]})
    rpc.reply("model.set_favorite", {"models": ["fake/old"]})
    assert "fake/old" in run_cli("model", "favorite", "list")[1]
    for action in ("add", "remove"):
        code, out, _ = run_cli("model", "favorite", action, "fake/chat::subscription")
        assert code == 0 and "fake/chat" in out
    assert rpc.calls == [
        ("model.favorites", {}),
        ("model.set_favorite", {"model": "fake/chat", "favorite": True}),
        ("model.set_favorite", {"model": "fake/chat", "favorite": False}),
    ]


def test_model_refresh_can_target_the_expected_system_database(
    rpc: FakeRpc, instance: ServerInstance, tmp_path: Path
) -> None:
    # The system target has no CLI option; the model DB refresh developer script uses it.
    resources_dir = tmp_path / "checkout" / "resources"
    rpc.reply("model.refresh_db", {"provider_id": "openai"})

    result = model_management.model_refresh(
        instance, provider_id="openai", target="system", expected_resources_dir=resources_dir
    )

    assert result.ok is True
    assert rpc.calls == [
        (
            "model.refresh_db",
            {
                "provider_id": "openai",
                "target": "system",
                "expected_resources_dir": str(resources_dir.resolve()),
            },
        )
    ]
