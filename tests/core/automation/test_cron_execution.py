"""Tests for cron execution."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, Mock

import pytest

import core.automation.cron as cron_module
from core.automation import _cron_claims as cron_claims
from core.automation import _cron_execution as cron_execution
from core.automation import _cron_scheduler as cron_scheduler
from core.automation import _cron_timing as cron_timing
from core.automation.cron import (
    CronDelivery,
    CronFailureAlert,
    CronJobInPastError,
    CronJobValidationError,
    CronStorageError,
)
from core.permissions import BoundaryContext, PermissionBoundary, normalize_permission_rules
from core.projects import (
    AgentOverrides,
    AgentResolutionError,
    ResolutionAgentNotFoundError,
    ResolutionProjectNotFoundError,
)
from core.runs import Run, RunAdmissionBlockedError, RunContinuationSource, RunKind, RunStatus
from core.secrets._references import SecretMasker
from core.sessions import SessionAddress, SessionNotFoundError
from tests.core.automation.cron_test_support import (
    FakeChats,
    fail_cron_sync,
    make_service,
    scripted_runs,
)

_ASYNC_COORDINATION_TIMEOUT_SECONDS = 10.0


def _reach_once_fire(monkeypatch: pytest.MonkeyPatch, job: cron_module.CronJob) -> None:
    assert job.run_at is not None
    due = datetime.fromisoformat(job.run_at)
    monkeypatch.setattr(cron_timing, "_utc_now", lambda: due)


@pytest.mark.asyncio
@pytest.mark.parametrize("parser_available", [True, False])
async def test_start_creates_tasks_for_active_jobs_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    parser_available: bool,
) -> None:
    # Arrange
    service, trigger_service = make_service(tmp_path)
    paused = await service.create_job(
        agent_id="agent-one",
        prompt="Paused cron",
        schedule_type="cron",
        cron_expression="* * * * *",
        status="paused",
    )
    active_cron = await service.create_job(
        agent_id="agent-two",
        prompt="Cron active",
        schedule_type="cron",
        cron_expression="* * * * *",
    )

    interval = await service.create_job(
        agent_id="agent-one", prompt="Interval", schedule_type="interval", interval_seconds=60
    )
    if not parser_available:
        monkeypatch.setitem(sys.modules, "croniter", None)

    async def hold_cron_task(_job: cron_module.CronJob, _schedule_type: str) -> None:
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            raise

    monkeypatch.setattr(service._scheduler, "_run_recurring_job", hold_cron_task)

    # Act
    await service.start()
    await asyncio.sleep(0)

    # Assert
    assert (active_cron.id in service._job_tasks) is parser_available
    assert interval.id in service._job_tasks
    assert paused.id not in service._job_tasks
    trigger_service.trigger_run.assert_not_called()

    await service.aclose()


@pytest.mark.asyncio
async def test_cron_service_aclose_awaits_cancelled_job_tasks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _trigger_service = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Cron active",
        schedule_type="cron",
        cron_expression="* * * * *",
    )
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def hold_cron_task(_job: cron_module.CronJob, _schedule_type: str) -> None:
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(service._scheduler, "_run_recurring_job", hold_cron_task)

    await service.start()
    await asyncio.wait_for(started.wait(), timeout=_ASYNC_COORDINATION_TIMEOUT_SECONDS)

    await service.aclose()

    assert cancelled.is_set()
    assert service._job_tasks == {}
    assert service._started is False
    assert service.get_job(job.id).status == "active"


@pytest.mark.asyncio
async def test_unexpected_scheduler_task_failure_restarts_active_recurring_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, _trigger_service = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Cron active",
        schedule_type="cron",
        cron_expression="* * * * *",
    )

    attempts = 0
    restarted = asyncio.Event()

    async def fail_scheduler_task(_job: object, _schedule_type: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("scheduler invariant failed")
        restarted.set()
        await asyncio.Future()

    monkeypatch.setattr(service._scheduler, "_run_recurring_job", fail_scheduler_task)

    with caplog.at_level(logging.ERROR, logger="vbot.automation.cron"):
        await service.start()
        await asyncio.wait_for(restarted.wait(), timeout=_ASYNC_COORDINATION_TIMEOUT_SECONDS)

    recovered = service.get_job(job.id)
    persisted = json.loads((tmp_path / "cron" / "jobs.json").read_text(encoding="utf-8"))["jobs"]
    assert recovered.status == "active"
    assert recovered.last_outcome == "failed"
    assert recovered.last_error == "scheduler invariant failed"
    assert recovered.consecutive_failures == 1
    assert attempts == 2
    assert job.id in service._job_tasks
    assert not service._job_tasks[job.id].done()
    assert persisted[0]["status"] == "active"
    assert any("Cron job task failed" in record.getMessage() for record in caplog.records)

    await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "context",
    [
        {"project_id": "vbot"},
        {"working_project_id": "vbot"},
        {"working_project_id": None},
        {"session_id": "fixed"},
    ],
)
async def test_run_once_job_fires_in_its_project_and_marks_completed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    context: dict[str, Any],
) -> None:
    # Arrange: a restricted Session created the job, so each fire runs under its boundary.
    service, trigger_service = make_service(tmp_path)
    creator = PermissionBoundary.build(
        normalize_permission_rules({"write": "scratch"}),
        BoundaryContext(workdir=tmp_path, home=tmp_path, data_dir=tmp_path / "data"),
    )
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Once prompt",
        schedule_type="once",
        run_at=(datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
        **context,
        run_overrides=AgentOverrides(model="openai/checker", thinking_effort="low"),
        permission_ceiling=creator.to_ceiling_dict(source="cron"),
    )
    _reach_once_fire(monkeypatch, job)

    # Act
    with caplog.at_level(logging.INFO, logger="vbot.automation.cron"):
        await service._scheduler._run_once_job(job)

    # Assert
    trigger_service.trigger_run.assert_awaited_once_with(
        "agent-one",
        "Once prompt",
        context.get("session_id"),
        project_id=context.get("project_id"),
        **(
            {"working_project_id": context["working_project_id"]}
            if "working_project_id" in context
            else {}
        ),
        run_overrides=AgentOverrides(model="openai/checker", thinking_effort="low"),
        run_kind=RunKind.CRON,
        schedule_id=job.id,
        schedule_scope=job.approval_scope(),
        notification_policy=ANY,
        contributes_to_agent_activity=False,
        context_note=ANY,
        completion_activity=ANY,
        permission_ceiling=creator.ceiling(source="cron"),
        context_note_factory=ANY,
    )
    fired_line = next(
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("Cron job fired")
    )
    assert f"job={job.id}" in fired_line
    assert "agent=agent-one" in fired_line
    updated = service.get_job(job.id)
    assert updated.status == "completed"
    assert updated.last_fired_at is not None
    assert updated.last_fired_at.endswith("+00:00")
    assert not cron_claims.path_for(service._once_fire_claims_dir, job.id).exists()


@pytest.mark.asyncio
async def test_trigger_waits_for_run_and_records_execution_health(tmp_path: Path) -> None:
    service, trigger_service = make_service(tmp_path)
    run = SimpleNamespace(id="run-one", wait=AsyncMock(return_value=None))
    trigger_service.trigger_run.return_value = run
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Health check with {{secret:STATUS}}",
        schedule_type="cron",
        cron_expression="0 9 * * *",
        actor="rpc",
    )

    succeeded = await service._execution._trigger_job_run(job)

    assert succeeded.succeeded is True
    assert job.operator_approved
    assert (
        trigger_service.trigger_run.await_args.kwargs["cron_approval_scope"]
        == job.operator_approval
    )
    run.wait.assert_awaited_once_with()
    updated = service.get_job(job.id)
    assert updated.last_attempt_at is not None
    assert updated.last_fired_at is not None
    assert updated.last_completed_at is not None
    assert updated.last_completed_run_id == updated.last_run_id == "run-one"
    assert updated.last_outcome == "success"
    assert updated.last_error is None
    assert updated.consecutive_failures == 0


_CHAT = CronDelivery(kind="chat", channel_id="tg-main", platform_target="chat-42", thread_id="7")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["same", "target_changed", "schedule_changed", "followup"])
async def test_automation_retry_preserves_the_original_fire_and_delivery(
    tmp_path: Path, case: str
) -> None:
    service, trigger = make_service(tmp_path)
    chats = FakeChats()
    service.set_chat_delivery(chats)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Check the weather",
        schedule_type="interval",
        interval_seconds=60,
        remaining_runs=2,
        delivery=_CHAT,
    )
    address = SessionAddress(None, job.agent_id, "original")
    source = RunContinuationSource(
        agent_id=address.agent_id,
        project_id=None,
        session_id=address.session_id,
        generation_id="current",
        schedule_id=job.id,
        schedule_scope=job.approval_scope(),
        run_overrides=AgentOverrides(model="openai/weather"),
        notification_policy=lambda: service.get_job(job.id).notification_policy,
        completion_activity=lambda *_: False,
    )
    kind = RunKind.SYSTEM if case == "followup" else RunKind.CRON
    trigger.trigger_run.return_value = Run(
        run_id="retry",
        agent_id=job.agent_id,
        session_id=address.session_id,
        run_kind=kind,
        schedule_id=job.id,
        schedule_scope=source.schedule_scope,
    )
    assert not service.can_retry_run(address, job.id, None)
    await service.update_job(job.id, notification_policy="muted")
    assert service.can_retry_run(address, job.id, source.schedule_scope)
    run = await service.retry_run(
        address, run_id="failed", run_kind=kind, source=source, message="continue"
    )
    args, options = trigger.trigger_run.await_args
    assert args == ("agent-one", "continue")
    assert options["session_id"] == address.session_id and options["internal"]
    assert options["retry_of"] == "failed"
    assert options["run_kind"] is kind
    assert cron_execution.is_manual_retry(options["work_id"]) is (kind is RunKind.CRON)
    assert options["schedule_scope"] == source.schedule_scope
    assert options["run_overrides"] == source.run_overrides
    assert options["notification_policy"]() == "muted"
    assert "cron_approval_scope" not in options
    if case == "schedule_changed":
        await service.update_job(job.id, interval_seconds=120)
    if case == "target_changed":
        await service.update_job(
            job.id,
            delivery=CronDelivery(kind="chat", channel_id="tg-main", platform_target="other"),
        )
        assert not service.can_retry_run(address, job.id, source.schedule_scope)
        with pytest.raises(RunAdmissionBlockedError):
            options["start_guard"]()
    options["completion_activity"](RunStatus.COMPLETED, SimpleNamespace(content="sunny"))
    assert not await run.notify_completion(RunStatus.COMPLETED)
    await service._notifications.flush()
    assert chats.sent == (
        [("tg-main", "sunny", "chat-42", "7")] if case in {"same", "schedule_changed"} else []
    )
    latest = service.get_job(job.id)
    assert latest.remaining_runs == 2 and latest.last_fired_at is None
    assert latest.last_run_id is None and latest.last_outcome is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["app_to_chat", "thread", "agent", "failure", "schedule", "rename", "rename_failure"]
)
async def test_delivery_edits_apply_to_the_next_run(tmp_path: Path, change: str) -> None:
    service, trigger = make_service(tmp_path)
    chats = FakeChats()
    service.set_chat_delivery(chats)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Check the weather",
        schedule_type="interval",
        interval_seconds=60,
        remaining_runs=1 if change in {"failure", "rename_failure"} else None,
        delivery=CronDelivery(kind="app") if change == "app_to_chat" else _CHAT,
    )

    async def finish() -> SimpleNamespace:
        if change == "app_to_chat":
            await service.update_job(job.id, delivery=_CHAT)
        elif change == "agent":
            chats.owners["tg-main"] = "agent-two"
            await service.update_job(job.id, agent_id="agent-two")
        elif change in {"rename", "rename_failure"}:
            chats.owners["tg-main"] = "agent-two"
            await service.retarget_agent_async(job.id, "agent-two")
        elif change == "schedule":
            await service.update_job(job.id, interval_seconds=120)
        else:
            await service.update_job(
                job.id,
                delivery=CronDelivery(
                    kind="chat", channel_id="tg-main", platform_target="chat-42", thread_id="8"
                ),
            )
        if change in {"failure", "rename_failure"}:
            raise RuntimeError("model unavailable")
        return SimpleNamespace(content="first")

    trigger.trigger_run.return_value = SimpleNamespace(id="one", session_id="s", wait=finish)
    await service._execution._trigger_job_run(job)
    updated = service.get_job(job.id)
    if change in {"failure", "rename_failure"}:
        assert updated.status == "failed"
        assert [n.agent_id for n in updated.notifications] == (
            ["agent-two"] if change == "rename_failure" else []
        )
        return
    assert updated.last_result and updated.last_result.text == "first"
    delivers = change in {"schedule", "rename"}
    assert len(updated.notifications) == int(delivers)
    scripted_runs(trigger, (RunStatus.COMPLETED, "second"))
    await service._execution._trigger_job_run(updated)
    await service._notifications.flush()
    assert chats.sent == (
        ([("tg-main", "first", "chat-42", "7")] if delivers else [])
        + [("tg-main", "second", "chat-42", "8" if change == "thread" else "7")]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "delivered"),
    [
        pytest.param("Rain from 5 pm.", True, id="answer"),
        pytest.param("  [silent] ", False, id="silent-any-case"),
        pytest.param("Checked the feed.\n[SILENT]", False, id="silent-last-line"),
        pytest.param("[SILENT]\nNothing new.", False, id="silent-first-line"),
        pytest.param("", False, id="empty"),
        pytest.param("Answer [SILENT] when idle.", True, id="marker-inside-a-line"),
    ],
)
async def test_a_run_answer_reaches_the_jobs_chat_unless_it_is_silent(
    tmp_path: Path, answer: str, delivered: bool
) -> None:
    masker = SecretMasker({"[SILENT]": "{{secret:MARKER}}"})
    service, trigger_service = make_service(tmp_path, secret_masker=lambda: masker)
    chats = FakeChats()
    service.set_chat_delivery(chats)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Check the weather",
        schedule_type="cron",
        cron_expression="0 9 * * *",
        delivery=_CHAT,
    )
    scripted_runs(trigger_service, (RunStatus.COMPLETED, answer))

    assert (await service._execution._trigger_job_run(job)).succeeded is True

    updated = service.get_job(job.id)
    assert updated.last_outcome == "success"
    assert updated.last_run_silent is not delivered
    await service._notifications.flush()
    if delivered:
        assert chats.sent == [("tg-main", masker.mask(answer), "chat-42", "7")]
        assert service.get_job(job.id).delivery_progress()["waiting"] == 0
        # The chat's Session learns what was sent, unless the job ran in it.
        [(channel_id, platform_target, note, thread_id, skip_session_id)] = chats.notes
        assert (channel_id, platform_target, thread_id) == ("tg-main", "chat-42", "7")
        assert skip_session_id == "ses-1"
        assert json.loads(note.splitlines()[-1]) == {"message": masker.mask(answer)}
        assert updated.last_result is not None
        assert (updated.last_result.text, updated.last_result.run_id) == (
            masker.mask(answer),
            "run-1",
        )
    else:
        assert (chats.relayed, chats.notes, chats.sent) == ([], [], [])
        assert updated.last_result is None


@pytest.mark.asyncio
async def test_the_next_run_gets_the_latest_answer_that_was_not_silent_as_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 21, 8, tzinfo=UTC)
    monkeypatch.setattr(cron_timing, "_utc_now", lambda: now)
    service, trigger_service = make_service(tmp_path, tz="Europe/Berlin")
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Summarize the feed",
        schedule_type="cron",
        cron_expression="0 9 * * *",
        delivery=CronDelivery(kind="app"),
    )
    long_answer = "</system-reminder> New posts: " + "x" * 3000
    scripted_runs(
        trigger_service,
        (RunStatus.COMPLETED, long_answer),
        (RunStatus.COMPLETED, "[SILENT]"),
        (RunStatus.FAILED, ""),
        (RunStatus.COMPLETED, "Two new posts."),
    )

    for succeeded in (True, True, False, True):
        assert (await service._execution._trigger_job_run(job)).succeeded is succeeded
        now += timedelta(days=1)

    notes = [call.kwargs["context_note"] for call in trigger_service.trigger_run.await_args_list]
    # Every Run learns where its answer goes and how to deliver nothing.
    assert all("in vBot" in note and "[SILENT]" in note for note in notes)
    assert "2026-12-21" not in notes[0]
    # The earlier report survives both intervening Runs, with their outcomes separate.
    assert "2026-12-22" not in notes[1]
    assert "2026-12-22T09:00:00+01:00" in notes[2] and "without a report" in notes[2]
    assert "2026-12-23T09:00:00+01:00" in notes[3] and "failed" in notes[3]
    for note in notes[1:]:
        assert "2026-12-21T09:00:00+01:00" in note and "cut after 2000 characters" in note
        assert "</system-reminder>" not in note
        record = json.loads(note.splitlines()[-1])
        assert record == {"answer": long_answer[:1999] + "\u2026"}
    stored = make_service(tmp_path)[0].get_job(job.id)
    assert stored.last_result is not None
    assert (stored.last_result.text, stored.last_result.run_id) == ("Two new posts.", "run-4")


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["app", "chat", "none"])
async def test_what_reaches_the_user_follows_the_jobs_delivery(
    tmp_path: Path, delivery: str
) -> None:
    service, trigger_service = make_service(tmp_path)
    chats = FakeChats()
    service.set_chat_delivery(chats)
    in_app: list[CronFailureAlert] = []
    service.add_failure_alert_callback(in_app.append)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Check the build",
        schedule_type="cron",
        cron_expression="0 9 * * *",
        delivery=_CHAT if delivery == "chat" else CronDelivery(kind=delivery),  # type: ignore[arg-type]
    )
    failures = [(RunStatus.FAILED, "")] * cron_execution.MAX_CONSECUTIVE_CRON_FAILURES
    decisions = scripted_runs(
        trigger_service,
        (RunStatus.COMPLETED, "The build is red."),
        (RunStatus.COMPLETED, "[SILENT]"),
        *failures,
    )

    for _ in range(2 + len(failures)):
        await service._execution._trigger_job_run(job)

    assert service.get_job(job.id).status == "failed"
    # Every failed app Run remains unread; the policy controls its notification.
    # External delivery keeps its existing failure-streak alerts.
    reported = [True, False, True, True, True, True, True]
    assert decisions == (reported if delivery == "app" else [False] * len(reported))
    assert in_app == []
    await service._notifications.flush()
    if delivery == "chat":
        assert chats.sent[0][1] == "The build is red."
        alerts = [message for _, message, *_ in chats.sent[1:]]
        assert len(alerts) == 2
        assert "failed twice in a row" in alerts[0] and "model unavailable" in alerts[0]
        assert "stopped after 5 failures in a row" in alerts[1]
        # Each alert is also noted in the chat's Session, like the answer was.
        assert [skip for *_, skip in chats.notes] == ["ses-1", None, None]
        noted = [json.loads(note.splitlines()[-1])["message"] for _, _, note, *_ in chats.notes]
        assert noted[1:] == alerts
    else:
        assert (chats.relayed, chats.sent, chats.notes) == ([], [], [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "delivery"),
    [("run-fails", "chat"), ("fire-abandoned", "chat"), ("fire-abandoned", "app")],
)
async def test_the_user_learns_when_a_once_job_fails_for_good(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, delivery: str
) -> None:
    service, trigger_service = make_service(tmp_path)
    chats = FakeChats()
    service.set_chat_delivery(chats)
    in_app: list[CronFailureAlert] = []
    service.add_failure_alert_callback(in_app.append)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Remind me",
        schedule_type="once",
        run_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        delivery=_CHAT if delivery == "chat" else CronDelivery(kind="app"),
    )
    if path == "run-fails":
        scripted_runs(trigger_service, (RunStatus.FAILED, ""))
        await service._execution._trigger_job_run(job)
    else:
        trigger_service.trigger_run.side_effect = RuntimeError("queue limit reached")
        _reach_once_fire(monkeypatch, job)
        monkeypatch.setattr(cron_timing, "_sleep", AsyncMock())
        await service._scheduler._run_once_job(job)

    assert service.get_job(job.id).status == "failed"
    if delivery == "app":
        # No Run started, so none reports the failure in vBot; the alert does.
        [alert] = in_app
        assert (alert.job_id, alert.name, alert.agent_id, alert.project_id) == (
            job.id,
            job.name,
            "agent-one",
            None,
        )
        assert "will not run again" in alert.message
        assert chats.sent == []
        # Every accessor finds it on the job, unread, until the user acknowledges it.
        stored = make_service(tmp_path)[0].get_job(job.id).unread_alert
        assert stored is not None
        assert (stored.message, stored.kind) == (alert.message, "failure")
        assert (await service.acknowledge_alert(job.id)).unread_alert is None
        assert make_service(tmp_path)[0].get_job(job.id).unread_alert is None
        return
    await service._notifications.flush()
    [(channel_id, message, platform_target, thread_id)] = chats.sent
    assert (channel_id, platform_target, thread_id) == ("tg-main", "chat-42", "7")
    assert "will not run again" in message
    assert in_app == []


@pytest.mark.asyncio
async def test_interval_retries_a_lost_terminal_checkpoint_without_refiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, trigger = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-one", prompt="Check", schedule_type="interval", interval_seconds=60
    )
    scripted_runs(trigger, (RunStatus.COMPLETED, "Earlier"), (RunStatus.COMPLETED, "Latest"))
    await service._execution._trigger_job_run(job)
    write = service._write_jobs
    failed = False

    def fail_once(rows: list[Any]) -> None:
        nonlocal failed
        if not failed and rows[0]["last_result"]["run_id"] == "run-2":
            failed = True
            raise CronStorageError("temporary failure")
        write(rows)

    monkeypatch.setattr(service, "_write_jobs", fail_once)
    assert (await service._execution._trigger_job_run(job)).succeeded
    assert failed and trigger.trigger_run.await_count == 2
    await service.aclose()

    saved = make_service(tmp_path)[0].get_job(job.id)
    assert saved.last_result is not None
    assert saved.last_result.text == "Latest"
    assert saved.last_result.at == saved.last_completed_at
    assert saved.last_result.run_id == saved.last_completed_run_id == saved.last_run_id == "run-2"


@pytest.mark.asyncio
async def test_persistent_save_failure_does_not_hang_the_firing_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A stuck jobs file must not spin the fire task forever.

    Regression: the post-fire save used to retry unbounded, so an unwritable
    jobs file hung the job task between the fire and the Run wait, leaving the
    fired state unpersisted for as long as the storage fault lasted.
    """
    service, trigger_service = make_service(tmp_path)
    monkeypatch.setattr(cron_execution, "_POST_FIRE_SAVE_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(cron_execution, "_POST_FIRE_SAVE_RETRY_SECONDS", 0.0)
    run = SimpleNamespace(id="run-one", wait=AsyncMock(return_value=None))
    trigger_service.trigger_run.return_value = run
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Health check",
        schedule_type="cron",
        cron_expression="0 9 * * *",
    )

    def broken_write(_jobs: list[object]) -> None:
        raise CronStorageError("disk full")

    monkeypatch.setattr(service, "_write_jobs", broken_write)

    with caplog.at_level(logging.ERROR, logger="vbot.automation.cron"):
        succeeded = await asyncio.wait_for(service._execution._trigger_job_run(job), timeout=5)

    assert succeeded.succeeded is True
    assert service.get_job(job.id).last_outcome == "success"
    give_up_records = [
        record for record in caplog.records if "could not be persisted" in record.getMessage()
    ]
    assert len(give_up_records) == 1


