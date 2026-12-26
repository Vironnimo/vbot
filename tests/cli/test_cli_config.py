"""Tests for the ``vbot config`` commands: public Settings path requests and output."""

from __future__ import annotations

import io
import json
import sys
from typing import Any

import pytest

from tests.cli.cli_test_support import FakeRpc, RunCli

PROVIDER_CATALOG_ROW = {
    "path": "web_search.provider",
    "type": "string",
    "application": "live",
    "value": "brave",
    "source": "default",
}


@pytest.mark.parametrize(
    ("argv", "method", "settings", "expected"),
    [
        pytest.param(
            ("config", "raw"),
            "settings.get_raw",
            {"server_port": 8420},
            '{\n  "server_port": 8420\n}',
            id="raw",
        ),
        pytest.param(
            ("config", "effective"),
            "settings.values",
            {"web_search": {"provider": "brave"}},
            '{\n  "web_search": {\n    "provider": "brave"\n  }\n}',
            id="effective",
        ),
    ],
)
def test_config_raw_and_effective_print_the_settings_document(
    rpc: FakeRpc,
    run_cli: RunCli,
    argv: tuple[str, ...],
    method: str,
    settings: dict[str, Any],
    expected: str,
) -> None:
    rpc.reply(method, {"settings": settings})

    code, out, _err = run_cli(*argv)

    assert code == 0
    assert rpc.calls == [(method, {})]
    assert out.rstrip("\n") == expected


@pytest.mark.parametrize(
    ("argv", "params"),
    [
        pytest.param(("config", "list", "web_search"), {"prefix": "web_search"}, id="prefix"),
        pytest.param(("config", "list"), {}, id="all-paths"),
    ],
)
def test_config_list_prints_one_row_per_catalog_entry(
    rpc: FakeRpc, run_cli: RunCli, argv: tuple[str, ...], params: dict[str, str]
) -> None:
    rpc.reply("settings.catalog", {"settings": [PROVIDER_CATALOG_ROW]})

    code, out, _err = run_cli(*argv)

    assert code == 0
    assert rpc.calls == [("settings.catalog", params)]
    assert out.splitlines() == ['web_search.provider = "brave" (string, live, source=default)']


def test_config_get_prints_the_effective_json_value(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("settings.get_path", {"setting": {"path": "server.port", "value": 8420}})

    code, out, _err = run_cli("config", "get", "server.port")

    assert code == 0
    assert rpc.calls == [("settings.get_path", {"path": "server.port"})]
    assert out.splitlines() == ["8420"]


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(("config", "describe", "web_search.provider"), id="describe"),
        pytest.param(("config", "get", "web_search.provider", "--details"), id="get-details"),
    ],
)
def test_config_describe_prints_source_default_and_lifecycle(
    rpc: FakeRpc, run_cli: RunCli, argv: tuple[str, ...]
) -> None:
    rpc.reply(
        "settings.get_path",
        {
            "setting": {
                "path": "web_search.provider",
                "value": "searxng",
                "configured": True,
                "configured_value": "searxng",
                "source": "configured",
                "default": "brave",
                "type": "string",
                "allowed_values": ["brave", "duckduckgo", "searxng", "tavily"],
                "nullable": False,
                "unsettable": True,
                "application": "live",
                "restart_required": False,
                "description": "Provider used by web_search.\nNext: injected\x1b[2J",
            }
        },
    )

    code, out, _err = run_cli(*argv)

    assert code == 0
    assert rpc.calls == [
        ("settings.get_path", {"path": "web_search.provider", "allow_missing": True})
    ]
    for text in (
        "value: searxng",
        "source: configured",
        "default: brave",
        "application: live",
        "restart_required: false",
    ):
        assert text in out
    assert "\nNext:" not in out and "\x1b" not in out
    assert r"\nNext: injected\x1b[2J" in out


