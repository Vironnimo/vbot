"""The cron Tool against a real CronService: canonical calls, results, and errors."""

from __future__ import annotations

import asyncio
import json
import re
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

import core.tools.cron as cron_tool_module
from core.automation.cron import (
    CronDelivery,
    CronJobStatus,
    CronNotification,
    CronStorageError,
    CronWatch,
    WatchCheckError,
)
from core.channels import InboundMail
from core.chat import ReplySurface
from core.permissions import BoundaryContext, PermissionBoundary, normalize_permission_rules
from core.projects import (
    AgentResolutionError,
    ResolutionAgentNotFoundError,
    ResolutionProjectNotFoundError,
)
from core.sessions import SessionAddress
from core.tools import definition_change_announced
from core.tools._cron_arguments import render_call
from core.tools.cron import CRON_TOOL_NAME, CRON_TOOL_PARAMETERS
from tests.core.automation.cron_test_support import fail_cron_sync
from tests.core.tools.scheduling_tool_support import (
    WEBHOOK_BASE_URL,
    CronTool,
    cron_tool,
    scheduling_tools,
)

PROMPT = "Check the nightly build and summarize failures."
BERLIN_TIME = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+0[12]:00"


def _error(envelope: dict[str, Any]) -> dict[str, Any]:
    assert envelope["ok"] is False
    return cast(dict[str, Any], envelope["error"])


def test_schema_advertises_only_the_canonical_fields(tmp_path: Path) -> None:
    properties = cast(dict[str, Any], CRON_TOOL_PARAMETERS["properties"])
    # Only the canonical status selector is advertised.
    assert list(properties) == [
        "action",
        "id",
        "status",
        "target",
        "name",
        "prompt",
        "schedule",
        "event_id",
        "repeat",
        "session",
        "deliver",
        "working_project",
        "model",
        "thinking_effort",
        "notification_policy",
        "watch",
        "watch_runs",
        "email_channel",
        "email_from",
        "email_subject",
    ]
    assert properties["deliver"]["enum"] == ["here", "app", "none"]
    assert properties["status"]["enum"] == ["active", "paused", "completed", "failed", "missed"]
    assert properties["action"]["enum"] == [
        "create",
        "list",
        "update",
        "delete",
        "enable",
        "disable",
    ]
    assert CRON_TOOL_PARAMETERS["required"] == ["action"]
    assert properties["repeat"]["type"] == "integer"
    assert properties["repeat"]["minimum"] == 0
    assert all(
        isinstance(property_schema.get("description"), str) and property_schema["description"]
        for property_schema in properties.values()
    )
    tool = cron_tool(tmp_path)
    current = next(
        definition
        for definition in tool.registry.provider_definitions()
        if definition["name"] == CRON_TOOL_NAME
    )
    pinned = deepcopy(current)
    pinned["parameters"]["properties"]["repeat"].update(type=["integer", "null"], minimum=1)
    # Sessions must adopt the integer schema before null dialects normalize to 0.
    assert definition_change_announced(
        tool.registry.get(CRON_TOOL_NAME).announce_changes, pinned, current
    )
    pinned = deepcopy(current)
    del pinned["parameters"]["properties"]["status"]
    assert definition_change_announced(
        tool.registry.get(CRON_TOOL_NAME).announce_changes, pinned, current
    )


def test_create_returns_the_job_without_echoing_the_prompt(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)

    envelope, text = tool.call(
        {"action": "create", "name": "Build check", "prompt": PROMPT, "schedule": "0 9 * * *"}
    )

    assert envelope["ok"] is True
    job = tool.only_job()
    assert (job.agent_id, job.project_id, job.status) == ("agent-one", None, "active")
    assert (job.schedule_type, job.cron_expression, job.remaining_runs) == (
        "cron",
        "0 9 * * *",
        None,
    )
    assert job.prompt == PROMPT
    assert text.splitlines()[:4] == [
        f"id: {job.id}",
        "name: Build check",
        "status: active",
        "schedule: 0 9 * * *",
    ]
    assert re.search(r"^next_run: \d{4}-\d\d-\d\dT09:00:00\+0[12]:00$", text, re.MULTILINE)
    assert "target: agent-one" in text
    assert PROMPT not in text
    assert "repeat" not in text
    tool.trigger.trigger_run.assert_not_called()


def test_create_defaults_to_current_agent_and_project(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)

    _envelope, text = tool.call(
        {"action": "create", "prompt": PROMPT, "schedule": "0 9 * * *"}, project_id="vbot"
    )

    job = tool.only_job()
    assert (job.agent_id, job.project_id) == ("agent-one", "vbot")
    assert "target: agent-one@vbot" in text


def test_create_derives_the_name_from_the_prompt(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)

    _envelope, text = tool.call(
        {"action": "create", "prompt": "Run this later", "schedule": "*/5 * * * *"}
    )

    assert tool.only_job().name == "Run this later"
    assert "name: Run this later" in text


def test_limited_interval_shows_the_remaining_fires(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)

    _envelope, text = tool.call(
        {"action": "create", "prompt": PROMPT, "schedule": "every 2h", "repeat": 3}
    )

    job = tool.only_job()
    assert (job.schedule_type, job.interval_seconds, job.remaining_runs) == ("interval", 7200, 3)
    assert "schedule: every 2h" in text
    assert "repeat: 3" in text


def test_one_time_job_shows_its_local_time_once(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)

    _envelope, text = tool.call(
        {"action": "create", "prompt": PROMPT, "schedule": "2030-01-01T09:00"}
    )

    job = tool.only_job()
    assert (job.schedule_type, job.remaining_runs) == ("once", 1)
    assert "schedule: 2030-01-01T09:00:00+01:00" in text
    # The time is the next run; it is not repeated.
    assert "next_run" not in text
    assert "repeat" not in text


@pytest.mark.parametrize(
    ("action", "send_schedule"), [("create", True), ("update", True), ("update", False)]
)
@pytest.mark.parametrize("repeat", [2, 0, None, "unlimited"])
def test_one_time_schedule_refuses_another_repeat(
    tmp_path: Path, action: str, send_schedule: bool, repeat: int | str | None
) -> None:
    tool = cron_tool(tmp_path)
    created, _ = tool.call(
        {
            "action": "create",
            "prompt": PROMPT,
            "schedule": "every 1d" if send_schedule else "in 30m",
        }
    )
    subject = {"prompt": PROMPT} if action == "create" else {"id": created["data"]["id"]}
    before = [job.to_dict() for job in tool.jobs()]

    envelope, _text = tool.call(
        {
            "action": action,
            **subject,
            **({"schedule": "in 30m"} if send_schedule else {}),
            "repeat": repeat,
        }
    )

    error = _error(envelope)
    assert error["code"] == "invalid_arguments"
    assert '"repeat":1' in error["message"]
    assert "retryable" not in error
    assert [job.to_dict() for job in tool.jobs()] == before
    assert "null" not in error["message"]
    corrected = json.loads(error["message"].split(" Send: ", 1)[1])
    tool.succeeded(corrected)