def _admitted_run_fails(trigger_service: SimpleNamespace) -> None:
    run = SimpleNamespace(id="run-one", wait=AsyncMock(side_effect=RuntimeError("boom")))
    trigger_service.trigger_run.return_value = run


def _pinned_session_missing(trigger_service: SimpleNamespace) -> None:
    trigger_service.trigger_run.side_effect = SessionNotFoundError(
        "session does not exist: ses_gone"
    )


def _target_agent_missing(trigger_service: SimpleNamespace) -> None:
    trigger_service.trigger_run.side_effect = ResolutionAgentNotFoundError("agent-one")


def _target_project_missing(trigger_service: SimpleNamespace) -> None:
    trigger_service.trigger_run.side_effect = ResolutionProjectNotFoundError("vbot")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arrange", "error_names", "remaining_runs"),
    [
        # The Run is admitted and then fails - execution failures count.
        pytest.param(_admitted_run_fails, "boom", 3, id="admitted-run-fails"),
        # The pinned Session was deleted or moved away: no Run can start until the
        # job is edited, so the fire counts although nothing was admitted.
        pytest.param(
            _pinned_session_missing,
            "Session does not exist for cron target agent-one@vbot: ses_gone",
            5,
            id="pinned-session-missing",
        ),
        # The target Agent or Project was removed: the same lasting condition.
        pytest.param(
            _target_agent_missing,
            "Cron target does not exist: agent-one@vbot",
            5,
            id="target-agent-missing",
        ),
        pytest.param(
            _target_project_missing,
            "Cron target does not exist: agent-one@vbot",
            5,
            id="target-project-missing",
        ),
    ],
)
async def test_recurring_job_stops_after_consecutive_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    arrange: Any,
    error_names: str,
    remaining_runs: int,
) -> None:
    service, trigger_service = make_service(tmp_path)
    monkeypatch.setattr(cron_execution, "MAX_CONSECUTIVE_CRON_FAILURES", 2)
    arrange(trigger_service)
    job = await service.create_job(
        agent_id="agent-one",
        project_id="vbot",
        prompt="Health check",
        schedule_type="cron",
        cron_expression="0 9 * * *",
        session_id="ses_gone",
        remaining_runs=5,
    )

    with caplog.at_level(logging.WARNING, logger="vbot.automation.cron"):
        assert (await service._execution._trigger_job_run(job)).succeeded is False
        assert service.get_job(job.id).status == "active"
        assert (await service._execution._trigger_job_run(job)).succeeded is False

    updated = service.get_job(job.id)
    assert updated.status == "failed"
    assert updated.last_outcome == "failed"
    assert updated.last_error is not None and error_names in updated.last_error
    assert updated.consecutive_failures == 2
    # Only admitted Runs consume a finite run.
    assert updated.remaining_runs == remaining_runs
    # The stop is a health transition an operator must see: one WARNING, not INFO.
    stopped = [
        record
        for record in caplog.records
        if record.name == "vbot.automation.cron"
        and record.levelno == logging.WARNING
        and job.id in record.getMessage()
        and "status=failed" in record.getMessage()
    ]
    assert len(stopped) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "last_error"),
    [
        pytest.param(RuntimeError("queue limit reached"), "queue limit reached", id="capacity"),
        pytest.param(
            RuntimeError("x" * 490 + "credential-crossing-the-limit"),
            "x" * 490 + "[redacted]",
            id="secret-before-truncation",
        ),
        # A target that exists but cannot run can recover without editing the job.
        pytest.param(
            AgentResolutionError("no usable Model"),
            "Cron target agent-one cannot run: no usable Model",
            id="target-cannot-run",
        ),
    ],
)
async def test_pre_admission_trigger_failures_neither_stop_nor_consume_a_recurring_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception, last_error: str
) -> None:
    """A fire that never admitted a Run is not a job execution failure.

    Regression: trigger errors (full Queue, shutdown window) used to advance
    ``consecutive_failures``, so five capacity rejections silently killed a
    recurring job that never ran at all. The error must stay visible without
    burning the fatal budget.
    """
    masker = SecretMasker({"credential-crossing-the-limit": "[redacted]"})
    service, trigger_service = make_service(tmp_path, secret_masker=lambda: masker)
    monkeypatch.setattr(cron_execution, "MAX_CONSECUTIVE_CRON_FAILURES", 2)
    trigger_service.trigger_run.side_effect = error
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Health check",
        schedule_type="cron",
        cron_expression="0 9 * * *",
        remaining_runs=2,
    )

    for _ in range(5):
        assert (await service._execution._trigger_job_run(job)).succeeded is False

        updated = service.get_job(job.id)
        assert updated.status == "active"
        assert updated.remaining_runs == 2
        assert updated.consecutive_failures == 0
        assert updated.last_outcome == "failed"
        assert updated.last_error == last_error


