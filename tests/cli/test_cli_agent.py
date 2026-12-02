"""Tests for the ``vbot agent`` commands: option mapping, RPC requests and output."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from cli import main as cli_main
from cli._server_target import ServerInstance
from tests.cli.cli_test_support import FakeRpc, RunCli


def agent_payload(agent_id: str = "coder") -> dict[str, Any]:
    return {
        "id": agent_id,
        "name": "Coder",
        "description": "Implements focused code changes",
        "model": "openai/gpt-5.2",
        "fallback_models": ["anthropic/claude-sonnet-4"],
        "workspace": "C:/data/workspace-coder",
        "root_project_id": "vbot",
        "temperature": 0.4,
        "thinking_effort": "high",
        "memory_prompt_mode": "agent_user",
        "project_memory_enabled": True,
        "custom_system_prompt_enabled": False,
        "librarian_enabled": True,
        "tool_access": {"mode": "all"},
        "tool_loading": {"on_demand": True, "always_loaded": ["read"]},
        "config": {
            "tool_loading": {"always_loaded": ["read"]},
            "permission_rules": {"deny": ["Read(.env)"]},
        },
        "permission_rules": {"read": "work_area", "write": "work_area", "deny": ["Read(.env)"]},
        "permission_rules_default": {"read": "work_area", "write": "work_area"},
        "allowed_skills": ["debugging"],
        "excluded_skills": ["pdf"],
        "current_session_id": "session-one",
        "context_window": 256000,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-02T00:00:00+00:00",
    }


def test_agent_list_prints_one_row_per_agent(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("agent.list", {"agents": [agent_payload("writer"), agent_payload()]})

    code, out, _err = run_cli("agent", "list")

    assert code == 0
    assert rpc.calls == [("agent.list", {})]
    row = (
        "name=Coder model=openai/gpt-5.2 fallback_models=anthropic/claude-sonnet-4 "
        "temperature=0.4 top_p=- thinking_effort=high current_session_id=session-one "
        "context_window=256000"
    )
    assert out.splitlines()[1:] == [f"- id=writer {row}", f"- id=coder {row}"]


def test_soul_edit_uses_the_read_revision_and_preserves_text(
    rpc: FakeRpc,
    run_cli: RunCli,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draft = "Prüfe résumé.\r\n\n  "
    document = {
        "path": "/coder/SOUL.md",
        "content": "",
        "revision": "",
        "prompt_limit_bytes": 65536,
    }
    incarnation = "2026-10-01T00:00:00.000001Z"
    rpc.reply("agent.soul.get", {**document, "incarnation": incarnation})
    code, out, _ = run_cli("agent", "soul", "get", "coder", "--json")
    assert code == 0
    original = json.loads(out)["result"]
    token = original["revision"]
    assert token and original == {"agent_id": "coder", **document, "revision": token}

    source = tmp_path / "draft.md"
    source.write_bytes(draft.encode("utf-16"))
    saved = document | {"content": draft, "revision": "saved"}
    rpc.reply("agent.soul.set", saved)
    rpc.fail("agent.soul.set", "soul_conflict", "another editor changed the file")
    code, out, _ = run_cli(
        "agent", "soul", "set", "coder", "--revision", token, "--file", str(source), "--json"
    )
    assert code == 0
    result = json.loads(out)["result"]
    assert token != result["revision"]
    assert result == {"agent_id": "coder", **saved, "revision": result["revision"]}

    monkeypatch.setattr(sys, "stdin", io.StringIO("\n"))
    code, out, err = run_cli("agent", "soul", "set", "coder", "--revision", token, "--stdin")
    assert code == 1
    assert "soul_conflict" in out and "vbot agent soul get coder --host" in err
    assert rpc.calls == [
        ("agent.soul.get", {"id": "coder"}),
        (
            "agent.soul.set",
            {"id": "coder", "content": draft, "revision": "", "expected_incarnation": incarnation},
        ),
        (
            "agent.soul.set",
            {"id": "coder", "content": "\n", "revision": "", "expected_incarnation": incarnation},
        ),
    ]

    # A token belongs to the read Agent. Neither a different id nor a bare file
    # hash supplies the binding needed for an edit.
    for target, value in (("other", token), ("coder", "f" * 64)):
        code, _, _ = run_cli(
            "agent", "soul", "set", target, "--revision", value, "--file", str(source)
        )
        assert code == 2
    assert len(rpc.calls) == 3


def test_soul_get_refuses_an_unbound_revision_from_an_older_server(
    rpc: FakeRpc,
    run_cli: RunCli,
) -> None:
    rpc.reply(
        "agent.soul.get",
        {
            "content": "old",
            "revision": "hash",
            "path": "/agent/SOUL.md",
            "prompt_limit_bytes": 65536,
        },
    )
    code, out, _ = run_cli("agent", "soul", "get", "coder", "--json")
    assert code == 1 and "Update" in json.loads(out)["error"]["message"]
    assert "result" not in json.loads(out)


@pytest.mark.parametrize("bound", [True, False])
def test_run_refuses_operator_soul_access_before_file_review_or_rpc(
    bound: bool,
    instance: ServerInstance,
    rpc: FakeRpc,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if bound:
        monkeypatch.delenv("VBOT_RUN_AGENT_ID", raising=False)
    else:
        monkeypatch.setenv("VBOT_RUN_AGENT_ID", "worker")
    for operation in [["get", "other"], ["set", "other", "--file", "missing", "--revision=base"]]:
        code = cli_main.run(
            ["agent", "soul", *operation, "--json"],
            app_instance=instance if bound else None,
            check_app_command=lambda _: pytest.fail("Run requested a file review"),
            resolve=lambda **_: pytest.fail("Run resolved an operator target"),
        )
        assert code == 2
        assert "Workspace" in json.loads(capsys.readouterr().out)["error"]["message"]
    assert rpc.calls == []


def test_agent_show_prints_every_agent_field(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("agent.get", agent_payload())
    rpc.reply("agent.get", agent_payload("librarian") | {"builtin": "librarian"})

    code, out, _err = run_cli("agent", "show", "coder")

    assert code == 0
    assert rpc.calls == [("agent.get", {"id": "coder"})]
    assert out.splitlines()[1:] == [
        "id: coder",
        "name: Coder",
        "description: Implements focused code changes",
        "model: openai/gpt-5.2",
        "fallback_models: anthropic/claude-sonnet-4",
        "workspace: C:/data/workspace-coder",
        "default_project: vbot",
        "temperature: 0.4",
        "top_p: -",
        "thinking_effort: high",
        "memory_prompt_mode: agent_user",
        "project_memory_enabled: yes",
        "custom_system_prompt_enabled: no",
        "librarian_enabled: yes",
        'tool_access: {"mode":"all"}',
        'tool_loading: {"always_loaded":["read"],"on_demand":true}',
        'tool_loading_own: {"always_loaded":["read"]}',
        "permissions: work-dir (own rules over the shared default)",
        'permission_rules: {"deny":["Read(.env)"],"read":"work_area","write":"work_area"}',
        'permission_rules_own: {"deny":["Read(.env)"]}',
        'permission_rules_default: {"read":"work_area","write":"work_area"}',
        "allowed_skills: debugging",
        "excluded_skills: pdf",
        "current_session_id: session-one",
        "context_window: 256000",
        "created_at: 2026-01-01T00:00:00+00:00",
        "updated_at: 2026-01-02T00:00:00+00:00",
    ]

    # The built-in Librarian says what it is and what can change.
    code, out, _err = run_cli("agent", "show", "librarian")

    assert out.splitlines()[1:4] == [
        "id: librarian",
        "name: Coder",
        "builtin: librarian (curates the skills of your other agents; only model, "
        "fallback_models, temperature, top_p and thinking_effort can change)",
    ]


@pytest.mark.parametrize(
    ("placement", "display"),
    [
        ({"kind": "helper"}, "helper"),
        ({"kind": "private", "owner_id": "researcher"}, "private (owner: researcher)"),
        (
            {"kind": "private", "owner_id": "researcher", "orphaned": True},
            "private (owner: researcher, owner missing)",
        ),
    ],
)
def test_agent_reads_expose_hidden_placement(
    rpc: FakeRpc, run_cli: RunCli, placement: dict[str, Any], display: str
) -> None:
    payload = agent_payload() | {"placement": placement}
    rpc.reply("agent.get", payload)
    rpc.reply("agent.list", {"agents": [payload]})
    code, out, _err = run_cli("agent", "show", "coder")
    assert code == 0
    assert f"placement: {display}" in out.splitlines()
    code, out, _err = run_cli("agent", "list")
    assert code == 0
    assert f"placement={display}" in out


def test_agent_create_sends_the_given_fields(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("agent.create", {"id": "writer"})
    note = "Bash(git push:*) was saved as Shell(git push *)."
    rpc.reply("permissions.validate", {"notes": [note]})

    code, out, _err = run_cli(
        "agent", "create", "writer", "Writer",
        "--description", "Drafts texts",
        "--placement", "private", "--owner", "researcher",
        "--project-memory", "false",
        "--model", "openai/gpt-5.2",
        "--tool-access-mode", "selected",
        "--tool-allow", "read_file",
        "--allowed-skills", "debugging",
        "--permissions", "work-dir-read-only",
        "--deny-rule", "Bash(git push:*)",
    )  # fmt: skip

    assert code == 0
    rules = {"read": "work_area", "write": "scratch", "deny": ["Bash(git push:*)"]}
    # A new agent has no rules to keep, so nothing is read first; the saved rules are
    # checked afterwards for what the server rewrote.
    assert rpc.calls == [
        (
            "agent.create",
            {
                "id": "writer",
                "name": "Writer",
                "description": "Drafts texts",
                "placement": {"kind": "private", "owner_id": "researcher"},
                "project_memory_enabled": False,
                "model": "openai/gpt-5.2",
                "tool_access": {"mode": "selected", "allowed": ["read_file"]},
                "permission_rules": rules,
                "allowed_skills": ["debugging"],
            },
        ),
        ("permissions.validate", {"permission_rules": rules, "agent_id": "writer"}),
    ]
    lines = out.splitlines()
    assert "writer" in lines[0]
    assert lines[1] == f"Note: {note}"


LIBRARIAN = {
    "id": "librarian",
    "name": "Librarian",
    "fallback_models": [],
    "workspace": "C:/agents/librarian/workspace",
    "memory_prompt_mode": "full",
    "allowed_skills": [],
    "current_session_id": "session-1",
    "created_at": "now",
    "updated_at": "now",
}
MODEL_HINTS = ("vbot model list --task chat --host", "--model", "--port 8420")


@pytest.mark.parametrize(
    ("saved", "shown", "hidden"),
    [
        pytest.param(
            {
                "model": "openai/gpt-5",
                "default_workspace": "C:/agents/librarian/workspace",
                "root_project_id": "second-brain",
                "temperature": 0.2,
                "thinking_effort": "high",
                "custom_system_prompt_enabled": True,
                "tool_access": {"mode": "selected", "allowed": ["read"]},
                "tools": {"subagent": {"allowed_agents": []}},
                "compaction_policy": None,
                "effective_compaction_policy": {"enabled": True},
                "effective": {"model": {"value": "openai/gpt-5", "source": "agent"}},
                "context_window": 128000,
            },
            (
                "workspace: C:/agents/librarian/workspace",
                "default_project: second-brain",
                'effective_sources: {"model":"agent"}',
            ),
            MODEL_HINTS[:1],
            id="saved-state",
        ),
        pytest.param(
            {
                "model": "",
                "root_project_id": None,
                "temperature": None,
                "thinking_effort": None,
                "custom_system_prompt_enabled": False,
                "tool_access": {"mode": "none"},
                "context_window": None,
            },
            MODEL_HINTS,
            (),
            id="no-effective-model",
        ),
    ],
)
def test_agent_create_confirms_the_saved_agent(
    rpc: FakeRpc,
    run_cli: RunCli,
    saved: dict[str, Any],
    shown: tuple[str, ...],
    hidden: tuple[str, ...],
) -> None:
    rpc.reply("agent.create", LIBRARIAN | saved)

    code, out, _err = run_cli("agent", "create", "librarian", "Librarian")

    assert code == 0
    assert rpc.calls == [("agent.create", {"id": "librarian", "name": "Librarian"})]
    for text in shown:
        assert text in out
    for text in hidden:
        assert text not in out


@pytest.mark.parametrize(
    ("options", "changes"),
    [
        pytest.param(
            ("--placement", "chat"),
            {"placement": {"kind": "chat"}},
            id="placement-chat",
        ),
        pytest.param(
            ("--placement", "helper"),
            {"placement": {"kind": "helper"}},
            id="placement-helper",
        ),
        pytest.param(
            ("--placement", "private", "--owner", "researcher"),
            {"placement": {"kind": "private", "owner_id": "researcher"}},
            id="placement-private",
        ),
        pytest.param(
            (
                "--clear-temperature",
                "--thinking-effort", "none",
                "--tool-access-mode", "none",
                "--allowed-skills", "*",
                "--excluded-skills", "pdf",
                "--workspace", "C:/agents/coder",
                "--copy-workspace-files",
                "--project", "vbot",
            ),
            {
                "temperature": None,
                "thinking_effort": "none",
                "tool_access": {"mode": "none"},
                "allowed_skills": ["*"],
                "excluded_skills": ["pdf"],
                "workspace": "C:/agents/coder",
                "copy_workspace_identity_files": True,
                "root_project_id": "vbot",
            },
            id="values-nulls-and-lists",
        ),
        pytest.param(
            (
                "--clear-model",
                "--clear-fallback-models",
                "--subagent-allow", "reviewer", "librarian",
                "--compaction-policy", '{"enabled":false}',
                "--librarian", "false",
            ),
            {
                "model": "",
                "fallback_models": [],
                "subagent_allow": ["reviewer", "librarian"],
                "compaction_policy": {"enabled": False},
                "librarian_enabled": False,
            },
            id="clears-delegation-and-policy",
        ),
        pytest.param(
            ("--memory-prompt-mode", "off", "--project-memory", "true"),
            {"memory_prompt_mode": "off", "project_memory_enabled": True},
            id="project-memory-only",
        ),
        pytest.param(
            ("--project-memory", "false"),
            {"project_memory_enabled": False},
            id="project-memory-disabled",
        ),
        pytest.param(
            (
                "--name", "Coder Two",
                "--tool-access-mode", "selected",
                "--tool-allow", "read_file",
                "--tool-deny", "memory",
                "--default-workspace",
                "--copy-workspace-files",
                "--clear-project",
            ),
            {
                "name": "Coder Two",
                "tool_access": {"mode": "selected", "allowed": ["read_file"], "denied": ["memory"]},
                "workspace": None,
                "copy_workspace_identity_files": True,
                "root_project_id": None,
            },
            id="selected-tools-and-default-workspace",
        ),
        pytest.param(
            ("--tool-access-mode", "selected"),
            {"tool_access": {"mode": "selected", "allowed": []}},
            id="explicit-empty-selection",
        ),
        pytest.param(
            ("--tools-on-demand", "on", "--always-loaded", "read", "bash"),
            {"tool_loading": {"on_demand": True, "always_loaded": ["read", "bash"]}},
            id="tools-on-demand",
        ),
        pytest.param(
            ("--tools-on-demand", "off"),
            {"tool_loading": {"on_demand": False}},
            id="tools-on-demand-off",
        ),
        pytest.param(
            ("--tools-on-demand", "default", "--always-loaded", "read"),
            {"tool_loading": {"always_loaded": ["read"]}},
            id="tools-on-demand-own-list-only",
        ),
        pytest.param(
            ("--tools-on-demand", "default"),
            {"tool_loading": None},
            id="tools-on-demand-removed",
        ),
        # A JSON rule set replaces the own rules, so nothing is read first.
        pytest.param(
            ("--permissions", '{"web":"listed"}', "--allow-rule", "Web(docs.python.org)"),
            {"permission_rules": {"web": "listed", "allow": ["Web(docs.python.org)"]}},
            id="permission-rules-json",
        ),
        # Full access is the explicit full set: it overrides a restrictive shared default.
        pytest.param(
            ("--permissions", "full-access"),
            {"permission_rules": {
                "read": "anywhere", "write": "anywhere", "commands": "any", "web": "any",
                "allow": [], "deny": [],
            }},
            id="permissions-full-access",
        ),
        pytest.param(
            ("--permission-profile", "Read notes"),
            {"permission_profile": "Read notes"},
            id="named-permission-profile",
        ),
        pytest.param(
            ("--clear-permissions",),
            {"permission_rules": None, "permission_profile": None},
            id="permissions-cleared",
        ),
    ],
)  # fmt: skip
def test_agent_update_sends_only_the_given_changes(
    rpc: FakeRpc, run_cli: RunCli, options: tuple[str, ...], changes: dict[str, Any]
) -> None:
    rpc.reply("agent.update", {"id": "coder"})
    rpc.reply("permissions.validate", {"notes": []})

    code, out, _err = run_cli("agent", "update", "coder", *options)

    assert code == 0
    assert rpc.calls[0] == ("agent.update", {"id": "coder", **changes})
    # Only rule strings can be rewritten: a preset alone needs no check afterwards.
    rules = changes.get("permission_rules") or {}
    assert rpc.methods[1:] == (["permissions.validate"] if rules.get("allow") else [])
    assert "coder" in out


@pytest.mark.parametrize(
    ("options", "named_options"),
    [
        pytest.param(("--placement", "private"), ("--owner",), id="private-without-owner"),
        pytest.param(
            ("--permission-profile", "restricted", "--allow-rule", "Read(notes)"),
            ("--permission-profile", "--allow-rule"),
            id="profile-and-individual-rules",
        ),
        pytest.param(("--owner", "researcher"), ("--placement",), id="owner-without-placement"),
        pytest.param(
            ("--placement", "helper", "--owner", "researcher"),
            ("--owner",),
            id="helper-with-owner",
        ),
        pytest.param(
            (),
            (
                "--name",
                "--model",
                "--fallback-models",
                "--temperature",
                "--thinking-effort",
                "--memory-prompt-mode",
                "--tool-access-mode",
                "--tool-allow",
                "--tool-deny",
                "--allowed-skills",
                "--excluded-skills",
                "--workspace",
                "--project",
                "--current-session-id",
            ),
            id="no-changes",
        ),
        pytest.param(
            ("--copy-workspace-files",),
            ("--copy-workspace-files", "--workspace", "--default-workspace"),
            id="copy-without-workspace-target",
        ),
        pytest.param(
            ("--tool-deny", "memory"),
            ("require --tool-access-mode",),
            id="tool-names-without-mode",
        ),
        pytest.param(
            ("--always-loaded",),
            ("--always-loaded requires --tools-on-demand",),
            id="always-loaded-without-switch",
        ),
        pytest.param(
            ("--clear-permissions", "--allow-rule", "Read(docs)"),
            ("--clear-permissions", "--allow-rule"),
            id="clear-with-rules",
        ),
        pytest.param(
            ("--permissions", "full-access", "--deny-rule", "Read(.env)"),
            ("work-dir", "JSON object"),
            id="full-access-with-rules",
        ),
    ],
)
def test_agent_update_rejects_incomplete_changes_before_any_request(
    rpc: FakeRpc, run_cli: RunCli, options: tuple[str, ...], named_options: tuple[str, ...]
) -> None:
    code, out, err = run_cli("agent", "update", "coder", *options)

    assert code == 2
    assert rpc.calls == []
    assert "Nothing was changed." in err
    for option in named_options:
        assert option in out


@pytest.mark.parametrize(
    ("options", "params", "deleted", "shown"),
    [
        pytest.param(
            (),
            {"id": "writer"},
            {"archive_entry_id": "arc_7k2m9q4xw1ab", "purged": False},
            [
                "archived agent writer as archive entry arc_7k2m9q4xw1ab (12 sessions); "
                "restore with: vbot archive restore arc_7k2m9q4xw1ab"
            ],
            id="archived",
        ),
        pytest.param(
            ("--permanent", "--yes"),
            {"id": "writer", "permanent": True},
            {
                "archive_entry_id": "arc_7k2m9q4xw1ab",
                "purged": True,
                "external_workspace": "C:/notes/writer",
            },
            [
                "deleted agent writer permanently (12 sessions)",
                "external Workspace left in place: C:/notes/writer",
            ],
            id="permanent",
        ),
    ],
)
def test_agent_delete_archives_or_deletes_the_agent(
    rpc: FakeRpc,
    run_cli: RunCli,
    options: tuple[str, ...],
    params: dict[str, Any],
    deleted: dict[str, Any],
    shown: list[str],
) -> None:
    rpc.reply(
        "agent.delete",
        {
            "agent_id": "writer",
            "session_count": 12,
            "external_workspace": None,
            "purge_pending": False,
        }
        | deleted,
    )

    code, out, _err = run_cli("agent", "delete", "writer", *options)

    assert code == 0
    assert rpc.calls == [("agent.delete", params)]
    assert len(out.splitlines()) == len(shown)
    assert all(
        actual.startswith(expected)
        for actual, expected in zip(out.splitlines(), shown, strict=True)
    )


def test_agent_rename_renames_the_agent(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("agent.rename", {"id": "researcher"})

    code, out, _err = run_cli("agent", "rename", "writer", "researcher")

    assert code == 0
    assert rpc.calls == [("agent.rename", {"id": "writer", "new_id": "researcher"})]
    assert "writer" in out and "researcher" in out


def test_agent_rename_to_the_same_id_sends_nothing(rpc: FakeRpc, run_cli: RunCli) -> None:
    code, out, _err = run_cli("agent", "rename", "writer", "writer")

    assert code == 2
    assert out.strip()
    assert rpc.calls == []


def test_agent_reorder_reads_the_revision_and_appends_unlisted_agents(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    rpc.reply(
        "agent.list",
        {
            "agents": [{"id": "assistant"}, {"id": "coder"}, {"id": "researcher"}],
            "order_revision": 4,
        },
    )
    rpc.reply("agent.reorder", {"agents": [], "order_revision": 5})

    code, out, _err = run_cli("agent", "reorder", "researcher", "assistant")

    assert code == 0
    assert rpc.params("agent.reorder") == {
        "agent_ids": ["researcher", "assistant", "coder"],
        "expected_revision": 4,
    }
    assert out.startswith("agent roster reordered (revision 5): ")
    assert out.rstrip().endswith("researcher, assistant, coder")


def test_agent_reorder_rejects_duplicate_ids_before_any_request(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    code, out, _err = run_cli("agent", "reorder", "assistant", "assistant")

    assert code == 2
    assert "duplicate" in out
    assert rpc.calls == []


def test_agent_reorder_suggests_a_close_match_for_an_unknown_id(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    rpc.reply(
        "agent.list", {"agents": [{"id": "assistant"}, {"id": "researcher"}], "order_revision": 2}
    )

    code, out, _err = run_cli("agent", "reorder", "assistent")

    assert code == 1
    assert rpc.methods == ["agent.list"]
    for text in (
        "unknown agent id: assistent",
        "did you mean: assistant",
        "available agents: assistant, researcher",
    ):
        assert text in out


@pytest.mark.parametrize("profile", [None, "Team rules"])
def test_a_preset_and_added_rules_keep_the_agents_own_rules(
    rpc: FakeRpc, run_cli: RunCli, profile: str | None
) -> None:
    own = {"commands": "listed", "allow": ["Shell(npm test)"], "deny": ["Read(.env)"]}
    config = {"permission_profile": profile} if profile is not None else {"permission_rules": own}
    rpc.reply("agent.get", agent_payload() | {"config": config})
    rpc.reply("agent.update", {"id": "coder"})
    rpc.reply("permissions.validate", {"notes": []})

    code, _out, _err = run_cli(
        "agent", "update", "coder",
        "--permissions", "work_dir",
        "--allow-rule", "Shell(npm run lint)",
        "--deny-rule", "Read(secrets/**)",
    )  # fmt: skip

    if profile is not None:
        assert code == 2 and rpc.methods == ["agent.get"]
        return
    assert code == 0
    assert rpc.params("agent.update") == {
        "id": "coder",
        "require_no_permission_profile": True,
        "permission_rules": {
            "read": "work_area",
            "write": "work_area",
            "allow": ["Shell(npm test)", "Shell(npm run lint)"],
            "deny": ["Read(.env)", "Read(secrets/**)"],
        },
    }


def test_an_unknown_permission_preset_is_a_usage_error(
    rpc: FakeRpc, run_cli: RunCli, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as done:
        run_cli("agent", "update", "coder", "--permissions", "everything")

    assert done.value.code == 2
    assert rpc.calls == []
    assert "Use full-access, work-dir or work-dir-read-only" in capsys.readouterr().err


def test_full_access_run_can_replace_a_profile_with_explicit_rules(
    rpc: FakeRpc, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VBOT_RUN_AGENT_ID", "builder")
    rpc.reply("agent.create", {"id": "helper"})
    rpc.reply("agent.update", {"id": "helper"})
    assert run_cli("agent", "create", "helper", "Helper", "--permissions", "work-dir")[0] == 0
    assert run_cli("agent", "update", "helper", "--permissions", "full-access")[0] == 0
    assert "require_no_permission_profile" not in rpc.params("agent.create")
    assert "require_no_permission_profile" not in rpc.params("agent.update")