@pytest.mark.parametrize("partial", [False, True])
def test_unreadable_catalog_is_not_an_empty_job_list(tmp_path: Path, partial: bool) -> None:
    tool = cron_tool(tmp_path)
    catalog = tmp_path / "cron" / "jobs.json"
    catalog.parent.mkdir(exist_ok=True)
    contents = json.dumps({"format_version": 2, "jobs": [{"id": "job"}]}) if partial else "{"
    catalog.write_text(contents, encoding="utf-8")
    listed, text = tool.call({"action": "list"})
    if partial:
        assert listed["ok"] and listed["data"]["jobs"] == 0
        assert listed["data"]["catalog_warning"] in text
    else:
        assert _error(listed)["code"] == "cron_service_error"
    for arguments in (
        {"action": "list", "id": "job"},
        {"action": "update", "id": "job", "name": "new"},
    ):
        result, _ = tool.call(arguments)
        error = _error(result)
        assert error["code"] == "cron_service_error"
        assert str(tmp_path) not in error["message"] and "storage" in error["message"]
    assert catalog.read_text(encoding="utf-8") == contents


def test_list_shows_every_job_as_a_readable_block(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)
    tool.call(
        {
            "action": "create",
            "name": "Digest",
            "prompt": "Write the digest.\nKeep it short.",
            "schedule": "0 8 * * *",
        }
    )
    paused, _ = tool.call(
        {"action": "create", "name": "Paused", "prompt": PROMPT, "schedule": "every 2h"}
    )
    paused_id = paused["data"]["id"]
    quiet = next(job for job in tool.jobs() if job.name == "Digest")
    tool.service._jobs[quiet.id].last_outcome = "success"
    tool.service._jobs[quiet.id].last_run_silent = True
    tool.call({"action": "disable", "id": paused_id})
    failed = tool.service._jobs[paused_id]
    failed.status = "failed"
    failed.last_outcome = "failed"
    failed.last_error = "Model unavailable"
    failed.consecutive_failures = 5
    failed.last_fired_at = "2026-01-05T08:00:00+00:00"
    failed.remaining_runs = 0
    failed.notifications = (
        CronNotification("n1", "agent-one", "ch", "chat", "message", "note", state="uncertain"),
    )
    failed.last_delivered_at = "2026-01-05T07:00:00.123456Z"

    envelope, text = tool.call({"action": "list"})

    assert envelope["data"]["jobs"] == 2
    header, digest, stopped = text.split("\n\n")
    assert header == "jobs: 2\ntimezone: Europe/Berlin"
    assert "name: Digest\nstatus: active\nschedule: 0 8 * * *\n" in digest
    assert "last_outcome: success (answered [SILENT])" in digest
    assert "prompt: Write the digest." in digest
    assert "Keep it short." not in digest
    python, _ = tool.call({"action": "list"}, programmatic=True)
    assert python["data"]["jobs"] == 2
    assert "Write the digest.\n  Keep it short." in python["data"]["content"]
    assert json.loads(digest[digest.index('{"action":"list"') :].split(" shows", 1)[0]) == {
        "action": "list",
        "id": quiet.id,
    }
    assert "notification_policy: all" not in text
    assert "status: failed" in stopped
    assert "next_run" not in stopped
    assert "repeat: 0" in stopped
    progress_line = next(
        line for line in stopped.splitlines() if line.startswith("delivery_progress:")
    )
    assert "1 uncertain" in progress_line and "2026-01-05T08:00:00+01:00" in progress_line
    assert "{" not in progress_line and "None" not in progress_line
    assert "last_run: 2026-01-05T09:00:00+01:00" in stopped
    assert "last_outcome: failed\nlast_error: Model unavailable\nfailures_in_a_row: 5" in stopped
    assert (
        f'note: stopped after failed runs; {{"action":"enable","id":"{paused_id}"}} restarts it.'
        in stopped
    )
    display = tool.registry.display_for_call(CRON_TOOL_NAME, {"action": "list"}, result=envelope)
    assert display["facts"] == [{"kind": "count", "value": 2, "unit": "results", "at_least": False}]


def test_list_with_an_id_shows_that_job(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)
    prompt = "A" * 300 + "\nKeep the complete instruction."
    first, _ = tool.call(
        {
            "action": "create",
            "name": "First",
            "prompt": prompt,
            "schedule": "every 2h",
            "notification_policy": "errors",
        }
    )
    tool.call({"action": "create", "name": "Second", "prompt": PROMPT, "schedule": "every 3h"})

    _envelope, text = tool.call({"action": "list", "id": first["data"]["id"]})

    assert "jobs: 1" in text
    assert "name: First" in text
    assert "Second" not in text
    assert "prompt: " + prompt.replace("\n", "\n  ") in text
    assert "notification_policy: errors" in text
    overview = tool.succeeded({"action": "list"})
    assert "A" * 200 in overview and "A" * 201 not in overview
    assert "Keep the complete instruction." not in overview


def test_empty_list_has_no_body(tmp_path: Path) -> None:
    _envelope, text = cron_tool(tmp_path).call({"action": "list"})

    assert text == "jobs: 0\ntimezone: Europe/Berlin"


def test_update_changes_only_the_named_fields(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)
    created, _ = tool.call(
        {
            "action": "create",
            "prompt": PROMPT,
            "schedule": "every 2h",
            "repeat": 3,
            "working_project": "builds",
            "model": "test/model",
            "thinking_effort": "high",
        }
    )
    job_id = created["data"]["id"]

    _envelope, text = tool.call(
        {
            "action": "update",
            "id": job_id,
            "name": "Renamed",
            "prompt": "New prompt",
            "schedule": "every 4h",
            "thinking_effort": "low",
        }
    )

    job = tool.only_job()
    assert (job.name, job.prompt, job.interval_seconds, job.remaining_runs) == (
        "Renamed",
        "New prompt",
        14400,
        3,
    )
    assert "schedule: every 4h" in text
    assert "repeat: 3" in text
    assert job.working_project_id == "builds"
    assert job.run_overrides is not None
    assert job.run_overrides.as_dict() == {"model": "test/model", "thinking_effort": "low"}
    assert "working_project: builds" in text and "model: test/model" in text
    defaulted, defaulted_text = tool.call(
        {"action": "update", "id": job_id, "working_project": "none", "thinking_effort": "default"}
    )
    assert defaulted["ok"] is True
    assert "inherit" in defaulted["data"].get("note", "")
    assert "inherit" in defaulted_text
    job = tool.only_job()
    assert job.working_project_id is None
    assert job.run_overrides is not None
    # "default" reads as inherit: the Session or Agent effort applies again.
    assert job.run_overrides.as_dict() == {"model": "test/model"}
    cleared, _ = tool.call(
        {"action": "update", "id": job_id, "model": "inherit", "thinking_effort": "inherit"}
    )
    assert cleared["ok"] is True
    assert "note" not in cleared["data"]
    assert tool.only_job().run_overrides is None


@pytest.mark.parametrize("fields", [{"working_project": "bad/id"}, {"thinking_effort": "extreme"}])
def test_invalid_execution_choices_do_not_save_a_job_or_change_it(
    tmp_path: Path, fields: dict[str, str]
) -> None:
    tool = cron_tool(tmp_path)
    create = {"action": "create", "prompt": PROMPT, "schedule": "every 2h"}

    rejected, _ = tool.call({**create, **fields})

    assert _error(rejected)["code"] == "invalid_arguments"
    assert "run_overrides" not in rejected["error"]["message"]
    assert "working_project_id" not in rejected["error"]["message"]
    assert tool.jobs() == []
    created, _ = tool.call(create)
    before = tool.only_job().to_dict()

    rejected, _ = tool.call({"action": "update", "id": created["data"]["id"], **fields})

    assert _error(rejected)["code"] == "invalid_arguments"
    assert tool.only_job().to_dict() == before