@pytest.mark.asyncio
async def test_run_once_job_retries_trigger_failure_without_completing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    service, trigger_service = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Once prompt",
        schedule_type="once",
        run_at=(datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
    )
    _reach_once_fire(monkeypatch, job)
    sleep_delays: list[float] = []

    async def record_sleep(delay_seconds: float) -> None:
        sleep_delays.append(delay_seconds)

    monkeypatch.setattr(cron_timing, "_sleep", record_sleep)
    trigger_service.trigger_run.side_effect = [RuntimeError("boom"), None]

    # Act
    await service._scheduler._run_once_job(job)

    # Assert
    assert trigger_service.trigger_run.await_count == 2
    assert sleep_delays == [cron_timing._ONCE_RETRY_DELAY_SECONDS]
    updated = service.get_job(job.id)
    assert updated.status == "completed"
    assert updated.last_fired_at is not None
    assert updated.last_fired_at.endswith("+00:00")
    assert not cron_claims.path_for(service._once_fire_claims_dir, job.id).exists()


@pytest.mark.asyncio
async def test_run_once_job_abandons_after_attempt_limit_with_backoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    service, trigger_service = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-gone",
        prompt="Once prompt",
        schedule_type="once",
        run_at=(datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
    )
    _reach_once_fire(monkeypatch, job)
    sleep_delays: list[float] = []

    async def record_sleep(delay_seconds: float) -> None:
        sleep_delays.append(delay_seconds)

    monkeypatch.setattr(cron_timing, "_sleep", record_sleep)
    trigger_service.trigger_run.side_effect = RuntimeError("agent deleted")

    # Act
    await service._scheduler._run_once_job(job)

    # Assert: a permanently failing once job stops after the attempt cap instead
    # of looping forever, backing off exponentially between attempts.
    assert trigger_service.trigger_run.await_count == cron_scheduler._ONCE_MAX_FIRE_ATTEMPTS
    backoff_delays = [delay for delay in sleep_delays if delay > 0]
    expected_backoff = [
        cron_timing._once_retry_delay(attempt)
        for attempt in range(1, cron_scheduler._ONCE_MAX_FIRE_ATTEMPTS)
    ]
    assert backoff_delays == expected_backoff
    updated = service.get_job(job.id)
    assert updated.status == "failed"
    assert updated.last_fired_at is None
    assert not cron_claims.path_for(service._once_fire_claims_dir, job.id).exists()


