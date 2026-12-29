"""Tests for the ``vbot project`` commands: RPC requests and printed output."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.cli.cli_test_support import FakeRpc, RunCli

CLEAN_SCAN = {"team": [], "report": {"clean": True, "findings": []}}
TEAM_MEMBER = {
    "agent_id": "orchestrator",
    "display_name": "Orchestrator",
    "description": "Routes work",
    "model": "openai/gpt-5.2",
    "temperature": None,
    "source": "opencode",
    "status": "limited",
    "translations": [
        {"setting": "model", "status": "not_supported", "detail": "Set a Model mapping."}
    ],
    "source_path": "/repos/vbot/.opencode/agents/orchestrator.md",
}
TEAM_ROW = (
    "    - orchestrator model=openai/gpt-5.2 description=Routes work source=opencode status=limited"
)


def _project(**overrides: Any) -> dict[str, Any]:
    return {
        "project_id": "vbot",
        "display_name": "vBot",
        "cwd": "/repos/vbot",
        "cwd_exists": True,
        "memory_enabled": True,
        "default_agent": "orchestrator",
        "default_model": "openai/gpt-5.2",
        "default_temperature": None,
        "default_thinking_effort": None,
        "sources": [],
        "auto_load": ["AGENTS.md"],
        "created_at": "2026-06-18T08:00:00+00:00",
        "updated_at": "2026-06-18T08:00:00+00:00",
    } | overrides


def test_project_add_sends_every_option_and_previews_the_scan(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    finding = {
        "type": "unconfigured_model",
        "detail": "model not configured: ghost/model",
        "agent_id": "builder",
        "source_path": "/repos/vbot/.opencode/agents/builder.md",
    }
    scan = {"team": [TEAM_MEMBER], "report": {"clean": False, "findings": [finding]}}
    rpc.reply("project.add", {"project": _project(), "scan": scan})

    code, out, _err = run_cli(
        "project", "add", "./my-repo",
        "--name", "vBot",
        "--default-agent", "orchestrator",
        "--default-model", "openai/gpt-5.2",
        "--default-temperature", "0.4",
        "--default-thinking-effort", "high",
        "--sources", '[{"id":"claude.agents","enabled":true}]',
        "--model-mappings", '{"sonnet":"openai/gpt-5.2"}',
        "--auto-load", "AGENTS.md", "docs/guide.md",
        "--auto-instructions", "off",
        "--folder-instructions", "on",
        "--memory", "off",
        "--disabled-project-skills", "unsafe-skill",
    )  # fmt: skip

    assert code == 0
    assert rpc.calls == [
        (
            "project.add",
            {
                "cwd": "./my-repo",
                "display_name": "vBot",
                "default_agent": "orchestrator",
                "default_model": "openai/gpt-5.2",
                "default_temperature": 0.4,
                "default_thinking_effort": "high",
                "sources": [{"id": "claude.agents", "enabled": True}],
                "model_mappings": {"sonnet": "openai/gpt-5.2"},
                "auto_load": ["AGENTS.md", "docs/guide.md"],
                "auto_instructions": False,
                "folder_instructions": True,
                "memory_enabled": False,
                "skills_project_disabled": ["unsafe-skill"],
            },
        )
    ]
    lines = out.splitlines()
    for line in (
        "  display_name: vBot",
        "  cwd: /repos/vbot",
        "  cwd_exists: yes",
        "  memory_enabled: yes",
        "  default_agent: orchestrator",
        "  default_model: openai/gpt-5.2",
        "  sources: 0",
        "  auto_load: AGENTS.md",
        TEAM_ROW,
    ):
        assert line in lines
    for text in ("unconfigured_model", "ghost/model", "builder"):
        assert text in out
    assert "model: not_supported - Set a Model mapping." in out


@pytest.mark.parametrize(
    ("options", "location"),
    [
        (("./my-repo",), {"cwd": "./my-repo"}),
        (("--ssh", "lab", "/src"), {"ssh_directory": {"host": "lab", "path": "/src"}}),
    ],
)
def test_project_add_without_options_lets_the_server_detect_sources(
    rpc: FakeRpc, run_cli: RunCli, options: tuple[str, ...], location: dict[str, Any]
) -> None:
    rpc.reply(
        "project.add", {"project": _project(default_model="", auto_load=[]), "scan": CLEAN_SCAN}
    )

    code, out, _err = run_cli("project", "add", *options)

    assert code == 0
    assert rpc.calls == [("project.add", location)]
    assert "added project vbot" in out
    assert {"  team: (empty)", "  report: clean"} <= set(out.splitlines())


def test_project_add_rejects_malformed_sources(rpc: FakeRpc, run_cli: RunCli) -> None:
    with pytest.raises(SystemExit) as exc_info:
        run_cli("project", "add", "./my-repo", "--sources", "{")

    assert exc_info.value.code == 2
    assert rpc.calls == []


@pytest.mark.parametrize(
    ("projects", "rows"),
    [
        pytest.param(
            [
                _project(),
                _project(
                    project_id="site",
                    display_name="Site",
                    cwd="/repos/site",
                    cwd_exists=False,
                    default_agent="",
                ),
            ],
            [
                "- id=vbot name=vBot cwd=/repos/vbot cwd_exists=yes default_agent=orchestrator",
                "- id=site name=Site cwd=/repos/site cwd_exists=no default_agent=-",
            ],
            id="projects",
        ),
        pytest.param([], None, id="empty"),
    ],
)
def test_project_list_prints_one_row_per_project(
    rpc: FakeRpc, run_cli: RunCli, projects: list[dict[str, Any]], rows: list[str] | None
) -> None:
    rpc.reply("project.list", {"projects": projects})

    code, out, _err = run_cli("project", "list")

    assert code == 0
    assert rpc.calls == [("project.list", {})]
    if rows is None:
        assert out.strip()
    else:
        assert out.splitlines()[1:] == rows


@pytest.mark.parametrize(
    ("knobs", "shown"),
    [
        # 0.0 is a real temperature; a legacy "" effort is no Project default ("-").
        pytest.param(
            {"default_temperature": 0.0, "default_thinking_effort": ""},
            ("  default_temperature: 0.0", "  default_thinking_effort: -"),
            id="legacy-empty-effort",
        ),
        pytest.param(
            {"default_temperature": 0.4, "default_thinking_effort": "high"},
            ("  default_temperature: 0.4", "  default_thinking_effort: high"),
            id="explicit-effort",
        ),
        pytest.param(
            {
                "auto_instructions": True,
                "folder_instructions": False,
                "auto_load": ["NOTES.md"],
                "instruction_status": {"main_file": "CLAUDE.md", "missing": ["NOTES.md"]},
            },
            (
                "  auto_instructions: on (CLAUDE.md)",
                "  folder_instructions: off",
                "  auto_load_missing: NOTES.md",
            ),
            id="instruction-files",
        ),
    ],
)
def test_project_show_renders_the_team_and_the_default_knobs(
    rpc: FakeRpc, run_cli: RunCli, knobs: dict[str, Any], shown: tuple[str, ...]
) -> None:
    scan = {"team": [TEAM_MEMBER], "report": {"clean": True, "findings": []}}
    rpc.reply("project.show", {"project": _project(**knobs), "scan": scan})

    code, out, _err = run_cli("project", "show", "vbot")

    assert code == 0
    assert rpc.calls == [("project.show", {"project_id": "vbot"})]
    lines = out.splitlines()
    for line in (TEAM_ROW, *shown):
        assert line in lines


@pytest.mark.parametrize(
    ("options", "changes"),
    [
        pytest.param(("--ssh", "lab", "/work"), {"ssh_directory": {"host": "lab", "path": "/work"}},
                     id="ssh"),
        pytest.param(("--default-agent", "builder"), {"default_agent": "builder"}, id="agent"),
        pytest.param(
            (
                "--default-temperature", "0.4",
                "--default-thinking-effort", "high",
                "--sources", "[]",
            ),
            {
                "default_temperature": 0.4,
                "default_thinking_effort": "high",
                "sources": [],
            },
            id="default-knobs",
        ),
        pytest.param(
            (
                "--clear-default-agent",
                "--clear-default-model",
                "--clear-default-temperature",
                "--clear-default-thinking-effort",
            ),
            {
                "default_agent": None,
                "default_model": None,
                "default_temperature": None,
                "default_thinking_effort": None,
            },
            id="clear-defaults",
        ),
        pytest.param(
            ("--disabled-project-skills", "unsafe-skill"),
            {"skills_project_disabled": ["unsafe-skill"]},
            id="skill-policy",
        ),
        pytest.param(
            ("--auto-instructions", "off", "--folder-instructions", "off"),
            {"auto_instructions": False, "folder_instructions": False},
            id="instruction-switches",
        ),
        pytest.param(("--memory", "on"), {"memory_enabled": True}, id="memory-enabled"),
        pytest.param(("--memory", "off"), {"memory_enabled": False}, id="memory-disabled"),
        pytest.param(
            ("--context-commands", "git status --short", "npm outdated"),
            {"context_commands": ["git status --short", "npm outdated"]},
            id="context-commands",
        ),
        pytest.param(
            ("--context-commands",), {"context_commands": []}, id="context-commands-cleared"
        ),
    ],
)  # fmt: skip
def test_project_set_sends_the_requested_changes(
    rpc: FakeRpc, run_cli: RunCli, options: tuple[str, ...], changes: dict[str, Any]
) -> None:
    rpc.reply("project.set", {"project": _project(default_agent="builder"), "scan": CLEAN_SCAN})

    code, out, _err = run_cli("project", "set", "vbot", *options)

    assert code == 0
    assert rpc.calls == [("project.set", {"project_id": "vbot", **changes})]
    assert {"  default_agent: builder", "  report: clean"} <= set(out.splitlines())


def test_project_set_without_changes_lists_every_option(rpc: FakeRpc, run_cli: RunCli) -> None:
    code, out, _err = run_cli("project", "set", "vbot")

    assert code == 2
    assert rpc.calls == []
    for option in (
        "--cwd",
        "--name",
        "--default-agent",
        "--default-model",
        "--default-temperature",
        "--default-thinking-effort",
        "--sources",
        "--model-mappings",
        "--auto-load",
        "--context-commands",
        "--auto-instructions",
        "--folder-instructions",
        "--disabled-project-skills",
    ):
        assert option in out


@pytest.mark.parametrize(
    ("field", "raw", "value"),
    [
        pytest.param("temperature", "0.35", 0.35, id="number"),
        pytest.param("project_memory_enabled", "false", False, id="project-memory-disabled"),
        pytest.param("project_memory_enabled", "true", True, id="project-memory-enabled"),
        pytest.param(
            "tool_access",
            '{"mode":"selected","allowed":["read"]}',
            {"mode": "selected", "allowed": ["read"]},
            id="json-object",
        ),
        pytest.param(
            "tool_loading",
            '{"on_demand":true}',
            {"on_demand": True},
            id="tool-loading",
        ),
        pytest.param(
            "permission_profile",
            "Local editing",
            "Local editing",
            id="shared-permission-profile",
        ),
        pytest.param(
            "permission_rules",
            "Work-Dir-Read-Only",
            {"read": "work_area", "write": "scratch"},
            id="permission-preset",
        ),
        pytest.param(
            "permission_rules",
            '{"deny":["Read(.env)"]}',
            {"deny": ["Read(.env)"]},
            id="permission-rules-json",
        ),
        pytest.param(
            "permission_rules",
            "full-access",
            {
                "read": "anywhere",
                "write": "anywhere",
                "commands": "any",
                "web": "any",
                "allow": [],
                "deny": [],
            },
            id="permission-full-access",
        ),
    ],
)
def test_project_override_set_coerces_the_value(
    rpc: FakeRpc, run_cli: RunCli, field: str, raw: str, value: object
) -> None:
    rpc.reply("project.set_override", {"project": _project(), "scan": CLEAN_SCAN})
    rpc.reply("permissions.validate", {"notes": []})

    code, out, _err = run_cli("project", "override", "set", "vbot", "builder", field, raw)

    assert code == 0
    assert rpc.calls[0] == (
        "project.set_override",
        {"project_id": "vbot", "agent_id": "builder", "field": field, "value": value},
    )
    # Only rule strings can be rewritten: a preset alone needs no check afterwards.
    checked = isinstance(value, dict) and bool(value.get("deny"))
    assert rpc.calls[1:] == (
        [("permissions.validate", {"permission_rules": value, "agent_id": "builder@vbot"})]
        if checked
        else []
    )
    assert f"set builder.{field} override on" in out and "vbot" in out


def test_a_permission_override_says_how_its_rules_were_saved_and_what_applies(
    rpc: FakeRpc, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VBOT_RUN_AGENT_ID", "manager")
    rpc.reply("project.set_override", {"project": _project(), "scan": CLEAN_SCAN})
    # The rules the member inherits keep reading in the work area.
    rpc.reply(
        "permissions.validate",
        {
            "notes": ["Shell() was saved as Shell(*)."],
            "bases": {
                "read": {"value": "work_area", "source": "inherited"},
                "write": {
                    "value": "anywhere",
                    "source": "own",
                    "excluded": ["anywhere"],
                    "narrowed_by_read": {"work_area": {"anywhere": "work_area"}},
                },
            },
        },
    )

    code, out, _err = run_cli(
        "project", "override", "set", "vbot", "builder", "permission_rules",
        '{"write":"anywhere","deny":["Shell()"]}',
    )  # fmt: skip

    assert code == 0
    lines = out.splitlines()
    assert lines[0].startswith("set builder.permission_rules override on")
    assert "require_no_permission_profile" not in rpc.params("project.set_override")
    assert lines[1] == "Note: Shell() was saved as Shell(*)."
    assert lines[2].startswith("Note: write anywhere applies as work_area, because the inherited")


def test_project_override_refuses_an_unknown_preset_before_any_request(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    code, out, _err = run_cli(
        "project", "override", "set", "vbot", "builder", "permission_rules", "everything"
    )

    assert code == 2
    assert rpc.calls == []
    assert "work-dir-read-only" in out


@pytest.mark.parametrize(
    ("options", "params", "removed", "shown"),
    [
        pytest.param(
            (),
            {"project_id": "vbot"},
            {"archive_entry_id": "arc_7k2m9q4xw1ab", "session_count": 3},
            [
                "removed project vbot (archived as archive entry arc_7k2m9q4xw1ab, 3 sessions); "
                "restore with: vbot archive restore arc_7k2m9q4xw1ab"
            ],
            id="archived",
        ),
        pytest.param(
            ("--permanent", "--yes"),
            {"project_id": "vbot", "permanent": True},
            {"archive_entry_id": "arc_7k2m9q4xw1ab", "purged": True, "session_count": 3},
            ["removed project vbot permanently (3 sessions); the repo is untouched"],
            id="permanent",
        ),
        pytest.param(
            ("--copy-rooted-agent-files",),
            {"project_id": "vbot", "copy_rooted_agent_identity_files": True},
            {
                "archive_entry_id": "arc_7k2m9q4xw1ab",
                "affected_agent_ids": ["librarian"],
                "copied_files": {"librarian": ["SOUL.md", "MEMORY.md"]},
                "backed_up_files": {"librarian": ["SOUL.md"]},
            },
            ["default_project_cleared_for: librarian", "  librarian: SOUL.md,MEMORY.md"],
            id="rooted-agent-files-copied",
        ),
    ],
)
def test_project_remove_archives_the_project_and_reports_side_effects(
    rpc: FakeRpc,
    run_cli: RunCli,
    options: tuple[str, ...],
    params: dict[str, Any],
    removed: dict[str, Any],
    shown: list[str],
) -> None:
    rpc.reply("project.rm", {"project_id": "vbot"} | removed)

    code, out, _err = run_cli("project", "remove", "vbot", *options)

    assert code == 0
    assert rpc.calls == [("project.rm", params)]
    lines = out.splitlines()
    for line in shown:
        assert any(actual.startswith(line) for actual in lines)


@pytest.mark.parametrize(
    ("error", "message", "detail"),
    [
        pytest.param(
            "project_busy",
            "cannot remove project with active or queued runs: agent builder",
            "builder",
            id="busy",
        ),
        pytest.param(
            "project_in_use",
            "cannot remove project referenced by cron:job-1",
            "cron:job-1",
            id="in-use",
        ),
    ],
)
def test_project_remove_surfaces_the_block_reason(
    rpc: FakeRpc, run_cli: RunCli, error: str, message: str, detail: str
) -> None:
    rpc.fail("project.rm", error, message, status=200)

    code, out, err = run_cli("project", "rm", "vbot")

    assert code == 1
    assert out.startswith(f"{error}:")
    assert detail in out
    assert "rpc_method: project.rm" in err


@pytest.mark.parametrize(
    ("cwd", "facts", "expected"),
    [
        pytest.param(
            "C:/repos/demo",
            {
                "cwd_exists": True,
                "sources": [
                    {
                        "id": "opencode.agents",
                        "agents": 2,
                        "skills": 0,
                        "paths": [".opencode/agents"],
                    }
                ],
            },
            [
                "detected project facts for C:/repos/demo:",
                "opencode.agents: agents=2 skills=0 paths=.opencode/agents",
            ],
            id="existing-directory",
        ),
        pytest.param(
            "C:/repos/missing",
            {"cwd_exists": False, "sources": []},
            [
                "no directory at C:/repos/missing; nothing to detect "
                "(a nonexistent path is not an error)"
            ],
            id="missing-path-is-not-an-error",
        ),
    ],
)
def test_project_detect_reports_source_facts(
    rpc: FakeRpc, run_cli: RunCli, cwd: str, facts: dict[str, Any], expected: list[str]
) -> None:
    rpc.reply("project.detect", facts)

    code, out, _err = run_cli("project", "detect", cwd)

    assert code == 0
    assert rpc.calls == [("project.detect", {"cwd": cwd})]
    assert out.splitlines() == expected


def test_an_incomplete_project_list_keeps_readable_rows_without_a_total(
    rpc: FakeRpc,
    run_cli: RunCli,
) -> None:
    listing = {"projects": [_project()], "order_revision": 4}
    for _ in range(3):
        rpc.reply("project.list", {**listing, "incomplete": True})
    rpc.reply("project.list", listing)
    args = ("project", "list", "--limit", "5")
    code, out, _ = run_cli(*args, "--output", "plain")
    assert code == 0 and "id=vbot" in out and "of 1" not in out
    code, raw, _ = run_cli(*args, "--json")
    partial = json.loads(raw)
    assert code == 0 and partial["warnings"][0] in out
    assert partial["result"]["incomplete"]
    assert partial["result"]["page"]["total"] is None
    assert partial["result"]["projects"][0]["project_id"] == "vbot"

    assert run_cli("project", "reorder", "vbot")[0] == 1
    assert set(rpc.methods) == {"project.list"}
    code, raw, _ = run_cli(*args, "--json")
    complete = json.loads(raw)
    assert code == 0 and "warnings" not in complete
    assert complete["result"]["page"]["total"] == 1


def test_project_cursor_rejects_reordering_across_an_unchanged_boundary(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    rows = [_project(project_id=name) for name in ("a", "b", "c")]
    rpc.reply("project.list", {"projects": rows, "order_revision": 4})
    rpc.reply("project.list", {"projects": rows[::-1], "order_revision": 5})
    args = ("project", "list", "--limit", "2", "--json")
    code, raw, _ = run_cli(*args)
    assert code == 0
    cursor = json.loads(raw)["result"]["page"]["next_cursor"]
    assert run_cli(*args, "--cursor", cursor)[0] == 2


def test_project_reorder_preserves_unlisted_projects_and_checks_the_revision(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    rows = [_project(project_id=name) for name in ("a", "b", "c")]
    rpc.reply("project.list", {"projects": rows, "order_revision": 4})
    rpc.reply("project.reorder", {"projects": [rows[2], *rows[:2]], "order_revision": 5})

    code, out, _ = run_cli("project", "reorder", "c")

    assert code == 0 and "c, a, b" in out
    assert rpc.calls == [
        ("project.list", {}),
        ("project.reorder", {"project_ids": ["c", "a", "b"], "expected_revision": 4}),
    ]
