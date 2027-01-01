"""Tests for the ``vbot session`` commands: RPC requests, paging and printed output."""

from __future__ import annotations

import json
import shlex
from typing import Any

import pytest

from cli import main
from cli._pagination import encode_cursor
from cli.parser import parse_args
from cli.session_management import SESSION_TEXT_BUDGET
from tests.cli.cli_test_support import FakeRpc, RunCli

DEFAULT_LIST = {
    "agent_id": "assistant",
    "limit": 40,
    "include_subagents": True,
    "include_memory_reflections": True,
    "include_skill_reflections": True,
    "include_cron": True,
}
SESSION = {"agent_id": "assistant", "session_id": "session-one"}


def test_session_list_without_agent_preserves_global_paging(rpc: FakeRpc, run_cli: RunCli) -> None:
    cursor = {"id": "older"}
    rpc.reply(
        "session.list",
        {
            "sessions": [
                {
                    "id": "one",
                    "agent_address": "coder",
                    "run_kinds": ["cron"],
                    "latest_completion_status": "cancelled",
                }
            ],
            "total_count": 2,
            "next_cursor": cursor,
        },
    )
    code, out, _err = run_cli("session", "list", "--limit", "5")
    assert code == 0 and "agent=coder" in out and "type=cron" in out and "last_run=cancelled" in out
    assert "agent_id" not in rpc.calls[0][1]
    assert "working_project_id" not in rpc.calls[0][1]
    next_command = shlex.split(
        next(line[6:] for line in out.splitlines() if line.startswith("Next: "))
    )[1:]
    assert parse_args(next_command).agent_filter is None
    run_cli(*next_command)
    assert rpc.calls[-1][1]["cursor"] == cursor


@pytest.mark.parametrize("project", ["workspace", None])
def test_session_list_filters_by_project_and_excluded_types_preserving_paging(
    rpc: FakeRpc, run_cli: RunCli, project: str | None
) -> None:
    cursor = {"id": "older"}
    rpc.reply(
        "session.list",
        {
            "sessions": [{"id": "chat-1", "agent_address": "coder", "run_kinds": ["user"]}],
            "total_count": 3,
            "next_cursor": cursor,
        },
    )
    code, out, _err = run_cli(
        "session",
        "list",
        *(("--no-project",) if project is None else ("--project", project)),
        "--no-subagents",
        "--no-cron",
        "--no-reflections",
        "--no-channels",
        "--limit",
        "100",
    )
    assert code == 0
    scope = "without a registered Working Project" if project is None else "in Project workspace"
    assert f"{scope} (excluding subagents, cron, reflections, channels)" in out
    assert rpc.calls[0] == (
        "session.list",
        {
            "limit": 100,
            "working_project_id": project,
            "include_subagents": False,
            "include_memory_reflections": False,
            "include_skill_reflections": False,
            "include_cron": False,
            "include_channels": False,
        },
    )
    next_command = shlex.split(
        next(line[6:] for line in out.splitlines() if line.startswith("Next: "))
    )[1:]
    parsed = parse_args(next_command)
    assert parsed.project == project and parsed.no_project is (project is None)
    assert parsed.no_subagents and parsed.no_cron and parsed.no_reflections and parsed.no_channels
    run_cli(*next_command)
    assert rpc.calls[-1][1] == rpc.calls[0][1] | {"cursor": cursor}