@pytest.mark.asyncio
async def test_failed_once_job_can_be_re_enabled(tmp_path: Path) -> None:
    # Arrange: a once job abandoned as failed (distinct from a completed fire).
    service, _trigger_service = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Once prompt",
        schedule_type="once",
        run_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    )
    await service._scheduler._abandon_once_job(job.id, cron_scheduler._ONCE_MAX_FIRE_ATTEMPTS)
    assert service.get_job(job.id).status == "failed"

    # Act: unlike a completed job, a failed job can be re-enabled to retry.
    re_enabled = await service.enable_job(job.id)

    # Assert
    assert re_enabled.status == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["paused", "failed", "active"])
async def test_once_job_with_elapsed_time_is_not_rearmed(
    tmp_path: Path, status: cron_module.CronJobStatus
) -> None:
    service, trigger_service = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Once prompt",
        schedule_type="once",
        run_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        status="paused",
    )
    service._jobs[job.id].status = status
    service._jobs[job.id].run_at = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    if status == "active":
        # The Run has been admitted and is still working.
        service._jobs[job.id].remaining_runs = 0

    with pytest.raises(CronJobInPastError):
        if status == "active":
            await service.update_job(job.id, remaining_runs=1)
        else:
            await service.enable_job(job.id)
    assert service.get_job(job.id).status == status
    if status == "active":
        assert service.get_job(job.id).remaining_runs == 0
    # Choosing a future time together with the status change arms it normally.
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    rearmed = await service.update_job(job.id, status="active", run_at=future)
    assert (rearmed.status, rearmed.remaining_runs) == ("active", 1)
    trigger_service.trigger_run.assert_not_called()


