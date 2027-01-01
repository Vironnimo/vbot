"""Tests for the ``vbot prompt`` commands: block requests, scopes and printed output."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.cli.cli_test_support import FakeRpc, RunCli

AGENT_SCOPE = {"type": "agent", "agent_id": "librarian"}


def test_prompt_list_prints_one_row_per_block_and_the_scopes(rpc: FakeRpc, run_cli: RunCli) -> None:
    text_block = {"owner": "always", "kind": "text", "editable": True, "enabled": True}
    rpc.reply(
        "prompt.list",
        {
            "blocks": [
                {
                    **text_block,
                    "id": "core:tools",
                    "rank": 0,
                    "source": "core",
                    "is_modified": False,
                },
                {
                    **text_block,
                    "id": "user:my-rules",
                    "rank": 1,
                    "source": "user",
                    "is_modified": True,
                },
                {
                    "id": "memory:guidance",
                    "owner": "memory",
                    "kind": "data",
                    "editable": False,
                    "enabled": False,
                    "rank": 2,
                    "source": "memory",
                },
            ],
            "scopes": [{"type": "default", "label": "Default"}],
        },
    )

    code, out, _err = run_cli("prompt", "list")

    assert code == 0
    assert rpc.calls == [("prompt.list", {})]
    assert out.splitlines()[3:] == [
        "- core:tools owner=always kind=text enabled=yes editable=yes source=core modified=no",
        "- user:my-rules owner=always kind=text enabled=yes editable=yes source=user modified=yes",
        "- memory:guidance owner=memory kind=data enabled=no editable=no source=memory modified=-",
    ]
    assert "default" in out


def test_prompt_list_reports_an_empty_block_list(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("prompt.list", {"blocks": [], "scopes": []})

    code, out, _err = run_cli("prompt", "list")

    assert code == 0
    assert out.strip()


def test_prompt_show_prints_only_the_requested_block_in_the_exact_scope(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    expected = {"id": "user:long", "text": "sentinel line\n" * 80, "editable": True}
    rpc.reply("prompt.list", {"blocks": [expected, {"id": "other", "text": "excluded"}]})

    code, out, _err = run_cli("prompt", "show", "user:long", "--scope", "agent:assistant")

    assert code == 0
    assert rpc.calls == [("prompt.list", {"scope": {"type": "agent", "agent_id": "assistant"}})]
    assert json.loads(out) == {"scope": "agent:assistant", **expected}


@pytest.mark.parametrize(
    "command,target,scope",
    [
        ("show", "test", "agent:"),
        ("show", "test", "global"),
        ("preview", "other", "agent:coder"),
        ("preview", "coder@project", "agent:coder"),
    ],
)
def test_invalid_prompt_scope_is_refused_without_suggesting_it_again(
    rpc: FakeRpc, run_cli: RunCli, command: str, target: str, scope: str
) -> None:
    code, out, err = run_cli("prompt", command, target, "--scope", scope, "--json")
    assert code == 2 and rpc.calls == []
    assert json.loads(out)["error"]["code"] == "refused"
    assert f"vbot prompt {command} --help" in err
    assert "--scope" not in err


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-16-be"])
def test_prompt_update_sends_the_file_content_to_the_default_scope(
    rpc: FakeRpc, run_cli: RunCli, tmp_path: Path, encoding: str
) -> None:
    content_file = tmp_path / "tools.txt"
    content = "# Z\u00fcrich\n\u6771\u4eac\n"
    raw = content.replace("\n", "\r\n").encode(encoding)
    content_file.write_bytes((b"\xfe\xff" if encoding == "utf-16-be" else b"") + raw)
    rpc.reply("prompt.update", {"id": "core:tools", "text": content, "is_modified": True})

    code, out, _err = run_cli("prompt", "update", "core:tools", "--file", str(content_file))

    assert code == 0
    assert rpc.calls == [("prompt.update", {"id": "core:tools", "content": content})]
    assert "core:tools" in out


@pytest.mark.parametrize("raw", [b"\xffsecret", b"\xff\xfe\x00", "secret".encode("utf-32")])
def test_prompt_update_refuses_undecodable_content_before_rpc(
    rpc: FakeRpc, run_cli: RunCli, tmp_path: Path, raw: bytes
) -> None:
    content_file = tmp_path / "invalid.txt"
    content_file.write_bytes(raw)

    code, out, err = run_cli("prompt", "update", "core:tools", "--file", str(content_file))

    assert code == 2
    assert rpc.calls == []
    assert "UTF-8" in out + err and "UTF-16" in out + err
    assert "secret" not in out + err


def test_prompt_reset_restores_the_block(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("prompt.reset", {"id": "core:skills", "text": "# Skills", "is_modified": False})

    code, out, _err = run_cli("prompt", "reset", "core:skills")

    assert code == 0
    assert rpc.calls == [("prompt.reset", {"id": "core:skills"})]
    assert "core:skills" in out


def test_prompt_preview_prints_the_token_estimate_and_the_rendered_text(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    rpc.reply("prompt.preview", {"text": "System for coder", "tokens": 12, "estimated": True})

    code, out, _err = run_cli("prompt", "preview", "coder")

    assert code == 0
    assert rpc.calls == [("prompt.preview", {"agent_id": "coder"})]
    assert "12" in out and "estimated=yes" in out
    assert out.rstrip().endswith("System for coder")
    for raw, scope in (
        ("default", {"type": "default"}),
        ("agent:coder", {"type": "agent", "agent_id": "coder"}),
    ):
        code, _, _ = run_cli("prompt", "preview", "coder", "--scope", raw, "--json")
        assert code == 0 and rpc.calls[-1] == (
            "prompt.preview",
            {"agent_id": "coder", "scope": scope},
        )


def test_prompt_preview_preserves_requested_tool_schemas_and_block_origins(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    tools = [{"definition": {"name": "find", "parameters": {"enum": ["needle"]}}, "tokens": 7}]
    blocks = [{"id": "ext:test", "owner": "example", "text": "System", "included": True}]
    result = {"text": "System", "tools": tools, "blocks": blocks}
    rpc.reply("prompt.preview", result)
    args = ("prompt", "preview", "coder", "--include-tools", "--include-blocks")

    code, out, _ = run_cli(*args)
    assert code == 0 and "needle" in out and "ext:test" in out and "example" in out
    assert rpc.params("prompt.preview") == {
        "agent_id": "coder",
        "include_tools": True,
        "include_blocks": True,
    }
    code, out, _ = run_cli(*args, "--json")
    assert code == 0 and json.loads(out)["result"] == result


def test_prompt_agent_scope_mutations_send_the_scope_object(rpc: FakeRpc, run_cli: RunCli) -> None:
    created = {
        "id": "user:catalog-rules",
        "owner": "always",
        "kind": "text",
        "enabled": True,
        "editable": True,
        "source": "user",
        "is_modified": True,
    }
    rpc.reply("prompt.create_block", created)
    rpc.reply(
        "prompt.set_layout",
        {"layout": [{"id": "user:catalog-rules", "enabled": True, "source": "user"}]},
    )
    rpc.reply("prompt.remove_block", {"id": "user:catalog-rules"})
    scope = ("--scope", "agent:librarian")

    content = ("--content", "Keep the index current.", "--position", "0")
    layout_json = ("--layout-json", '[{"id": "user:catalog-rules", "enabled": true}]')

    create = run_cli("prompt", "create", "catalog-rules", *content, *scope)
    layout = run_cli("prompt", "set-layout", *layout_json, *scope)
    remove = run_cli("prompt", "remove", "user:catalog-rules", *scope)

    assert [code for code, _out, _err in (create, layout, remove)] == [0, 0, 0]
    assert "user:catalog-rules" in create[1]
    assert "agent:librarian" in layout[1]
    assert "user:catalog-rules" in remove[1]
    assert rpc.params("prompt.create_block") == {
        "slug": "catalog-rules",
        "scope": AGENT_SCOPE,
        "content": "Keep the index current.",
        "position": 0,
    }
    assert rpc.params("prompt.set_layout")["scope"] == AGENT_SCOPE
    assert rpc.params("prompt.remove_block")["scope"] == AGENT_SCOPE


def test_prompt_set_layout_rejects_a_layout_that_is_not_an_array(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        run_cli("prompt", "set-layout", "--layout-json", '{"id":"core:tools"}')

    assert exc_info.value.code == 2
    assert rpc.calls == []
