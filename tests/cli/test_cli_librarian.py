"""Tests for the ``vbot librarian`` commands."""

from __future__ import annotations

import json
from typing import Any, cast

import pytest

from cli._recovery import format_command, target_options
from cli.server_management import ServerInstance
from tests.cli.cli_test_support import FakeRpc, RunCli

_LAST_PASS: dict[str, Any] = {
    "started_at": "2026-09-30T10:00:00Z",
    "finished_at": "2026-09-30T10:02:00Z",
    "trigger": "schedule",
    "archived": 1,
    "archived_revisions": [7],
    "candidates": 3,
    "consolidation": "ran",
    "session_id": "lib-1",
    "run_id": "r-9",
    "created": 0,
    "changed": 1,
    "merged": 1,
}
_EARLIER_PASS = {
    **_LAST_PASS,
    "started_at": "2026-09-23T10:00:00Z",
    "finished_at": "2026-09-23T10:01:00Z",
    "trigger": "manual",
    "archived": 0,
    "consolidation": "unchanged",
    "session_id": None,
    "run_id": None,
}
_HINT_SESSION = (
    "read a pass's session in the WebUI under Settings > Memory > Skill maintenance, or ask "
    'the Librarian about it with: vbot chat --agent librarian --session <session-id> "<message>"'
)
_STATUS = {
    "agent_id": "assistant",
    "settings": {
        "enabled": True,
        "interval_days": 7,
        "archive_after_days": 90,
        "consolidate": True,
    },
    "available": True,
    "unscheduled_reason": None,
    "librarian_problem": None,
    "running": False,
    "running_since": None,
    "last_pass": _LAST_PASS,
    "next_due_at": "2026-10-07T10:02:00Z",
    "passes": [],
    "changes": [
        {
            "id": 9,
            "at": "2026-09-30T10:01:30Z",
            "skill": "deploy-api",
            "kind": "archive",
            "actor": "librarian",
            "files": [],
            "session_id": "lib-1",
            "run_id": "r-9",
            "reason": "absorbed",
            "absorbed_into": "deploy-web",
        },
        {
            "id": 7,
            "at": "2026-09-30T10:00:01Z",
            "skill": "old-fix",
            "kind": "archive",
            "actor": "librarian",
            "files": [],
            "reason": "inactive",
        },
        {
            "id": 7,
            "at": "2026-09-30T10:00:00Z",
            "skill": "deploy-api",
            "skill_owner_id": "release",
            "kind": "change",
            "actor": "librarian",
            "files": [],
        },
    ],
}


def test_librarian_status_reports_the_passes_and_how_to_undo_the_last_one(
    rpc: FakeRpc, run_cli: RunCli, instance: ServerInstance
) -> None:
    failed = {
        **_LAST_PASS,
        "outcome": "failed",
        "consolidation": "failed",
        "history_incomplete": True,
    }
    rpc.reply("librarian.status", {**_STATUS, "passes": [_LAST_PASS, _EARLIER_PASS]})
    rpc.reply("librarian.status", {**_STATUS, "last_pass": failed, "changes": []})

    code, out, _err = run_cli("librarian", "status", "assistant")

    assert code == 0
    assert rpc.calls == [("librarian.status", {"agent_id": "assistant"})]
    assert out.splitlines() == [
        "Librarian of assistant",
        "scheduled passes: every 7 days; unpinned skills are archived after "
        "90 days unused; merging overlapping skills: on",
        "next scheduled pass: 2026-10-07T10:02:00Z (when the agent is idle)",
        "last pass: 2026-09-30T10:02:00Z (scheduled)",
        "  started 2026-09-30T10:00:00Z",
        "  archived 1 unused skills",
        "  merge: merged and fixed overlapping skills (3 skills it may change)",
        "  created 0, changed 1, merged away 1",
        "  session lib-1, run r-9",
        "earlier passes, newest first:",
        "- 2026-09-23T10:01:00Z; started by hand; started 2026-09-23T10:00:00Z; archived 0; "
        "merge: skipped, no skill it may "
        "change has changed since the last merge",
        "recorded changes of the last pass: 3 revisions, newest first",
        "revision 9  2026-09-30T10:01:30Z  deploy-api  archived (merged into deploy-web) "
        "by librarian (session lib-1, run r-9)",
        "revision 7  2026-09-30T10:00:01Z  old-fix  archived (retired after long disuse) "
        "by librarian",
        "revision 7  2026-09-30T10:00:00Z  deploy-api (release)  changed by librarian",
        "Undo: "
        + format_command(
            (
                "vbot",
                "librarian",
                "undo",
                "assistant",
                "--started-at",
                _LAST_PASS["started_at"],
                *target_options(instance),
            )
        ),
        f"{_HINT_SESSION} {format_command(target_options(instance))}",
    ]

    # A pass that stopped early says so.
    code, out, _err = run_cli("librarian", "status", "assistant")

    assert out.splitlines()[3:7] == [
        "last pass: 2026-09-30T10:02:00Z (scheduled)",
        "  started 2026-09-30T10:00:00Z",
        "  stopped early by an error",
        "  archived 1 unused skills",
    ]
    assert "  merge: did not finish (3 skills it may change)" in out.splitlines()
    assert "saved pass" in out and "changed no skill" not in out
    assert "Restore the missing Skill history" in out and "Undo:" not in out


