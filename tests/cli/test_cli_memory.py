"""Tests for the ``vbot memory`` commands (pinned Memory)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from cli import memory_management
from cli.server_management import ServerInstance
from tests.cli.cli_test_support import FakeRpc, RunCli

AGENTS = {"agents": [{"id": "assistant"}, {"id": "coder"}]}


def memory_response(entry: dict[str, Any] | None = None) -> dict[str, Any]:
    scopes = {"agent": [{"id": 1, "scope": "agent", "content": "Keep answers short"}], "user": []}
    result: dict[str, Any] = {"agent_id": "assistant", "scopes": scopes}
    if entry is not None:
        result["entry"] = entry
    return result


@pytest.mark.parametrize("scope", [None, "agent", "user"])
def test_memory_list_prints_only_the_requested_scopes(rpc: FakeRpc, run_cli: RunCli, scope) -> None:
    rpc.reply("memory.list", memory_response())

    code, out, _err = run_cli("memory", "list", "assistant", *(["--scope", scope] if scope else []))

    assert code == 0
    assert rpc.calls == [("memory.list", {"agent_id": "assistant"})]
    assert out.splitlines()[0] == "pinned memory for assistant:"
    assert ("agent scope:" in out) == (scope in (None, "agent"))
    assert ("Keep answers short" in out) == (scope in (None, "agent"))
    assert ("user scope:" in out) == (scope in (None, "user"))
    assert ("  (no entries)" in out) == (scope in (None, "user"))


@pytest.mark.parametrize("revision", [8, None])
def test_memory_add_defaults_to_the_agent_scope_and_reports_the_entry(
    rpc: FakeRpc, run_cli: RunCli, revision: int | None
) -> None:
    data = memory_response(entry={"id": 2, "scope": "agent", "content": "New"})
    if revision:
        data["revision"] = revision
    rpc.reply("memory.add", data)

    code, out, _err = run_cli("memory", "add", "assistant", "--content", "New")

    assert code == 0
    assert rpc.calls == [
        ("memory.add", {"agent_id": "assistant", "scope": "agent", "content": "New"})
    ]
    assert "#2: New" in out and "remaining entries: agent=1 user=0" in out
    if revision:
        assert out.startswith("added memory entry") and "Revision: 8" in out
        assert "Next: vbot memory show assistant 8" in out
    else:
        assert out.startswith("Memory entry present") and "Revision:" not in out


def test_memory_add_cannot_confirm_an_empty_result(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("memory.add", {})
    code, out, err = run_cli("memory", "add", "assistant", "--content", "New")
    assert code == 1 and "Undo:" not in out
    assert "vbot memory list assistant" in err


def test_memory_history_lists_revisions_newest_first(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply(
        "memory.history",
        {
            "agent_id": "assistant",
            "total": 5,
            "revisions": [
                {
                    "id": 5,
                    "at": "2026-09-30T10:00:00Z",
                    "scope": "agent",
                    "kind": "revert",
                    "actor": "rpc",
                    "reverts": [4],
                    "changes": [{"op": "added", "text": "Keep answers short", "index": 0}],
                },
                {
                    "id": 4,
                    "at": "2026-09-30T09:00:00Z",
                    "scope": "agent",
                    "kind": "edit",
                    "actor": "tool",
                    "session_id": "s-1",
                    "run_id": "r-1",
                    "changes": [
                        {"op": "replaced", "text": "Short", "index": 0, "previous": "Keep"}
                    ],
                },
            ],
        },
    )

    code, out, _err = run_cli("memory", "history", "assistant", "--limit", "2")

    assert code == 0
    assert rpc.calls == [("memory.history", {"agent_id": "assistant", "limit": 2})]
    assert out.splitlines() == [
        "Memory history of assistant: 2 of 5 revisions, newest first",
        "revision 5  2026-09-30T10:00:00Z  agent scope  revert of revision 4 by rpc",
        "  + [after #1] Keep answers short",
        "revision 4  2026-09-30T09:00:00Z  agent scope  changed by tool (session s-1, run r-1)",
        "  ~ [before #1] Keep",
        "    -> Short",
        "older revisions: re-run with --limit 5",
    ]


def test_large_revision_remains_readable_and_the_next_page_starts_after_it(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    large = {"id": 3, "scope": "agent", "changes": [{"op": "added", "text": "x" * 12_000}]}
    small = {"id": 2, "scope": "agent"}
    rpc.reply("memory.history", {"revisions": [large, small], "total": 3, "next_before": 2})
    rpc.reply("memory.history", {"revisions": [large], "total": 3, "next_before": 3})
    rpc.reply(
        "memory.history", {"revisions": [large, {**large, "id": 2}], "total": 3, "next_before": 2}
    )
    args = ("memory", "history", "assistant", "--scope", "agent")
    code, text, _ = run_cli(*args, "--limit", "2")
    assert code == 0 and len(text) < 10_000 and "--before 4 --json" in text
    assert text.splitlines()[-1].startswith(
        "Next: vbot memory history assistant --scope agent --limit 2 --before 3"
    )
    code, out, _ = run_cli(*args, "--limit", "1", "--before", "4", "--json")
    assert code == 0 and json.loads(out)["result"]["revisions"] == [large]

    code, out, _ = run_cli(*args, "--limit", "2", "--json")
    data = json.loads(out)["result"]
    assert code == 0 and data["next_before"] == 2
    assert [row["id"] for row in data["revisions"]] == [3, 2]


def test_irregular_history_continues_by_row_for_text_json_and_all(
    rpc: FakeRpc,
    run_cli: RunCli,
) -> None:
    big = {
        "id": 2,
        "position": 4,
        "ambiguous_id": True,
        "changes": [{"op": "added", "text": "x" * 12_000}],
    }
    middle = {"id": 5, "position": 3}
    older = [{"id": 2, "position": 2, "ambiguous_id": True}, {"id": 7, "position": 1}]
    first = {"revisions": [big, middle], "total": 4, "next_before_position": 3}
    last = {**first, "revisions": older, "next_before": None, "next_before_position": None}
    method = "memory.history"
    rpc.reply(method, first)
    rpc.reply(method, {**first, "revisions": [big], "next_before_position": 4})
    rpc.reply(method, first)
    rpc.reply(method, last)
    rpc.reply(method, {**first, "revisions": [middle]})
    args = ("memory", "history", "assistant", "--scope", "agent")
    code, out, _ = run_cli(*args, "--limit", "2")
    assert code == 0 and "--before-position 5 --json" in out
    assert "--limit 2 --before-position 4" in out.splitlines()[-1]
    code, out, _ = run_cli(*args, "--limit", "1", "--before-position", "5", "--json")
    assert code == 0 and json.loads(out)["result"]["revisions"] == [big]
    code, out, _ = run_cli(*args, "--limit", "2", "--all", "--json")
    assert code == 0 and json.loads(out)["result"]["revisions"] == [big, middle, *older]
    code, out, _ = run_cli(*args, "--limit", "1", "--before-position", "4")
    assert code == 0 and "--before-position 3" in out and "re-run with --limit" not in out
    assert [params.get("before_position") for _, params in rpc.calls] == [None, 5, None, 3, 4]


@pytest.mark.parametrize("positional", [False, True], ids=["revision", "history-row"])
def test_revision_history_refuses_repeated_cursors_on_the_final_page(
    rpc: FakeRpc, run_cli: RunCli, positional: bool
) -> None:
    # A duplicated revision number is valid only with a strictly descending row cursor.
    row = {"id": 3, "position": 5} if positional else {"id": 3}
    key = "next_before_position" if positional else "next_before"
    rpc.reply("memory.history", {"revisions": [row], key: 5 if positional else 3})
    rpc.reply("memory.history", {"revisions": [row], key: None})
    code, out, _ = run_cli("memory", "history", "assistant", "--limit", "1", "--all", "--json")
    result = json.loads(out)
    assert code == 1 and result["ok"] is False and "descending" in result["error"]["message"]


def test_memory_revert_sends_every_revision(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("memory.revert", {**memory_response(), "revisions": []})
    failed_read = {"revisions": [], "refresh_required": True, "warning": "read failed"}
    rpc.reply("memory.revert", failed_read)

    code, out, _err = run_cli("memory", "revert", "assistant", "7", "4")

    assert code == 0
    assert rpc.calls == [("memory.revert", {"agent_id": "assistant", "revisions": [7, 4]})]
    assert out.strip() == (
        "nothing to revert in assistant: the changes of revisions 7, 4 are already gone"
    )
    command = ("memory", "revert", "demo", "7", "--project")
    code, out, _ = run_cli(*command)
    assert code == 0 and "vbot memory list demo --project" in out and "--port 8420" in out
    assert "Memory was saved" not in out
    code, out, _ = run_cli(*command, "--json")
    assert code == 0 and json.loads(out)["result"] == failed_read


def test_memory_remove_runs_without_confirmation_and_links_the_recorded_revision(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    deleted = {"id": 1, "scope": "agent", "content": "Keep"}
    rpc.reply("memory.remove", {**memory_response(entry=deleted), "revision": 7})
    rpc.reply("memory.remove", {"entry": deleted, "revision": 8, "refresh_required": True})

    code, out, _err = run_cli("memory", "remove", "assistant", "1")

    assert code == 0
    assert rpc.methods == ["memory.remove"]
    assert "Next: vbot memory show assistant 7 --host" in out and "--port 8420" in out
    assert "memory revert" not in out

    code, out, _err = run_cli("memory", "remove", "assistant", "1")
    assert code == 0
    assert "Next: vbot memory list assistant --host" in out and "--port 8420" in out
    assert "memory remove" not in out


def test_memory_replace_accepts_a_different_id_only_for_a_confirmed_merge(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    result = memory_response(entry={"id": 2, "scope": "agent", "content": "Blue"})
    args = ("memory", "replace", "assistant", "1", "--content", "Blue")
    rpc.reply("memory.replace", result)
    rpc.reply("memory.replace", {**result, "merged_from": 1})
    rpc.reply("memory.replace", {**result, "merged_from": 1, "entry": {**result["entry"], "id": 1}})
    assert run_cli(*args)[0] == 1
    assert run_cli(*args)[0] == 0
    code, out, _ = run_cli(*args)
    assert code == 0 and "Merged memory entry 1 with an existing entry" in out
    assert "#1: Blue" in out


@pytest.mark.parametrize(
    ("command", "args", "params", "response", "shown"),
    [
        ("list", [], {}, {"scopes": {"project": [{"id": 1, "content": "Keep"}]}}, "#1: Keep"),
        ("add", ["--content", "Keep"], {"scope": "project", "content": "Keep"},
         {"entry": {"id": 1, "scope": "project", "content": "Keep"},
          "scopes": {"project": ["Keep"]}}, "project=1"),
        ("replace", ["1", "--content", "Changed"],
         {"scope": "project", "entry_id": 1, "content": "Changed"},
         {"entry": {"id": 1, "scope": "project", "content": "Changed"},
          "scopes": {"project": ["Changed"]}},
         "#1: Changed"),
        ("remove", ["1"], {"scope": "project", "entry_id": 1},
         {"entry": {"id": 1, "scope": "project", "content": "Keep"},
          "scopes": {"project": []}}, "project=0"),
        ("history", [], {"scope": "project", "limit": 20}, {"revisions": [], "total": 0}, "vbot"),
        ("show", ["2"], {"revision": 2}, {"scopes": {"project": ["Keep"]}}, "- Keep"),
        ("diff", ["1", "2"], {"from": 1, "to": 2},
         {"changes": {"project": [{"op": "added", "text": "Keep", "index": 2}]}},
         "+ [after #3] Keep"),
        ("revert", ["2", "3"], {"revisions": [2, 3]}, {"revisions": []}, "vbot"),
    ],
)  # fmt: skip
def test_project_memory_commands_preserve_owner_and_scope(
    rpc: FakeRpc,
    run_cli: RunCli,
    command: str,
    args: list[str],
    params: dict[str, Any],
    response: dict[str, Any],
    shown: str,
) -> None:
    rpc.reply(f"memory.{command}", {"project_id": "vbot", **response})

    code, out, _err = run_cli("memory", command, "vbot", "--project", *args)

    assert code == 0
    assert rpc.calls == [(f"memory.{command}", {"project_id": "vbot", **params})]
    assert shown in out
    assert "agent scope:" not in out and "user scope:" not in out
    if command == "remove":
        assert "Next: vbot memory history vbot --scope project --project --host" in out


@pytest.mark.parametrize(
    "selection",
    [("--project", "--scope", "agent"), ("--project", "--scope", "user"), ("--scope", "project")],
)
def test_memory_rejects_scope_from_another_owner_before_rpc(
    rpc: FakeRpc, run_cli: RunCli, selection: tuple[str, ...]
) -> None:
    code, out, err = run_cli("memory", "add", "vbot", *selection, "--content", "Keep")

    assert code == 2
    assert rpc.calls == []
    assert "--project" in out + err and "scope" in out + err


@pytest.mark.parametrize(
    ("command", "code", "lookup", "shown", "hidden"),
    [
        pytest.param(
            "list",
            "invalid_request",
            None,
            ["entry 99 does not exist"],
            ["available agents"],
            id="list-other-failure-needs-no-lookup",
        ),
        pytest.param(
            "list",
            "agent_not_found",
            ("agent.list", AGENTS),
            ["did you mean: assistant", "available agents: assistant, coder"],
            [],
            id="list-unknown-agent",
        ),
        pytest.param(
            "remove",
            "auth_required",
            None,
            [],
            ["entry lookup"],
            id="no-entry-lookup-after-auth-failure",
        ),
        pytest.param(
            "remove",
            "agent_not_found",
            ("agent.list", AGENTS),
            ["did you mean: assistant", "available agents: assistant, coder"],
            [],
            id="remove-unknown-agent",
        ),
        pytest.param(
            "remove",
            "project_not_found",
            None,
            ["entry 99 does not exist"],
            ["available agents", "entry lookup"],
            id="remove-unknown-project",
        ),
        pytest.param(
            "remove",
            "not_found",
            ("memory.list", {"ok": True, "result": memory_response()}),
            ["entry 99 does not exist", "existing agent-scope entries: 1"],
            [],
            id="remove-unknown-entry",
        ),
        pytest.param(
            "remove",
            "domain_error",
            ("memory.list", {"ok": True, "result": {}}),
            ["entry 99 does not exist", "entry lookup"],
            ["has no agent-scope entries"],
            id="malformed-entry-lookup",
        ),
        pytest.param(
            "remove",
            "domain_error",
            ("memory.list", {"ok": False}),
            ["entry 99 does not exist", "entry lookup"],
            ["has no agent-scope entries"],
            id="failed-entry-lookup",
        ),
    ],
)
def test_memory_failure_lookup_follows_the_rpc_code_and_keeps_the_failure(
    rpc: FakeRpc,
    instance: ServerInstance,
    command: str,
    code: str,
    lookup: tuple[str, dict[str, Any]] | None,
    shown: list[str],
    hidden: list[str],
) -> None:
    # The structured code selects the lookup; the message wording is never parsed.
    rpc.fail(f"memory.{command}", code, "entry 99 does not exist")
    lookups = [] if lookup is None else [lookup[0]]
    if lookup is not None and lookup[0] == "agent.list":
        rpc.reply(*lookup)
    elif lookup is not None:
        rpc.respond(*lookup)

    if command == "list":
        result = memory_management.memory_list(instance, "assistnt")
    else:
        project = code == "project_not_found"
        result = memory_management.memory_remove(
            instance, "assistnt", "project" if project else "agent", 99, project=project
        )

    assert result.ok is False
    assert rpc.methods == [f"memory.{command}", *lookups]
    assert result.failure is not None
    assert (result.failure.method, result.failure.code) == (f"memory.{command}", code)
    assert all(text in result.message for text in shown)
    assert not any(text in result.message for text in hidden)
