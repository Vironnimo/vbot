"""Tests for jobs that watch a command or URL and run only when its output changed."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from core.automation import _cron_schedule as cron_schedule
from core.automation import _cron_timing as cron_timing
from core.automation import _cron_watch as cron_watch
from core.automation import _cron_watcher as cron_watcher
from core.automation._cron_watch import WATCH_STATE_DIR_NAME, baseline_path
from core.automation.cron import (
    CronDelivery,
    CronFailureAlert,
    CronJobValidationError,
    CronService,
    CronStorageError,
    CronWatch,
    WatchCheckError,
)
from core.runs import RunStatus
from core.secrets._references import SecretMasker
from core.sessions import AGENT_DEFAULT_PROJECT
from tests.core.automation.cron_test_support import (
    FakeChats,
    FakeChecks,
    make_service,
    scripted_runs,
)

_COMMAND = CronWatch.parse("command", "Get-Content status.txt")
_CHAT = CronDelivery(kind="chat", channel_id="tg-main", platform_target="chat-42")


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    current = _Clock(datetime(2026, 10, 5, 4, 0, tzinfo=UTC))
    monkeypatch.setattr(cron_timing, "_utc_now", current)
    return current


async def _watching_job(
    service: CronService, checks: FakeChecks, *, watch: CronWatch = _COMMAND, **fields: Any
) -> str:
    service.set_watch_checks(checks)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Tell me what changed",
        schedule_type="interval",
        interval_seconds=3600,
        watch=watch,
        **fields,
    )
    return job.id


def _baseline(service: CronService, job_id: str) -> dict[str, Any]:
    path = baseline_path(service._cron_dir / WATCH_STATE_DIR_NAME, job_id)
    return dict(json.loads(path.read_text(encoding="utf-8")))


@pytest.mark.asyncio
async def test_completed_watch_check_survives_a_transient_save_error_and_restart(
    tmp_path: Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _ = make_service(tmp_path)
    checks = FakeChecks(["baseline"])
    job_id = await _watching_job(
        service, checks, watch=CronWatch.parse("url", "https://example.org")
    )
    write = service._write_jobs
    failed = False

    def fail_once(rows: list[Any]) -> None:
        nonlocal failed
        if not failed:
            failed = True
            raise CronStorageError("temporary failure")
        write(rows)

    monkeypatch.setattr(service, "_write_jobs", fail_once)
    clock.now += timedelta(hours=1)
    job = service.get_job(job_id)
    await service._watcher.fire(job, cron_schedule.owed_fire(UTC, clock.now, job))
    await service.aclose()

    restarted, _ = make_service(tmp_path)
    assert failed and len(checks.calls) == 1
    assert cron_schedule.owed_fire(UTC, clock.now, restarted.get_job(job_id)) is None
    await restarted.aclose()


@pytest.mark.asyncio
async def test_a_watching_job_runs_only_when_its_check_output_changed(
    tmp_path: Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, trigger_service = make_service(tmp_path, tz="Europe/Berlin")
    checks = FakeChecks(["v1\r\n", "v1  \n\n", "v2\n<b>", "v2\n<b>", "v2\n<b>\n"])
    job_id = await _watching_job(service, checks)
    scripted_runs(
        trigger_service, (RunStatus.FAILED, ""), (RunStatus.COMPLETED, "Status moved to v2.")
    )

    async def fire() -> None:
        clock.now += timedelta(hours=1)
        await service._watcher.fire(service.get_job(job_id))

    # The first check records the baseline; the same output in other whitespace starts nothing.
    await fire()
    await fire()
    trigger_service.trigger_run.assert_not_awaited()
    unchanged = service.get_job(job_id)
    assert unchanged.last_checked_at == "2026-10-05T06:00:00+00:00"
    assert (unchanged.last_outcome, unchanged.last_attempt_at, unchanged.last_changed_at) == (
        None,
        None,
        None,
    )
    assert _baseline(service, job_id)["output"] == "v1"

    # A change starts the Run with the diff and the output as escaped data.
    await fire()
    note = trigger_service.trigger_run.await_args.kwargs["context_note"]
    change_note = note.split("\n\n")[0]
    assert "changed since the check at 2026-10-05T07:00:00+02:00" in change_note
    assert "<b>" not in note
    assert json.loads(change_note.splitlines()[-1]) == {
        "command": "Get-Content status.txt",
        "diff": "@@ -1 +1,2 @@\n-v1\n+v2\n+<b>",
        "current": "v2\n<b>",
    }
    # Its Run failed, so the change is found again and runs again.
    assert _baseline(service, job_id)["output"] == "v1"
    # A transient baseline write failure after success must not repeat the Run.
    write = cron_watch.atomic_write_text
    attempts = 0

    def fail_once(path: Path, text: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("temporary failure")
        write(path, text)

    monkeypatch.setattr(cron_watch, "atomic_write_text", fail_once)
    await fire()
    assert attempts == 2
    assert trigger_service.trigger_run.await_count == 2
    changed = service.get_job(job_id)
    assert changed.last_changed_at == "2026-10-05T08:00:00+00:00"
    assert (changed.last_outcome, changed.consecutive_failures) == ("success", 0)
    baseline = _baseline(service, job_id)
    assert (baseline["output"], baseline["changed_at"]) == ("v2\n<b>", "2026-10-05T08:00:00+00:00")

    await fire()
    assert trigger_service.trigger_run.await_count == 2
    assert checks.calls[0] == ("command", "Get-Content status.txt", "agent-one", "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [None, CronWatch("command", "git status"), CronWatch("command", _COMMAND.target, always=True)],
)
async def test_partial_edits_refuse_a_changed_watch(
    tmp_path: Path,
    change: CronWatch | None,
) -> None:
    service, _ = make_service(tmp_path)
    job_id = await _watching_job(service, FakeChecks([]))
    try:
        changed = await service.update_job(
            job_id, watch=change, expected_triggers={"watch": _COMMAND}
        )
        edit = (
            CronWatch("command", "git status")
            if change and change.always
            else CronWatch("command", _COMMAND.target, always=True)
        )
        with pytest.raises(CronJobValidationError):
            await service.update_job(
                job_id, watch=edit, prompt="stale", expected_triggers={"watch": _COMMAND}
            )
        assert service.get_job(job_id) == changed
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_a_replaced_watch_does_not_report_the_previous_checks_change(
    tmp_path: Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, trigger = make_service(tmp_path)
    job_id = await _watching_job(service, FakeChecks(["before", "after"]))
    await service._watcher.fire(service.get_job(job_id))
    scripted_runs(trigger, (RunStatus.COMPLETED, "Changed"))
    written, release = asyncio.Event(), asyncio.Event()
    call_async = service._writer.call_async

    async def hold_baseline_save(operation: Any) -> Any:
        result = await call_async(operation)
        if getattr(operation, "func", None) is cron_watcher.write_baseline:
            written.set()
            await release.wait()
        return result

    monkeypatch.setattr(service._writer, "call_async", hold_baseline_save)
    clock.now += timedelta(hours=1)
    fire = asyncio.create_task(service._watcher.fire(service.get_job(job_id)))
    try:
        await asyncio.wait_for(written.wait(), timeout=5)
        replacement = CronWatch.parse("command", "Get-Content release.txt")
        await service.update_job(job_id, watch=replacement)
        release.set()
        await fire
        restarted, _ = make_service(tmp_path)
        job = restarted.get_job(job_id)
        assert job.watch == replacement
        assert job.last_checked_at is None
        assert job.last_changed_at is None
        assert job.last_outcome == "success"
    finally:
        release.set()
        await fire
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schedule", "delay_minutes", "first_minutes", "next_minutes"),
    [
        ({"schedule_type": "cron", "cron_expression": "0 * * * *"}, 150, 150, 180),
        ({"schedule_type": "interval", "interval_seconds": 3600}, 240, 240, 300),
        ({"schedule_type": "interval", "interval_seconds": 3600}, 10, 60, 120),
    ],
)
async def test_waiting_watch_projects_one_check_then_resumes_the_original_cadence(
    tmp_path: Path,
    clock: _Clock,
    schedule: dict[str, Any],
    delay_minutes: int,
    first_minutes: int,
    next_minutes: int,
) -> None:
    service, _ = make_service(tmp_path, tz="UTC")
    outage = WatchCheckError("HTTP 429", transient=True, retry_after=60 * delay_minutes)
    service.set_watch_checks(FakeChecks(["baseline", outage]))
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Tell me what changed",
        watch=CronWatch.parse("url", "https://example.org"),
        remaining_runs=2,
        **schedule,
    )
    clock.now += timedelta(hours=1)
    await service._watcher.fire(job)
    history = clock.now
    clock.now += timedelta(hours=1)
    await service._watcher.fire(service.get_job(job.id))
    recovered, _ = make_service(tmp_path, tz="UTC")
    pending = recovered.get_job(job.id)
    first, second = (clock.now + timedelta(minutes=m) for m in (first_minutes, next_minutes))
    end = second + timedelta(hours=5)
    assert recovered.next_fire_at(pending) == first.isoformat()
    assert not recovered.project_occurrences(clock.now, first).occurrences
    preview = recovered.project_occurrences(history, end)
    assert not preview.incomplete
    assert [row.fire_at_utc for row in preview.occurrences] == [history, first, second]
    # Reopening a later window cannot renew the two remaining checks.
    preview = recovered.project_occurrences(first + timedelta(seconds=1), end)
    assert [row.fire_at_utc for row in preview.occurrences] == [second]
    clock.now = first - timedelta(minutes=1)
    assert recovered.next_fire_at(pending) == first.isoformat()
    assert recovered.project_occurrences(clock.now, end).occurrences[0].fire_at_utc == first


@pytest.mark.asyncio
async def test_a_transient_url_outage_keeps_the_schedule_and_baseline_across_restart(
    tmp_path: Path, clock: _Clock
) -> None:
    service, _trigger = make_service(tmp_path)
    failure = WatchCheckError("HTTP 429", transient=True, retry_after=2 * 86400)
    checks = FakeChecks(["before", failure])
    job_id = await _watching_job(
        service, checks, watch=CronWatch.parse("url", "https://example.org")
    )
    await service._watcher.fire(service.get_job(job_id))
    await service._watcher.fire(service.get_job(job_id))
    recovered, trigger = make_service(tmp_path)
    responses: list[str | Exception] = [failure] * 5
    next_checks = FakeChecks([*responses, "after"])
    recovered.set_watch_checks(next_checks)
    await recovered._watcher.fire(recovered.get_job(job_id))
    assert next_checks.calls == []
    pending = recovered.get_job(job_id)
    assert recovered.next_fire_at(pending) == (clock.now + timedelta(days=2)).isoformat()
    scripted_runs(trigger, (RunStatus.COMPLETED, "changed"))
    for _ in range(6):
        pending = recovered.get_job(job_id)
        assert pending.status == "active" and pending.watch_retry_at
        clock.now = datetime.fromisoformat(pending.watch_retry_at)
        await recovered._watcher.fire(pending)
    assert trigger.trigger_run.await_count == 1
    assert recovered.get_job(job_id).watch_retry_at is None
    assert _baseline(recovered, job_id)["output"] == "after"


@pytest.mark.asyncio
async def test_an_always_watch_starts_every_run_with_the_output_and_any_change(
    tmp_path: Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, trigger_service = make_service(tmp_path, tz="Europe/Berlin")
    checks = FakeChecks(["v1", "v1", "v2", "v2"])
    watch = CronWatch.parse("command", "Get-Content status.txt", always=True)
    job_id = await _watching_job(service, checks, watch=watch)
    scripted_runs(
        trigger_service,
        (RunStatus.COMPLETED, ""),
        (RunStatus.COMPLETED, ""),
        (RunStatus.FAILED, ""),
        (RunStatus.COMPLETED, ""),
    )
    stored = service.get_job(job_id).watch
    assert stored is not None
    assert stored.to_dict() == {
        "command": "Get-Content status.txt",
        "always": True,
    }

    async def fire() -> tuple[str, Any]:
        clock.now += timedelta(hours=1)
        await service._watcher.fire(service.get_job(job_id))
        note = trigger_service.trigger_run.await_args.kwargs["context_note"].split("\n\n")[0]
        return note.splitlines()[0], json.loads(note.splitlines()[-1])

    # Without a baseline, and with unchanged output, the Run still starts with the output.
    opening, record = await fire()
    assert "there is no earlier output to compare it with" in opening
    assert record == {"command": "Get-Content status.txt", "current": "v1"}
    opening, record = await fire()
    assert "its output is unchanged since the check at 2026-10-05T07:00:00+02:00" in opening
    assert "diff" not in record

    # A change brings its diff; the baseline moves only once a Run with it succeeded.
    opening, record = await fire()
    assert "its output changed since the check at 2026-10-05T07:00:00+02:00" in opening
    assert record["diff"] == "@@ -1 +1 @@\n-v1\n+v2"
    assert _baseline(service, job_id)["output"] == "v1"
    opening, record = await fire()
    assert "diff" in record
    assert _baseline(service, job_id)["output"] == "v2"
    assert trigger_service.trigger_run.await_count == 4

    # Switching back to runs on a change keeps the check, its baseline and its last check.
    await service.update_job(job_id, watch=CronWatch.parse("command", "Get-Content status.txt"))
    switched = service.get_job(job_id)
    assert switched.watch is not None and not switched.watch.always
    assert switched.last_checked_at is not None
    assert _baseline(service, job_id)["output"] == "v2"
    assert _baseline(service, job_id)["watch"] == {"command": "Get-Content status.txt"}

    # When the mode changes during a check the new mode decides even for unchanged output.
    async def switch_back(*args: Any, **kwargs: Any) -> str:
        await service.update_job(job_id, watch=watch)
        return "v2"

    monkeypatch.setattr(checks, "run_command", switch_back)
    scripted_runs(trigger_service, (RunStatus.COMPLETED, ""))
    _, record = await fire()
    assert trigger_service.trigger_run.await_count == 5
    assert record == {"command": watch.target, "current": "v2"}


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["chat", "app"])
async def test_failed_checks_count_toward_the_streak_and_alert_without_touching_run_outcomes(
    tmp_path: Path, delivery: str
) -> None:
    service, trigger_service = make_service(tmp_path)
    chats = FakeChats()
    service.set_chat_delivery(chats)
    in_app: list[CronFailureAlert] = []
    service.add_failure_alert_callback(in_app.append)
    failure = WatchCheckError("The check command exited with code 1: boom")
    checks = FakeChecks(["ok", failure, failure, "ok", *[failure] * 5])
    job_id = await _watching_job(
        service, checks, delivery=_CHAT if delivery == "chat" else CronDelivery(kind="app")
    )

    for _ in range(3):
        await service._watcher.fire(service.get_job(job_id))
    # vBot keeps the alert on the job as unread; a chat got it as a message.
    failing = service.get_job(job_id).unread_alert
    assert (failing is not None) == (delivery == "app")
    await service._watcher.fire(service.get_job(job_id))
    # A successful check ends the streak its failures started, and the alert about it.
    recovered = service.get_job(job_id)
    assert (recovered.consecutive_failures, recovered.last_check_error) == (0, None)
    assert recovered.unread_alert is None
    for _ in range(5):
        await service._watcher.fire(service.get_job(job_id))

    stopped = service.get_job(job_id)
    assert stopped.status == "failed"
    assert stopped.last_check_error == "The check command exited with code 1: boom"
    assert (stopped.last_outcome, stopped.last_error) == (None, None)
    trigger_service.trigger_run.assert_not_awaited()
    # A chat gets the alerts as messages; vBot, without a failed Run to mark, gets
    # them as alerts for its accessors.
    await service._notifications.flush()
    alerts = [message for _, message, *_ in chats.sent] + [alert.message for alert in in_app]
    assert {(alert.job_id, alert.agent_id) for alert in in_app} <= {(job_id, "agent-one")}
    assert len(alerts) == 3
    assert alerts[0] == alerts[1]
    assert alerts[0] == (
        f'Scheduled job "{stopped.name}" failed twice in a row. Last error: The check command '
        "exited with code 1: boom. It keeps checking on schedule and stops after 5 failures in "
        "a row."
    )
    assert "stopped after 5 failures in a row" in alerts[2]
    if delivery == "app":
        assert stopped.unread_alert is not None
        assert stopped.unread_alert.message == alerts[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_field", ["watch", "working_project_id", "session_id"])
async def test_a_new_watch_is_checked_at_once_and_its_failure_counts_toward_no_streak(
    tmp_path: Path,
    changed_field: str,
) -> None:
    service, trigger_service = make_service(tmp_path)
    service.start()
    checks = FakeChecks([WatchCheckError("The watched URL answered HTTP 503"), "Status: up"])
    try:
        watch = (
            CronWatch.parse("url", "https://status.example/a")
            if changed_field == "watch"
            else _COMMAND
        )
        job_id = await _watching_job(service, checks, watch=watch)
        assert await service.await_first_check(job_id)
        failed = service.get_job(job_id)
        assert failed.last_check_error == "The watched URL answered HTTP 503"
        assert failed.consecutive_failures == 0

        updates: dict[str, Any] = {
            "watch": CronWatch.parse("url", "https://status.example/b"),
            "working_project_id": "project-a",
            "session_id": "pinned",
        }
        await service.update_job(job_id, **{changed_field: updates[changed_field]})
        assert await service.await_first_check(job_id)
        checked = service.get_job(job_id)
        assert checked.last_checked_at is not None and checked.last_check_error is None
        expected_watch = updates["watch"] if changed_field == "watch" else watch
        assert _baseline(service, job_id)["watch"] == expected_watch.to_dict()
        if changed_field != "watch":
            assert checks.targets[-1] == (
                "pinned" if changed_field == "session_id" else None,
                "project-a" if changed_field == "working_project_id" else AGENT_DEFAULT_PROJECT,
            )
        trigger_service.trigger_run.assert_not_awaited()
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["baseline", "directory", "command"])
async def test_pausing_withdraws_a_pending_first_check_or_discards_its_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    service, trigger = make_service(tmp_path)
    checks = FakeChecks(["unexpected"])
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(*args: Any, **kwargs: Any) -> None:
        entered.set()
        await release.wait()
        if phase == "command":
            raise WatchCheckError("Temporary failure")

    if phase == "baseline":
        call_async = service._writer.call_async

        async def hold_read(operation: Any) -> Any:
            value = await call_async(operation)
            if getattr(operation, "func", None) is cron_watcher.read_baseline:
                await hold()
            return value

        monkeypatch.setattr(service._writer, "call_async", hold_read)
    elif phase == "directory":
        monkeypatch.setattr(service, "verify_run_directory", hold)
    else:
        monkeypatch.setattr(checks, "run_command", hold)
    service.start()
    try:
        job_id = await _watching_job(service, checks)
        await entered.wait()
        await service.disable_job(job_id)
        release.set()
        assert await service.await_first_check(job_id)
        job = service.get_job(job_id)
        assert job.status == "paused"
        assert job.last_checked_at is None
        assert job.last_check_error is None
        assert checks.calls == []
        trigger.trigger_run.assert_not_awaited()
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_await_first_check_waits_for_a_replacement_watch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _ = make_service(tmp_path)
    checks = FakeChecks()
    entered, release = asyncio.Event(), asyncio.Event()

    async def command(name: str, **kwargs: Any) -> str:
        if not entered.is_set():
            entered.set()
            await release.wait()
            return "obsolete"
        return name

    monkeypatch.setattr(checks, "run_command", command)
    await service.start()
    try:
        job_id = await _watching_job(service, checks)
        await entered.wait()

        async def checked_at_return() -> str | None:
            assert await service.await_first_check(job_id)
            return service.get_job(job_id).last_checked_at

        waiter = asyncio.create_task(checked_at_return(), eager_start=True)
        replacement = CronWatch("command", "git status")
        await service.update_job(job_id, watch=replacement)
        await service.update_job(job_id, watch=_COMMAND)
        release.set()
        assert await waiter is not None
        assert _baseline(service, job_id)["output"] == _COMMAND.target
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_a_watch_replaced_during_a_run_gets_its_first_check_after_that_run(
    tmp_path: Path, clock: _Clock
) -> None:
    service, trigger = make_service(tmp_path)
    checks = FakeChecks(["before", "changed", "new baseline"])
    job_id = await _watching_job(service, checks)
    await service._watcher.fire(service.get_job(job_id))
    replacement = CronWatch("command", "git status")
    scripted_runs(trigger, (RunStatus.COMPLETED, ""))
    trigger_run = trigger.trigger_run.side_effect
    edited = asyncio.Event()

    async def replace_watch(*args: Any, **kwargs: Any) -> Any:
        await service.update_job(job_id, watch=replacement)
        # Changing back still needs a new baseline, not the previous Run's output.
        await service.update_job(job_id, watch=_COMMAND)
        edited.set()
        return await trigger_run(*args, **kwargs)

    trigger.trigger_run.side_effect = replace_watch
    clock.now += timedelta(hours=1)
    try:
        await service.start()
        await edited.wait()
        assert await service.await_first_check(job_id)
        assert service.get_job(job_id).last_checked_at == clock.now.isoformat()
        assert _baseline(service, job_id)["output"] == "new baseline"
        trigger.trigger_run.assert_awaited_once()
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["waiting", "check", "admission"])
async def test_retargeting_a_watch_discards_output_from_its_earlier_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, clock: _Clock
) -> None:
    service, trigger_service = make_service(tmp_path)
    checks = FakeChecks(
        ["before", "new project"] if phase == "waiting" else ["before", "changed", "new project"]
    )
    job_id = await _watching_job(service, checks, working_project_id=None)
    await service._watcher.fire(service.get_job(job_id))
    entered, release = asyncio.Event(), asyncio.Event()
    if phase == "waiting":
        # A due time of the old job can still be waiting for a check slot.
        clock.now += timedelta(hours=1)
        previous = service.get_job(job_id)
        owed = cron_schedule.owed_fire(UTC, clock.now, previous)
        assert owed is not None
        await service.update_job(job_id, working_project_id="project-a")
        await service._watcher.fire(previous, owed)
    elif phase == "check":
        run_command = checks.run_command

        async def blocked_check(*args: Any, **kwargs: Any) -> str:
            entered.set()
            await release.wait()
            return await run_command(*args, **kwargs)

        monkeypatch.setattr(checks, "run_command", blocked_check)
    else:
        trigger = service._execution._trigger_job_run

        async def blocked_admission(*args: Any, **kwargs: Any) -> Any:
            entered.set()
            await release.wait()
            return await trigger(*args, **kwargs)

        monkeypatch.setattr(service._execution, "_trigger_job_run", blocked_admission)

    if phase != "waiting":
        fire = asyncio.create_task(service._watcher.fire(service.get_job(job_id)))
        await entered.wait()
        await service.update_job(job_id, working_project_id="project-a")
        release.set()
        await fire
    trigger_service.trigger_run.assert_not_awaited()
    assert service.get_job(job_id).last_checked_at is None
    assert not baseline_path(service._cron_dir / WATCH_STATE_DIR_NAME, job_id).exists()

    await service._watcher.fire(service.get_job(job_id))
    assert _baseline(service, job_id)["output"] == "new project"
    assert checks.targets[-1] == (None, "project-a")
    trigger_service.trigger_run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage", ["unreadable", "comparison_hash", "target_changed", "target_missing"]
)
async def test_the_baseline_is_replaced_when_unusable_and_removed_with_its_watch(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, damage: str
) -> None:
    service, trigger_service = make_service(tmp_path)
    job_id = await _watching_job(service, FakeChecks(["v1", "v2"]))
    await service._watcher.fire(service.get_job(job_id))
    path = baseline_path(service._cron_dir / WATCH_STATE_DIR_NAME, job_id)
    if damage == "unreadable":
        path.write_text("{broken", encoding="utf-8")
    else:
        payload = _baseline(service, job_id)
        if damage == "comparison_hash":
            payload["comparison_hash"] = "?" * 64
        elif damage == "target_changed":
            payload["execution_target"] = "0" * 64
        else:
            payload.pop("execution_target")
        path.write_text(json.dumps(payload), encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="vbot.automation.cron"):
        await service._watcher.fire(service.get_job(job_id))

    trigger_service.trigger_run.assert_not_awaited()
    if damage == "unreadable":
        assert "baseline unreadable" in caplog.text
    assert _baseline(service, job_id)["output"] == "v2"
    await service.update_job(job_id, watch=None)
    assert not path.exists()
    assert service.get_job(job_id).last_checked_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("always", [False, True], ids=["on-change", "always"])
async def test_a_missed_due_time_checks_once_and_only_an_always_run_hears_it_is_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: _Clock, always: bool
) -> None:
    service, trigger_service = make_service(tmp_path, tz="Europe/Berlin")
    checks = FakeChecks(["v1", "v2"])
    watch = CronWatch.parse("command", "Get-Content status.txt", always=always)
    job_id = await _watching_job(service, checks, watch=watch)
    clock.now += timedelta(hours=1)
    await service._watcher.fire(service.get_job(job_id))
    trigger_service.trigger_run.reset_mock()
    # vBot was off for five due times.
    clock.now += timedelta(hours=5, minutes=30)
    waits: list[datetime] = []

    async def wait(target: datetime, **_kwargs: Any) -> bool:
        if target <= clock.now:
            return True
        waits.append(target)
        service._jobs[job_id].status = "paused"
        return False

    monkeypatch.setattr(cron_timing, "_sleep_until_utc", wait)

    await service._scheduler._run_recurring_job(service.get_job(job_id), "interval")

    assert len(checks.calls) == 2
    trigger_service.trigger_run.assert_awaited_once()
    note = trigger_service.trigger_run.await_args.kwargs["context_note"]
    # A change, not the due time, starts an on-change Run.
    assert "changed since" in note
    assert ("is starting late" in note) == always
    assert waits == [datetime(2026, 10, 5, 11, 0, tzinfo=UTC)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schedule", "message"),
    [
        pytest.param(
            {"schedule_type": "once", "run_at": "2099-01-01T09:00:00+00:00"},
            "watch applies only to a repeating schedule",
            id="once",
        ),
        pytest.param(
            {"schedule_type": "cron", "cron_expression": "0 9 * * *", "watch_checks": False},
            "this vBot process runs no watch checks",
            id="no-checks",
        ),
    ],
)
async def test_a_watch_is_refused_where_no_check_can_run(
    tmp_path: Path, schedule: dict[str, Any], message: str
) -> None:
    service, _trigger_service = make_service(tmp_path)
    if schedule.pop("watch_checks", True):
        service.set_watch_checks(FakeChecks())

    with pytest.raises(CronJobValidationError, match=message):
        await service.create_job(agent_id="agent-one", prompt="Report", watch=_COMMAND, **schedule)


@pytest.mark.asyncio
async def test_watch_redacts_before_storage_and_still_detects_secret_changes(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    old, new = "synthetic-old\ncredential", "synthetic-new-credential"
    reference = "{{secret:API}}"
    masker = SecretMasker({old: reference, new: reference})
    service, trigger = make_service(tmp_path, secret_masker=lambda: masker)
    # Dropping trailing spaces on each line recreates the known multiline Secret.
    checks = FakeChecks([old.replace("\n", "  \r\n"), old, new, WatchCheckError(f"Failed: {new}")])
    job_id = await _watching_job(service, checks)
    scripted_runs(trigger, (RunStatus.COMPLETED, "Updated."))
    await service._watcher.fire(service.get_job(job_id))
    assert _baseline(service, job_id)["output"] == reference
    for _ in range(3):
        await service._watcher.fire(service.get_job(job_id))
    assert trigger.trigger_run.await_count == 1
    assert _baseline(service, job_id)["output"] == reference
    assert reference in (service.get_job(job_id).last_check_error or "")
    note = trigger.trigger_run.await_args.kwargs["context_note"]
    stored = "\n".join(
        path.read_text(encoding="utf-8") for path in (tmp_path / "cron").rglob("*.json")
    )
    for value in [old, new]:
        assert value not in stored
        assert value not in note
        assert value not in caplog.text


@pytest.mark.asyncio
async def test_a_secret_learned_during_the_run_is_masked_before_saving_its_baseline(
    tmp_path: Path,
) -> None:
    value, reference = "synthetic-credential", "{{secret:API}}"
    masker = SecretMasker({})
    service, trigger = make_service(tmp_path, secret_masker=lambda: masker)
    job_id = await _watching_job(service, FakeChecks(["before", value, value]))
    scripted_runs(trigger, (RunStatus.COMPLETED, ""))
    trigger_run = trigger.trigger_run.side_effect

    async def learn_secret(*args: Any, **kwargs: Any) -> Any:
        nonlocal masker
        masker = SecretMasker({value: reference})
        return await trigger_run(*args, **kwargs)

    trigger.trigger_run.side_effect = learn_secret
    await service._watcher.fire(service.get_job(job_id))
    await service._watcher.fire(service.get_job(job_id))
    assert _baseline(service, job_id)["output"] == reference
    await service._watcher.fire(service.get_job(job_id))
    trigger.trigger_run.assert_awaited_once()
