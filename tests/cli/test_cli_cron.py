"""Tests for the ``vbot automation`` commands: schedule options, RPC requests and output."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from cli import main
from cli.server_management import ServerInstance
from core.permissions import apply_preset
from tests.cli.cli_test_support import FakeRpc, RunCli

CREATE = (
    "automation",
    "create",
    "assistant",
    "--name",
    "Morning news",
    "--prompt",
    "Check the news",
)
CREATED = {"agent_id": "assistant", "prompt": "Check the news", "name": "Morning news"}
HOOK_URL = "https://vbot.example.com/api/hooks/job-1"


@pytest.mark.parametrize("mode", ["ordinary", "reselect", "incomplete", "missing"])
def test_cron_retry_delivery_preserves_or_explicitly_reselects_the_destination(
    rpc: FakeRpc, run_cli: RunCli, mode: str
) -> None:
    if mode == "missing":
        rpc.fail("automation.retry_delivery", "cron_job_not_found", "Unknown job")
    else:
        rpc.reply(
            "automation.retry_delivery",
            {
                "id": "job-1",
                "status": "completed",
                "rebound_notifications": 2,
                "delivery_progress": {"waiting": 3, "uncertain": 1, "platform_blocked": 0},
            },
        )
    options: tuple[str, ...] = (
        ("--channel", "chosen", "--chat", "42", "--thread", "7") if mode == "reselect" else ()
    )
    if mode == "incomplete":
        options = ("--channel", "chosen")
    code, out, _err = run_cli("automation", "retry-delivery", "job-1", *options)
    if mode == "incomplete":
        assert code != 0 and rpc.calls == []
        return
    expected: dict[str, Any] = {"id": "job-1"}
    if mode == "reselect":
        expected["delivery"] = {
            "kind": "chat",
            "channel_id": "chosen",
            "platform_target": "42",
            "thread_id": "7",
        }
    assert rpc.calls == [("automation.retry_delivery", expected)]
    assert code == (1 if mode == "missing" else 0)
    if mode != "missing":
        assert "job-1" in out and "waiting=3" in out and "uncertain=1" in out


def _webhook(reach: str = "internet") -> dict[str, Any]:
    return {
        "url": HOOK_URL,
        "path": "/api/hooks/job-1",
        "reach": reach,
        "last_received_at": None,
        "waiting": 0,
        "dropped": 0,
    }


@pytest.mark.parametrize(
    ("options", "schedule"),
    [
        pytest.param(
            ("--cron", "0 9 * * *", "--session", "session-one"),
            {"schedule_type": "cron", "cron_expression": "0 9 * * *", "session_id": "session-one"},
            id="recurring-in-session",
        ),
        pytest.param(
            ("--every", "15", "--repeat", "3"),
            {"schedule_type": "interval", "interval_seconds": 900, "repeat": 3},
            id="interval-minutes",
        ),
        pytest.param(
            ("--at", "2026-07-01T09:00:00+00:00"),
            {"schedule_type": "once", "run_at": "2026-07-01T09:00:00+00:00"},
            id="once",
        ),
        pytest.param(
            (
                "--every",
                "15",
                "--working-project",
                "builds",
                "--model",
                "test/model",
                "--thinking-effort",
                "low",
            ),
            {
                "schedule_type": "interval",
                "interval_seconds": 900,
                "working_project_id": "builds",
                "run_overrides": {"model": "test/model", "thinking_effort": "low"},
            },
            id="fixed-project-and-run-settings",
        ),
        pytest.param(
            ("--every", "15", "--no-project"),
            {"schedule_type": "interval", "interval_seconds": 900, "working_project_id": None},
            id="workspace",
        ),
        # The server reads the event time.
        pytest.param(
            ("--event", "evt_1", "--event-time", "start - 30m"),
            {"schedule_type": "event", "event_id": "evt_1", "event_time": "start - 30m"},
            id="event",
        ),
        pytest.param(
            (
                "--email",
                "mail-main",
                "--email-from",
                "ann@example.com",
                "--email-from",
                "@partner.org",
                "--email-subject",
                "Invoice",
            ),
            {
                "schedule_type": "email",
                "email": {
                    "channel_id": "mail-main",
                    "senders": ["ann@example.com", "@partner.org"],
                    "subject": "Invoice",
                },
            },
            id="email",
        ),
        pytest.param(
            ("--cron", "0 9 * * *", "--deliver", "app", "--watch", "https://example.com/status"),
            {
                "schedule_type": "cron",
                "cron_expression": "0 9 * * *",
                "delivery": {"kind": "app"},
                "watch": {"url": "https://example.com/status"},
            },
            id="app-delivery-and-page-watch",
        ),
        # A chat named alone can only mean delivery to it.
        pytest.param(
            (
                "--every",
                "15",
                "--channel",
                "telegram",
                "--chat",
                "-100123",
                "--watch",
                "git log -1",
            ),
            {
                "schedule_type": "interval",
                "interval_seconds": 900,
                "delivery": {
                    "kind": "chat",
                    "channel_id": "telegram",
                    "platform_target": "-100123",
                },
                "watch": {"command": "git log -1"},
            },
            id="chat-delivery-and-command-watch",
        ),
    ],
)
def test_cron_create_sends_the_schedule_fields(
    rpc: FakeRpc, run_cli: RunCli, options: tuple[str, ...], schedule: dict[str, Any]
) -> None:
    rpc.reply("automation.create", {"id": "job-1"})

    code, out, _err = run_cli(*CREATE, *options)

    assert code == 0
    assert rpc.calls == [("automation.create", CREATED | schedule)]
    assert "job-1" in out


@pytest.mark.parametrize("command", ["create", "update"])
@pytest.mark.parametrize("valid_file", [True, False])
def test_cron_prompt_file_is_decoded_before_the_request(
    rpc: FakeRpc, run_cli: RunCli, tmp_path: Path, command: str, valid_file: bool
) -> None:
    prompt = 'Prüfe den Build.\nAntworte mit "fertig".\n'
    source = tmp_path / "prompt.txt"
    source.write_bytes(prompt.encode("utf-16") if valid_file else b"\xffnot-valid")
    rpc.reply(f"automation.{command}", {"id": "job-one"})
    target = ("assistant", "--every", "15") if command == "create" else ("job-one",)

    code, _out, _err = run_cli("automation", command, *target, "--file", str(source))

    assert code == (0 if valid_file else 2)
    if valid_file:
        assert rpc.params(f"automation.{command}")["prompt"] == prompt
    else:
        assert rpc.calls == []


@pytest.mark.parametrize(
    "options",
    [
        pytest.param(
            ("--cron", "0 9 * * *", "--at", "2026-07-01T09:00:00+00:00"), id="cron-and-at"
        ),
        pytest.param((), id="no-schedule"),
        pytest.param(("--cron", "0 9 * * *", "--timezone", "Europe/Berlin"), id="per-job-timezone"),
        pytest.param(
            ("--every", "15", "--working-project", "builds", "--no-project"),
            id="conflicting-project",
        ),
    ],
)
def test_cron_create_rejects_invalid_schedule_options(
    rpc: FakeRpc, run_cli: RunCli, options: tuple[str, ...]
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        run_cli(*CREATE, *options)

    assert exc_info.value.code == 2
    assert rpc.calls == []


@pytest.mark.parametrize(
    ("options", "named"),
    [
        pytest.param(("--event-time", "end"), "--event", id="event-time-without-event"),
        pytest.param(("--deliver", "chat", "--channel", "telegram"), "--chat", id="chat-unnamed"),
        pytest.param(("--deliver", "app", "--chat", "-100123"), "--chat", id="chat-for-app"),
    ],
)
def test_cron_create_refuses_options_that_need_another(
    rpc: FakeRpc, run_cli: RunCli, options: tuple[str, ...], named: str
) -> None:
    code, out, _err = run_cli(*CREATE, "--cron", "0 9 * * *", *options)

    assert code == 2
    assert named in out
    assert rpc.calls == []


def test_cron_create_confirms_the_target_schedule_and_next_fire(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    rpc.reply(
        "automation.create",
        {
            "id": "job-1",
            "agent_id": "builder",
            "project_id": "vbot",
            "target": "builder@vbot",
            "name": "Build check",
            "prompt": "Check the build",
            "watch": {"command": "cat 'Plan  A\tB\nC\\n.txt'"},
            "schedule_type": "cron",
            "cron_expression": "0 9 * * *",
            "run_at": None,
            "status": "active",
            "next_fire_at": "2026-07-21T07:00:00+00:00",
            "last_outcome": None,
            "working_project_id": "vbot",
            "run_overrides": {"model": "test/model", "thinking_effort": "low"},
        },
    )

    code, out, _err = run_cli(
        "automation", "create", "builder@vbot", "--name", "Build check",
        "--prompt", "Check the build",
        "--watch", "cat 'Plan  A\tB\nC\\n.txt'",
        "--cron", "0 9 * * *",
    )  # fmt: skip

    assert code == 0
    assert rpc.params("automation.create")["agent_id"] == "builder@vbot"
    for text in (
        "name=Build check",
        r"watch=command[cat 'Plan  A\tB\nC\\n.txt']",
        "agent=builder@vbot",
        "next_fire_at=2026-07-21T07:00:00+00:00",
        "working_project=vbot",
        "model=test/model",
        "thinking_effort=low",
    ):
        assert text in out


def test_cron_list_prints_one_row_per_job(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply(
        "automation.list",
        {
            "system_timezone": "Europe/Berlin",
            "jobs": [
                {
                    "id": "job-1",
                    "agent_id": "assistant",
                    "name": "Morning news",
                    "prompt": "Check the news",
                    "schedule_type": "cron",
                    "cron_expression": "0 9 * * *",
                    "run_at": None,
                    "status": "active",
                    "next_fire_at": "2026-06-12T07:00:00+00:00",
                    "delivery": {"kind": "app"},
                    "notification_policy": "errors",
                    "watch": {"url": "https://example.com/news"},
                    "last_check_error": "Watch\ntimeout",
                    "last_error": "Earlier Run failed",
                },
                {
                    "id": "job-2",
                    "agent_id": "coder",
                    "name": "One-time audit",
                    "prompt": "A" * 100,
                    "session_id": "new",
                    "schedule_type": "once",
                    "cron_expression": None,
                    "run_at": "2026-07-01T09:00:00+00:00",
                    "status": "paused",
                    "next_fire_at": None,
                    "delivery": {
                        "kind": "chat",
                        "channel_id": "telegram",
                        "platform_target": "-100123",
                        "thread_id": "7",
                    },
                },
                {
                    "id": "job-3",
                    "agent_id": "assistant",
                    "name": "Prepare standup",
                    "prompt": "Prepare the standup",
                    "schedule_type": "event",
                    "schedule": "start - 30m",
                    "event_id": "evt_1",
                    "status": "active",
                    "next_fire_at": "2026-06-15T06:30:00+00:00",
                },
                {
                    "id": "job-1",
                    "agent_id": "assistant",
                    "name": "Triage issues",
                    "prompt": "Triage the issue",
                    "schedule_type": "webhook",
                    "status": "active",
                    "next_fire_at": None,
                    "webhook": _webhook(),
                },
            ],
        },
    )

    code, out, _err = run_cli("automation", "list")

    assert code == 0
    assert rpc.calls == [("automation.list", {})]
    assert "system_timezone=Europe/Berlin" in out.splitlines()[0]
    assert out.splitlines()[1:] == [
        "- name=Morning news id=job-1 agent=assistant status=active "
        "schedule=cron[0 9 * * *] remaining_runs=unlimited "
        "next_fire_at=2026-06-12T07:00:00+00:00 session=new notification_policy=errors "
        r"delivery=app watch=url[https://example.com/news] last_check_error=Watch\ntimeout "
        "last_outcome=- last_error=Earlier Run failed prompt=Check the news",
        "- name=One-time audit id=job-2 agent=coder status=paused "
        "schedule=once[2026-07-01T09:00:00+00:00] remaining_runs=1 "
        "next_fire_at=- session_id=new delivery=chat[telegram -100123 7] watch=- "
        "last_outcome=- last_error=- prompt=" + "A" * 57 + "...",
        "- name=Prepare standup id=job-3 agent=assistant status=active "
        "schedule=event[evt_1 start - 30m] remaining_runs=unlimited "
        "next_fire_at=2026-06-15T06:30:00+00:00 session=new delivery=none watch=- "
        "last_outcome=- last_error=- prompt=Prepare the standup",
        "- name=Triage issues id=job-1 agent=assistant status=active "
        f"schedule=webhook[{HOOK_URL}] remaining_runs=unlimited "
        "next_fire_at=- session=new delivery=none watch=- last_outcome=- last_error=- "
        "prompt=Triage the issue",
    ]
    code, out, _err = run_cli("automation", "list", "--limit", "1", "--json")
    assert code == 0
    page = json.loads(out)["result"]
    assert page["system_timezone"] == "Europe/Berlin"
    assert [job["id"] for job in page["jobs"]] == ["job-1"]


def test_cron_list_keeps_the_startup_budget_after_failure(rpc: FakeRpc, run_cli: RunCli) -> None:
    startup = {"schedule_type": "startup", "startup_mode": "once"}
    jobs = [
        {**startup, "id": "finished", "status": "completed", "remaining_runs": 0},
        {**startup, "id": "admitted", "status": "failed", "remaining_runs": 0},
        {**startup, "id": "refused", "status": "failed", "remaining_runs": 1},
    ]
    rpc.reply("automation.list", {"jobs": jobs})

    code, out, _ = run_cli("automation", "list")
    assert code == 0
    counts = [int(value) for value in re.findall(r"remaining_runs=(\d+)", out)]
    code, data, _ = run_cli("automation", "list", "--json")
    assert code == 0
    assert (
        counts == [row["remaining_runs"] for row in json.loads(data)["result"]["jobs"]] == [0, 0, 1]
    )


@pytest.mark.parametrize("incomplete", [False, True])
def test_cron_list_reports_the_empty_state(rpc: FakeRpc, run_cli: RunCli, incomplete: bool) -> None:
    rpc.reply("automation.list", {"jobs": [], "catalog_incomplete": incomplete})

    code, out, _err = run_cli("automation", "list")

    assert code == 0
    assert out.strip()
    code, data, _ = run_cli("automation", "list", "--limit", "1", "--json")
    document = json.loads(data)
    assert code == 0 and document["result"]["jobs"] == []
    assert document["result"]["page"]["total"] == (None if incomplete else 0)
    if incomplete:
        assert document["result"]["incomplete"] is True
        assert document["warnings"][0] in out
        code, data, _ = run_cli("automation", "show", "unknown", "--json")
        assert code == 1 and json.loads(data)["result"]["incomplete"] is True
    else:
        assert "incomplete" not in document["result"] and "warnings" not in document


@pytest.mark.parametrize(
    "jobs",
    [
        pytest.param([], id="no-jobs"),
        pytest.param([{"id": "another"}], id="other-job"),
        pytest.param(
            [{"id": "wanted", "prompt": "long prompt " * 40, "session_id": "pinned"}],
            id="exact-job",
        ),
    ],
)
def test_cron_show_prints_exactly_the_complete_saved_job(
    rpc: FakeRpc, run_cli: RunCli, jobs: list[dict[str, Any]]
) -> None:
    rpc.reply("automation.list", {"jobs": jobs, "system_timezone": "America/New_York"})

    code, out, _err = run_cli("automation", "show", "wanted")

    assert rpc.calls == [("automation.list", {})]
    if jobs and jobs[0]["id"] == "wanted":
        expected = {**jobs[0], "system_timezone": "America/New_York"}
        assert (code, json.loads(out)) == (0, expected)
        code, out, _err = run_cli("automation", "show", "wanted", "--json")
        assert (code, json.loads(out)["result"]) == (0, expected)
    else:
        assert code == 1


@pytest.mark.parametrize(
    ("options", "changes"),
    [
        pytest.param(
            ("--cron", "30 7 * * 1-5"),
            {"schedule_type": "cron", "cron_expression": "30 7 * * 1-5"},
            id="schedule",
        ),
        pytest.param(("--status", "paused"), {"status": "paused"}, id="status"),
        pytest.param(("--repeat", "2"), {"repeat": 2}, id="limit-runs"),
        pytest.param(("--clear-repeat",), {"repeat": None}, id="unlimited-runs"),
        pytest.param(
            ("--no-project", "--clear-model", "--clear-thinking-effort"),
            {"working_project_id": None, "run_overrides": {"model": None, "thinking_effort": None}},
            id="clear-execution-overrides",
        ),
        pytest.param(
            ("--thinking-effort", "high"),
            {"run_overrides": {"thinking_effort": "high"}},
            id="effort-patch-keeps-model",
        ),
        pytest.param(
            ("--permissions", '{"write": "scratch"}'),
            {"permission_rules": {"write": "scratch"}},
            id="job-permissions",
        ),
        pytest.param(
            ("--permissions", "work-dir"),
            {"permission_rules": apply_preset("work_dir", {})},
            id="job-permission-preset",
        ),
        pytest.param(("--clear-permissions",), {"permission_rules": None}, id="agent-permissions"),
        pytest.param(
            ("--event", "evt_1", "--event-time", "end + 1h"),
            {"schedule_type": "event", "event_id": "evt_1", "event_time": "end + 1h"},
            id="event",
        ),
        # A job already bound to an event keeps it.
        pytest.param(("--event-time", "end"), {"event_time": "end"}, id="event-time"),
        pytest.param(
            ("--deliver", "chat", "--channel", "slack", "--chat", "C01", "--thread", "1712.5"),
            {
                "delivery": {
                    "kind": "chat",
                    "channel_id": "slack",
                    "platform_target": "C01",
                    "thread_id": "1712.5",
                }
            },
            id="chat-delivery",
        ),
        pytest.param(
            ("--deliver", "none", "--clear-watch"),
            {"delivery": {"kind": "none"}, "watch": None},
            id="no-delivery-no-watch",
        ),
        pytest.param(
            ("--watch", "git log -1", "--watch-runs", "always"),
            {"watch": {"command": "git log -1", "always": True}},
            id="watch-runs-always",
        ),
    ],
)
def test_cron_update_sends_only_the_given_changes(
    rpc: FakeRpc, run_cli: RunCli, options: tuple[str, ...], changes: dict[str, Any]
) -> None:
    rpc.reply("automation.update", {"ok": True})

    code, out, _err = run_cli("automation", "update", "job-1", *options)

    assert code == 0
    assert rpc.calls == [("automation.update", {"id": "job-1", **changes})]
    assert "job-1" in out


@pytest.mark.parametrize(
    ("options", "confirmed"),
    [
        (("--same-session",), {"session_rule": "same", "session_id": None}),
        (("--clear-session",), {"session_rule": "new", "session_id": None}),
        (("--session", "pinned"), {"session_id": "pinned"}),
        (("--notification-policy", "muted"), {"notification_policy": "all"}),
    ],
)
def test_cron_update_reports_the_confirmed_settings(
    rpc: FakeRpc, run_cli: RunCli, options: tuple[str, ...], confirmed: dict[str, Any]
) -> None:
    rpc.reply("automation.update", {"id": "job", **confirmed})
    code, out, _ = run_cli("automation", "update", "job", *options, "--json")
    assert code == 0
    assert json.loads(out)["result"] == {"id": "job", **confirmed}
    if "notification_policy" in confirmed:
        code, out, _ = run_cli("automation", "update", "job", *options)
        assert code == 0
        assert "notification_policy=all" in out


@pytest.mark.parametrize(
    ("stored", "options", "watch"),
    [
        pytest.param(
            {"command": "git log -1"},
            ("--watch-runs", "always"),
            {"command": "git log -1", "always": True},
            id="mode-only",
        ),
        pytest.param(
            {"command": "git log -1", "always": True},
            ("--watch", "git status"),
            {"command": "git status", "always": True},
            id="target-keeps-mode",
        ),
    ],
)
def test_cron_update_keeps_what_the_watch_options_leave_out(
    rpc: FakeRpc,
    run_cli: RunCli,
    stored: dict[str, Any],
    options: tuple[str, ...],
    watch: dict[str, Any],
) -> None:
    rpc.reply("automation.list", {"jobs": [{"id": "job-1", "watch": stored}]})
    rpc.reply("automation.update", {"ok": True})

    code, _out, _err = run_cli("automation", "update", "job-1", *options)

    assert code == 0
    assert rpc.calls[-1] == (
        "automation.update",
        {"id": "job-1", "watch": watch, "trigger_base": {"watch": stored}},
    )


@pytest.mark.parametrize(
    ("options", "email"),
    [
        pytest.param(
            ("--email-subject", "Invoice"),
            {"channel_id": "mail-main", "senders": ["ann@example.com"], "subject": "Invoice"},
            id="subject-keeps-channel-and-senders",
        ),
        pytest.param(
            ("--email", "mail-other", "--clear-email-from"),
            {"channel_id": "mail-other", "senders": [], "subject": "Bill"},
            id="channel-and-any-sender",
        ),
    ],
)
def test_cron_update_keeps_what_the_email_options_leave_out(
    rpc: FakeRpc, run_cli: RunCli, options: tuple[str, ...], email: dict[str, Any]
) -> None:
    stored = {
        "channel_id": "mail-main",
        "senders": ["ann@example.com"],
        "subject": "Bill",
        "waiting": 2,
    }
    rpc.reply("automation.list", {"jobs": [{"id": "job-1", "email": stored}]})
    rpc.reply(
        "automation.update",
        {"id": "job-1", "schedule_type": "email", "email": {**email, "waiting": 2}},
    )

    code, out, _err = run_cli("automation", "update", "job-1", *options)

    assert code == 0
    assert rpc.calls[-1][1]["email"] == email
    assert rpc.calls[-1][1]["trigger_base"] == {
        "email": {key: value for key, value in stored.items() if key != "waiting"}
    }
    assert f"schedule=email[{email['channel_id']}" in out
    assert "mails_waiting=2" in out


def test_email_filters_need_an_email_job(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("automation.list", {"jobs": [{"id": "job-1", "email": None}]})

    created, created_out, _err = run_cli(*CREATE, "--every", "15", "--email-subject", "Bill")
    updated, updated_out, _err = run_cli("automation", "update", "job-1", "--email-from", "@a.org")

    assert (created, updated) == (2, 2)
    assert "narrow an --email <channel-id> job" in created_out
    assert "automation job-1 runs on no mail; add --email <channel-id>" in updated_out
    assert [method for method, _params in rpc.calls] == ["automation.list"]


def test_watch_runs_needs_a_watch(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("automation.list", {"jobs": [{"id": "job-1", "watch": None}]})

    created, created_out, _err = run_cli(*CREATE, "--every", "15", "--watch-runs", "always")
    updated, updated_out, _err = run_cli("automation", "update", "job-1", "--watch-runs", "always")

    assert (created, updated) == (2, 2)
    assert "--watch-runs needs --watch <command-or-url>" in created_out
    assert "automation job-1 has none" in updated_out
    assert [method for method, _params in rpc.calls] == ["automation.list"]


def test_cron_update_without_changes_names_every_option(rpc: FakeRpc, run_cli: RunCli) -> None:
    code, out, _err = run_cli("automation", "update", "job-1")

    assert code == 2
    assert rpc.calls == []
    for option in (
        "--agent",
        "--name",
        "--prompt",
        "--cron",
        "--every",
        "--at",
        "--event",
        "--webhook",
        "--email",
        "--event-time",
        "--repeat",
        "--clear-repeat",
        "--session",
        "--status",
        "--deliver",
        "--watch",
    ):
        assert option in out


@pytest.mark.parametrize("command", ["delete", "enable", "disable"])
def test_cron_job_commands_address_the_job_by_id(
    rpc: FakeRpc, run_cli: RunCli, command: str
) -> None:
    rpc.reply(f"automation.{command}", {"ok": True, "durability_warning": "Unconfirmed flush"})

    code, out, _err = run_cli("automation", command, "job-1")

    assert code == 0
    assert rpc.calls == [(f"automation.{command}", {"id": "job-1"})]
    assert "job-1" in out and "Unconfirmed flush" in out


@pytest.mark.parametrize(
    ("command", "reach"),
    [
        pytest.param(CREATE, "internet", id="create"),
        # Only a caller on the same computer reaches it, so GitHub cannot.
        pytest.param(("automation", "update", "job-1"), "computer", id="update"),
    ],
)
def test_a_webhook_job_prints_its_url_and_secret(
    rpc: FakeRpc, run_cli: RunCli, command: tuple[str, ...], reach: str
) -> None:
    method = f"automation.{command[1]}"
    rpc.reply(method, {"id": "job-1", "schedule_type": "webhook", "webhook": _webhook(reach)})
    rpc.reply("automation.secret", {"secret": "vbw_s3cret", "webhook": _webhook(reach)})

    code, out, _err = run_cli(*command, "--webhook")

    assert code == 0
    assert rpc.calls[0][1]["schedule_type"] == "webhook"
    assert rpc.calls[1] == ("automation.secret", {"id": "job-1"})
    assert f"schedule=webhook[{HOOK_URL}]" in out
    assert f"url: {HOOK_URL}" in out
    assert "secret: vbw_s3cret" in out
    assert '"Authorization: Bearer vbw_s3cret"' in out
    assert ("cannot reach this URL" in out) is (reach != "internet")


def test_a_created_webhook_job_names_how_to_show_an_unreadable_secret(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    warning = "Unconfirmed directory flush"
    rpc.reply(
        "automation.create",
        {
            "id": "job-1",
            "schedule_type": "webhook",
            "webhook": _webhook(),
            "durability_warning": warning,
        },
    )
    rpc.fail("automation.secret", "storage_error", "The Secret Store is locked")

    code, out, _err = run_cli(*CREATE, "--webhook")

    assert code == 0
    assert "job-1" in out
    assert "vbot automation secret job-1 --host" in out and warning in out
    assert [method for method, _ in rpc.calls] == ["automation.create", "automation.secret"]


@pytest.mark.parametrize(
    ("options", "method"),
    [
        pytest.param((), "automation.secret", id="show"),
        pytest.param(("--rotate",), "automation.rotate_secret", id="rotate"),
    ],
)
def test_cron_secret_shows_or_replaces_the_secret_with_the_url(
    rpc: FakeRpc, run_cli: RunCli, options: tuple[str, ...], method: str
) -> None:
    rpc.reply(method, {"secret": "vbw_s3cret", "webhook": _webhook()})

    code, out, _err = run_cli("automation", "secret", "job-1", *options)

    assert code == 0
    assert rpc.calls == [(method, {"id": "job-1"})]
    assert f"url: {HOOK_URL} (reachable from the internet)" in out
    assert "secret: vbw_s3cret" in out
    assert ("old secret" in out) is bool(options)


@pytest.mark.parametrize(
    ("flags", "kind", "fields"),
    [
        (
            ("--task", "--name", "Program", "--notification-policy", "muted"),
            "task",
            {"name": "Program", "notification_policy": "muted"},
        ),
        (
            ("--on-startup", "always", "--prompt", "Check updates", "--same-session"),
            "startup",
            {"prompt": "Check updates", "startup_mode": "always", "session_rule": "same"},
        ),
    ],
)
def test_program_and_startup_automation(
    rpc: FakeRpc, run_cli: RunCli, flags: tuple[str, ...], kind: str, fields: dict[str, Any]
) -> None:
    rpc.reply("automation.create", {"id": "job", "schedule_type": kind})
    rpc.reply("automation.secret", {"secret": "test", "webhook": {"path": "/api/inputs/job"}})
    code, _, _ = run_cli("automation", "create", "assistant", *flags)
    assert code == 0
    assert rpc.calls[0] == (
        "automation.create",
        {"agent_id": "assistant", "schedule_type": kind, **fields},
    )


@pytest.mark.parametrize("job", [None, "job"])
def test_run_history_keeps_the_page_scope_and_acknowledges_only_seen_notifications(
    rpc: FakeRpc,
    run_cli: RunCli,
    job: str | None,
) -> None:
    method = "automation.runs" if job else "automation.recent_runs"
    row = {
        "run_id": "run_a",
        "run_key": 8,
        "started_at": "2026-12-02T10:00:00.000000Z",
        "agent_id": "a",
        "project_id": "p",
        "session_id": "s",
        "status": "failed",
        "schedule_id": "job",
    }
    rpc.reply(method, {"runs": [row], "next_before": 8})
    options = [job] if job else ["--failed"]
    code, data, _ = run_cli("automation", "runs", *options, "--limit", "1", "--before", "9")
    assert code == 0 and "run_a" in data and "a@p" in data
    assert "Next: vbot automation runs " + options[0] in data and "--before 8" in data
    assert rpc.params(method) == {
        "limit": 1,
        "before": 9,
        **({"id": job} if job else {"failed_only": True}),
    }
    next_row = {
        **row,
        "run_id": "run_b",
        "run_key": 10,
        "started_at": "2026-12-02T09:57:00.000000Z",
    }
    rpc.reply(method, {"runs": [next_row], "next_before": None})
    code, out, _ = run_cli("automation", "runs", *options, "--limit", "1", "--all", "--json")
    assert code == 0 and json.loads(out) == {"runs": [row, next_row], "next_before": None}
    expected_filter = {"id": job} if job else {"failed_only": True}
    assert rpc.calls[-2:] == [
        (method, {"limit": 1, **expected_filter}),
        (method, {"limit": 1, "before": 8, **expected_filter}),
    ]
    if job:
        rpc.reply("automation.mark_read", {"marked_read": 1})
        rpc.reply("automation.mark_read", {"marked_read": 0, "unread_alert_at": "newer-time"})
        rpc.reply(
            "automation.mark_read",
            {"marked_read": 0, "unread_alert_at": None, "durability_warning": "Unconfirmed flush"},
        )
        assert (
            run_cli("automation", "mark-read", job, "--through", "8", "--alert-at", "timestamp")[0]
            == 0
        )
        assert rpc.params("automation.mark_read") == {
            "id": job,
            "through": 8,
            "alert_at": "timestamp",
        }
        code, out, _ = run_cli("automation", "mark-read", job, "--alert-at", "old-time")
        assert code == 0 and "newer-time" in out and "old-time" not in out
        code, out, _ = run_cli("automation", "mark-read", job, "--alert-at", "newer-time", "--json")
        assert code == 0 and json.loads(out)["result"]["unread_alert_at"] is None
        assert json.loads(out)["warnings"] == ["Unconfirmed flush"]


def test_reminder_conversion_and_event_discovery_use_the_series_id(
    rpc: FakeRpc, run_cli: RunCli
) -> None:
    rpc.reply("automation.convert_to_reminder", {"job": {"id": "job"}, "event": {"id": "event"}})
    timed = {
        "event_id": "event",
        "all_day": False,
        "title": "Appointment",
        "start": "2026-10-25T02:15:00",
        "timezone": "Europe/Berlin",
    }
    first = "2026-10-25T00:15:00+00:00"
    second = "2026-10-25T01:15:00+00:00"
    rpc.reply(
        "calendar.window",
        {
            "occurrences": [
                {**timed, "id": "occurrence_a", "start_utc": second},
                {**timed, "id": "occurrence_b", "start_utc": first},
                {
                    "id": "day",
                    "event_id": "day",
                    "title": "All day",
                    "all_day": True,
                    "start": "2026-10-25",
                    "start_utc": "2026-10-24T22:00:00+00:00",
                },
            ],
            "calendar_incomplete": False,
            "system_timezone": "Europe/Berlin",
        },
    )
    converted = run_cli("automation", "convert-to-reminder", "job")
    assert converted[0] == 0 and "event" in converted[1] and "job" in converted[1]
    for options in ((), ("--all",)):
        code, out, _ = run_cli("automation", "events", "2026-10-25", "2026-10-25", *options)
        assert code == 0 and out.count("event 2026-10-25T02:15:00 Europe/Berlin") == 2
        assert out.index(first) < out.index(second) and "occurrence_" not in out
        assert out.count("Appointment") == 2
        assert "day 2026-10-25" in out and "2026-10-24T22:00" not in out
    assert rpc.calls == [
        ("automation.convert_to_reminder", {"id": "job"}),
        ("calendar.window", {"from": "2026-10-25", "to": "2026-10-25"}),
        ("calendar.window", {"from": "2026-10-25", "to": "2026-10-25"}),
    ]


@pytest.mark.parametrize(
    ("command", "report", "value"),
    [
        (
            "activity",
            {
                "jobs": {"job": {"notification_count": 1, "alert_at": "alert-time"}},
                "notification_count": 1,
            },
            "alert-time",
        ),
        (
            "overview",
            {
                "summary": {"day": {}, "week": {}, "running": 0},
                "upcoming": {"days": [{"job_id": "job", "count": 5, "capped": True}]},
            },
            "5+",
        ),
    ],
)
def test_automation_reports_expose_attention_and_schedule_bounds(
    rpc: FakeRpc,
    run_cli: RunCli,
    command: str,
    report: dict[str, Any],
    value: str,
) -> None:
    rpc.reply("automation." + command, report)
    code, out, _ = run_cli("automation", command)
    assert code == 0 and "job" in out and value in out
    assert json.loads(run_cli("automation", command, "--json")[1]) == report


@pytest.mark.parametrize("view", ["events", "overview", "activity"])
def test_automation_text_pages_resume_after_every_visible_row(
    rpc: FakeRpc,
    run_cli: RunCli,
    instance: ServerInstance,
    capsys: pytest.CaptureFixture[str],
    view: str,
) -> None:
    ids = [f"item_{i:04d}" for i in range(100)]
    args = ["automation", view]
    stamp = "2026-12-02T16:00:00.000000Z"
    report: dict[str, Any]
    if view == "events":
        args.extend(["2026-12-01", "2026-12-07"])
        report = {
            "calendar_incomplete": False,
            "cron_incomplete": False,
            "occurrences": [
                {
                    "id": "occ_" + key,
                    "event_id": key,
                    "start": stamp,
                    "timezone": "Europe/Berlin",
                    "title": "X" * (12000 if key == ids[5] else 210),
                }
                for key in ids
            ],
        }
        method = "calendar.window"
    elif view == "activity":
        report = {
            "notification_count": len(ids),
            "jobs": {key: {"notification_count": 1, "alert_at": stamp} for key in ids},
        }
        method = "automation.activity"
    else:
        report = {
            "summary": {"day": {}, "week": {}, "running": 0},
            "upcoming": {
                "incomplete": False,
                "days": [
                    {"date": "2026-12-02", "job_id": key, "count": 4, "first_fire_at": stamp}
                    for key in ids
                ],
            },
        }
        method = "automation.overview"
    with pytest.raises(SystemExit) as conflict:
        run_cli(*args, "--all", "--limit", "1")
    assert conflict.value.code == 2 and not rpc.calls
    assert "--limit" in capsys.readouterr().err
    rpc.reply(method, report)
    shown: list[str] = []
    cursor: list[str] = []
    for _ in range(10):
        code, output, _err = run_cli(*args, *cursor)
        page = re.findall(r"(?m)^item_\d{4}", output)
        assert code == 0 and len(output) <= 10_000 and 0 < len(page) <= 40
        shown.extend(page)
        next_page = re.search(r"(?m)^Next: vbot (.+) --cursor (v1\.[A-Za-z0-9_-]+) --host ", output)
        if next_page is None:
            break
        assert next_page[1] == " ".join(args)
        cursor = ["--cursor", next_page[2]]
    assert shown == ids
    # The fake returns the same boundary row at a different server address.
    other = [
        "--host",
        instance.host,
        "--port",
        str(instance.port + 1),
        "--data-dir",
        str(instance.data_dir),
    ]
    assert main.run([*args, *cursor, *other]) == 1
    out, err = capsys.readouterr()
    assert "--cursor" in out and "item_" not in out and "vbot automation list" not in err
    assert json.loads(run_cli(*args, "--json")[1]) == report
    code, whole, _ = run_cli(*args, "--all")
    assert code == 0 and re.findall(r"(?m)^item_\d{4}", whole) == ids and "Next:" not in whole
    code, short, _ = run_cli(*args, "--limit", "2")
    assert code == 0 and "--limit 2 --cursor" in short
    assert re.findall(r"(?m)^item_\d{4}", short) == ids[:2]
    if view != "activity":
        if view == "overview":
            report["upcoming"]["incomplete"] = True
        else:
            report["calendar_incomplete"] = True
        rpc.reply(method, report)
        # The fake keeps its last response until the next queued response is reached.
        run_cli(*args)
        code, out, _ = run_cli(*args, "--all", "--json")
        answer = json.loads(out)
        assert code == 1 and answer["ok"] is False and answer["result"] == report
        if view == "overview":
            report["upcoming"]["incomplete"] = False
            report["timeline"] = {"runs_truncated": True, "next_before": 7}
            rpc.reply(method, report)
            run_cli(*args)
            code, out, _ = run_cli(*args, "--all", "--json")
            answer = json.loads(out)
            assert code == 1 and answer["result"] == report
            assert "automation runs --failed" in answer["error"]["message"]


def test_long_run_history_resumes_after_the_last_run_actually_shown(
    rpc: FakeRpc,
    run_cli: RunCli,
) -> None:
    rows = [
        {
            "run_key": key,
            "run_id": f"run_{key}",
            "agent_id": "a" * 170,
            "project_id": "p" * 140,
            "session_id": "s" * 125,
        }
        for key in range(50, 0, -1)
    ]
    rpc.reply("automation.recent_runs", {"runs": rows, "next_before": None})
    code, out, _err = run_cli("automation", "runs", "--limit", "50")
    shown = re.findall(r"(?m)^run_(\d+) ", out)
    assert code == 0 and len(out) <= 10000 and 0 < len(shown) < 50
    assert f"--before {shown[-1]} --host" in out
    code, out, _ = run_cli("automation", "runs", "--all", "--limit", "50")
    assert code == 0 and [int(k) for k in re.findall(r"(?m)^run_(\d+) ", out)] == list(
        range(50, 0, -1)
    )


def test_automation_runs_refuses_a_nonadvancing_continuation(rpc: FakeRpc, run_cli: RunCli) -> None:
    rpc.reply("automation.recent_runs", {"runs": [{"run_key": 7}], "next_before": 7})
    code, out, _ = run_cli("automation", "runs", "--limit", "1", "--all", "--json")
    assert code == 1 and "continuation" in json.loads(out)["error"]["message"]
    assert len(rpc.calls) == 2