def test_a_restricted_session_bounds_the_jobs_it_creates_or_changes(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)
    boundary = PermissionBoundary.build(
        normalize_permission_rules({"write": "scratch"}),
        BoundaryContext(workdir=tmp_path, home=tmp_path, data_dir=tmp_path / "data"),
    )
    create = {
        "action": "create",
        "prompt": PROMPT,
        "schedule": "0 9 * * *",
        "working_project": "none",
        "model": "test/model",
        "thinking_effort": "low",
    }

    bounded, _ = tool.call(create, permissions=boundary)
    unbounded, _ = tool.call(create)

    def ceiling(envelope: dict[str, Any]) -> Any:
        return tool.service.get_job(envelope["data"]["id"]).ceiling()

    assert ceiling(bounded) == boundary.ceiling(source="cron")
    assert ceiling(unbounded) is None
    # A full-access change keeps the creator's boundary; a restricted one adds its own.
    tool.call({"action": "update", "id": bounded["data"]["id"], "name": "Renamed"})
    tool.call(
        {"action": "update", "id": unbounded["data"]["id"], "thinking_effort": "high"},
        permissions=boundary,
    )
    assert ceiling(bounded) == ceiling(unbounded) == boundary.ceiling(source="cron")
    # Another restricted Session's change never widens the job: both boundaries apply.
    other = PermissionBoundary.build(
        normalize_permission_rules({"web": "listed", "allow": ["Web(example.com)"]}),
        BoundaryContext(workdir=tmp_path, home=tmp_path, data_dir=tmp_path / "data"),
    )
    tool.call({"action": "update", "id": bounded["data"]["id"], "name": "Again"}, permissions=other)
    both = ceiling(bounded)
    first, second = boundary.ceiling(source="cron"), other.ceiling(source="cron")
    assert both is not None and first is not None and second is not None
    assert both.layers == (*first.layers, *second.layers)
    # A watch the job's boundary refuses is refused before the job changes.
    tool.checks.refusal = boundary.refusal(
        "web", "intranet.example", "not_permitted", base="listed"
    )
    refused, _ = tool.call(
        {"action": "update", "id": bounded["data"]["id"], "watch": "https://intranet.example/"},
        permissions=boundary,
    )
    assert refused["error"]["code"] == "permission_denied"
    assert tool.service.get_job(bounded["data"]["id"]).watch is None


def test_a_restricted_session_pins_jobs_only_to_its_own_session_tree(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)
    boundary = PermissionBoundary.build(
        normalize_permission_rules({"write": "scratch"}),
        BoundaryContext(workdir=tmp_path, home=tmp_path, data_dir=tmp_path / "data"),
    )
    own = SessionAddress(None, "agent-one", "session-one")
    tool.parents[SessionAddress(None, "agent-one", "child")] = [own]
    tool.parents[SessionAddress(None, "agent-one", "grandchild")] = [
        SessionAddress(None, "agent-one", "child"),
        own,
    ]
    create = {"action": "create", "prompt": PROMPT, "schedule": "0 9 * * *"}

    pinned = {
        session: tool.call({**create, "session": session}, permissions=boundary)[0]
        for session in ("current", "session-one", "new", "child", "grandchild", "main-chat")
    }
    users_job, _ = tool.call({**create, "session": "main-chat"})
    changed, _ = tool.call(
        {"action": "update", "id": users_job["data"]["id"], "name": "Mine"}, permissions=boundary
    )

    assert {session: envelope["ok"] for session, envelope in pinned.items()} == {
        "current": True,
        "session-one": True,
        "new": True,
        "child": True,
        "grandchild": True,
        "main-chat": False,
    }
    reason = (
        'Session "main-chat": the job runs under your permission rules, and that Session would '
        "keep them for all its later Runs."
    )
    assert pinned["main-chat"]["error"] == {
        "code": "permission_denied",
        "message": f"cron was not run: the permission rules refuse running a job in {reason} "
        'Pin a job only to this conversation ("current") or a Session of your Sub-Agents. '
        f"Send: {render_call({**create, 'session': 'new'})}",
        "retryable": False,
    }
    # Changing the user's job pinned elsewhere would restrict that Session too.
    assert changed["error"]["code"] == "permission_denied"
    assert changed["error"]["message"] == (
        f"cron was not run: the permission rules refuse changing a job that runs in {reason} "
        "If the task needs this change, tell the user."
    )
    job = tool.service.get_job(users_job["data"]["id"])
    assert job.name != "Mine" and job.ceiling() is None
    assert len(tool.jobs()) == 6


@pytest.mark.parametrize("repeat", [0, "0", 0.0, None, "unlimited"])
def test_update_with_unlimited_repeat_removes_the_limit(tmp_path: Path, repeat: Any) -> None:
    tool = cron_tool(tmp_path)
    created, _ = tool.call(
        {"action": "create", "prompt": PROMPT, "schedule": "every 2h", "repeat": 3}
    )

    tool.succeeded({"action": "update", "id": created["data"]["id"], "name": "Unchanged limit"})
    assert tool.only_job().remaining_runs == 3
    tool.succeeded({"action": "update", "id": created["data"]["id"], "repeat": repeat})

    assert tool.only_job().remaining_runs is None


def test_update_to_a_one_time_schedule_fires_once(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)
    created, _ = tool.call({"action": "create", "prompt": PROMPT, "schedule": "every 1d"})

    envelope, text = tool.call(
        {"action": "update", "id": created["data"]["id"], "schedule": "in 2d"}
    )

    assert envelope["ok"] is True
    job = tool.only_job()
    assert (job.schedule_type, job.remaining_runs, job.status) == ("once", 1, "active")
    assert re.search(rf"^schedule: {BERLIN_TIME}$", text, re.MULTILINE)


@pytest.mark.parametrize("fields", [{}, {"max_delay": "1h"}])
def test_update_needs_a_change(tmp_path: Path, fields: dict[str, Any]) -> None:
    tool = cron_tool(tmp_path)
    created, _ = tool.call({"action": "create", "prompt": PROMPT, "schedule": "every 2h"})
    job_id = created["data"]["id"]

    envelope, _text = tool.call({"action": "update", "id": job_id, **fields})

    message = _error(envelope)["message"]
    assert message.startswith("cron was not run: update needs a field to change")
    # A field without effect is named, not dropped silently.
    assert ('"max_delay" has no effect.' in message) == bool(fields)
    assert message.endswith(f'Send: {{"action":"update","id":"{job_id}","schedule":"<when>"}}')
    before = tool.only_job().to_dict()

    resent, _text = tool.call({"action": "update", "id": job_id, "schedule": "<when>"})

    assert resent["ok"] is False
    assert tool.only_job().to_dict() == before


def test_delete_enable_disable_and_paused_update(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)
    created, _ = tool.call(
        {"action": "create", "name": "Queue", "prompt": PROMPT, "schedule": "every 2h"}
    )
    job_id = created["data"]["id"]

    _envelope, disabled = tool.call({"action": "disable", "id": job_id})
    assert tool.only_job().status == "paused"
    assert "status: paused" in disabled
    assert "next_run" not in disabled
    _envelope, enabled = tool.call({"action": "enable", "id": job_id})
    assert tool.only_job().status == "active"
    assert "status: active" in enabled
    tool.call({"action": "update", "id": job_id, "enabled": False})
    assert tool.only_job().status == "paused"
    _envelope, deleted = tool.call({"action": "delete", "id": job_id})
    assert deleted == f"id: {job_id}\nname: Queue\nstatus: deleted"
    assert tool.jobs() == []


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "update", "id": "missing", "name": "x"},
        {"action": "delete", "id": "missing"},
        {"action": "enable", "id": "missing"},
        {"action": "disable", "id": "missing"},
        {"action": "list", "id": "missing"},
    ],
)
def test_unknown_id_names_the_list_call(tmp_path: Path, arguments: dict[str, Any]) -> None:
    envelope, _text = cron_tool(tmp_path).call(arguments)

    error = _error(envelope)
    assert error["code"] == "job_not_found"
    assert '"missing"' in error["message"] and '{"action":"list"}' in error["message"]


