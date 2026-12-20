"""Tests for the ``vbot tool`` catalog command."""

from __future__ import annotations

from tests.cli.cli_test_support import FakeRpc, RunCli


def test_tool_list_prints_each_public_tool(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply(
        "tool.list",
        {
            "tools": [
                {"name": "read_file", "description": "Read a file"},
                {"name": "edit_file", "description": "Edit a file", "ready": True},
                {"name": "classify", "description": "Classify text", "ready": False},
            ]
        },
    )

    code, out, _err = run_cli("tool", "list")

    assert code == 0
    assert rpc.calls == [("tool.list", {})]
    assert out.splitlines()[1:3] == ["- read_file  Read a file", "- edit_file  Edit a file"]
    assert "classify (waiting)" in out and "tool show classify" in out
    code, detail, _ = run_cli("tool", "show", "edit_file")
    assert code == 0 and '"name": "edit_file"' in detail and "read_file" not in detail
    assert run_cli("tool", "show", "missing")[0] == 1


def test_tool_list_fails_on_a_malformed_result(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("tool.list", {})

    code, _out, err = run_cli("tool", "list")

    assert code == 1
    assert err.strip()