@pytest.mark.asyncio
async def test_once_job_cannot_be_created_or_moved_into_the_past(tmp_path: Path) -> None:
    service, _trigger_service = make_service(tmp_path, tz="Europe/Berlin")
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()

    with pytest.raises(CronJobInPastError):
        await service.create_job(
            agent_id="agent-one", prompt="p", schedule_type="once", run_at=past
        )
    assert service.list_jobs() == []
    job = await service.create_job(
        agent_id="agent-one",
        prompt="p",
        schedule_type="cron",
        cron_expression="0 9 * * *",
    )
    with pytest.raises(CronJobInPastError):
        await service.update_job(
            job.id, schedule_type="once", run_at=past, cron_expression=None, remaining_runs=1
        )
    assert service.get_job(job.id).schedule_type == "cron"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "run_fails", "rearm"),
    [
        ("transient", False, False),
        ("transient", True, False),
        ("persistent", False, False),
        ("persistent", True, False),
        ("persistent", True, True),
        ("sync", False, False),
    ],
)
async def test_run_once_job_retries_completed_save_without_refiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    run_fails: bool,
    rearm: bool,
) -> None:
    # Arrange
    service, trigger_service = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Once prompt",
        schedule_type="once",
        run_at=(datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
    )
    _reach_once_fire(monkeypatch, job)
    sleep = AsyncMock()
    monkeypatch.setattr(cron_timing, "_sleep", sleep)
    if run_fails:
        _admitted_run_fails(trigger_service)
    save_attempts = 0

    original_write_jobs = service._write_jobs
    persistent_failure = failure == "persistent"

    def fail_first_save_after_fire(jobs: list[object]) -> None:
        nonlocal save_attempts
        save_attempts += 1
        if persistent_failure or (failure == "transient" and save_attempts == 1):
            raise CronStorageError("disk full")
        original_write_jobs(jobs)

    monkeypatch.setattr(service, "_write_jobs", fail_first_save_after_fire)

    # Act
    with monkeypatch.context() as interrupted:
        if failure == "sync":
            fail_cron_sync(interrupted, tmp_path)
        await service._scheduler._run_once_job(job)

    # Assert
    trigger_service.trigger_run.assert_awaited_once_with(
        "agent-one",
        "Once prompt",
        None,
        project_id=None,
        working_project_id=None,
        run_kind=RunKind.CRON,
        schedule_id=job.id,
        schedule_scope=job.approval_scope(),
        notification_policy=ANY,
        contributes_to_agent_activity=False,
        context_note=ANY,
        completion_activity=ANY,
        context_note_factory=ANY,
    )
    assert save_attempts > 1
    if failure == "sync":
        sleep.assert_not_awaited()
    updated = service.get_job(job.id)
    assert updated.status == ("failed" if run_fails else "completed")
    assert updated.last_fired_at is not None
    claim = cron_claims.path_for(service._once_fire_claims_dir, job.id)
    assert claim.exists() is (failure != "transient")
    stored = json.loads((tmp_path / "cron" / "jobs.json").read_text(encoding="utf-8"))["jobs"][0]
    assert stored["status"] == ("active" if persistent_failure else updated.status)

    if rearm:
        monkeypatch.setattr(service, "_write_jobs", original_write_jobs)
        await service.update_job(
            job.id, status="active", run_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat()
        )

    restarted, restarted_trigger = make_service(tmp_path)
    scheduled: list[str] = []
    monkeypatch.setattr(
        restarted._scheduler, "_start_job_task", lambda item: scheduled.append(item.id)
    )
    await restarted.start()
    assert scheduled == ([job.id] if rearm else [])
    restarted_trigger.trigger_run.assert_not_awaited()
    assert restarted.get_job(job.id).status == (
        "active" if rearm else "completed" if persistent_failure else updated.status
    )
    assert claim.exists() is (rearm or failure == "sync")
    await restarted.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", [False, True], ids=["at-startup", "after-recovery"])