@pytest.mark.parametrize(
    ("running", "extra", "expected"),
    [
        (False, {"pass_id": "lib_new", "ambiguous_start": True}, "--pass-id lib_new"),
        (False, {"pass_id": "lib_new", "history_incomplete": True}, None),
        (True, {}, None),
        (False, {"ambiguous_start": True}, None),
    ],
)
def test_status_only_offers_undo_for_an_identifiable_complete_idle_pass(
    rpc: FakeRpc, run_cli: RunCli, running: bool, extra: dict[str, Any], expected: str | None
) -> None:
    rpc.reply(
        "librarian.status",
        {**_STATUS, "last_pass": {**_LAST_PASS, **extra}, "running": running},
    )
    code, out, _ = run_cli("librarian", "status", "assistant")
    assert code == 0
    assert ("vbot librarian undo" in out) == (expected is not None)
    if expected:
        assert expected in out and "--started-at" not in out
    elif extra.get("ambiguous_start"):
        assert "cannot safely identify" in out
    elif running:
        assert "Check status again" in out
    else:
        assert "Restore the missing Skill history" in out


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize(
    ("field", "value"), [("started_at", _LAST_PASS["started_at"]), ("pass_id", "lib_new")]
)
def test_librarian_undo_addresses_one_pass_and_reports_its_result(
    rpc: FakeRpc, run_cli: RunCli, as_json: bool, field: str, value: str
) -> None:
    rpc.reply("librarian.undo", _STATUS)
    code, out, _err = run_cli(
        "librarian",
        "undo",
        "assistant",
        "--" + field.replace("_", "-"),
        value,
        *(["--json"] if as_json else []),
    )
    assert code == 0
    assert rpc.calls == [("librarian.undo", {"agent_id": "assistant", field: value})]
    if as_json:
        assert json.loads(out) == _STATUS
    else:
        assert "assistant" in out.splitlines()[0]
        assert value in out.splitlines()[0]
        assert "deploy-api (release)" in out
        assert "vbot skill revert" not in out


@pytest.mark.parametrize("as_json", [False, True])
def test_librarian_undo_preserves_the_server_refusal(
    rpc: FakeRpc, run_cli: RunCli, as_json: bool
) -> None:
    conflict = {"store": "skill", "skill": "deploy-api", "skill_owner_id": "release"}
    rpc.fail(
        "librarian.undo",
        "learning_undo_conflict",
        "Nothing was undone: a later change blocks it",
        data=conflict,
    )
    code, out, _err = run_cli(
        "librarian",
        "undo",
        "assistant",
        "--started-at",
        _LAST_PASS["started_at"],
        *(["--json"] if as_json else []),
    )
    assert code == 1
    assert rpc.methods == ["librarian.undo"]
    if as_json:
        error = json.loads(out)["error"]
        assert error["code"] == "learning_undo_conflict"
        assert error["data"] == conflict
    else:
        assert "Nothing was undone" in out


def test_librarian_undo_requires_an_exact_pass(rpc: FakeRpc, run_cli: RunCli) -> None:
    with pytest.raises(SystemExit) as stopped:
        run_cli("librarian", "undo", "assistant")
    assert stopped.value.code == 2
    assert rpc.calls == []


@pytest.mark.parametrize(
    ("enabled", "reason", "line"),
    [
        (
            True,
            "agent_disabled",
            "vbot agent update assistant --librarian true {target}",
        ),
        (
            True,
            "no_skills",
            "not scheduled: the agent has no skills of its own, so the Librarian has nothing to "
            "curate",
        ),
        (
            True,
            "librarian_unavailable",
            "vbot agent show librarian {target}",
        ),
        (
            False,
            "schedule_disabled",
            "not scheduled: scheduled passes are off (librarian.enabled); a pass can still be "
            "started",
        ),
    ],
)
def test_librarian_status_names_why_an_agent_is_not_scheduled(
    rpc: FakeRpc, run_cli: RunCli, instance: ServerInstance, enabled: bool, reason: str, line: str
) -> None:
    settings = {**cast(dict[str, Any], _STATUS["settings"]), "enabled": enabled}
    settings["consolidate"] = False
    problem = "agent_id_taken" if reason == "librarian_unavailable" else None
    rpc.reply(
        "librarian.status",
        {
            **_STATUS,
            "settings": settings,
            "unscheduled_reason": reason,
            "librarian_problem": problem,
            "next_due_at": None,
        },
    )

    code, out, _err = run_cli("librarian", "status", "assistant")

    assert code == 0
    assert line.format(target=format_command(target_options(instance))) in out.splitlines()[1]
    assert ("vbot chat --agent librarian" in out) is (problem is None)
    assert ("90 days" if enabled else _LAST_PASS["finished_at"]) in out.splitlines()[2]


