"""Automation RPCs: cron jobs and bootstrap jobs.

The RPC edge validates params, splits the ``agent@project`` address once and
projects the service's jobs; the services own scheduling and target validation.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from core.agents import AgentStore
from core.automation import CronService
from core.automation.cron import (
    CronAlert,
    CronDelivery,
    CronEmailTrigger,
    CronJob,
    CronResult,
    CronWatch,
    InboxCounts,
    WebhookStatus,
)
from core.projects import (
    AgentOverrides,
    AgentResolutionError,
    ResolutionAgentNotFoundError,
    ResolutionProjectNotFoundError,
)
from core.sessions import ChatSessionManager
from server.access import bound_principal
from server.access._principal import HOST
from server.events import ServerEventBus
from server.rpc.validation import service_request_fields
from tests.core.automation.cron_test_support import fail_cron_sync, make_service, secret_store
from tests.server.rpc_test_support import rpc_error, rpc_result

JsonObject = dict[str, Any]
_CRON_PARAMS: JsonObject = {
    "agent_id": "main",
    "name": "Status check",
    "prompt": "Run status check",
    "schedule_type": "cron",
    "cron_expression": "*/5 * * * *",
}
_CREATE_DEFAULTS: JsonObject = {
    "allowed_ssh_directory": None,
    "notification_policy": "all",
    "name": None,
    "cron_expression": None,
    "interval_seconds": None,
    "run_at": None,
    "remaining_runs": None,
    "session_id": None,
    "project_id": None,
    "delivery": None,
    "watch": None,
    "email": None,
    "actor": "internal_rpc",
}
_CHAT: JsonObject = {"kind": "chat", "channel_id": "tg-main", "platform_target": "chat-42"}


def _cron_state(cron_service: Any | None = None, *, resolver: Any | None = None) -> SimpleNamespace:
    # The cron RPC validates the target through the Agent resolver (the seam every
    # run path uses); the default resolver accepts any target.
    if resolver is None:
        resolver = Mock()
        resolver.resolve_agent.return_value = SimpleNamespace(id="main")
    if cron_service is None:
        cron_service = Mock()
        cron_service.load_projection = AsyncMock()
        cron_service.catalog_incomplete = False
        cron_service.format_schedule.side_effect = CronService.format_schedule
        cron_service.next_fire_at.return_value = None
        cron_service.bound_event.return_value = SimpleNamespace(title="Standup")
        cron_service.webhook_status.return_value = WebhookStatus(
            url="https://vbot.example.com/api/hooks/job-123",
            path="/api/hooks/job-123",
            reach="internet",
            last_received_at=None,
            waiting=0,
            dropped=0,
        )
        cron_service.email_status.return_value = InboxCounts(
            last_received_at="2026-05-14T09:30:00+00:00", waiting=2, dropped=1
        )
        for edit in (
            "create_job",
            "update_job",
            "delete_job",
            "enable_job",
            "disable_job",
            "retry_delivery",
            "acknowledge_alert",
        ):
            setattr(cron_service, edit, AsyncMock())
    return SimpleNamespace(
        runtime=SimpleNamespace(cron_service=cron_service, agent_resolver=resolver),
        event_bus=ServerEventBus(),
        agent_delete_lock=asyncio.Lock(),
    )


def _cron_job(**changes: Any) -> CronJob:
    fields: JsonObject = {
        "id": "job-123",
        "agent_id": "main",
        "project_id": None,
        "name": "Status check",
        "prompt": "Run status check",
        "schedule_type": "cron",
        "cron_expression": "*/5 * * * *",
        "interval_seconds": None,
        "interval_anchor_at": None,
        "run_at": None,
        "event_id": None,
        "event_edge": None,
        "event_offset_minutes": None,
        "remaining_runs": None,
        "session_id": "session-1",
        "session_rule": "pinned",
        "status": "active",
        "last_fired_at": None,
        "last_attempt_at": None,
        "last_completed_at": None,
        "last_run_id": None,
        "last_outcome": None,
        "last_error": None,
        "consecutive_failures": 0,
        "created_at": "2026-05-14T09:00:00+00:00",
        "delivery": None,
        "last_result": None,
        "last_run_silent": False,
        "watch": None,
        "last_checked_at": None,
        "last_changed_at": None,
        "last_check_error": None,
    }
    fields.update(changes)
    return CronJob(**fields)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "job", "service_call", "result"),
    [
        pytest.param(
            {**_CRON_PARAMS, "session_id": "session-1"},
            _cron_job(),
            {
                "agent_id": "main",
                "name": "Status check",
                "schedule_type": "cron",
                "cron_expression": "*/5 * * * *",
                "session_id": "session-1",
            },
            {"id": "job-123", "name": "Status check", "target": "main", "status": "active"},
            id="cron",
        ),
        # The address is split once at the edge into agent_id + project_id, never an
        # "@" string in agent_id.
        pytest.param(
            {**_CRON_PARAMS, "agent_id": "builder@vbot"},
            _cron_job(agent_id="builder", project_id="vbot", session_id=None),
            {
                "agent_id": "builder",
                "name": "Status check",
                "schedule_type": "cron",
                "cron_expression": "*/5 * * * *",
                "project_id": "vbot",
            },
            {"target": "builder@vbot", "project_id": "vbot"},
            id="project-target",
        ),
        pytest.param(
            {
                **_CRON_PARAMS,
                "working_project_id": "vbot",
                "run_overrides": {"model": "openai/checker", "thinking_effort": "high"},
            },
            _cron_job(
                session_id=None,
                working_project_id="vbot",
                run_overrides=AgentOverrides(model="openai/checker", thinking_effort="high"),
            ),
            {
                "agent_id": "main",
                "name": "Status check",
                "schedule_type": "cron",
                "cron_expression": "*/5 * * * *",
                "working_project_id": "vbot",
                "run_overrides": AgentOverrides(model="openai/checker", thinking_effort="high"),
            },
            {
                "working_project_id": "vbot",
                "run_overrides": {"model": "openai/checker", "thinking_effort": "high"},
            },
            id="execution-choices",
        ),
        pytest.param(
            {**_CRON_PARAMS, "working_project_id": None},
            _cron_job(session_id=None, working_project_id=None),
            {
                "agent_id": "main",
                "name": "Status check",
                "schedule_type": "cron",
                "cron_expression": "*/5 * * * *",
                "working_project_id": None,
            },
            {"working_project_id": None},
            id="explicit-workspace",
        ),
        # Kind none is stored as no delivery; a chat is passed on whole.
        pytest.param(
            {**_CRON_PARAMS, "delivery": {"kind": "none"}},
            _cron_job(),
            {
                "agent_id": "main",
                "name": "Status check",
                "schedule_type": "cron",
                "cron_expression": "*/5 * * * *",
            },
            {"delivery": {"kind": "none"}},
            id="delivery-none",
        ),
        pytest.param(
            {**_CRON_PARAMS, "delivery": {**_CHAT, "thread_id": " 7 "}},
            _cron_job(delivery=CronDelivery.from_dict({**_CHAT, "thread_id": "7"})),
            {
                "agent_id": "main",
                "name": "Status check",
                "schedule_type": "cron",
                "cron_expression": "*/5 * * * *",
                "delivery": CronDelivery.from_dict({**_CHAT, "thread_id": "7"}),
            },
            {"delivery": {**_CHAT, "thread_id": "7"}},
            id="delivery-chat",
        ),
        pytest.param(
            {**_CRON_PARAMS, "watch": {"url": " https://status.example/ "}},
            _cron_job(watch=CronWatch("url", "https://status.example/")),
            {
                "agent_id": "main",
                "name": "Status check",
                "schedule_type": "cron",
                "cron_expression": "*/5 * * * *",
                "watch": CronWatch("url", "https://status.example/"),
            },
            {"watch": {"url": "https://status.example/"}, "last_checked_at": None},
            id="watch",
        ),
        pytest.param(
            {
                "agent_id": "main",
                "prompt": "Check status",
                "schedule_type": "interval",
                "interval_seconds": 7200,
                "repeat": 3,
            },
            _cron_job(
                name="Check status",
                schedule_type="interval",
                cron_expression=None,
                interval_seconds=7200,
                interval_anchor_at="2026-07-28T12:00:00+00:00",
                remaining_runs=3,
            ),
            {
                "agent_id": "main",
                "schedule_type": "interval",
                "interval_seconds": 7200,
                "remaining_runs": 3,
            },
            {"schedule": "every 2h", "remaining_runs": 3},
            id="interval-repeat-unnamed",
        ),
        pytest.param(
            {
                "agent_id": "main",
                "prompt": "Check once",
                "schedule_type": "once",
                "run_at": "2099-01-01T09:00:00+00:00",
            },
            _cron_job(
                name="Check once",
                schedule_type="once",
                cron_expression=None,
                run_at="2099-01-01T09:00:00+00:00",
            ),
            {"agent_id": "main", "schedule_type": "once", "run_at": "2099-01-01T09:00:00+00:00"},
            {"schedule": "2099-01-01T09:00:00+00:00", "run_at": "2099-01-01T09:00:00+00:00"},
            id="once",
        ),
        # The event time is read at the edge into an edge and a signed offset.
        pytest.param(
            {
                "agent_id": "main",
                "prompt": "Prepare",
                "schedule_type": "event",
                "event_id": "evt_1",
                "event_time": "START-30m",
            },
            _cron_job(
                name="Prepare",
                schedule_type="event",
                cron_expression=None,
                event_id="evt_1",
                event_edge="start",
                event_offset_minutes=-30,
            ),
            {
                "agent_id": "main",
                "schedule_type": "event",
                "event_id": "evt_1",
                "event_edge": "start",
                "event_offset_minutes": -30,
            },
            {
                "schedule": "start - 30m",
                "event_id": "evt_1",
                "event_edge": "start",
                "event_offset_minutes": -30,
                "event_title": "Standup",
            },
            id="event",
        ),
        # A webhook job keeps no time; its URL comes back with it.
        pytest.param(
            {
                "agent_id": "main",
                "prompt": "Triage the issue",
                "schedule_type": "webhook",
                "cron_expression": "*/5 * * * *",
            },
            _cron_job(name="Triage the issue", schedule_type="webhook", cron_expression=None),
            {"agent_id": "main", "schedule_type": "webhook"},
            {
                "schedule": "webhook",
                "webhook": {
                    "url": "https://vbot.example.com/api/hooks/job-123",
                    "path": "/api/hooks/job-123",
                    "reach": "internet",
                    "last_received_at": None,
                    "waiting": 0,
                    "dropped": 0,
                },
            },
            id="webhook",
        ),
        # An email job names its email Channel and filters; its mails come back with it.
        pytest.param(
            {
                "agent_id": "main",
                "prompt": "Answer the mail",
                "schedule_type": "email",
                "email": {"channel_id": "mail-main", "senders": ["Ann@Example.com"]},
            },
            _cron_job(
                name="Answer the mail",
                schedule_type="email",
                cron_expression=None,
                email=CronEmailTrigger("mail-main", ("ann@example.com",)),
            ),
            {
                "agent_id": "main",
                "schedule_type": "email",
                "email": CronEmailTrigger("mail-main", ("ann@example.com",)),
            },
            {
                "schedule": "email",
                "webhook": None,
                "email": {
                    "channel_id": "mail-main",
                    "senders": ["ann@example.com"],
                    "last_received_at": "2026-05-14T09:30:00+00:00",
                    "waiting": 2,
                    "dropped": 1,
                },
            },
            id="email",
        ),
    ],
)
async def test_cron_create_passes_the_normalized_job_to_the_service(
    params: JsonObject, job: SimpleNamespace, service_call: JsonObject, result: JsonObject
) -> None:
    state = _cron_state()
    cron_service = state.runtime.cron_service
    cron_service.create_job.return_value = job

    created = await rpc_result(state, "automation.create", **params)

    assert created.items() >= result.items()
    cron_service.create_job.assert_called_once_with(
        **{**_CREATE_DEFAULTS, "prompt": params["prompt"], **service_call}
    )


@pytest.mark.asyncio
async def test_cron_list_projects_each_job_with_its_next_fire_time() -> None:
    cron_service = Mock()
    cron_service.load_projection = AsyncMock()
    cron_service.catalog_incomplete = True
    cron_service.list_jobs.return_value = [
        _cron_job(
            id="job-1",
            agent_id="builder",
            project_id="vbot",
            name="Report check",
            prompt="Check reports",
            last_fired_at="2026-05-14T09:55:00+00:00",
            last_attempt_at="2026-05-14T09:55:00+00:00",
            last_completed_at="2026-05-14T09:56:00+00:00",
            last_run_id="run-1",
            last_outcome="success",
            delivery=CronDelivery(kind="app"),
            last_run_silent=True,
            last_result=CronResult(
                text="Two new posts.", at="2026-05-14T08:56:00+00:00", run_id="run-0"
            ),
            watch=CronWatch("command", "git log -1 --oneline"),
            last_checked_at="2026-05-14T10:00:00+00:00",
            last_changed_at="2026-05-14T09:55:00+00:00",
            last_check_error="The check command exited with code 128: not a git repository",
        )
    ]
    cron_service.system_timezone_name.return_value = "Europe/Berlin"
    cron_service.next_fire_at.return_value = "2026-05-14T10:05:00+00:00"
    cron_service.format_schedule.side_effect = CronService.format_schedule

    result = await rpc_result(_cron_state(cron_service), "automation.list")

    assert result == {
        "catalog_incomplete": True,
        "jobs": [
            {
                "id": "job-1",
                "agent_id": "builder",
                "project_id": "vbot",
                "target": "builder@vbot",
                "name": "Report check",
                "prompt": "Check reports",
                "schedule_type": "cron",
                "schedule": "*/5 * * * *",
                "cron_expression": "*/5 * * * *",
                "interval_seconds": None,
                "interval_anchor_at": None,
                "run_at": None,
                "event_id": None,
                "event_edge": None,
                "event_offset_minutes": None,
                "event_title": None,
                "remaining_runs": None,
                "session_id": "session-1",
                "session_rule": "pinned",
                "startup_mode": None,
                "run_overrides": None,
                "permission_rules": None,
                "delivery": {"kind": "app"},
                "notification_policy": "all",
                "status": "active",
                "last_fired_at": "2026-05-14T09:55:00+00:00",
                "last_attempt_at": "2026-05-14T09:55:00+00:00",
                "last_completed_at": "2026-05-14T09:56:00+00:00",
                "last_run_id": "run-1",
                "last_outcome": "success",
                "last_run_silent": True,
                "last_result": {
                    "text": "Two new posts.",
                    "at": "2026-05-14T08:56:00+00:00",
                    "run_id": "run-0",
                },
                "last_error": None,
                "delivery_progress": {
                    "waiting": 0,
                    "uncertain": 0,
                    "platform_blocked": 0,
                    "error": None,
                    "last_delivered_at": None,
                    "dropped": 0,
                },
                "unread_alert": None,
                "watch": {"command": "git log -1 --oneline"},
                "last_checked_at": "2026-05-14T10:00:00+00:00",
                "last_changed_at": "2026-05-14T09:55:00+00:00",
                "last_check_error": (
                    "The check command exited with code 128: not a git repository"
                ),
                "consecutive_failures": 0,
                "next_fire_at": "2026-05-14T10:05:00+00:00",
                "can_convert_to_reminder": False,
                "created_at": "2026-05-14T09:00:00+00:00",
                "webhook": None,
                "email": None,
            }
        ],
        "system_timezone": "Europe/Berlin",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "updates"),
    [
        pytest.param(
            {"name": "Updated status check", "prompt": "Updated prompt", "status": "paused"},
            {"name": "Updated status check", "prompt": "Updated prompt", "status": "paused"},
            id="fields",
        ),
        # A schedule change without repeat keeps the job's remaining count.
        pytest.param(
            {"schedule_type": "cron", "cron_expression": "0 10 * * *"},
            {"schedule_type": "cron", "cron_expression": "0 10 * * *"},
            id="schedule-keeps-count",
        ),
        # A recurring job may clear its repeat count.
        pytest.param({"repeat": None}, {"remaining_runs": None}, id="clear-repeat"),
        pytest.param(
            {"schedule_type": "event", "event_id": "evt_1", "event_time": "end + 1h"},
            {
                "schedule_type": "event",
                "event_id": "evt_1",
                "event_edge": "end",
                "event_offset_minutes": 60,
            },
            id="event",
        ),
        # Re-targeting re-parses the address, so a bare target clears the Project.
        pytest.param({"agent_id": "main"}, {"agent_id": "main", "project_id": None}, id="retarget"),
        pytest.param(
            {"delivery": _CHAT}, {"delivery": CronDelivery.from_dict(_CHAT)}, id="delivery"
        ),
        # null and kind none both stop delivering.
        pytest.param({"delivery": None}, {"delivery": None}, id="no-delivery"),
        pytest.param({"delivery": {"kind": "none"}}, {"delivery": None}, id="delivery-none"),
        pytest.param(
            {"watch": {"command": "git status --short"}},
            {"watch": CronWatch("command", "git status --short")},
            id="watch",
        ),
        pytest.param(
            {"watch": {"url": "https://status.example/", "always": True}},
            {"watch": CronWatch("url", "https://status.example/", always=True)},
            id="watch-always",
        ),
        pytest.param({"watch": None}, {"watch": None}, id="no-watch"),
        pytest.param(
            {
                "watch": {"command": "git status", "always": True},
                "trigger_base": {"watch": {"command": "git status"}},
            },
            {
                "watch": CronWatch("command", "git status", always=True),
                "expected_triggers": {"watch": CronWatch("command", "git status")},
            },
            id="watch-mode",
        ),
        pytest.param(
            {"email": {"channel_id": "mail-main", "subject": " Invoice "}},
            {"email": CronEmailTrigger("mail-main", subject="Invoice")},
            id="email",
        ),
        pytest.param({"working_project_id": None}, {"working_project_id": None}, id="workspace"),
        pytest.param(
            {"working_project_id": "vbot"}, {"working_project_id": "vbot"}, id="working-project"
        ),
        pytest.param(
            {"run_overrides": {"thinking_effort": "high", "model": None}},
            {"run_overrides": {"thinking_effort": "high", "model": None}},
            id="run-override-patch",
        ),
        pytest.param({"run_overrides": None}, {"run_overrides": None}, id="clear-run-overrides"),
    ],
)
async def test_cron_update_passes_only_the_given_fields(
    params: JsonObject, updates: JsonObject
) -> None:
    state = _cron_state()
    cron_service = state.runtime.cron_service
    cron_service.update_job.return_value = _cron_job(status=updates.get("status", "active"))

    result = await rpc_result(state, "automation.update", id="job-1", **params)

    assert (result["id"], result["target"]) == ("job-123", "main")
    assert result["status"] == updates.get("status", "active")
    cron_service.update_job.assert_called_once_with(
        "job-1", actor="internal_rpc", allowed_ssh_directory=None, **updates
    )


@pytest.mark.asyncio
async def test_only_the_user_sets_a_jobs_permission_rules() -> None:
    state = _cron_state()
    cron_service = state.runtime.cron_service
    rules = {"write": "scratch"}
    cron_service.create_job.return_value = _cron_job(permission_rules=rules)
    cron_service.update_job.return_value = _cron_job()
    create = {**_CRON_PARAMS, "permission_rules": rules}

    # Agents, through the CLI or an Extension, cannot widen what a job may do.
    assert (await rpc_error(state, "automation.create", **create))["code"] == "access_denied"
    with bound_principal(HOST, agent_cli=True):
        assert (await rpc_error(state, "automation.create", **create))["code"] == "access_denied"
        await rpc_result(state, "automation.create", **_CRON_PARAMS)
        assert cron_service.create_job.call_args.kwargs["actor"] == "agent_cli"
    assert "permission_rules" not in service_request_fields("automation.update")
    with bound_principal(HOST):
        created = await rpc_result(state, "automation.create", **create)
        await rpc_result(state, "automation.update", id="job-1", permission_rules=None)
        invalid = await rpc_error(
            state, "automation.update", id="job-1", permission_rules={"write": "everywhere"}
        )

    assert created["permission_rules"] == rules
    assert cron_service.create_job.call_args.kwargs["permission_rules"] == rules
    cron_service.update_job.assert_called_once_with(
        "job-1", actor="rpc", allowed_ssh_directory="operator", permission_rules=None
    )
    assert invalid["code"] == "invalid_request"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "service_method", "job", "result"),
    [
        ("automation.delete", "delete_job", None, {"ok": True}),
        ("automation.enable", "enable_job", _cron_job(status="active"), {"status": "active"}),
        ("automation.disable", "disable_job", _cron_job(status="paused"), {"status": "paused"}),
    ],
)
async def test_cron_job_actions_address_one_job(
    method: str, service_method: str, job: SimpleNamespace | None, result: JsonObject
) -> None:
    state = _cron_state()
    getattr(state.runtime.cron_service, service_method).return_value = job

    response = await rpc_result(state, method, id="job-1")

    assert response.items() >= result.items()
    getattr(state.runtime.cron_service, service_method).assert_called_once_with(
        "job-1",
        actor="internal_rpc",
        **({"allowed_ssh_directory": None} if method == "automation.enable" else {}),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reselect", [False, True])
async def test_retry_delivery_only_retries_notifications(reselect) -> None:
    state = _cron_state()
    state.runtime.cron_service.get_job.return_value = _cron_job(status="completed")
    delivery = {**_CHAT, "platform": "discord"}
    state.runtime.cron_service.retry_delivery.return_value = 2
    params = {"delivery": delivery} if reselect else {}
    result = await rpc_result(state, "automation.retry_delivery", id="job-1", **params)
    assert result["status"] == "completed"
    state.runtime.cron_service.retry_delivery.assert_awaited_once_with(
        "job-1", **({"delivery": CronDelivery.from_dict(delivery)} if reselect else {})
    )
    if reselect:
        assert result["rebound_notifications"] == 2
    state.runtime.cron_service.enable_job.assert_not_called()


@pytest.mark.asyncio
async def test_a_jobs_unread_alert_is_returned_until_acknowledged() -> None:
    state = _cron_state()
    alert = CronAlert(message="Job failed twice.", at="2026-10-22T08:00:00.000000Z")
    state.runtime.cron_service.list_jobs.return_value = [_cron_job(unread_alert=alert)]
    listed = await rpc_result(state, "automation.list")
    assert listed["jobs"][0]["unread_alert"] == {
        "message": "Job failed twice.",
        "at": "2026-10-22T08:00:00.000000Z",
        "kind": "failure",
    }
    state.runtime.cron_service.acknowledge_alert.return_value = _cron_job()
    result = await rpc_result(state, "automation.acknowledge_alert", id="job-1")
    assert result["unread_alert"] is None
    state.runtime.cron_service.acknowledge_alert.assert_awaited_once_with(
        "job-1", actor="internal_rpc"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params"),
    [
        (
            "automation.create",
            {key: value for key, value in _CRON_PARAMS.items() if key != "agent_id"},
        ),
        ("automation.create", {**_CRON_PARAMS, "timezone": "Europe/Berlin"}),
        (
            "automation.create",
            {key: value for key, value in _CRON_PARAMS.items() if key != "prompt"},
        ),
        # A one-shot job cannot repeat, so an explicit null repeat is refused.
        (
            "automation.create",
            {
                "agent_id": "main",
                "prompt": "Run once",
                "schedule_type": "once",
                "run_at": "2026-08-01T09:00:00+00:00",
                "repeat": None,
            },
        ),
        (
            "automation.update",
            {
                "id": "job-1",
                "schedule_type": "once",
                "run_at": "2026-08-01T09:00:00+00:00",
                "repeat": None,
            },
        ),
        (
            "automation.create",
            {"agent_id": "main", "prompt": "Prepare", "schedule_type": "event"},
        ),
        (
            "automation.create",
            {
                "agent_id": "main",
                "prompt": "Prepare",
                "schedule_type": "event",
                "event_id": "evt_1",
                "event_time": "noon",
            },
        ),
        ("automation.update", {"id": "job-1", "event_time": "start - 32d"}),
        ("automation.create", {**_CRON_PARAMS, "delivery": "app"}),
        (
            "automation.create",
            {**_CRON_PARAMS, "delivery": {"kind": "chat", "channel_id": "tg-main"}},
        ),
        (
            "automation.update",
            {"id": "job-1", "delivery": {"kind": "app", "channel_id": "tg-main"}},
        ),
        ("automation.update", {"id": "job-1", "delivery": {"kind": "app", "sound": True}}),
        ("automation.create", {**_CRON_PARAMS, "watch": "https://status.example/"}),
        (
            "automation.update",
            {"id": "job-1", "watch": {"command": "ls", "url": "https://a.example"}},
        ),
        ("automation.update", {"id": "job-1", "watch": {"url": "ftp://files.example/status"}}),
        ("automation.update", {"id": "job-1", "watch": {"command": "ls", "always": "yes"}}),
        ("automation.update", {"id": "job-1", "trigger_base": {"email": None}}),
        ("automation.create", {**_CRON_PARAMS, "schedule_type": "email"}),
        (
            "automation.update",
            {"id": "job-1", "email": {"channel_id": "mail-main", "folder": "INBOX"}},
        ),
        (
            "automation.update",
            {"id": "job-1", "email": {"channel_id": "mail-main", "senders": ["ann"]}},
        ),
        ("automation.create", {**_CRON_PARAMS, "working_project_id": "../invalid"}),
        (
            "automation.create",
            {**_CRON_PARAMS, "agent_id": "main@work", "expected_incarnation": "stamp"},
        ),
        ("automation.update", {"id": "job-1", "expected_incarnation": "stamp"}),
        ("automation.update", {"id": "job-1", "run_overrides": {"temperature": 0.2}}),
        ("automation.update", {"id": "job-1", "run_overrides": {"model": ""}}),
        (
            "automation.update",
            {
                "id": "job-1",
                "run_overrides": {"thinking_effort": "high", "thinking_effort_default": True},
            },
        ),
        ("automation.update", {"id": "job-1", "run_overrides": {"thinking_effort_default": "yes"}}),
        ("automation.list", {"extra": True}),
        ("automation.update", {"prompt": "missing id"}),
        ("automation.delete", {}),
        ("automation.enable", {}),
        ("automation.disable", {}),
        ("automation.secret", {}),
        ("automation.rotate_secret", {"id": "job-1", "secret": "vbw_chosen"}),
    ],
)
async def test_automation_rpcs_reject_invalid_params_before_the_service(
    method: str, params: JsonObject
) -> None:
    state = _cron_state()

    error = await rpc_error(state, method, **params)

    assert error["code"] == "invalid_request"
    assert state.runtime.cron_service.mock_calls == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
@pytest.mark.parametrize(
    ("method", "params", "service_call"),
    [
        ("automation.create", _CRON_PARAMS, ("cron_service", "create_job")),
        # Only a status change: every update holds the lock, whatever it changes.
        ("automation.update", {"id": "job-1", "status": "paused"}, ("cron_service", "update_job")),
    ],
)
async def test_job_creates_and_updates_wait_for_the_reference_lock(
    method: str, params: JsonObject, service_call: tuple[str, str], tmp_path: Path
) -> None:
    """A removal that holds the lock ends before a job can select its Agent or Session."""
    state = _cron_state()
    state.runtime.cron_service.create_job.return_value = _cron_job()
    state.runtime.cron_service.update_job.return_value = _cron_job()
    state.agent_delete_lock = asyncio.Lock()
    service, method_name = service_call
    change = getattr(getattr(state.runtime, service), method_name)

    async with state.agent_delete_lock:
        request = asyncio.create_task(rpc_result(state, method, **params))
        for _ in range(5):
            await asyncio.sleep(0)
        change.assert_not_called()
    await request

    change.assert_called_once()

    # A delayed selection must not follow the id onto its new owner, even
    # for Workspace jobs with no pinned Session to expose the mismatch.
    with (
        closing(ChatSessionManager(tmp_path)) as sessions,
        closing(AgentStore(tmp_path, sessions=sessions)) as agents,
    ):
        state.runtime.chat_sessions = sessions
        state.runtime.agents = agents
        original = agents.create("main")
        selected = {
            **params,
            "agent_id": "main",
            "expected_incarnation": original.created_at,
            "working_project_id": None,
            "session_rule": "same",
        }
        change.reset_mock()
        async with state.agent_delete_lock:
            delayed = asyncio.create_task(rpc_error(state, method, **selected))
            await asyncio.sleep(0)
            agents.finish_rename(agents.rename("main", "desk").rename)
            replacement = agents.create("main")
        assert (await delayed)["code"] == "agent_not_found"
        change.assert_not_called()
        selected["expected_incarnation"] = replacement.created_at
        await rpc_result(state, method, **selected)
        change.assert_called_once()
        assert "expected_incarnation" not in change.call_args.kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("address", "resolver_error", "expected_code"),
    [
        (
            "ghost@vbot",
            ResolutionAgentNotFoundError("agent 'ghost' is not on project 'vbot' team"),
            "agent_not_found",
        ),
        (
            "ghost@vbot",
            ResolutionProjectNotFoundError("Project not found: vbot"),
            "project_not_found",
        ),
        (
            "stranded@vbot",
            AgentResolutionError("agent 'stranded' has no usable model"),
            "domain_error",
        ),
    ],
)
async def test_cron_target_resolution_failure_maps_to_precise_code(
    tmp_path: Path, address: str, resolver_error: AgentResolutionError, expected_code: str
) -> None:
    # A real CronService validates the target through the resolver: a missing
    # Agent or Project keeps its not-found code, a target that exists but cannot
    # run stays a domain error.
    resolver = Mock()
    resolver.resolve_agent.side_effect = resolver_error
    cron_service, _trigger_service = make_service(tmp_path, agent_resolver=resolver)
    state = _cron_state(cron_service, resolver=resolver)

    error = await rpc_error(state, "automation.create", **{**_CRON_PARAMS, "agent_id": address})

    assert error["code"] == expected_code
    resolver.resolve_agent.assert_called_once()
    assert cron_service.list_jobs() == []


@pytest.mark.asyncio
async def test_a_webhook_secret_is_revealed_and_rotated_by_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cron_service, _trigger_service = make_service(tmp_path)
    cron_service.set_webhook_secrets(secret_store(tmp_path))
    cron_service.bind_webhook_url("http://127.0.0.1:8765", "computer")
    state = _cron_state(cron_service)
    with monkeypatch.context() as patch:
        fail_cron_sync(patch, tmp_path)
        created = await rpc_result(
            state, "automation.create", agent_id="main", prompt="Triage", schedule_type="webhook"
        )
    assert created["durability_warning"] and "private-path" not in str(created)
    timed = await rpc_result(state, "automation.create", **_CRON_PARAMS)

    revealed = await rpc_result(state, "automation.secret", id=created["id"])
    rotated = await rpc_result(state, "automation.rotate_secret", id=created["id"])
    current = await rpc_result(state, "automation.secret", id=created["id"])
    refused = await rpc_error(state, "automation.secret", id=timed["id"])
    missing = await rpc_error(state, "automation.rotate_secret", id="cron_missing")

    assert created["webhook"] == {
        "url": f"http://127.0.0.1:8765/api/hooks/{created['id']}",
        "path": f"/api/hooks/{created['id']}",
        "reach": "computer",
        "last_received_at": None,
        "waiting": 0,
        "dropped": 0,
    }
    assert revealed["secret"].startswith("vbw_")
    assert revealed["secret"] not in str(created) and "secret" not in created
    assert revealed["webhook"] == created["webhook"]
    assert rotated["secret"] != revealed["secret"]
    assert current == rotated
    assert refused["code"] == "domain_error"
    assert "its schedule is not 'webhook'" in refused["message"]
    assert missing["code"] == "domain_error"


@pytest.mark.asyncio
@pytest.mark.parametrize("policy,expected", [("all", 4), ("errors", 2), ("muted", 0)])
async def test_schedule_policy_filters_attention_but_keeps_unread_and_bounded_acknowledgements(
    policy, expected
):
    state = _cron_state()
    job = _cron_job(
        notification_policy=policy,
        unread_alert=CronAlert(at="2026-10-24T09:00:00Z", kind="failure", message="Watch failed"),
    )
    state.runtime.cron_service.list_jobs.return_value = [job]
    state.runtime.cron_service.get_job.return_value = job
    notifications = SimpleNamespace(
        schedule_activity=Mock(
            return_value={
                job.id: {
                    "unread_count": 3,
                    "unread_error_count": 1,
                    "read_through": 42,
                    "last_activity_at": "2026-10-24T10:00:00Z",
                }
            }
        ),
        schedule_runs=Mock(return_value={"runs": [], "next_before": None}),
        recent_schedule_runs=Mock(return_value={"runs": [], "next_before": None}),
        mark_schedule_read=Mock(return_value=3),
    )

    async def run_async(function, *args, **kwargs):
        return function(*args, **kwargs)

    state.runtime.chat_sessions = SimpleNamespace(notifications=notifications, run_async=run_async)
    result = await rpc_result(state, "automation.activity")
    assert result["notification_count"] == expected
    assert result["jobs"][job.id]["unread_count"] == 3
    assert result["jobs"][job.id]["alert_at"] == job.unread_alert.at
    assert await rpc_result(state, "automation.recent_runs", before=9, failed_only=True) == {
        "runs": [],
        "next_before": None,
    }
    notifications.recent_schedule_runs.assert_called_once_with(
        [job.id], before=9, limit=20, failed_only=True
    )
    await rpc_result(state, "automation.runs", id=job.id)
    notifications.schedule_runs.assert_called_once_with(job.id, before=None, limit=5)
    state.runtime.cron_service.acknowledge_alert.return_value = _cron_job()
    assert await rpc_result(
        state, "automation.mark_read", id=job.id, through=42, alert_at=job.unread_alert.at
    ) == {"marked_read": 3, "unread_alert_at": None}
    notifications.mark_schedule_read.assert_called_once_with(job.id, 42)
    state.runtime.cron_service.acknowledge_alert.assert_awaited_once_with(
        job.id, actor="internal_rpc", expected_at=job.unread_alert.at
    )
    state.runtime.cron_service.acknowledge_alert.return_value = job
    assert await rpc_result(
        state, "automation.mark_read", id=job.id, alert_at="2026-10-24T08:59:00Z"
    ) == {"marked_read": 0, "unread_alert_at": job.unread_alert.at}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["task", "startup"])
async def test_operator_owns_program_and_startup_automations(kind: str) -> None:
    state = _cron_state()
    service = state.runtime.cron_service
    job = _cron_job(
        schedule_type=kind,
        prompt="" if kind == "task" else "Start",
        startup_mode="once" if kind == "startup" else None,
        session_id=None,
    )
    service.create_job.return_value = job
    service.get_job.return_value = job
    params = {
        "agent_id": "main",
        "name": "Automation",
        "schedule_type": kind,
        "session_rule": "same",
    }
    if kind == "startup":
        params.update(prompt="Start", startup_mode="once")
    with bound_principal(HOST):
        created = await rpc_result(state, "automation.create", **params)
        assert created["schedule_type"] == kind
    with bound_principal(HOST, agent_cli=True):
        for method, args in [
            ("create", params),
            ("update", {"id": job.id, "name": "Other"}),
            ("delete", {"id": job.id}),
            ("enable", {"id": job.id}),
            ("disable", {"id": job.id}),
            ("secret", {"id": job.id}),
            ("rotate_secret", {"id": job.id}),
        ]:
            assert (await rpc_error(state, f"automation.{method}", **args))[
                "code"
            ] == "access_denied"


@pytest.mark.asyncio
async def test_overview_projects_the_next_week_and_reads_the_run_history() -> None:
    from datetime import UTC, datetime, timedelta

    from core.automation import CronProjection
    from core.calendar import CalendarProjection

    now = datetime(2026, 12, 2, 7, 14, tzinfo=UTC)  # 12:59 in Kathmandu
    every_six_hours = _cron_job(id="six", name="Six", cron_expression="0 */6 * * *")
    minutely = _cron_job(id="minutely", name="Minutely", cron_expression="* * * * *")
    paused = _cron_job(id="paused", name="Paused", status="paused")
    zone = ZoneInfo("Asia/Kathmandu")
    state = _cron_state()
    cron = state.runtime.cron_service
    cron.list_jobs.return_value = [every_six_hours, minutely, paused]
    cron.load_projection = AsyncMock()
    cron.projection.return_value = CronProjection(
        (every_six_hours, minutely, paused), zone, now, CalendarProjection([], zone)
    )
    state.runtime.calendar_service = SimpleNamespace(load=AsyncMock())
    history = {"summary": {"running": 0}, "runs": [{"run_id": "r1"}], "next_before": 14}
    overview = Mock(return_value=history)

    async def run_async(function, *args, **kwargs):
        return function(*args, **kwargs)

    state.runtime.chat_sessions = SimpleNamespace(
        notifications=SimpleNamespace(schedule_overview=overview), run_async=run_async
    )

    result = await rpc_result(state, "automation.overview")

    overview.assert_called_once_with(
        ["six", "minutely", "paused"],
        day_since=now - timedelta(days=1),
        week_since=now - timedelta(days=7),
        now=now,
    )
    assert result["now"] == "2026-12-02T07:14:00.000000Z"
    assert result["summary"] == {"running": 0}
    assert result["timeline"]["runs"] == [{"run_id": "r1"}]
    assert result["timeline"]["runs_truncated"] and result["timeline"]["next_before"] == 14
    assert result["timeline"]["since"] == "2026-12-01T07:14:00.000000Z"
    fires = result["timeline"]["fires"]
    # Fires at local 18:00 and 00:00, 06:00, 12:00.
    assert [fire["fire_at"] for fire in fires if fire["job_id"] == "six"] == [
        "2026-12-02T12:15:00.000000Z",
        "2026-12-02T18:15:00.000000Z",
        "2026-12-03T00:15:00.000000Z",
        "2026-12-03T06:15:00.000000Z",
    ]
    # The first local hour has just one remaining fire. The final hour is partial too.
    minute_fires = [fire for fire in fires if fire["job_id"] == "minutely"]
    assert len(minute_fires) == 25
    assert [(fire["fire_at"], fire["more"]) for fire in minute_fires[:2]] == [
        ("2026-12-02T07:14:00.000000Z", False),
        ("2026-12-02T07:15:00.000000Z", True),
    ]
    assert minute_fires[-1]["fire_at"] == "2026-12-03T06:15:00.000000Z"
    assert not any(fire["more"] for fire in fires if fire["job_id"] == "six")
    days = {(day["date"], day["job_id"]): day for day in result["upcoming"]["days"]}
    assert days["2026-12-02", "six"] == {
        "date": "2026-12-02",
        "job_id": "six",
        "first_fire_at": "2026-12-02T12:15:00.000000Z",
        "count": 1,
        "capped": False,
    }
    assert days["2026-12-03", "six"]["count"] == 4
    # Days split at local midnight; a count at the cap is a lower bound.
    assert days["2026-12-02", "minutely"]["capped"] is True
    assert {date for date, _job in days} == {f"2026-12-{day:02d}" for day in range(2, 10)}
    assert "paused" not in {job for _date, job in days}
    assert result["upcoming"]["incomplete"] is True