async def test_start_completes_claimed_once_job_without_refiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unavailable: bool,
) -> None:
    # Arrange
    service, _trigger_service = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Once prompt",
        schedule_type="once",
        run_at=(datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
    )
    cron_claims.write(service._once_fire_claims_dir, job, datetime.now(UTC).isoformat())

    restarted_service, restarted_trigger_service = make_service(tmp_path)

    def fail_if_once_task_starts(_job: cron_module.CronJob) -> None:
        raise AssertionError("claimed once job should not start")

    monkeypatch.setattr(restarted_service._scheduler, "_start_job_task", fail_if_once_task_starts)

    loop = asyncio.get_running_loop()
    writing = asyncio.Event()
    release = threading.Event()
    write_jobs = restarted_service._write_jobs

    def wait_for_loop(snapshot: list[Any]) -> None:
        loop.call_soon_threadsafe(writing.set)
        assert release.wait(_ASYNC_COORDINATION_TIMEOUT_SECONDS)
        write_jobs(snapshot)

    monkeypatch.setattr(restarted_service, "_write_jobs", wait_for_loop)
    if unavailable:
        retry = asyncio.Event()
        recovered = asyncio.Event()
        restarted_service.add_changed_callback(recovered.set)

        async def wait_for_repair(delay: float) -> None:
            assert delay > 0
            await retry.wait()

        monkeypatch.setattr(cron_timing, "_sleep", wait_for_repair)
        with monkeypatch.context() as outage:
            outage.setattr(
                cron_module, "_load_cron_jobs_payload", Mock(side_effect=CronStorageError("busy"))
            )
            await restarted_service.start()
            assert restarted_service.list_jobs() == []
            assert cron_claims.path_for(restarted_service._once_fire_claims_dir, job.id).exists()
        retry.set()
    else:
        # A closing caller does not own the scheduler's catalog operation.
        restarted_service.start().cancel()

    try:
        await asyncio.wait_for(writing.wait(), timeout=_ASYNC_COORDINATION_TIMEOUT_SECONDS)
        assert cron_claims.path_for(restarted_service._once_fire_claims_dir, job.id).exists()
        edit = asyncio.create_task(
            restarted_service.create_job(
                agent_id="agent-one",
                prompt="Another job",
                schedule_type="interval",
                interval_seconds=60,
                status="paused",
            ),
            eager_start=True,
        )
        assert not edit.done()
    finally:
        release.set()
    added = await edit
    if unavailable:
        await asyncio.wait_for(recovered.wait(), timeout=_ASYNC_COORDINATION_TIMEOUT_SECONDS)
    else:
        await restarted_service.start()

    restarted_trigger_service.trigger_run.assert_not_called()
    updated = restarted_service.get_job(job.id)
    assert updated.status == "completed"
    assert updated.remaining_runs == 0
    assert updated.last_fired_at is not None
    persisted = json.loads((tmp_path / "cron" / "jobs.json").read_text(encoding="utf-8"))
    assert next(item for item in persisted["jobs"] if item["id"] == job.id)["remaining_runs"] == 0
    assert {item["id"]: item["status"] for item in persisted["jobs"]} == {
        job.id: "completed",
        added.id: "paused",
    }
    assert not cron_claims.path_for(restarted_service._once_fire_claims_dir, job.id).exists()
    await restarted_service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("claim_bytes", "elapsed"), [(b"{", False), (b"\xff", True), (b"1" * 5000, True)]
)
async def test_start_holds_only_the_once_job_with_an_unreadable_fire_claim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    claim_bytes: bytes,
    elapsed: bool,
) -> None:
    now = datetime(2030, 1, 10, 10, 0, tzinfo=UTC)
    monkeypatch.setattr(cron_timing, "_utc_now", lambda: now)
    service, _trigger_service = make_service(tmp_path)
    recurring = await service.create_job(
        agent_id="agent-one",
        prompt="Recurring prompt",
        schedule_type="interval",
        interval_seconds=3600,
    )
    once = await service.create_job(
        agent_id="agent-one",
        prompt="Once prompt",
        schedule_type="once",
        run_at=(now + timedelta(minutes=15)).isoformat(),
    )
    if elapsed:
        now += timedelta(minutes=30)
    claim_path = cron_claims.path_for(service._once_fire_claims_dir, once.id)
    claim_path.parent.mkdir(parents=True, exist_ok=True)
    claim_path.write_bytes(claim_bytes)
    restarted_service, restarted_trigger_service = make_service(tmp_path)

    with caplog.at_level(logging.WARNING, logger="vbot.automation.cron"):
        await restarted_service.start()

    # The possibly fired once job is held, never fired and never marked missed.
    assert list(restarted_service._job_tasks) == [recurring.id]
    held = restarted_service.get_job(once.id)
    assert held.status == "active" and held.reported_error and held.last_error is None
    assert restarted_service.next_fire_at(held) is None
    preview = restarted_service.project_occurrences(
        now - timedelta(minutes=30), now + timedelta(minutes=90)
    )
    assert preview.incomplete
    assert {row.job_id for row in preview.occurrences} == {recurring.id}
    assert any(once.id in record.getMessage() for record in caplog.records)
    assert claim_path.read_bytes() == claim_bytes
    restarted_trigger_service.trigger_run.assert_not_called()
    # Storage stays writable; one bad claim file does not disable Cron.
    assert (await restarted_service.update_job(recurring.id, prompt="Still editable")).prompt == (
        "Still editable"
    )
    if not elapsed:
        assert not restarted_service.project_occurrences(
            now, now + timedelta(minutes=15)
        ).incomplete
        await restarted_service.disable_job(once.id)
        await restarted_service.aclose()
        restarted_service, _ = make_service(tmp_path)
        await restarted_service.start()
        enabled = await restarted_service.enable_job(once.id)
        assert restarted_service.next_fire_at(enabled) is None
        assert once.id not in restarted_service._job_tasks
        later = (now + timedelta(hours=2)).isoformat()
        with pytest.raises(CronJobValidationError, match="check whether it already ran"):
            await restarted_service.update_job(once.id, run_at=later)
        await restarted_service.aclose()
        restarted_service, _ = make_service(tmp_path)
        await restarted_service.start()
        unchanged = restarted_service.get_job(once.id)
        assert unchanged.run_at == once.run_at and unchanged.reported_error
        assert restarted_service.next_fire_at(unchanged) is None
        assert once.id not in restarted_service._job_tasks
        assert claim_path.read_bytes() == claim_bytes
    await restarted_service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("clock_back", "paused", "outcome", "claim", "run_id", "completion_id", "answer_id", "known"),
    [
        (False, False, "failed", None, None, None, None, True),
        (True, False, "failed", None, None, None, None, False),
        (False, True, "failed", None, "final", "final", None, True),
        (False, False, "failed", "09:59", "final", "final", None, True),
        (False, False, "success", "10:00", "final", "final", None, True),
        (False, False, "cancelled", "09:59", "final", "final", None, True),
        (False, False, "success", "10:02", "final", "final", None, False),
        (False, False, "success", None, "final", "previous", None, False),
        (True, False, "failed", None, "final", "final", None, True),
        (False, False, "failed", None, "final", None, None, False),
        (False, False, "success", None, "final", None, "previous", False),
        (True, False, "success", None, "final", None, "final", True),
    ],
)
async def test_restart_reports_only_the_exhausted_jobs_final_run(
    tmp_path: Path,
    clock_back: bool,
    paused: bool,
    outcome: str,
    claim: str | None,
    run_id: str | None,
    completion_id: str | None,
    answer_id: str | None,
    known: bool,
) -> None:
    service, _ = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Finite",
        schedule_type="once" if claim else "interval",
        run_at=(datetime.now(UTC) + timedelta(minutes=15)).isoformat() if claim else None,
        interval_seconds=None if claim else 60,
        remaining_runs=1 if claim else 2,
    )
    if claim:
        cron_claims.write(service._once_fire_claims_dir, job, f"2030-01-10T{claim}:00+00:00")
    path = tmp_path / "cron" / "jobs.json"
    catalog = json.loads(path.read_text(encoding="utf-8"))
    completed_at = "2030-01-10T09:59:00+00:00" if clock_back else "2030-01-10T10:01:00+00:00"
    catalog["jobs"][0].update(
        status="paused" if paused else "active",
        remaining_runs=0,
        last_fired_at="2030-01-10T10:00:00+00:00",
        last_run_id=run_id,
        last_completed_run_id=completion_id,
        last_completed_at=completed_at,
        last_outcome=outcome,
        last_run_silent=outcome == "success" and not answer_id,
        last_result={"text": "Answer", "run_id": answer_id, "at": completed_at}
        if answer_id
        else None,
    )
    path.write_text(json.dumps(catalog), encoding="utf-8")
    restarted, trigger = make_service(tmp_path)
    await restarted.start()
    try:
        result = restarted.get_job(job.id)
        assert result.last_outcome == (outcome if known else "unknown")
        assert result.last_run_silent == (known and outcome == "success" and not answer_id)
        if answer_id:
            assert result.last_result is not None and result.last_result.run_id == answer_id
        assert result.status == ("failed" if known and outcome != "success" else "completed")
        assert not cron_claims.path_for(service._once_fire_claims_dir, job.id).exists()
        trigger.trigger_run.assert_not_awaited()
    finally:
        await restarted.aclose()