def test_librarian_status_without_an_agent_lists_the_recent_passes_of_all_agents(
    rpc: FakeRpc, run_cli: RunCli, instance: ServerInstance
) -> None:
    overview = {
        "agent_id": "librarian",
        "available": True,
        "problem": None,
        "settings": _STATUS["settings"],
        "running": "coder",
        "running_session_id": "lib-3",
        "passes": [
            {**_LAST_PASS, "agent_id": "assistant", "agent_name": "Assistant"},
            {**_EARLIER_PASS, "agent_id": "coder", "agent_name": "coder"},
        ],
    }
    rpc.reply("librarian.overview", overview)
    rpc.reply(
        "librarian.overview",
        {
            **overview,
            "available": False,
            "problem": "invalid_config",
            "settings": {**cast(dict[str, Any], _STATUS["settings"]), "enabled": False},
            "running": None,
            "passes": [],
        },
    )

    code, out, _err = run_cli("librarian", "status")

    assert code == 0
    assert rpc.calls == [("librarian.overview", {})]
    target = format_command(target_options(instance))
    model_hint = (
        "the Librarian is an agent with its own model; change it with: vbot agent update "
        "librarian --model <provider/model> --thinking-effort <level>"
    )
    assert out.splitlines() == [
        "Librarian (agent librarian)",
        "scheduled passes: every 7 days; unpinned skills are archived after "
        "90 days unused; merging overlapping skills: on",
        "a pass of coder is running; its session: lib-3",
        "recent passes, newest first:",
        "- 2026-09-30T10:02:00Z; Assistant (assistant); scheduled; started 2026-09-30T10:00:00Z; "
        "archived 1; merge: merged "
        "and fixed overlapping skills; created 0, changed 1, merged away 1; session lib-1",
        "- 2026-09-23T10:01:00Z; coder; started by hand; started 2026-09-23T10:00:00Z; "
        "archived 0; merge: skipped, no skill "
        "it may change has changed since the last merge",
        "see an agent's passes and undo their changes with: "
        f"vbot librarian status <agent-id> {target}",
        f"{_HINT_SESSION} {target}",
        f"{model_hint} {target}",
    ]

    # An unavailable Librarian says why and how to fix it.
    partial = {**overview, "unreadable_agents": ["main"]}
    rpc.reply("librarian.overview", partial)
    rpc.reply("librarian.overview", {**partial, "passes": []})
    code, out, _err = run_cli("librarian", "status")

    assert code == 0 and instance.url in out and "agents/librarian/agent.json" in out
    assert f"vbot librarian status <agent-id> {target}" in out
    assert "vbot agent update librarian" not in out

    code, out, _err = run_cli("librarian", "status", "--json")
    report = json.loads(out)
    assert code == 0 and report["warnings"] and report["result"] == partial
    code, out, _err = run_cli("librarian", "status", "--output", "plain")
    assert code == 0 and "main" in out and f"vbot librarian status {target}" in out


@pytest.mark.parametrize("total", [20, 21])
def test_librarian_preview_offers_all_only_for_more_retained_passes(
    rpc: FakeRpc, run_cli: RunCli, instance: ServerInstance, total: int
) -> None:
    rpc.reply(
        "librarian.overview",
        {
            "passes": [{**_LAST_PASS, "agent_id": str(i)} for i in range(20)],
            "total_passes": total,
        },
    )
    code, out, _ = run_cli("librarian", "status")
    assert code == 0
    more = total > 20
    assert ("--all" in out) is more
    code, out, _ = run_cli("librarian", "status", "--json")
    result = json.loads(out)["result"]
    assert code == 0 and len(result["passes"]) == 20 and result["total_passes"] == total
    if more:
        assert result["next_command"] == format_command(
            ("vbot", "librarian", "status", "--all", "--json", *target_options(instance))
        )
    else:
        assert not result.get("next_command")


def test_librarian_run_starts_a_pass(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("librarian.run", {**_STATUS, "running": True})

    code, out, _err = run_cli("librarian", "run", "assistant")

    assert code == 0
    assert rpc.calls == [("librarian.run", {"agent_id": "assistant"})]
    assert out.splitlines()[0] == "Librarian pass of assistant started"
    assert "vbot librarian status assistant --host" in out and "--port 8420" in out