@pytest.mark.parametrize("action", ["update", "delete", "enable", "disable"])
def test_missing_id_names_the_list_call(tmp_path: Path, action: str) -> None:
    envelope, _text = cron_tool(tmp_path).call({"action": action})

    message = _error(envelope)["message"]
    assert message.startswith(f'cron was not run: {action} needs the job "id"')
    assert '{"action":"list"}' in message


def test_past_one_time_schedule_asks_for_a_future_time(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)
    past = "2020-01-01T09:00:00"

    created, _ = tool.call({"action": "create", "prompt": "Remind me", "schedule": past})
    job, _ = tool.call({"action": "create", "prompt": "Remind me", "schedule": "in 30m"})
    job_id = job["data"]["id"]
    updated, _ = tool.call({"action": "update", "id": job_id, "schedule": past})

    for envelope in (created, updated):
        message = _error(envelope)["message"]
        assert "Choose a future time" in message
        assert message.endswith('"schedule":"<future time>"}')
    resent, _ = tool.call({"action": "create", "prompt": "Remind me", "schedule": "<future time>"})
    assert resent["ok"] is False
    assert [stored.id for stored in tool.jobs()] == [job_id]
    tool.trigger.trigger_run.assert_not_called()


@pytest.mark.parametrize("status", ["completed", "missed"])
@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "enable"},
        {"action": "update", "schedule": "in 30m"},
        {"action": "update", "prompt": "Changed instruction"},
    ],
)
def test_finished_job_cannot_resume_or_change(
    tmp_path: Path, status: CronJobStatus, arguments: dict[str, Any]
) -> None:
    tool = cron_tool(tmp_path)
    created, _ = tool.call({"action": "create", "prompt": PROMPT, "schedule": "every 2h"})
    job_id = created["data"]["id"]
    tool.service._jobs[job_id].status = status
    before = tool.only_job().to_dict()
    jobs_path = tmp_path / "cron" / "jobs.json"
    saved = jobs_path.read_bytes()

    envelope, _text = tool.call({**arguments, "id": job_id})

    message = _error(envelope)["message"]
    assert "The job has finished; create a new job instead" in message
    assert f'{{"action":"delete","id":"{job_id}"}}' in message
    assert _error(envelope)["code"] == "invalid_arguments"
    assert tool.only_job().to_dict() == before
    assert jobs_path.read_bytes() == saved
    tool.trigger.trigger_run.assert_not_called()


@pytest.mark.parametrize(
    ("fields", "value"),
    [
        ({"schedule": "whenever"}, "whenever"),
        # Digits int() cannot read are no epoch time or compact date.
        ({"run_at": "\u00b2" * 10}, "\u00b2" * 10),
        # A date has no time of day for Z to place in UTC, in any time zone.
        ({"schedule": "2030-01-10Z", "timezone": "Asia/Tokyo"}, "2030-01-10Z"),
    ],
)
def test_invalid_schedule_lists_the_forms(
    tmp_path: Path, fields: dict[str, str], value: str
) -> None:
    tool = cron_tool(tmp_path)

    envelope, _text = tool.call({"action": "create", "prompt": PROMPT, **fields})

    message = _error(envelope)["message"]
    assert message.startswith(f'cron was not run: schedule "{value}" is not valid')
    assert '"0 9 * * 1-5"' in message and '"every 2h"' in message and '"in 30m"' in message
    assert tool.jobs() == []


def test_invalid_cron_fields_are_refused(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)

    envelope, _text = tool.call({"action": "create", "prompt": PROMPT, "schedule": "61 9 * * *"})

    assert "is not a valid five-field cron expression" in _error(envelope)["message"]
    assert tool.jobs() == []


def test_invalid_action_is_a_contract_failure(tmp_path: Path) -> None:
    envelope, _text = cron_tool(tmp_path).call({"action": "invalid", "max_delay": "1h"})

    message = _error(envelope)["message"]
    assert '"action" must be one of "create", "list"' in message
    assert 'received "invalid"' in message
    assert '"max_delay" has no effect.' in message


@pytest.mark.parametrize("action", ["create", "update"])
@pytest.mark.parametrize(
    ("resolver_error", "code", "reason", "recommendation"),
    [
        (
            ResolutionAgentNotFoundError("agent 'ghost' is not on project 'vbot' team"),
            "agent_not_found",
            None,
            cron_tool_module._TARGET_ADDRESS_RECOMMENDATION,
        ),
        (
            ResolutionProjectNotFoundError("Project not found: vbot"),
            "project_not_found",
            None,
            cron_tool_module._TARGET_ADDRESS_RECOMMENDATION,
        ),
        (
            AgentResolutionError("agent 'ghost' has no usable model"),
            "agent_unavailable",
            "agent 'ghost' has no usable model",
            cron_tool_module._TARGET_UNAVAILABLE_RECOMMENDATION,
        ),
        (
            PermissionError("private-target-path"),
            "agent_unavailable",
            "ghost@vbot",
            cron_tool_module._TARGET_UNAVAILABLE_RECOMMENDATION,
        ),
    ],
)
def test_unresolvable_target_gets_target_guidance(
    tmp_path: Path,
    action: str,
    resolver_error: Exception,
    code: str,
    reason: str | None,
    recommendation: str,
) -> None:
    resolver = Mock()
    resolver.resolve_working_project.return_value = None
    tool = cron_tool(tmp_path, agent_resolver=resolver)
    job = asyncio.run(
        tool.service.create_job(
            agent_id="agent-one", prompt="Ping", schedule_type="interval", interval_seconds=7200
        )
    )
    resolver.resolve_agent.reset_mock()
    resolver.resolve_agent.side_effect = resolver_error
    arguments: dict[str, object] = (
        {"action": "create", "prompt": "Ping", "schedule": "every 2h", "target": "ghost@vbot"}
        if action == "create"
        else {"action": "update", "id": job.id, "target": "ghost@vbot"}
    )

    envelope, _text = tool.call(arguments)

    error = _error(envelope)
    assert error["code"] == code
    assert error["message"].endswith(f"{recommendation}.")
    if reason is not None:
        assert reason in error["message"]
    assert "private-target-path" not in error["message"]
    resolver.resolve_agent.assert_called_once_with("vbot", "ghost")
    assert [(stored.id, stored.project_id) for stored in tool.jobs()] == [(job.id, None)]
    tool.trigger.trigger_run.assert_not_called()


def test_malformed_target_gets_target_guidance(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)

    envelope, _text = tool.call(
        {"action": "create", "prompt": "Ping", "schedule": "every 2h", "target": "ghost@"}
    )

    error = _error(envelope)
    # A malformed address names no target, so it is an argument error.
    assert error["code"] == "invalid_arguments"
    assert error["message"].endswith(f"{cron_tool_module._TARGET_ADDRESS_RECOMMENDATION}.")
    assert tool.jobs() == []