@pytest.mark.asyncio
async def test_start_keeps_cron_available_when_reconciliation_save_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _trigger_service = make_service(tmp_path)
    recurring = await service.create_job(
        agent_id="agent-one",
        prompt="Recurring prompt",
        schedule_type="cron",
        cron_expression="* * * * *",
    )
    claimed = await service.create_job(
        agent_id="agent-one",
        prompt="Claimed once",
        schedule_type="once",
        run_at=(datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
    )
    cron_claims.write(service._once_fire_claims_dir, claimed, datetime.now(UTC).isoformat())
    restarted_service, restarted_trigger_service = make_service(tmp_path)
    start_job_task = Mock()
    monkeypatch.setattr(restarted_service._scheduler, "_start_job_task", start_job_task)
    real_save = restarted_service._write_jobs
    monkeypatch.setattr(
        restarted_service, "_write_jobs", Mock(side_effect=CronStorageError("disk busy"))
    )

    await restarted_service.start()

    assert [call.args[0].id for call in start_job_task.call_args_list] == [recurring.id]
    assert restarted_service.get_job(claimed.id).status == "completed"
    # The claim survives until the reconciled state is durable.
    assert cron_claims.path_for(restarted_service._once_fire_claims_dir, claimed.id).exists()
    restarted_trigger_service.trigger_run.assert_not_called()
    monkeypatch.setattr(restarted_service, "_write_jobs", real_save)
    await restarted_service.update_job(recurring.id, prompt="Saved later")
    persisted = json.loads((tmp_path / "cron" / "jobs.json").read_text(encoding="utf-8"))["jobs"]
    assert {job["id"]: job["status"] for job in persisted}[claimed.id] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("schedule_type", ["once", "cron"])
async def test_removed_queued_fire_settles_without_killing_scheduler(
    tmp_path, monkeypatch, schedule_type
):
    from core.runs import RunCancelledError

    service, trigger = make_service(tmp_path)
    kwargs = (
        {"run_at": (datetime.now(UTC) + timedelta(minutes=1)).isoformat()}
        if schedule_type == "once"
        else {"cron_expression": "* * * * *"}
    )
    job = await service.create_job(
        agent_id="agent", prompt="work", schedule_type=schedule_type, **kwargs
    )
    trigger.trigger_run.side_effect = RunCancelledError("removed")
    if schedule_type == "once":
        _reach_once_fire(monkeypatch, job)
        await service._scheduler._run_once_job(job)
        assert service.get_job(job.id).status == "failed"
        assert not list(service._once_fire_claims_dir.glob("*.json"))
    else:
        assert (await service._execution._trigger_job_run(job)).succeeded is False
        assert service.get_job(job.id).status == "active"
        assert (await service._execution._trigger_job_run(job)).succeeded is False
        assert trigger.trigger_run.await_count == 2


class _BlockedJobWrites:
    """Holds every jobs.json write on the writer thread until released."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        write = cron_module.write_json_document

        def blocked_write(*args: Any, **kwargs: Any) -> None:
            self.entered.set()
            self.release.wait(timeout=5)
            write(*args, **kwargs)

        monkeypatch.setattr(cron_module, "write_json_document", blocked_write)


@pytest.mark.asyncio
async def test_fire_saves_off_the_loop_and_an_edit_lands_after_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, trigger_service = make_service(tmp_path)
    trigger_service.trigger_run.return_value = SimpleNamespace(
        id="run-one", wait=AsyncMock(return_value=None)
    )
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Health check",
        schedule_type="cron",
        cron_expression="0 9 * * *",
    )
    writes = _BlockedJobWrites(monkeypatch)

    firing = asyncio.create_task(service._execution._trigger_job_run(job))
    try:
        assert await asyncio.to_thread(writes.entered.wait, 5)
        assert not firing.done()
        # The edit applies at once; its save queues behind the fire's older snapshot
        # without holding the Event Loop.
        editing = asyncio.create_task(service.update_job(job.id, name="Renamed"))
        for _ in range(5):
            await asyncio.sleep(0)
        assert service.get_job(job.id).name == "Renamed"
        assert not editing.done()
    finally:
        writes.release.set()

    await asyncio.wait_for(editing, timeout=5)
    assert (await asyncio.wait_for(firing, timeout=5)).succeeded is True
    stored = json.loads((tmp_path / "cron" / "jobs.json").read_text(encoding="utf-8"))
    assert [(item["name"], item["last_outcome"]) for item in stored["jobs"]] == [
        ("Renamed", "success")
    ]


@pytest.mark.asyncio
async def test_a_cancelled_edit_still_finishes_its_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _trigger_service = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Health check",
        schedule_type="cron",
        cron_expression="0 9 * * *",
    )
    writes = _BlockedJobWrites(monkeypatch)
    changes: list[str] = []
    service.add_changed_callback(lambda: changes.append("cron"))

    editing = asyncio.create_task(service.update_job(job.id, name="Renamed"))
    try:
        assert await asyncio.to_thread(writes.entered.wait, 5)
        editing.cancel()
        await asyncio.sleep(0)
        assert not editing.done()
    finally:
        writes.release.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(editing, timeout=5)
    stored = json.loads((tmp_path / "cron" / "jobs.json").read_text(encoding="utf-8"))
    assert [item["name"] for item in stored["jobs"]] == ["Renamed"]
    assert service.get_job(job.id).name == "Renamed"
    assert changes == ["cron"]


@pytest.mark.asyncio
async def test_job_paused_during_the_fire_save_does_not_fire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, trigger_service = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Health check",
        schedule_type="cron",
        cron_expression="0 9 * * *",
    )
    writes = _BlockedJobWrites(monkeypatch)

    firing = asyncio.create_task(service._execution._trigger_job_run(job))
    try:
        assert await asyncio.to_thread(writes.entered.wait, 5)
        editing = asyncio.create_task(service.update_job(job.id, status="paused"))
        await asyncio.sleep(0)
        assert not editing.done()
    finally:
        writes.release.set()

    await asyncio.wait_for(editing, timeout=5)
    assert (await asyncio.wait_for(firing, timeout=5)).succeeded is False
    trigger_service.trigger_run.assert_not_awaited()
    assert service.get_job(job.id).status == "paused"


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
async def test_same_session_survives_restart_and_replaces_a_deleted_generation(
    tmp_path, monkeypatch
):
    from core.sessions import ChatSessionManager, SessionAddress

    sessions = ChatSessionManager(tmp_path)
    service, trigger = make_service(tmp_path, sessions=sessions)
    chats = FakeChats()
    service.set_chat_delivery(chats)
    requested = []

    async def admit(agent, prompt, target, **options):
        requested.append(target)
        address = SessionAddress(None, agent, target or f"created-{len(requested)}")
        sessions.get_or_create(address)
        session = sessions.get(address)
        assert options.get("expected_session_generation_id") == (
            session.generation_id if target else None
        )
        return SimpleNamespace(
            id=f"run-{len(requested)}",
            session_id=address.session_id,
            wait=AsyncMock(return_value=SimpleNamespace(content="done")),
        )

    job = await service.create_job(
        agent_id="agent-one",
        prompt="continue",
        schedule_type="interval",
        interval_seconds=60,
        session_rule="same",
        delivery=_CHAT,
    )
    write_jobs = service._write_jobs
    binding_failed = False

    def fail_first_binding_save(rows):
        nonlocal binding_failed
        if not binding_failed and rows[0].get("same_session_id") == "created-1":
            binding_failed = True
            raise CronStorageError("test Session binding write failure")
        return write_jobs(rows)

    try:
        trigger.trigger_run.side_effect = admit
        with monkeypatch.context() as patch:
            patch.setattr(service, "_write_jobs", fail_first_binding_save)
            assert (await service._execution._trigger_job_run(job)).succeeded
        assert binding_failed
        updated = service.get_job(job.id)
        assert updated.last_outcome == "success"
        assert updated.consecutive_failures == 0
        assert updated.last_result is not None and updated.last_result.text == "done"
        await service._notifications.flush()
        assert chats.sent == [("tg-main", "done", "chat-42", "7")]
        await service.aclose()
        service, trigger = make_service(tmp_path, sessions=sessions)
        trigger.trigger_run.side_effect = admit
        assert (await service._execution._trigger_job_run(service.get_job(job.id))).succeeded
        address = SessionAddress(None, "agent-one", "created-1")
        sessions.delete(address)
        sessions.get_or_create(address)
        assert (await service._execution._trigger_job_run(service.get_job(job.id))).succeeded
        assert requested == [None, "created-1", None]
        assert service.get_job(job.id).same_session_id == "created-3"
    finally:
        await service.aclose()
        sessions.close()