def test_session_list_without_project_keeps_null_scope_on_every_page(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    cursor = {"id": "older"}
    rpc.reply("session.list", {"sessions": [{"id": "in-workspace"}], "next_cursor": cursor})
    rpc.reply("session.list", {"sessions": [{"id": "orphan", "working_project_id": "gone"}]})
    code, out, _err = run_cli("session", "list", "--no-project", "--all", "--json")

    assert code == 0
    assert [params["working_project_id"] for _, params in rpc.calls] == [None, None]
    report = json.loads(out)
    assert report["project_id"] is None
    assert [session["id"] for session in report["sessions"]] == ["in-workspace", "orphan"]


@pytest.mark.parametrize(
    ("flags", "conflicts"),
    [
        (("--no-project", "--project", "workspace"), {"--no-project", "--project"}),
        (("--no-project", "--agent", "coder"), {"--no-project", "--agent"}),
        (("coder", "--no-project"), {"--no-project", "--agent"}),
        (
            ("--no-project", "--parent", "parent-1", "--parent-agent", "coder"),
            {"--no-project", "--parent", "--parent-agent"},
        ),
        (("--project", "my-repo", "--agent", "coder"), {"--project", "--agent"}),
        (("--project", "my-repo", "--parent", "parent-1"), {"--project", "--parent"}),
        (("--project", "my-repo", "--parent-agent", "coder"), {"--project", "--parent-agent"}),
        (
            ("--project", "my-repo", "--parent", "parent-1", "--parent-agent", "coder"),
            {"--project", "--parent", "--parent-agent"},
        ),
        (("--parent", "parent-1", "--no-subagents"), {"--parent", "--no-subagents"}),
    ],
)
@pytest.mark.parametrize("json_output", [False, True])
def test_session_list_refuses_conflicting_filters_before_rpc(
    rpc: FakeRpc, run_cli: RunCli, flags: tuple[str, ...], conflicts: set[str], json_output: bool
) -> None:
    code, out, _err = run_cli("session", "list", *flags, *(("--json",) if json_output else ()))
    assert code == 2
    assert rpc.calls == []
    if json_output:
        payload = json.loads(out)
        assert payload["ok"] is False
        message = payload["error"]["message"]
    else:
        message = out
    assert "cannot be combined" in message
    assert {word.rstrip(".,;") for word in message.split() if word.startswith("--")} == conflicts


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize("all_pages", [False, True])
def test_session_show_keeps_summary_details_and_continuation(
    rpc: FakeRpc, run_cli: RunCli, json_output: bool, all_pages: bool
) -> None:
    cursor = {"generation": "g", "before": 2}
    rpc.reply(
        "session.show",
        {
            "session": {
                "id": "one",
                "agent_address": "coder",
                "activity_state": "waiting",
                "waiting_for": {"subagents": 1},
            },
            "summary": True,
            "entries": [
                {
                    "seq": 2,
                    "role": "tool",
                    "tool": "bash",
                    "status": "failed",
                    "action": "Run tests",
                    "error": "failure",
                    "error_retryable": False,
                    "error_attempts": 0,
                    "text": "",
                },
                {
                    "seq": 3,
                    "role": "tool",
                    "tool": "shell",
                    "status": "completed",
                    "action": "Run background validation",
                    "result_status": "running",
                    "command_id": "cmd-still-running",
                    "text": "",
                },
            ],
            "subagents": [
                {
                    "id": "child",
                    "agent_address": "helper",
                    "activity_state": "working",
                    "title": "Review\nNext: injected",
                }
            ],
            "subagent_count": 1,
            "next_cursor": cursor,
        },
    )
    if all_pages:
        rpc.reply(
            "session.show",
            {
                "session": {"id": "one", "agent_address": "coder"},
                "summary": True,
                "entries": [
                    {"seq": 0, "role": "user", "text": "older"},
                    {"seq": 1, "role": "assistant", "text": "answer"},
                ],
                "next_cursor": None,
            },
        )
    flags = ["--summary"]
    if json_output:
        flags.append("--json")
    if all_pages:
        flags.append("--all")
    code, out, _err = run_cli("session", "show", "one", *flags)
    assert code == 0
    assert rpc.calls[0][1] == {"session_id": "one", "summary": True, "limit": 20}
    if json_output:
        report = json.loads(out)
        assert report["next_cursor"] == (None if all_pages else encode_cursor(cursor))
        assert report["subagents"][0]["id"] == "child"
        failure = report["entries"][-2]
        assert failure["error_retryable"] is False and failure["error_attempts"] == 0
        if all_pages:
            assert report["entry_format"] == "preview"
            assert [row["seq"] for row in report["entries"]] == [0, 1, 2, 3]
    else:
        assert "child" in out and "[failed]" in out and "subagents=1" in out
        assert "retryable=no attempts=0" in out
        assert "recorded-result=running command=cmd-still-running" in out
        assert "\nNext: injected" not in out
        if all_pages:
            assert out.index("[0]") < out.index("[1]") < out.index("[2]") < out.index("[3]")
            assert not any(line.startswith("Next:") for line in out.splitlines())
        else:
            follow = shlex.split(
                next(line[6:] for line in out.splitlines() if line.startswith("Next: "))
            )[1:]
            args = parse_args(follow)
            assert args.summary and args.session == "one" and args.cursor == cursor
            assert len(out) <= SESSION_TEXT_BUDGET
    if all_pages:
        assert rpc.calls[-1][1] == {
            "session_id": "one",
            "agent_id": "coder",
            "summary": True,
            "limit": 20,
            "cursor": cursor,
        }


@pytest.mark.parametrize("entry", [0, 2])
def test_session_show_exact_entry_continues_within_the_same_entry(
    rpc: FakeRpc,
    run_cli: RunCli,
    entry: int,
) -> None:
    page = {
        "session": {"id": "one", "agent_address": "coder"},
        "entries": [
            {
                "seq": entry,
                "role": "assistant",
                "pending_calls": [
                    {"name": "bash", "arguments": "prefix", "arguments_truncated": True}
                ],
            }
        ],
    }
    rpc.reply("session.show", {**page, "next_offset": 6}).reply("session.show", page)
    code, out, _ = run_cli("session", "show", "one", "--entry", str(entry))
    assert code == 0 and out.splitlines()[2].endswith(str(entry))
    next_line = next(line[6:] for line in out.splitlines() if line.startswith("Next: "))
    args = parse_args(shlex.split(next_line)[1:])
    assert (args.session, args.entry, args.offset) == ("one", entry, 6)
    code, out, _ = run_cli("session", "show", "one")
    assert code == 0 and f"--entry {entry}" in out


def test_session_show_reduces_page_without_skipping_unseen_entries(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    start = {"before": 100}
    for size in (20, 10, 5):
        rpc.reply(
            "session.show",
            {
                "session": {"id": "one", "agent_address": "coder"},
                "entries": [
                    {"seq": seq, "role": "user", "text": "x" * 1400}
                    for seq in range(100 - size, 100)
                ],
                "next_cursor": {"before": 100 - size},
            },
        )
    code, out, _err = run_cli("session", "show", "one", "--cursor", encode_cursor(start))
    assert code == 0 and len(out) <= SESSION_TEXT_BUDGET
    assert [params["limit"] for _, params in rpc.calls] == [20, 10, 5]
    assert all(params["cursor"] == start for _, params in rpc.calls)
    follow = shlex.split(next(line[6:] for line in out.splitlines() if line.startswith("Next: ")))[
        1:
    ]
    assert parse_args(follow).cursor == {"before": 95}
    assert "[95]" in out and "[94]" not in out


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize("server_cursor", ["bad", {"before": "bad"}, {"before": 1}, {"before": 3}])
def test_session_show_rejects_a_malformed_server_cursor(
    rpc: FakeRpc, run_cli: RunCli, json_output: bool, server_cursor: object
) -> None:
    rpc.reply(
        "session.show",
        {
            "session": {"id": "one", "agent_address": "coder"},
            "entries": [{"seq": 3}],
            "next_cursor": server_cursor,
        },
    )
    code, out, _err = run_cli(
        "session", "show", "one", "--all", *(("--json",) if json_output else ())
    )

    assert code == 1
    if json_output:
        assert json.loads(out)["ok"] is False
    else:
        assert "cursor" in out
    # A repeated cursor is only visible on the second fetch.
    assert rpc.methods == ["session.show"] * (2 if server_cursor == {"before": 3} else 1)


@pytest.mark.parametrize("json_output", [False, True])
def test_session_usage_sends_multiple_ids_and_keeps_unknown_costs(
    rpc: FakeRpc, run_cli: RunCli, json_output: bool
) -> None:
    unknown = {"input_tokens": 30, "output_tokens": 4, "cost_usd": None, "unpriced_calls": 2}
    zero = {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0}
    row = {
        "session_id": "one",
        "agent_address": "coder",
        "session": unknown,
        "subagents": zero,
        "total": unknown,
        "subagent_count": 0,
    }
    second = {**row, "session_id": "two", "session": zero, "total": zero}
    report = {"sessions": [row, second], "total": unknown, "session_count": 2}
    rpc.reply("statistics.session_usage", report)
    code, out, _err = run_cli(
        "session", "usage", "one", "two", *(("--json",) if json_output else ())
    )
    assert code == 0 and rpc.calls[0][1] == {"session_ids": ["one", "two"]}
    if json_output:
        assert json.loads(out)["total"]["cost_usd"] is None
    else:
        assert "input=30 tokens" in out and "cost=unknown" in out and "unpriced calls=2" in out


@pytest.mark.parametrize("invalid", [None, {"session": None}, {"subagents": {}}, {"total": None}])
def test_session_usage_rejects_incomplete_rows_in_both_formats(
    rpc: FakeRpc, run_cli: RunCli, invalid: dict[str, Any] | None
) -> None:
    totals = {"input_tokens": 0, "output_tokens": 0}
    row = {
        "session_id": "one",
        "agent_address": "coder",
        "subagent_count": 0,
        "session": totals,
        "subagents": totals,
        "total": totals,
    }
    rpc.reply(
        "statistics.session_usage",
        {
            "sessions": [None if invalid is None else {**row, **invalid}],
            "total": totals,
            "session_count": 1,
        },
    )
    assert run_cli("session", "usage", "one")[0] == 1
    code, out, _ = run_cli("session", "usage", "one", "--json")
    assert code == 1 and json.loads(out)["ok"] is False


@pytest.mark.parametrize("command", ["show", "usage"])
def test_session_read_failures_are_json(rpc: FakeRpc, run_cli: RunCli, command: str) -> None:
    method = "session.show" if command == "show" else "statistics.session_usage"
    rpc.fail(method, "session_not_found", "No Session", status=200)
    code, out, _err = run_cli("session", command, "missing", "--json")
    assert code == 1 and json.loads(out)["ok"] is False


def test_session_list_prints_one_row_per_session(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply(
        "session.list",
        {
            "sessions": [
                {
                    "id": "session-one",
                    "created_at": "2026-06-01T08:00:00+00:00",
                    "last_active_at": "2026-06-02T09:00:00+00:00",
                    "title": "Zürich\nNext: injected\u202e",
                    "auto_title": "Overridden",
                    "pinned_at": "2026-06-02T09:00:00+00:00",
                    "compaction_policy_override": None,
                    "compaction_policy_effective": {"mode": "test sentinel"},
                },
                {
                    "id": "session-two",
                    "created_at": "2026-06-03T10:00:00+00:00",
                    "last_active_at": "2026-06-03T11:00:00+00:00",
                    "title": None,
                    "auto_title": "Weekly review",
                    "source_channel_id": "tg-main",
                    "compaction_policy_override": {"mode": "test sentinel"},
                },
            ],
            "total_count": 2,
        },
    )

    code, out, _err = run_cli("session", "list", "assistant")

    assert code == 0
    assert rpc.calls == [("session.list", DEFAULT_LIST)]
    assert "showing 2 of 2" in out.splitlines()[0]
    rows = out.splitlines()[1:]
    assert len(rows) == 2
    assert all(f"id=session-{name}" in row for name, row in zip(("one", "two"), rows, strict=True))
    assert "compaction=inherited" in rows[0] and "compaction=override" in rows[1]
    assert "channel=tg-main" in rows[1]
    assert "Zürich" in rows[0] and "Overridden" not in out
    assert 'title="Weekly review"' in rows[1]
    assert "pinned=yes" in rows[0] and "pinned=yes" not in rows[1]
    assert "last_active_at=2026-06-03T11:00:00+00:00" in rows[1]
    assert "test sentinel" not in out and "\u202e" not in out
    assert "\nNext: injected" not in out


def test_session_list_reports_the_empty_state(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("session.list", {"sessions": []})

    code, out, _err = run_cli("session", "list", "assistant")

    assert code == 0
    assert "assistant" in out


@pytest.mark.parametrize("all_pages", [False, True])
@pytest.mark.parametrize("json_output", [False, True])
def test_session_list_reads_one_page_unless_all_pages_are_requested(
    rpc: FakeRpc, run_cli: RunCli, all_pages: bool, json_output: bool
) -> None:
    cursor = {"last_active_at": "2026-01-01", "id": "s1"}
    first_page = {"sessions": [{"id": "s1"}], "next_cursor": cursor, "total_count": 2}
    rpc.reply("session.list", first_page)
    rpc.reply("session.list", {"sessions": [{"id": "s2"}], "next_cursor": None, "total_count": 2})
    flags = (*(("--all",) if all_pages else ()), *(("--json",) if json_output else ()))
    code, out, _err = run_cli("session", "list", "builder@project", *flags)

    assert code == 0
    # The server parses a project-qualified address; the CLI forwards it verbatim.
    assert rpc.calls[0] == ("session.list", DEFAULT_LIST | {"agent_id": "builder@project"})
    assert [params.get("cursor") for _method, params in rpc.calls] == (
        [None, cursor] if all_pages else [None]
    )
    if json_output:
        report = json.loads(out)
        assert report["ok"] and report["total_count"] == 2
        assert [session["id"] for session in report["sessions"]] == (
            ["s1", "s2"] if all_pages else ["s1"]
        )
        assert report["next_cursor"] == (None if all_pages else encode_cursor(cursor))
    else:
        assert "id=s1" in out and ("id=s2" in out) is all_pages
    if not all_pages:
        if json_output:
            tokens = [
                "session",
                "list",
                "builder@project",
                "--cursor",
                report["next_cursor"],
                "--json",
            ]
        else:
            tokens = shlex.split(
                next(
                    line.removeprefix("Next: ")
                    for line in out.splitlines()
                    if line.startswith("Next: ")
                )
            )[1:]
            followup = parse_args(tokens)
            assert followup.agent_filter == "builder@project"
            assert followup.port == 8420 and followup.data_dir
        code, out, _err = run_cli(*tokens)
        assert code == 0 and "s2" in out
        assert rpc.calls[-1][1]["cursor"] == cursor


def test_session_list_all_stops_at_a_repeated_cursor(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("session.list", {"sessions": [], "next_cursor": {"id": "same"}})

    code, _out, _err = run_cli("session", "list", "assistant", "--all")

    assert code == 1
    assert len(rpc.calls) == 2


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize("failure", ["domain", "records", "cursor", "filters"])
def test_session_list_reports_failures(
    rpc: FakeRpc, run_cli: RunCli, json_output: bool, failure: str
) -> None:
    if failure == "domain":
        rpc.fail("session.list", "not_found", "Unknown agent: missing", status=200)
    elif failure != "filters":
        rpc.reply(
            "session.list",
            {"sessions": [{"title": "missing id"}]}
            if failure == "records"
            else {"sessions": [], "next_cursor": "not a cursor"},
        )

    flags = ("--agent", "other") if failure == "filters" else ()
    code, out, _err = run_cli(
        "session", "list", "missing", *flags, *(("--json",) if json_output else ())
    )

    assert code == (2 if failure == "filters" else 1)
    if failure == "filters":
        assert rpc.calls == []
    assert ("not_found: Unknown agent: missing" in out) is (failure == "domain")
    if json_output:
        report = json.loads(out)
        assert report["ok"] is False and report["error"]["message"]
        if failure == "domain":
            assert report["error"]["code"] == "not_found"


@pytest.mark.parametrize("json_output", [False, True])
def test_session_list_bounds_text_without_skipping_sessions_and_keeps_json_complete(
    rpc: FakeRpc, run_cli: RunCli, json_output: bool
) -> None:
    rows = [
        {
            "id": f"sess_{index:012d}",
            "last_active_at": "2026-10-23T10:30:00.000000Z",
            "created_at": "2026-10-22T10:30:00.000000Z",
            "auto_title": "Überblick zu den Projektarbeiten. " * 60,
            "activity_state": "waiting",
            "source_channel_id": "telegram-project-planning",
            "compaction_policy_override": None,
            "compaction_policy_effective": {"instructions": "long policy detail " * 150},
        }
        for index in range(40)
    ]
    cursors = []
    for size in (40, 20, 10):
        cursor = {
            "last_activity_at": rows[size - 1]["last_active_at"],
            "project_id": None,
            "agent_id": "assistant",
            "session_id": rows[size - 1]["id"],
        }
        cursors.append(cursor)
        rpc.reply(
            "session.list", {"sessions": rows[:size], "total_count": 70, "next_cursor": cursor}
        )

    code, out, _err = run_cli("session", "list", "assistant", *(("--json",) if json_output else ()))

    assert code == 0
    if json_output:
        report = json.loads(out)
        assert report["sessions"] == rows
        assert report["next_cursor"] == encode_cursor(cursors[0])
        assert len(rpc.calls) == 1
    else:
        assert len(out) <= SESSION_TEXT_BUDGET
        assert "Note:" in out and "previews" in out and "--json" in out
        assert "long policy detail" not in out
        assert len(rpc.calls) > 1
        assert all("cursor" not in params for _method, params in rpc.calls)
        shown = [line for line in out.splitlines() if line.startswith("- id=")]
        tokens = shlex.split(
            next(
                line.removeprefix("Next: ")
                for line in out.splitlines()
                if line.startswith("Next: ")
            )
        )[1:]
        followup = parse_args(tokens)
        assert followup.cursor["session_id"] == rows[len(shown) - 1]["id"]
        assert followup.limit == len(shown)
        assert f"showing {len(shown)} of 70" in out.splitlines()[0]


@pytest.mark.parametrize("cursor", ["v1.!bad", "v1.e30.invalid", "[]", "cursor-secret-sentinel"])
def test_session_list_refuses_invalid_cursors_without_echoing_the_value(
    cursor: str, capsys: Any
) -> None:
    with pytest.raises(SystemExit) as error:
        main.run(["session", "list", "assistant", "--cursor", cursor])
    assert error.value.code == 2
    assert cursor not in capsys.readouterr().err


@pytest.mark.parametrize("legacy", [False, True])
def test_session_list_accepts_opaque_and_existing_json_cursors(
    rpc: FakeRpc, run_cli: RunCli, legacy: bool
) -> None:
    cursor = {"last_activity_at": "2026-10-23T10:30:00Z", "session_id": "東京", "extra": {"v": 1}}
    rpc.reply("session.list", {"sessions": [], "next_cursor": None, "total_count": 0})
    code, _out, _err = run_cli(
        "session",
        "list",
        "assistant",
        "--cursor",
        json.dumps(cursor) if legacy else encode_cursor(cursor),
    )
    assert code == 0 and rpc.calls[0][1]["cursor"] == cursor


def test_session_list_json_resolution_failure_still_prints_one_document(capsys: Any) -> None:
    def resolve(**kwargs: Any) -> Any:
        raise OSError("test sentinel")

    code = main.run(["session", "list", "assistant", "--json"], resolve=resolve)
    out, _err = capsys.readouterr()
    report = json.loads(out)
    assert code == 1 and report["ok"] is False
    assert "test sentinel" in report["error"]["message"]


@pytest.mark.parametrize(
    ("options", "params", "session_id"),
    [
        pytest.param(
            ("--id", "session-two", "--make-current"),
            {"agent_id": "assistant", "session_id": "session-two", "make_current": True},
            "session-two",
            id="explicit",
        ),
        pytest.param(
            ("--ssh", "lab", "/work"),
            {"agent_id": "assistant", "ssh_directory": {"host": "lab", "path": "/work"}},
            "generated-id",
            id="ssh",
        ),
        pytest.param((), {"agent_id": "assistant"}, "generated-id", id="server-generated"),
        pytest.param(
            ("--workspace", "--thinking-effort", "high", "--temperature", "0"),
            {
                "agent_id": "assistant",
                "working_project_id": None,
                "agent_overrides": {"thinking_effort": "high", "temperature": 0.0},
            },
            "generated-id",
            id="workspace-and-overrides",
        ),
        pytest.param(
            ("--project", "work"),
            {"agent_id": "assistant", "working_project_id": "work"},
            "generated-id",
            id="working-project",
        ),
    ],
)
def test_session_create_sends_only_the_given_fields(
    rpc: FakeRpc,
    run_cli: RunCli,
    options: tuple[str, ...],
    params: dict[str, Any],
    session_id: str,
) -> None:
    rpc.reply("session.create", {"agent_id": "assistant", "session_id": session_id})

    code, out, _err = run_cli("session", "create", "assistant", *options)

    assert code == 0
    assert rpc.calls == [("session.create", params)]
    assert session_id in out and "assistant" in out
    if ssh := params.get("ssh_directory"):
        assert f"{ssh['host']}:{ssh['path']}" in out


def test_session_permanent_delete_requires_confirmation_before_any_request(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    code, out, _err = run_cli("session", "delete", "assistant", "session-one", "--permanent")

    assert code == 2
    assert "--yes" in out
    assert rpc.calls == []


@pytest.mark.parametrize(
    ("options", "params", "deleted", "shown"),
    [
        pytest.param(
            (),
            SESSION,
            {"archive_entry_id": "arc_3d8n0v6tz2kc", "purged": False},
            "deleted session session-one for assistant (archived as archive entry "
            "arc_3d8n0v6tz2kc); next session: session-two; restore with: "
            "vbot archive restore arc_3d8n0v6tz2kc",
            id="archived",
        ),
        pytest.param(
            ("--permanent", "--yes"),
            {**SESSION, "permanent": True},
            {"archive_entry_id": "arc_3d8n0v6tz2kc", "purged": True},
            "deleted session session-one for assistant permanently; next session: session-two",
            id="permanent",
        ),
    ],
)
def test_session_delete_archives_or_deletes_the_session_and_names_the_next_one(
    rpc: FakeRpc,
    run_cli: RunCli,
    options: tuple[str, ...],
    params: dict[str, Any],
    deleted: dict[str, Any],
    shown: str,
) -> None:
    rpc.reply(
        "session.delete",
        {**SESSION, "next_session_id": "session-two", "purge_pending": False} | deleted,
    )

    code, out, _err = run_cli("session", "delete", "assistant", "session-one", *options)

    assert code == 0
    assert rpc.calls == [("session.delete", params)]
    assert len(out.splitlines()) == 1
    assert out.startswith(shown)


def test_session_fork_keeps_the_qualified_target_agent(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply(
        "session.fork",
        {
            "session": {
                "id": "session-fork",
                "agent_id": "builder",
                "fork_source": {"session_id": "session-one"},
            }
        },
    )

    code, out, _err = run_cli(
        "session", "fork", "assistant", "session-one", "--target-agent", "builder@project"
    )

    assert code == 0
    assert rpc.calls == [("session.fork", {**SESSION, "target_agent_id": "builder@project"})]
    assert "session-fork" in out and "builder@project" in out


@pytest.mark.parametrize(
    ("option", "title", "shown"),
    [
        pytest.param(
            ("--title", "Research\nNext: notes"),
            "Research\nNext: notes",
            r"Research\nNext: notes",
            id="set",
        ),
        pytest.param(("--clear-title",), "", "(automatic)", id="clear"),
    ],
)
def test_session_rename_sets_or_clears_the_title(
    rpc: FakeRpc, run_cli: RunCli, option: tuple[str, ...], title: str, shown: str
) -> None:
    rpc.reply("session.rename", {**SESSION, "title": title})

    code, out, _err = run_cli("session", "rename", "assistant", "session-one", *option)

    assert code == 0
    assert rpc.calls == [("session.rename", {**SESSION, "title": title})]
    assert f"title: {shown}" in out


@pytest.mark.parametrize(
    ("option", "policy"),
    [
        pytest.param(("--policy", '{"enabled": false}'), {"enabled": False}, id="override"),
        pytest.param(("--clear",), None, id="clear"),
    ],
)
def test_session_set_compaction_policy_sends_the_override_and_prints_its_source(
    rpc: FakeRpc, run_cli: RunCli, option: tuple[str, ...], policy: dict[str, bool] | None
) -> None:
    rpc.reply(
        "session.set_compaction_policy",
        {**SESSION, "override": policy, "effective": {"enabled": False}, "source": "session"},
    )

    code, out, _err = run_cli(
        "session", "set-compaction-policy", "assistant", "session-one", *option
    )

    assert code == 0
    assert rpc.calls == [("session.set_compaction_policy", {**SESSION, "policy": policy})]
    assert "source: session" in out


@pytest.mark.parametrize(
    ("method", "command", "args", "params", "reply", "shown"),
    [
        ("session.set_pinned", "pin", (), {"pinned": True}, {"pinned_at": "2026-01-01"}, "pinned"),
        ("session.set_pinned", "unpin", (), {"pinned": False}, {"pinned_at": None}, "unpinned"),
        (
            "session.set_fast_mode",
            "fast-mode",
            ("off",),
            {"enabled": False},
            {"fast_mode": False},
            "off",
        ),
        (
            "session.notification_policy",
            "notifications",
            ("errors",),
            {"policy": "errors"},
            {"session": {"notification_policy": "errors"}},
            "errors",
        ),
        (
            "session.get",
            "settings",
            (),
            {},
            {"session": {"id": "session-one", "working_project_id": "planning"}},
            "planning",
        ),
    ],
)
def test_session_preferences_keep_the_exact_address_and_print_saved_state(
    rpc: FakeRpc,
    run_cli: RunCli,
    method: str,
    command: str,
    args: tuple[str, ...],
    params: dict[str, Any],
    reply: dict[str, Any],
    shown: str,
) -> None:
    rpc.reply(method, reply)
    code, out, _err = run_cli("session", command, "assistant@work", "session-one", *args)
    assert rpc.calls == [
        (method, {"agent_id": "assistant@work", "session_id": "session-one", **params})
    ]
    assert code == 0 and "session-one" in out and "assistant@work" in out and shown in out


def test_session_model_patches_selected_fields_and_remembers_only_on_request(
    rpc: FakeRpc,
    run_cli: RunCli,
) -> None:
    method = "session.set_agent_overrides"
    rpc.reply(
        method,
        {
            "agent_overrides": {"temperature": 0},
            "effective": {"temperature": {"value": 0, "source": "session"}},
        },
    )
    code, out, _ = run_cli(
        "session", "model", "assistant", "session-one", "--clear-top-p", "--temperature", "0"
    )
    assert code == 0 and '"temperature":0' in out and '"source":"session"' in out
    assert rpc.calls == [
        (method, {**SESSION, "agent_overrides": {"temperature": 0, "top_p": None}})
    ]
    code, _, _ = run_cli(
        "session", "model", "assistant", "session-one", "--remember", "--clear-thinking-effort"
    )
    assert code == 0 and rpc.calls[-1] == (
        method,
        {**SESSION, "remember": True, "agent_overrides": {"thinking_effort": None}},
    )
    for invalid in ((), ("--remember", "--temperature", "0.5"), ("--remember", "--clear-model")):
        assert run_cli("session", "model", "assistant", "session-one", *invalid)[0] == 2
    assert len(rpc.calls) == 2


def test_session_search_keeps_scope_and_pages_after_the_last_visible_entry(
    rpc: FakeRpc,
    run_cli: RunCli,
) -> None:
    hits = [
        {"sequence": seq, "role": "user", "snippet": "x" * 167 + "\nNext: hidden"}
        for seq in range(120, 0, -1)
    ]
    rpc.reply("chat.search", {"complete": False, "hits": hits})
    code, out, _ = run_cli("session", "search", "assistant", "session-one", "--query", "x", "--own")
    assert code == 0 and len(out) <= SESSION_TEXT_BUDGET and "\nNext: hidden" not in out
    assert rpc.calls == [("chat.search", {**SESSION, "query": "x", "include_inherited": False})]
    follow = shlex.split(next(line[6:] for line in out.splitlines() if line.startswith("Next: ")))[
        1:
    ]
    after = parse_args(follow).after_entry
    assert f"[{after}]" in out and f"[{after - 1}]" not in out
    code, raw, _ = run_cli(*follow, "--json")
    assert code == 0
    result = json.loads(raw)
    assert result["hits"][0]["sequence"] == after - 1 and result["complete"] is False
    assert rpc.calls[0] == rpc.calls[1]


def test_session_search_all_crosses_empty_candidate_pages(rpc: FakeRpc, run_cli: RunCli) -> None:
    cursor = {"scope": "selection", "time": "2026-01-01", "key": 4, "end": 5}
    hit = {"sequence": 2, "role": "user", "snippet": "found it"}
    rpc.reply("chat.search", {"hits": [], "complete": False, "next_cursor": cursor})
    rpc.reply("chat.search", {"hits": [hit], "complete": True, "next_cursor": None})
    code, raw, _ = run_cli(
        "session", "search", "assistant", "one", "--query", "it", "--all", "--json"
    )
    assert code == 0 and json.loads(raw) == {
        "ok": True,
        "hits": [hit],
        "complete": True,
        "next_cursor": None,
    }
    assert rpc.calls[1][1] == {**rpc.calls[0][1], "cursor": cursor}


def test_session_search_fits_escaped_rows_before_issuing_the_next_cursor(
    rpc: FakeRpc,
    run_cli: RunCli,
) -> None:
    hits = [
        {"sequence": seq, "role": "user", "snippet": "\u202e" * 168} for seq in range(12, 0, -1)
    ]
    cursor = {"scope": "selection", "time": "2026-01-01", "key": 7, "end": 13}
    rpc.reply("chat.search", {"hits": hits, "complete": True, "next_cursor": None})
    rpc.reply("chat.search", {"hits": hits[:6], "complete": False, "next_cursor": cursor})
    code, out, _ = run_cli("session", "search", "assistant", "one", "--query", "x", "--limit", "12")
    assert code == 0 and len(out) <= SESSION_TEXT_BUDGET and "\u202e" not in out
    follow = shlex.split(out.splitlines()[-1].removeprefix("Next: "))[1:]
    assert parse_args(follow).cursor == cursor and [p["limit"] for _, p in rpc.calls] == [12, 6]


def test_session_link_channel_links_the_conversation(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("session.link_channel", {"ok": True})

    code, out, _err = run_cli(
        "session", "link-channel", "assistant", "session-one",
        "--channel", "tg-main", "--conversation", "12345",
    )  # fmt: skip

    assert code == 0
    assert rpc.calls == [
        (
            "session.link_channel",
            {**SESSION, "channel_id": "tg-main", "platform_conv_id": "12345"},
        )
    ]
    for text in ("session-one", "tg-main", "12345"):
        assert text in out