def test_conflicting_target_spellings_create_nothing(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)

    envelope, _text = tool.call(
        {
            "action": "create",
            "prompt": "Ping",
            "schedule": "every 2h",
            "target": "builder@vbot",
            "agent_id": "reviewer@vbot",
            "max_delay": "1h",
        }
    )

    assert "Conflicting values for target" in _error(envelope)["message"]
    assert '"max_delay" has no effect.' in _error(envelope)["message"]
    assert tool.jobs() == []


@pytest.mark.parametrize("action", ["create", "update"])
def test_target_choices_wait_for_the_reference_lock(tmp_path: Path, action: str) -> None:
    """A removal that holds the lock ends before a call can select its Agent or Project."""
    tool = cron_tool(tmp_path)
    job_id = tool.add_job()
    arguments = {
        "create": {"action": "create", "prompt": PROMPT, "schedule": "every 3h"},
        "update": {"action": "update", "id": job_id, "target": "builder@vbot"},
    }[action]

    def jobs() -> list[dict[str, Any]]:
        return [job.to_dict() for job in tool.jobs()]

    before = jobs()

    async def while_a_removal_holds_the_lock() -> list[dict[str, Any]]:
        async with tool.reference_lock:
            call = asyncio.create_task(tool.call_async(arguments))
            for _ in range(5):
                await asyncio.sleep(0)
            held = jobs()
        envelope, text = await call
        assert envelope["ok"] is True, text
        return held

    assert asyncio.run(while_a_removal_holds_the_lock()) == before
    assert jobs() != before


# -- jobs at calendar events -----------------------------------------------------------------


def _chat(thread_id: str | None = None) -> ReplySurface:
    """The calling Run answers chat-42 of agent-one's Telegram Channel tg-main."""
    return ReplySurface(
        kind="channel",
        platform="telegram",
        platform_display_name="Telegram",
        channel_id="tg-main",
        conversation_kind="direct",
        platform_target="chat-42",
        thread_id=thread_id,
    )


@pytest.mark.parametrize(
    ("surface", "fields", "delivery", "shown"),
    [
        pytest.param(None, {}, CronDelivery(kind="app"), "app", id="vbot"),
        pytest.param(None, {"deliver": "here"}, CronDelivery(kind="app"), "app", id="here-in-vbot"),
        pytest.param(
            replace(_chat(), platform="whatsapp", channel_id="wa", platform_target="wa_origin"),
            {"deliver": "here"},
            CronDelivery(
                kind="chat",
                channel_id="wa",
                platform="whatsapp",
                platform_target="self",
                whatsapp_route="wa_origin",
            ),
            "chat self of Channel wa",
            id="whatsapp-origin-account",
        ),
        pytest.param(
            _chat(),
            {},
            CronDelivery(
                kind="chat", channel_id="tg-main", platform_target="chat-42", platform="telegram"
            ),
            "chat chat-42 of Channel tg-main",
            id="chat",
        ),
        pytest.param(
            _chat("7"),
            {"deliver": "here"},
            CronDelivery(
                kind="chat",
                channel_id="tg-main",
                platform_target="chat-42",
                thread_id="7",
                platform="telegram",
            ),
            "chat chat-42, thread 7, of Channel tg-main",
            id="chat-thread",
        ),
        # Hermes names the platform of the chat the job was made in.
        pytest.param(
            _chat(),
            {"deliver": "Telegram"},
            CronDelivery(
                kind="chat", channel_id="tg-main", platform_target="chat-42", platform="telegram"
            ),
            "chat chat-42 of Channel tg-main",
            id="this-platform",
        ),
        pytest.param(_chat(), {"deliver": "app"}, CronDelivery(kind="app"), "app", id="app"),
        pytest.param(_chat(), {"deliver": "none"}, None, "none", id="none"),
        # The chat belongs to the caller's Channel; another Agent's job reports in vBot.
        pytest.param(
            _chat(), {"target": "builder"}, CronDelivery(kind="app"), "app", id="other-agent"
        ),
    ],
)
def test_answers_go_to_the_conversation_the_job_was_made_in_unless_told_otherwise(
    tmp_path: Path,
    surface: ReplySurface | None,
    fields: dict[str, Any],
    delivery: CronDelivery | None,
    shown: str,
) -> None:
    tool = cron_tool(tmp_path)
    tool.chats.owners["wa"] = "agent-one"
    tool.chats.platforms["wa"] = "whatsapp"
    tool.chats.whatsapp_routes["wa"] = "wa_another"

    envelope, text = tool.call(
        {"action": "create", "prompt": PROMPT, "schedule": "0 9 * * *", **fields},
        reply_surface=surface,
    )

    assert envelope["ok"] is True, text
    assert tool.only_job().delivery == delivery
    assert f"deliver: {shown}" in text
    assert ("not to builder" in text) == ("target" in fields)
    explicit_here_in_app = surface is None and fields.get("deliver") == "here"
    assert ("its Session in vBot" in text) == explicit_here_in_app
    if explicit_here_in_app:
        updated = tool.succeeded({"action": "update", "id": tool.only_job().id, "deliver": "here"})
        assert "its Session in vBot" in updated and tool.only_job().delivery == delivery


@pytest.mark.parametrize(
    ("fields", "cause"),
    [
        pytest.param(
            {"target": "builder", "deliver": "here"},
            "this chat belongs to your Channel, so a job of builder cannot deliver here",
            id="another-agents-job",
        ),
        pytest.param(
            {"deliver": "slack"}, "this conversation is not a slack chat", id="another-platform"
        ),
        pytest.param({}, "delivery Channel tg-main is not available", id="channel-gone"),
        pytest.param({"deliver": "here"}, "platform changed", id="platform-changed"),
    ],
)
def test_a_chat_that_cannot_take_the_answers_is_refused_with_vbot_instead(
    tmp_path: Path, fields: dict[str, Any], cause: str
) -> None:
    tool = cron_tool(tmp_path)
    if not fields:
        tool.chats.owners.clear()
    elif fields == {"deliver": "here"}:
        tool.chats.platforms["tg-main"] = "discord"

    message = tool.refused(
        {"action": "create", "prompt": PROMPT, "schedule": "0 9 * * *", **fields},
        reply_surface=_chat(),
    )

    assert cause in message
    assert message.endswith('"deliver":"app"}')


@pytest.mark.asyncio
async def test_a_watch_is_checked_at_once_and_none_stops_it(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)
    missing = WatchCheckError("The check command exited with code 1: status.txt not found")
    tool.checks.answers.extend(
        ["Status: up", missing, "command baseline", missing, "initial", "moved"]
    )
    tool.service.start()
    try:
        envelope, created = await tool.call_async(
            {
                "action": "create",
                "prompt": PROMPT,
                "schedule": "every 1h",
                "watch": "https://status.example/",
            }
        )
        job_id = envelope["data"]["id"]
        _envelope, broken = await tool.call_async(
            {"action": "update", "id": job_id, "watch": "Get-Content status.txt"}
        )
        # The same watch is not checked again.
        _envelope, renamed = await tool.call_async(
            {"action": "update", "id": job_id, "name": "Status", "watch": "Get-Content status.txt"}
        )
        # The RPC can store an explicit command that looks like an HTTP URL.
        url = "https://status.example/next"
        await tool.service.update_job(job_id, watch=CronWatch("command", url))
        await tool.service.await_first_check(job_id)
        _envelope, switched = await tool.call_async(
            {"action": "update", "id": job_id, "watch": url}
        )
        await tool.call_async(
            {"action": "update", "id": job_id, "watch": "Get-Content summary.txt"}
        )
        _envelope, moved = await tool.call_async(
            {"action": "update", "id": job_id, "target": "builder"}
        )
        _envelope, stopped = await tool.call_async(
            {"action": "update", "id": job_id, "watch": "none"}
        )
    finally:
        await tool.service.aclose()

    assert "watch: https://status.example/" in created
    assert re.search(rf"^last_check: {BERLIN_TIME}$", created, re.MULTILINE)
    assert "last_check_error" not in created
    assert "The first check recorded the current output" in created
    assert "watch: Get-Content status.txt" in broken
    assert "last_check_error: The check command exited with code 1: status.txt not found" in broken
    assert "The first check failed" in broken
    assert "first check" not in renamed
    assert "first check failed" in switched and "last_check_error" in switched
    assert "first check recorded" in moved
    assert "watch" not in stopped and "last_check" not in stopped
    assert tool.only_job().watch is None
    assert tool.checks.calls == [
        ("url", "https://status.example/"),
        ("command", "Get-Content status.txt", "agent-one", ""),
        ("command", url, "agent-one", ""),
        ("url", url),
        ("command", "Get-Content summary.txt", "agent-one", ""),
        ("command", "Get-Content summary.txt", "builder", ""),
    ]