def test_config_set_sends_one_atomic_patch_and_prints_the_applied_change(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    rpc.reply(
        "settings.patch",
        {
            "changed": ["web_search.provider"],
            "changes": [
                {
                    "path": "web_search.provider",
                    "value": "searxng",
                    "configured": True,
                    "configured_value": "searxng",
                    "application": "live",
                }
            ],
            "restart_required": False,
        },
    )

    code, out, _err = run_cli("config", "set", "web_search.provider", "searxng")

    assert code == 0
    assert rpc.calls == [
        (
            "settings.patch",
            {"operations": [{"op": "set", "path": "web_search.provider", "value": "searxng"}]},
        )
    ]
    for text in ('web_search.provider = "searxng"', "application: live", "restart_required: no"):
        assert text in out


def test_config_set_of_the_default_permission_rules_says_how_they_were_saved(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    path = "defaults.agent.permission_rules"
    saved = {"deny": ["Shell(git push *)"]}
    rpc.reply(
        "settings.patch",
        {
            "changed": [path],
            "changes": [{"path": path, "value": saved, "application": "live"}],
            "restart_required": False,
        },
    )
    note = "Bash(git push:*) was saved as Shell(git push *)."
    rpc.reply("permissions.validate", {"notes": [note]})

    code, out, _err = run_cli("config", "set", path, '{"deny":["Bash(git push:*)"]}')

    assert code == 0
    # The shared default stands alone: it is checked without an Agent.
    assert rpc.calls[1] == (
        "permissions.validate",
        {"permission_rules": {"deny": ["Bash(git push:*)"]}},
    )
    lines = out.splitlines()
    assert lines[lines.index(f"updated: {path} = {json.dumps(saved)}") + 1] == f"Note: {note}"


@pytest.mark.parametrize(
    ("stdin", "operations"),
    [
        pytest.param(
            '\ufeff["C:/skills with spaces/ä"]\r\n',
            [{"op": "set", "path": "skills.directories", "value": ["C:/skills with spaces/ä"]}],
            id="json-value-without-shell-quoting",
        ),
        pytest.param("{broken", None, id="invalid-json-never-posts"),
        pytest.param("[NaN]", None, id="non-json-number"),
        pytest.param("[1e400]", None, id="number-overflows"),
        pytest.param(r'["\ud800"]', None, id="unpaired-surrogate"),
        pytest.param(r'[{"key":1,"k\u0065y":2}]', None, id="duplicate-key"),
    ],
)
def test_config_set_reads_the_json_value_from_stdin(
    rpc: FakeRpc,
    run_cli: RunCli,
    monkeypatch: pytest.MonkeyPatch,
    stdin: str,
    operations: list[dict[str, Any]] | None,
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    rpc.reply("settings.patch", {"changed": [], "changes": [], "restart_required": False})

    code, _out, _err = run_cli("config", "set", "skills.directories", "--stdin")

    if operations is None:
        assert code == 2
        assert rpc.calls == []
    else:
        assert code == 0
        assert rpc.calls == [("settings.patch", {"operations": operations})]


def test_config_patch_coerces_json_values_and_reports_a_pending_restart(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    rpc.reply(
        "settings.patch",
        {
            "changed": ["server.port", "defaults.agent.temperature", "compaction.trigger.tokens"],
            "changes": [
                {
                    "path": "server.port",
                    "value": 8420,
                    "configured": True,
                    "configured_value": 9000,
                    "pending_value": 9000,
                    "application": "restart",
                },
                {"path": "defaults.agent.temperature", "value": None, "application": "live"},
                {"path": "compaction.trigger.tokens", "application": "live"},
            ],
            "restart_required": True,
        },
    )

    code, out, err = run_cli(
        "config", "patch",
        "--set", "server.port", "9000",
        "--set", "debug.enabled", "true",
        "--set", "web_search.searxng", '{"a":1}',
        "--set", "web_search.searxng.base_url", "https://search.example",
        "--unset", "defaults.agent.temperature",
        "--unset", "compaction.trigger.tokens",
    )  # fmt: skip

    assert code == 0
    assert rpc.params("settings.patch") == {
        "operations": [
            {"op": "set", "path": "server.port", "value": 9000},
            {"op": "set", "path": "debug.enabled", "value": True},
            {"op": "set", "path": "web_search.searxng", "value": {"a": 1}},
            {"op": "set", "path": "web_search.searxng.base_url", "value": "https://search.example"},
            {"op": "unset", "path": "defaults.agent.temperature"},
            {"op": "unset", "path": "compaction.trigger.tokens"},
        ]
    }
    for text in ("pending: 9000", "application: restart", "restart_required: yes"):
        assert text in out
    assert "updated: defaults.agent.temperature = null" in out.splitlines()
    assert "updated: compaction.trigger.tokens" in out.splitlines()
    assert "Settings saved; restart required for pending values" in err


def test_config_unset_sends_an_unset_patch(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("settings.patch", {"changed": [], "changes": [], "restart_required": False})

    code, _out, _err = run_cli("config", "unset", "defaults.agent.temperature")

    assert code == 0
    assert rpc.calls == [
        ("settings.patch", {"operations": [{"op": "unset", "path": "defaults.agent.temperature"}]})
    ]


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(("set", "defaults.agent.temperature", "Infinity"), id="non-finite-value"),
        pytest.param(
            (
                "set",
                'extensions.config["demo"]["state"]',
                '{"format_version":1,"format_version":2}',
            ),
            id="duplicate-root-version",
        ),
        pytest.param(
            (
                "patch",
                "--set",
                "debug.enabled",
                "true",
                "--set",
                "defaults.agent.permission_rules",
                '{"deny":["Shell(*)"],"deny":[]}',
            ),
            id="duplicate-rule-field",
        ),
    ],
)
def test_config_refuses_invalid_json_values_before_sending_any_change(
    rpc: FakeRpc, run_cli: RunCli, argv: tuple[str, ...]
) -> None:
    code, _out, _err = run_cli("config", *argv)

    assert code == 2
    assert rpc.calls == []


def test_config_patch_without_operations_sends_nothing(rpc: FakeRpc, run_cli: RunCli) -> None:
    code, out, _err = run_cli("config", "patch")

    assert code == 2
    assert "at least one --set or --unset" in out
    assert rpc.calls == []


@pytest.mark.parametrize(
    ("argv", "method", "failure", "shown"),
    [
        pytest.param(
            ("config", "raw"),
            "settings.get_raw",
            ("internal_error", "boom"),
            "internal_error: boom",
            id="server-error",
        ),
        pytest.param(
            ("config", "set", "debug.enabled", "true"),
            "settings.patch",
            None,
            "RPC result missing settings patch result",
            id="malformed-patch-result",
        ),
        pytest.param(
            ("config", "raw"),
            "settings.get_raw",
            None,
            "missing Settings document",
            id="missing-raw-document",
        ),
        pytest.param(
            ("config", "effective"),
            "settings.values",
            None,
            "missing Settings document",
            id="missing-effective-document",
        ),
    ],
)
def test_config_reports_a_failed_request(
    rpc: FakeRpc,
    run_cli: RunCli,
    argv: tuple[str, ...],
    method: str,
    failure: tuple[str, str] | None,
    shown: str,
) -> None:
    if failure is None:
        rpc.reply(method, {})
    else:
        rpc.fail(method, *failure, status=500)

    code, out, _err = run_cli(*argv)

    assert code == 1
    assert shown in out