@pytest.mark.asyncio
async def test_watch_runs_always_starts_every_run_and_stays_with_its_watch(
    tmp_path: Path,
) -> None:
    tool = cron_tool(tmp_path)
    tool.checks.answers.extend(["Status: up", "v1"])
    tool.service.start()
    try:
        envelope, created = await tool.call_async(
            {
                "action": "create",
                "prompt": PROMPT,
                "schedule": "every 1h",
                "watch": "https://status.example/",
                "watch_runs": "every time",
            }
        )
        job_id = envelope["data"]["id"]
        # A new watch target keeps the mode; watch_runs alone changes it.
        await tool.call_async({"action": "update", "id": job_id, "watch": "Get-Content v.txt"})
        always = tool.only_job().watch
        _envelope, on_change = await tool.call_async(
            {"action": "update", "id": job_id, "watch_runs": "on_change"}
        )
    finally:
        await tool.service.aclose()

    assert "watch_runs: always" in created
    assert "each run gets the current output" in created
    assert always is not None and always.always
    watch = tool.only_job().watch
    assert watch is not None and (watch.target, watch.always) == ("Get-Content v.txt", False)
    assert "first check" not in on_change
    assert "watch_runs" not in on_change

    # Without a watch, there is nothing for watch_runs to change.
    envelope, _refused = await tool.call_async(
        {"action": "update", "id": job_id, "watch": "none", "watch_runs": "always"}
    )
    assert envelope["ok"] is False
    assert tool.only_job().watch is not None
    await tool.call_async({"action": "update", "id": job_id, "watch": "none"})
    envelope, refused = await tool.call_async(
        {"action": "update", "id": job_id, "watch_runs": "always"}
    )
    assert envelope["ok"] is False
    assert "watch_runs needs watch, the command or http(s) URL to check" in refused
    # The corrected call keeps the mode the Agent asked for.
    assert '"watch":"<command or URL to check>","watch_runs":"always"' in refused
    assert tool.only_job().watch is None


@pytest.mark.parametrize(
    ("fields", "cause", "send"),
    [
        pytest.param(
            {"schedule": "in 2h", "watch": "https://status.example/"},
            'watch needs a repeating schedule (five cron fields or "every <duration>")',
            '"schedule":"<repeating schedule>","watch":"https://status.example/"} or '
            f'{{"action":"create","prompt":"{PROMPT}","schedule":"in 2h"}}',
            id="one-time",
        ),
        pytest.param(
            {"schedule": "every 1h", "watch": "x" * 4001},
            "a command can have at most 4000",
            '"watch":"<command or URL to check>"}',
            id="long-command",
        ),
        pytest.param(
            {"schedule": "every 1h", "watch": "https://example.org/" + "x" * 2030},
            "2048",
            '"watch":"<command or URL to check>"}',
            id="long-url",
        ),
    ],
)
def test_a_watch_the_job_cannot_check_is_refused(
    tmp_path: Path, fields: dict[str, Any], cause: str, send: str
) -> None:
    message = cron_tool(tmp_path).refused({"action": "create", "prompt": PROMPT, **fields})

    assert cause in message
    assert message.endswith(send)


def test_session_current_dedicated_and_new_choose_where_later_runs_continue(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)

    job, created = tool.created(
        {"action": "create", "prompt": PROMPT, "schedule": "0 9 * * *", "session": "current"}
    )
    refused = tool.refused(
        {"action": "update", "id": job.id, "target": "builder", "session": "current"}
    )
    assert job.session_id == "session-one"
    assert "session: session-one" in created
    assert 'session "current" is your conversation, so a job of builder cannot continue it' in (
        refused
    )

    separate = tool.succeeded({"action": "update", "id": job.id, "session": "dedicated"})
    dedicated = tool.only_job()
    assert (dedicated.session_rule, dedicated.session_id) == ("same", None)
    assert "session: dedicated" in separate
    assert asyncio.run(tool.service.session_for_run(dedicated)) is None
    asyncio.run(tool.service.remember_run_session(dedicated, "job-conversation"))

    # Read the existing persisted "same" rule, then send the Tool's choice back.
    asyncio.run(tool.service.aclose())
    tool = cron_tool(tmp_path)
    listed = tool.succeeded({"action": "list", "id": job.id})
    assert "session: dedicated" in listed
    tool.succeeded({"action": "update", "id": job.id, "session": "dedicated"})
    assert asyncio.run(tool.service.session_for_run(tool.only_job())) == "job-conversation"
    ambiguous = tool.refused({"action": "update", "id": job.id, "session": "same"})
    assert '"current"' in ambiguous and '"dedicated"' in ambiguous

    renewed = tool.succeeded({"action": "update", "id": job.id, "session": "new"})
    assert (tool.only_job().session_rule, tool.only_job().same_session_id) == ("new", None)
    assert "session:" not in renewed
    other = tool.add_job(target="builder", session="dedicated")
    assert tool.service.get_job(other).session_rule == "same"
    assert asyncio.run(tool.service.session_for_run(tool.service.get_job(other))) is None
    # An existing pinned Session may have the same name as a mode.
    tool.succeeded({"action": "update", "id": other, "session": "id:dedicated"})
    assert "session: id:dedicated" in tool.succeeded({"action": "list", "id": other})
    assert (tool.service.get_job(other).session_rule, tool.service.get_job(other).session_id) == (
        "pinned",
        "dedicated",
    )


def _standup(tool: CronTool) -> str:
    """Mondays 09:00-09:15 from 2030-01-07; return its id."""
    return tool.calendar.create_event(
        title="Standup", start="2030-01-07T09:00", end="2030-01-07T09:15", rrule="FREQ=WEEKLY"
    ).id


@pytest.mark.parametrize(
    ("schedule", "edge", "offset", "next_run"),
    [
        ("start - 30m", "start", -30, "2030-01-07T08:30:00+01:00"),
        ("start", "start", 0, "2030-01-07T09:00:00+01:00"),
        ("end + 1h", "end", 60, "2030-01-07T10:15:00+01:00"),
    ],
)
def test_event_job_runs_before_at_or_after_each_occurrence(
    tmp_path: Path, schedule: str, edge: str, offset: int, next_run: str
) -> None:
    tool = cron_tool(tmp_path)
    standup = _standup(tool)

    job, text = tool.created(
        {"action": "create", "event_id": standup, "prompt": PROMPT, "schedule": schedule}
    )

    assert (job.schedule_type, job.event_id, job.event_edge, job.event_offset_minutes) == (
        "event",
        standup,
        edge,
        offset,
    )
    assert job.remaining_runs is None
    assert text.splitlines()[2:] == [
        "status: active",
        f"schedule: {schedule}",
        f"event: Standup ({standup})",
        f"next_run: {next_run}",
        "target: agent-one",
        "working_project: none",
        "deliver: app",
        "notification_policy: all",
    ]


def test_event_job_without_an_occurrence_ahead_says_so(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)
    past = tool.calendar.create_event(title="Old", start="2020-01-07T09:00").id

    _job, text = tool.created(
        {"action": "create", "event_id": past, "prompt": PROMPT, "schedule": "start"}
    )

    assert "next_run: none; no occurrence of the event lies ahead" in text


def test_list_with_an_event_id_shows_the_jobs_at_that_event(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)
    standup = _standup(tool)
    empty, _ = tool.call({"action": "list", "event_id": standup})
    assert empty["ok"] is True and empty["data"]["jobs"] == 0
    unrelated_id = tool.add_job(name="Elsewhere")
    tool.succeeded(
        {
            "action": "create",
            "event_id": standup,
            "name": "Agenda",
            "prompt": PROMPT,
            "schedule": "start",
        }
    )

    envelope, text = tool.call({"action": "list", "event_id": standup})
    assert "event_id" in tool.refused({"action": "list", "id": unrelated_id, "event_id": standup})

    assert envelope["data"]["jobs"] == 1
    assert "name: Agenda" in text and "Elsewhere" not in text
    (agenda,) = tool.service.list_jobs(event_id=standup)
    for selection in ({"event_id": standup}, {"event_id": standup, "id": agenda.id}):
        assert "name: Agenda" in tool.succeeded({"action": "list", **selection, "status": "active"})
        assert "jobs: 0" in tool.succeeded({"action": "list", **selection, "status": "paused"})
    assert "does not belong" in tool.refused(
        {"action": "list", "id": unrelated_id, "event_id": standup, "status": "paused"}
    )
    display = tool.registry.display_for_call(
        CRON_TOOL_NAME, {"action": "list", "event_id": standup}
    )
    assert [part["value"] for part in display["primary"]] == ["list", standup]


@pytest.mark.parametrize("action", ["create", "update"])
def test_event_job_refuses_repeat(tmp_path: Path, action: str) -> None:
    tool = cron_tool(tmp_path)
    standup = _standup(tool)
    call = {"action": "create", "event_id": standup, "prompt": PROMPT, "schedule": "start"}
    if action == "update":
        job_id = tool.created(call)[0].id
        call = {"action": "update", "id": job_id, "name": "Agenda"}

    message = tool.refused({**call, "repeat": 3})

    assert message == (
        "cron was not run: a job at a calendar event runs at every occurrence of the event, so "
        f"it takes no repeat. Nothing was changed. Send: {render_call(call)}"
    )


@pytest.mark.parametrize("calendar_offered", [True, False])
@pytest.mark.parametrize("action", ["create", "list"])
def test_unknown_event_is_refused(tmp_path: Path, calendar_offered: bool, action: str) -> None:
    tool = scheduling_tools(
        tmp_path, offered=("calendar", "cron") if calendar_offered else ("cron",)
    )[1]

    call = {"action": action, "event_id": "evt_missing"}
    if action == "create":
        call.update(prompt=PROMPT, schedule="start")
    message = tool.refused(call)

    listing = " The calendar list shows events and their ids." if calendar_offered else ""
    assert message == f'cron was not run: no calendar event has id "evt_missing".{listing}'


@pytest.mark.parametrize(
    ("call", "message"),
    [
        (
            {"action": "create", "event_id": "{event}", "prompt": PROMPT},
            'cron was not run: create needs "schedule", start or end of the event, optionally '
            '+/- a duration. Send: {"action":"create","event_id":"{event}","prompt":"'
            + PROMPT
            + '","schedule":"<start or end, e.g. start - 30m>"}',
        ),
        (
            {"action": "create", "event_id": "{event}", "prompt": PROMPT, "schedule": "lunch"},
            'cron was not run: schedule "lunch" is not an event time: event time must be start '
            "or end, optionally + or - a duration such as 'start - 30m'. Send: "
            '{"action":"create","event_id":"{event}","prompt":"'
            + PROMPT
            + '","schedule":"<start or end, e.g. start - 30m>"}',
        ),
        (
            {"action": "create", "prompt": PROMPT, "schedule": "start - 30m"},
            'cron was not run: schedule "start - 30m" is a time at a calendar event; send its '
            'event_id. Send: {"action":"create","event_id":"<calendar event id>","prompt":"'
            + PROMPT
            + '","schedule":"start - 30m"}',
        ),
    ],
)
def test_event_time_needs_its_event_and_an_edge(
    tmp_path: Path, call: dict[str, Any], message: str
) -> None:
    tool = cron_tool(tmp_path)
    standup = _standup(tool)
    filled = {key: value.replace("{event}", standup) for key, value in call.items()}

    assert tool.refused(filled) == message.replace("{event}", standup)


def test_update_moves_an_event_job_between_times_events_and_schedules(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)
    standup = _standup(tool)
    review = tool.calendar.create_event(title="Review", start="2030-01-08T14:00").id
    job_id = tool.created(
        {"action": "create", "event_id": standup, "prompt": PROMPT, "schedule": "end + 1h"}
    )[0].id

    def fields() -> tuple[Any, ...]:
        job = tool.only_job()
        return (job.schedule_type, job.event_id, job.event_edge, job.event_offset_minutes)

    # Another event keeps the event time; a new event time keeps the event.
    tool.succeeded({"action": "update", "id": job_id, "event_id": review})
    assert fields() == ("event", review, "end", 60)
    tool.succeeded({"action": "update", "id": job_id, "schedule": "start - 10m"})
    assert fields() == ("event", review, "start", -10)
    # A schedule of another kind ends the binding.
    tool.succeeded({"action": "update", "id": job_id, "schedule": "every 2h"})
    assert fields() == ("interval", None, None, None)


def test_a_webhook_job_shows_its_url_and_hands_out_its_secret_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = cron_tool(tmp_path)
    timed_id = tool.add_job()

    with monkeypatch.context() as patch:
        fail_cron_sync(patch, tmp_path)
        envelope, created = tool.call({"action": "create", "prompt": PROMPT, "schedule": "webhook"})
    assert envelope["ok"] and envelope["data"]["durability_warning"] in created
    assert "private-path" not in created
    job_id = envelope["data"]["id"]
    secret = asyncio.run(tool.service.webhook_secret(job_id))
    renamed = tool.succeeded({"action": "update", "id": job_id, "name": "GitHub events"})
    switched = tool.succeeded({"action": "update", "id": timed_id, "schedule": "webhook"})
    switched_secret = asyncio.run(tool.service.webhook_secret(timed_id))
    received = asyncio.run(
        tool.service.receive_webhook(job_id, [("authorization", f"Bearer {secret}")], b"{}")
    )
    listed = tool.succeeded({"action": "list", "id": job_id})

    job = tool.service.get_job(job_id)
    assert (job.schedule_type, job.cron_expression, job.interval_seconds) == ("webhook", None, None)
    url = f"url: {WEBHOOK_BASE_URL}/api/hooks/{job_id}"
    assert f"schedule: webhook\n{url}\nreachable_from: the internet\n" in created
    assert "next_run" not in created
    assert f"secret: {secret}" in created
    assert f'"Authorization: Bearer {secret}"' in created
    assert "X-Hub-Signature-256" in created
    # The secret comes with the call that made the webhook, never again.
    assert secret not in renamed and secret not in envelope["data"]["durability_warning"]
    assert f"secret: {switched_secret}" in switched
    assert received == "accepted"
    assert url in listed
    assert "requests_waiting: 1" in listed
    assert re.search(rf"^last_request: {BERLIN_TIME}$", listed, re.MULTILINE)
    assert secret not in listed
    monkeypatch.setattr(
        tool.service, "webhook_secret", AsyncMock(side_effect=CronStorageError("private-path"))
    )
    partial, text = tool.call(
        {"action": "create", "schedule": "webhook", "prompt": "Review events"}
    )
    assert tool.service.get_job(partial["data"]["id"]).schedule_type == "webhook"
    assert "secret" not in partial["data"] and "Automations" in text and "private-path" not in text


def test_an_email_job_names_its_channel_and_filters_and_shows_its_mails(tmp_path: Path) -> None:
    tool = cron_tool(tmp_path)
    timed_id = tool.add_job()

    created = tool.succeeded(
        {
            "action": "create",
            "prompt": PROMPT,
            "schedule": "email",
            "email_channel": "mail-main",
            "email_from": ["Ann@Example.com", "@partner.org"],
            "email_subject": "invoice",
        }
    )
    job_id = tool.service.list_jobs()[-1].id
    asyncio.run(
        tool.service.accept_mail(
            InboundMail(
                channel_id="mail-main",
                message_id="<m1@example.com>",
                received_at="2026-10-20T12:00:00+00:00",
                folder="INBOX",
                sender="ann@example.com",
                sender_name="Ann",
                sender_authenticated=True,
                recipients=(),
                subject="Invoice 7",
                sent_at=None,
                text="Hello",
                text_cut=False,
            )
        )
    )
    listed = tool.succeeded({"action": "list", "id": job_id})
    # An update keeps the filters it does not send; [] and "" remove one.
    filters = tool.service.get_job(job_id).email
    for action in ("disable", "enable", "list"):
        tool.succeeded({"action": action, "id": job_id, "email_subject": "", "email_from": []})
        assert tool.service.get_job(job_id).email == filters
    tool.succeeded(
        {
            "action": "update",
            "id": job_id,
            "email_subject": None,
            "email_from": "",
            "name": "Invoices",
        }
    )
    assert tool.service.get_job(job_id).email == filters
    tool.succeeded({"action": "update", "id": job_id, "email_subject": ""})
    kept = tool.service.get_job(job_id).email
    ambiguous = tool.refused({"id": job_id, "email_from": []})
    assert '"action":"list"' in ambiguous and '"action":"update"' in ambiguous
    tool.succeeded({"id": job_id, "name": "Filtered", "email_subject": "N/A", "email_from": []})
    cleared = tool.service.get_job(job_id).email
    assert cleared is not None and (cleared.senders, cleared.subject) == ((), "N/A")
    switched = tool.succeeded(
        {"action": "update", "id": timed_id, "schedule": "email", "email_channel": "mail-main"}
    )

    assert "schedule: email\nemail_channel: mail-main\n" in created
    assert "email_from: ann@example.com, @partner.org\nemail_subject: invoice\n" in created
    assert "next_run" not in created
    assert "mails_waiting: 1" in listed
    assert re.search(rf"^last_mail: {BERLIN_TIME}$", listed, re.MULTILINE)
    assert kept is not None and (kept.senders, kept.subject) == (
        ("ann@example.com", "@partner.org"),
        None,
    )
    assert "email_channel: mail-main" in switched
    missing = _error(tool.call({"action": "create", "prompt": PROMPT, "schedule": "email"})[0])
    assert "needs email_channel" in missing["message"]
    assert '"email_channel":"<email Channel id>"' in missing["message"]
    telegram = tool.refused(
        {"action": "create", "prompt": PROMPT, "schedule": "email", "email_channel": "tg-main"}
    )
    assert "not an email Channel" in telegram
    sender = tool.refused({"action": "update", "id": job_id, "email_from": ["ann"]})
    assert "email_from: 'ann' is neither an address" in sender
    # Leaving the email schedule drops the trigger; its fields no longer apply.
    tool.succeeded({"action": "update", "id": job_id, "schedule": "every 2h"})
    assert tool.service.get_job(job_id).email is None
    timed = tool.refused({"action": "update", "id": job_id, "email_subject": "x"})
    corrected = json.loads(timed.split("Send: ")[-1])
    assert corrected["schedule"] == "email"
    assert corrected["email_channel"] == "<email Channel id>"
    assert corrected["email_subject"] == "x"
    tool.succeeded({**corrected, "email_channel": "mail-main"})
    tool.succeeded({"action": "update", "id": job_id, "schedule": "every 2h"})
    tool.succeeded(
        {"action": "update", "id": job_id, "email_subject": "", "email_from": [], "name": "Timed"}
    )
    tool.succeeded({"action": "delete", "id": job_id, "email_subject": "", "email_from": []})


def test_notification_policy_controls_app_attention_independently_of_delivery(tmp_path: Path):
    tool = cron_tool(tmp_path)
    job_id = tool.add_job(notification_policy="errors")
    assert tool.only_job().notification_policy == "errors"
    assert tool.only_job().delivery == CronDelivery(kind="app")
    envelope, text = tool.call({"action": "update", "id": job_id, "notifications": "off"})
    assert envelope["ok"] is True, text
    assert envelope["data"]["notification_policy"] == "muted"
    assert tool.only_job().delivery == CronDelivery(kind="app")
    tool.refused({"action": "update", "id": job_id, "notification_policy": "urgent"})
    for value in (0, False):
        error = _error(
            tool.call({"action": "update", "id": job_id, "notification_policy": value})[0]
        )
        assert error["code"] == "invalid_arguments"
        assert "notification_policy" in error["message"] and "muted" in error["message"]
    tool.succeeded({"action": "update", "id": job_id, "name": "Quiet", "notification_policy": None})
    assert tool.only_job().notification_policy == "muted"
    # Legacy notify is a delivery alias and retains its existing meaning.
    tool.succeeded({"action": "update", "id": job_id, "notify": "none"})
    assert tool.only_job().delivery is None
    assert tool.only_job().notification_policy == "muted"
    # A terminal job remains configurable without changing its execution history.
    tool.service._jobs[job_id].status = "completed"
    tool.succeeded({"action": "update", "id": job_id, "notification_policy": "all"})
    assert tool.only_job().status == "completed"
    assert tool.only_job().notification_policy == "all"


@pytest.mark.parametrize("kind", ["task", "startup"])
def test_program_and_startup_automations_are_read_only_to_the_agent(tmp_path, kind):
    tool = cron_tool(tmp_path)
    fields = {"startup_mode": "once", "prompt": "Check the server."} if kind == "startup" else {}
    job = asyncio.run(
        tool.service.create_job(name="Operator work", agent_id="main", schedule_type=kind, **fields)
    )
    envelope, body = tool.call({"action": "list", "id": job.id})
    assert envelope["ok"] and "Only the user can change this automation." in body
    for action in ("update", "enable", "disable", "delete"):
        arguments = {"name": "Edited"} if action == "update" else {}
        envelope, _ = tool.call({"action": action, "id": job.id, **arguments})
        assert _error(envelope)["code"] == "permission_denied"
    assert tool.service.get_job(job.id).name == "Operator work"
