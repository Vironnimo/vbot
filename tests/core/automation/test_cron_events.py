"""Cron jobs bound to a calendar event: one Run per occurrence, catch-up windows and event edits."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest

from core.automation import TriggerService
from core.automation import _cron_events as cron_events
from core.automation import _cron_timing as cron_timing
from core.automation import cron as cron_module
from core.automation._cron_progress import Checkpoint
from core.automation.cron import (
    CronDurabilityError,
    CronJob,
    CronJobValidationError,
    CronOccurrence,
    CronService,
    CronStorageError,
)
from core.automation.reminders import (
    convert_to_reminder,
    convertible_reminder,
    create_with_reminders,
)
from core.calendar import (
    BoundJob,
    CalendarService,
    CalendarStorageError,
    CalendarValidationError,
    EventJobTargetMissingError,
    occurrence_id,
)
from core.calendar import _document as calendar_document
from core.calendar import service as calendar_module
from core.projects import ResolutionAgentNotFoundError, ResolutionProjectNotFoundError
from core.runs import RunKind, RunStatus, WaitingWorkLimitError
from core.sessions import SessionAddress
from core.utils.file_status import exists_strict
from tests.core.automation.cron_test_support import fail_cron_sync, make_service, scripted_runs
from tests.core.chat.chat_loop_support import StubAdapter, StubAgent, StubRuntime, build_chat_loop

_ZONE = "Europe/Berlin"
_PROMPT = "Prepare the meeting."


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@dataclass
class _Services:
    calendar: CalendarService
    cron: CronService
    trigger: SimpleNamespace
    clock: _Clock


def _local(text: str) -> datetime:
    """A Berlin wall-clock time as a UTC instant."""
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo(_ZONE)).astimezone(UTC)


@pytest.fixture
def services(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Services:
    clock = _Clock(_local("2030-01-06T13:00"))
    monkeypatch.setattr(cron_timing, "_utc_now", clock)
    calendar = CalendarService(tmp_path, tz=_ZONE)
    cron, trigger = make_service(tmp_path, tz=_ZONE, calendar=calendar)
    return _Services(calendar, cron, trigger, clock)


def _schedule(cron: CronService, event_id: str, event_time: str) -> dict[str, Any]:
    """The job fields of a schedule at ``event_time`` of every occurrence of ``event_id``."""
    return dict(cron.parse_event_schedule(event_id, event_time).as_job_fields())


async def _event_job(
    services: _Services, event_id: str, event_time: str = "start", **fields: Any
) -> CronJob:
    schedule = _schedule(services.cron, event_id, event_time)
    return await services.cron.create_job(
        agent_id="agent-one", prompt=_PROMPT, **schedule, **fields
    )


def _let_time_pass(
    services: _Services, job_id: str, monkeypatch: pytest.MonkeyPatch, *, until: datetime
) -> list[datetime]:
    """Each wait of the job jumps the clock to its target; one beyond ``until`` ends the job."""
    waits: list[datetime] = []

    async def wait(target: datetime, **_kwargs: Any) -> bool:
        if target <= services.clock.now:
            return True
        waits.append(target)
        if target > until:
            services.cron._jobs[job_id].status = "paused"
            return False
        services.clock.now = target
        return True

    monkeypatch.setattr(cron_timing, "_sleep_until_utc", wait)
    return waits


def _notes(services: _Services) -> list[str]:
    return [call.kwargs["context_note"] for call in services.trigger.trigger_run.await_args_list]


def _event_times(services: _Services) -> list[str]:
    return [
        line.removeprefix("Event time: ")
        for note in _notes(services)
        for line in note.splitlines()
        if line.startswith("Event time: ")
    ]


@pytest.mark.asyncio
async def test_each_occurrence_runs_the_prompt_once_with_the_event_as_context(
    services: _Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = services.calendar.create_event(
        title="Standup",
        start="2030-01-07T09:00",
        end="2030-01-07T09:30",
        location="Hall B",
        description="Status round.",
        rrule="FREQ=WEEKLY;BYDAY=MO",
    )
    job = await _event_job(services, event.id, "start - 30m")
    _let_time_pass(services, job.id, monkeypatch, until=_local("2030-01-20T00:00"))

    await services.cron._scheduler._run_event_job(job)

    calls = services.trigger.trigger_run.await_args_list
    assert [call.args for call in calls] == [("agent-one", _PROMPT, None)] * 2
    assert all(call.kwargs["run_kind"] is RunKind.CRON for call in calls)
    assert _notes(services)[0].split("\n\n")[0] == (
        f'Cron job {job.id} is due (start - 30m) for the calendar event "Standup" '
        f"(event {event.id}, occurrence {event.id}_20300107T0900).\n"
        "Event time: 2030-01-07T09:00+01:00 to 2030-01-07T09:30+01:00 (Europe/Berlin)\n"
        "Location: Hall B\n"
        "Description: Status round."
    )
    assert f"occurrence {event.id}_20300114T0900" in _notes(services)[1]
    assert services.cron.get_job(job.id).last_fired_at == _local("2030-01-14T08:30").isoformat()


@pytest.mark.asyncio
async def test_event_context_preserves_both_instants_across_the_repeated_hour(
    services: _Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = "2030-10-27T02:10+02:00"
    end = "2030-10-27T02:25+01:00"
    event = services.calendar.create_event(title="Maintenance", start=start, end=end)
    job = await _event_job(services, event.id)
    _let_time_pass(services, job.id, monkeypatch, until=_local("2030-10-27T04:00"))

    await services.cron._scheduler._run_event_job(job)

    assert _event_times(services) == [f"{start} to {end} ({_ZONE})"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["publish", "remove"])
async def test_first_calendar_and_cron_reads_require_the_actual_catalogs(
    tmp_path: Path, services: _Services, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    event = services.calendar.create_event(title="Meeting", start="2030-01-07T09:00")
    job = await _event_job(services, event.id)
    target = tmp_path / "fresh"
    catalogs = {
        target / name: (tmp_path / name).read_bytes()
        for name in ("calendar/events.json", "cron/jobs.json")
    }

    if change == "remove":
        for path, contents in catalogs.items():
            path.parent.mkdir(parents=True)
            path.write_bytes(contents)

    def change_after_check(path: Path, **kwargs: Any) -> bool:
        exists = exists_strict(path, **kwargs)
        if path in catalogs:
            if change == "publish":
                path.write_bytes(catalogs[path])
            else:
                path.unlink()
        return exists

    monkeypatch.setattr(calendar_module, "exists_strict", change_after_check)
    monkeypatch.setattr(cron_module, "exists_strict", change_after_check)
    calendar = CalendarService(target, tz=_ZONE)
    cron, _ = make_service(target, tz=_ZONE, calendar=calendar)
    if change == "remove":
        with pytest.raises(CalendarStorageError):
            calendar.get_event(event.id)
        with pytest.raises(CronStorageError):
            cron.get_job(job.id)
        assert not any(path.exists() for path in catalogs)
        return
    assert calendar.get_event(event.id) == event
    assert cron.get_job(job.id).event_id == event.id
    assert all(path.read_bytes() == content for path, content in catalogs.items())


@pytest.mark.asyncio
async def test_a_temporarily_unreadable_calendar_recovers_without_an_event_edit(
    tmp_path: Path, services: _Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = services.calendar.create_event(title="Meeting", start="2030-01-07T09:00")
    job = await _event_job(services, event.id)
    calendar = CalendarService(tmp_path, tz=_ZONE)
    cron, trigger = make_service(tmp_path, tz=_ZONE, calendar=calendar)
    services = _Services(calendar, cron, trigger, services.clock)
    services.clock.now = _local("2030-01-07T09:00")
    monkeypatch.setattr(calendar_module, "monotonic", lambda: services.clock.now.timestamp())
    with monkeypatch.context() as outage:

        def unreadable(*_args: Any) -> None:
            raise CalendarStorageError("Calendar storage temporarily unavailable")

        outage.setattr(calendar_document, "_load_events_document", unreadable)
        await calendar.load(allow_degraded=True)
    waits = _let_time_pass(services, job.id, monkeypatch, until=_local("2030-01-07T09:05"))

    await cron._scheduler._run_event_job(cron.get_job(job.id))

    assert waits[0] == _local("2030-01-07T09:01")
    assert len(_notes(services)) == 1
    assert "Meeting" in _notes(services)[0]
    assert calendar.get_event(event.id).id == event.id


_SINGLE = {"title": "Review", "start": "2030-01-10T15:00", "end": "2030-01-10T16:00"}
_DAILY = {
    "title": "Sync",
    "start": "2030-01-10T09:00",
    "end": "2030-01-10T10:00",
    "rrule": "FREQ=DAILY",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event", "event_time", "back_at", "fired"),
    [
        # Due before the event: it may start late until the event starts.
        pytest.param(
            _SINGLE, "start - 2h", "2030-01-10T14:30", ["2030-01-10T15:00+01:00"], id="before"
        ),
        pytest.param(_SINGLE, "start - 2h", "2030-01-10T15:05", [], id="before-closed"),
        # Due during the event: until it ends.
        pytest.param(
            _SINGLE, "start + 30m", "2030-01-10T15:50", ["2030-01-10T15:00+01:00"], id="during"
        ),
        pytest.param(_SINGLE, "start + 30m", "2030-01-10T16:10", [], id="during-closed"),
        pytest.param(
            {**_DAILY, "end": _DAILY["start"], "kind": "reminder"},
            "start",
            "2030-01-11T09:30",
            ["2030-01-11T09:00+01:00"],
            id="only-the-latest-point-reminder-is-owed",
        ),
        pytest.param(
            {"title": "Call doctor", "start": "2030-01-10", "kind": "reminder"},
            "start",
            "2030-01-11T09:30",
            ["2030-01-10"],
            id="a-date-only-reminder-is-owed-after-its-date",
        ),
        # Due after the event: until the next occurrence starts; one starting later replaces it.
        pytest.param(
            _DAILY, "end + 1h", "2030-01-11T08:00", ["2030-01-10T09:00+01:00"], id="after"
        ),
        pytest.param(_DAILY, "end + 1h", "2030-01-11T09:30", [], id="after-replaced"),
        # After the last occurrence, however late.
        pytest.param(
            _SINGLE, "end + 1h", "2031-01-10T12:00", ["2030-01-10T15:00+01:00"], id="after-last"
        ),
        # Several open windows each start their own Run, earliest first.
        pytest.param(
            _DAILY,
            "start - 2d",
            "2030-01-11T08:30",
            ["2030-01-11T09:00+01:00", "2030-01-12T09:00+01:00"],
            id="several",
        ),
        pytest.param(
            {
                "title": "Spring gap",
                "start": "2026-03-29T02:00",
                "end": "2026-03-29T02:15",
                "rrule": "FREQ=DAILY;BYHOUR=2,3;BYMINUTE=0,30;COUNT=4",
            },
            "start",
            "2026-03-29T03:02",
            ["2026-03-29T03:00+02:00", "2026-03-29T03:00+02:00"],
            id="gap-shifted-and-ordinary-occurrences-share-a-due-time",
        ),
    ],
)
async def test_an_occurrence_missed_while_vbot_was_off_starts_late_while_its_window_is_open(
    services: _Services,
    monkeypatch: pytest.MonkeyPatch,
    event: dict[str, str],
    event_time: str,
    back_at: str,
    fired: list[str],
) -> None:
    services.clock.now = min(services.clock.now, _local(event["start"]) - timedelta(days=7))
    created = services.calendar.create_event(**event)
    job = await _event_job(services, created.id, event_time)
    services.clock.now = _local(back_at)
    _let_time_pass(services, job.id, monkeypatch, until=services.clock.now)

    await services.cron._scheduler._run_event_job(job)

    assert [text.split(" (")[0].split(" to ")[0] for text in _event_times(services)] == fired
    assert all("is starting late" in note for note in _notes(services))


@pytest.mark.asyncio
async def test_an_occurrence_due_before_the_job_existed_is_not_owed(
    services: _Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = services.calendar.create_event(**_SINGLE)
    services.clock.now = _local("2030-01-10T14:30")
    job = await _event_job(services, event.id, "start - 1h")
    waits = _let_time_pass(services, job.id, monkeypatch, until=_local("2030-02-01T00:00"))

    await services.cron._scheduler._run_event_job(job)

    services.trigger.trigger_run.assert_not_awaited()
    # A Calendar edit will revive the job. There is no scheduler task to park.
    assert waits == []
    assert services.cron.next_fire_at(job) is None
    assert services.cron.can_fire(job) is False


@pytest.mark.asyncio
async def test_changed_and_removed_occurrences_move_or_skip_the_job(
    services: _Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = services.calendar.create_event(
        title="Standup", start="2030-01-07T09:00", rrule="FREQ=WEEKLY;BYDAY=MO;COUNT=4"
    )
    job = await _event_job(services, event.id)
    await services.calendar.update_occurrence(
        f"{event.id}_20300114T0900", start="2030-01-15T14:00", actor="test"
    )
    await services.calendar.delete_occurrence(f"{event.id}_20300121T0900", actor="test")
    _let_time_pass(services, job.id, monkeypatch, until=_local("2030-02-01T00:00"))

    await services.cron._scheduler._run_event_job(job)

    assert [text.split(" to ")[0] for text in _event_times(services)] == [
        "2030-01-07T09:00+01:00",
        "2030-01-15T14:00+01:00",
        "2030-01-28T09:00+01:00",
    ]


@pytest.mark.asyncio
async def test_a_calendar_change_wakes_the_job_to_follow_a_moved_event(
    services: _Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = services.calendar.create_event(**_SINGLE)
    job = await _event_job(services, event.id)
    waits: list[datetime] = []
    woken: list[bool] = []

    async def wait(target: datetime, *, wake_event: asyncio.Event | None = None) -> bool:
        if target <= services.clock.now:
            return True
        waits.append(target)
        if len(waits) == 1:
            await services.calendar.update_event(event.id, start="2030-01-10T17:00", actor="test")
            woken.append(wake_event is not None and wake_event.is_set())
            return False
        if len(waits) == 2:
            services.clock.now = target
            return True
        services.cron._jobs[job.id].status = "paused"
        return False

    monkeypatch.setattr(cron_timing, "_sleep_until_utc", wait)

    await services.cron._scheduler._run_event_job(job)

    assert woken == [True]
    assert waits[:2] == [_local("2030-01-10T15:00"), _local("2030-01-10T17:00")]
    assert _event_times(services) == [
        "2030-01-10T17:00+01:00 to 2030-01-10T18:00+01:00 (Europe/Berlin)"
    ]


def _park_idle_scheduler(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Observe that all currently owed work settled, without advancing the clock."""
    parked = asyncio.Event()

    async def wait(_target: datetime, **_kwargs: Any) -> bool:
        parked.set()
        await asyncio.Future()
        return False

    from core.automation._cron_scheduler import CronScheduler

    original_done = CronScheduler._on_job_task_done

    def done(scheduler: CronScheduler, job_id: str, task: asyncio.Task[None]) -> None:
        original_done(scheduler, job_id, task)
        if not task.cancelled() and task.exception() is None:
            parked.set()

    monkeypatch.setattr(CronScheduler, "_on_job_task_done", done)
    monkeypatch.setattr(cron_timing, "_sleep_until_utc", wait)
    return parked


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["slot", "claim_save"])
@pytest.mark.parametrize("change", ["remove", "later", "earlier", "expire", "context", "late"])
async def test_event_admission_rechecks_the_occurrence_after_waiting(
    services: _Services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, change: str
) -> None:
    event = services.calendar.create_event(**_DAILY)
    job = await _event_job(services, event.id)
    occurrence_id = f"{event.id}_20300110T0900"
    parked = _park_idle_scheduler(monkeypatch)
    idle_wait = cron_timing._sleep_until_utc

    async def reach_first_due(target: datetime, **kwargs: Any) -> bool:
        if services.clock.now == _local("2030-01-10T08:30"):
            assert target == _local("2030-01-10T09:00")
            services.clock.now = target
            return True
        return await idle_wait(target, **kwargs)

    monkeypatch.setattr(cron_timing, "_sleep_until_utc", reach_first_due)
    saving, release = asyncio.Event(), asyncio.Event()
    save = services.cron._execution._save_jobs_after_fire
    first = True

    async def held_save(job_id: str) -> Checkpoint:
        nonlocal first
        result = await save(job_id)
        if first:
            first = False
            saving.set()
            await release.wait()
        return result

    if phase == "slot":
        for _ in range(4):
            await services.cron._run_slots.acquire()
    else:
        monkeypatch.setattr(services.cron._execution, "_save_jobs_after_fire", held_save)
    # Establish a settled scan before the selected occurrence comes due.
    services.clock.now = _local("2030-01-10T08:30")
    await services.cron.start()
    try:
        if phase == "slot":
            await asyncio.sleep(0)
            assert job.id in services.cron._executing_jobs
        else:
            await saving.wait()
        if change == "remove":
            await services.calendar.delete_occurrence(occurrence_id)
        elif change in ("later", "earlier"):
            start = "2030-01-10T11:00" if change == "later" else "2030-01-10T08:15"
            await services.calendar.update_occurrence(occurrence_id, start=start)
        elif change == "context":
            await services.calendar.update_occurrence(occurrence_id, location="New room")
        else:
            services.clock.now = _local(
                "2030-01-10T11:00" if change == "expire" else "2030-01-10T09:05"
            )
        if phase == "slot":
            services.cron._run_slots.release()
        release.set()
        await parked.wait()

        if change in ("remove", "later", "expire"):
            services.trigger.trigger_run.assert_not_awaited()
            # A withdrawn selection is not persisted as an attempted Run.
            stored = make_service(tmp_path, tz=_ZONE)[0].get_job(job.id)
            assert (stored.covered_until, stored.event_progress, stored.last_attempt_at) == (
                None,
                None,
                None,
            )
        else:
            services.trigger.trigger_run.assert_awaited_once()
            [note] = _notes(services)
            if change == "earlier":
                assert "2030-01-10T08:15" in note
            elif change == "context":
                assert "Location: New room" in note
            else:
                assert "2030-01-10T09:05" in note
    finally:
        release.set()
        await services.cron.aclose()


@pytest.mark.asyncio
async def test_event_admission_and_preview_ignore_a_pending_reminder_edit(
    services: _Services,
) -> None:
    calendar, cron = services.calendar, services.cron
    event = calendar.create_event(**_SINGLE)
    job = await _event_job(services, event.id)
    due_at = _local(_SINGLE["start"])

    async def reject_change(
        candidate: calendar_module.CalendarEvent, _prepare: calendar_module.PrepareJobChange
    ) -> None:
        assert calendar.get_binding_event(event.id) == candidate
        assert cron.bound_event(job) == event
        assert cron.next_fire_at(job) == due_at.isoformat()
        services.clock.now = due_at
        # A refusal here would immediately retry the same committed occurrence,
        # preventing the pending edit from settling on the Event Loop.
        await cron._scheduler._run_event_job(job)
        raise CalendarValidationError("Uncommitted reminder change")

    with pytest.raises(CalendarValidationError):
        await calendar.update_event_fields(
            event.id,
            {"start": "2030-01-10T17:00"},
            actor="rpc",
            change_reminders=reject_change,
        )
    services.trigger.trigger_run.assert_awaited_once()
    assert cron.get_job(job.id).covered_until == due_at.isoformat()
    assert calendar.get_event(event.id) == event


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_equal_time_occurrences_each_run_once_with_durable_progress(
    services: _Services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restart: bool
) -> None:
    event = services.calendar.create_event(**(_DAILY | {"rrule": "FREQ=DAILY;COUNT=2"}))
    job = await _event_job(services, event.id)
    await services.calendar.update_occurrence(f"{event.id}_20300111T0900", start="2030-01-10T09:00")
    parked = _park_idle_scheduler(monkeypatch)
    admitted, finish = asyncio.Event(), asyncio.Event()

    async def wait_first_run() -> None:
        admitted.set()
        await finish.wait()

    services.trigger.trigger_run.return_value = SimpleNamespace(id="run-first", wait=wait_first_run)
    services.clock.now = _local("2030-01-10T09:00")
    await services.cron.start()
    try:
        await admitted.wait()
        first_notes = _notes(services)
        if restart:
            await services.cron.aclose()
            services.cron, services.trigger = make_service(
                tmp_path, tz=_ZONE, calendar=services.calendar
            )
            await services.cron.start()
        else:
            services.trigger.trigger_run.return_value = SimpleNamespace(id="run-second")
            finish.set()
        await parked.wait()
        notes = first_notes + _notes(services) if restart else _notes(services)
        assert len(notes) == 2
        assert f"occurrence {event.id}_20300110T0900" in notes[0]
        assert f"occurrence {event.id}_20300111T0900" in notes[1]
        stored = make_service(tmp_path, tz=_ZONE, calendar=services.calendar)[0].get_job(job.id)
        assert stored.event_progress is not None
        assert stored.event_progress.occurrence_ids == (
            f"{event.id}_20300110T0900",
            f"{event.id}_20300111T0900",
        )
        assert services.cron.can_fire(stored) is False
    finally:
        finish.set()
        await services.cron.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("progress", ["absent", "matching", "older"])
async def test_saved_coverage_reopens_only_occurrences_with_matching_progress(
    services: _Services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, progress: str
) -> None:
    event = services.calendar.create_event(**(_DAILY | {"rrule": "FREQ=DAILY;COUNT=2"}))
    job = await _event_job(services, event.id)
    await services.calendar.update_occurrence(f"{event.id}_20300111T0900", start="2030-01-10T09:00")
    path = tmp_path / "cron" / "jobs.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    [saved] = data["jobs"]
    saved["covered_until"] = _local("2030-01-10T09:00").isoformat()
    saved.pop("event_progress", None)
    if progress != "absent":
        saved["event_progress"] = {
            "due_at": _local(
                "2030-01-10T09:00" if progress == "matching" else "2030-01-09T09:00"
            ).isoformat(),
            "occurrence_ids": [f"{event.id}_20300110T0900"],
        }
    path.write_text(json.dumps(data), encoding="utf-8")
    services.clock.now = _local("2030-01-10T09:00")
    parked = _park_idle_scheduler(monkeypatch)
    await services.cron.start()
    try:
        await parked.wait()
        assert services.trigger.trigger_run.await_count == (1 if progress == "matching" else 0)
        assert services.cron.can_fire(services.cron.get_job(job.id)) is False
    finally:
        await services.cron.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["claim", "queue", "queue-until-expired"])
async def test_an_unadmitted_event_stays_owed_and_retries_only_inside_its_window(
    services: _Services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    event = services.calendar.create_event(
        title="Sync", start="2030-01-09T09:00", end="2030-01-09T10:00", rrule="FREQ=DAILY;COUNT=3"
    )
    job = await _event_job(services, event.id)
    await services.calendar.update_occurrence(f"{event.id}_20300111T0900", start="2030-01-10T09:00")
    services.clock.now = _local("2030-01-09T09:00")
    silent = failure == "queue-until-expired"
    scripted_runs(services.trigger, (RunStatus.COMPLETED, "[SILENT]" if silent else "Prior report"))
    due = services.cron._scheduler._owed_event_now(job)
    assert due is not None
    await services.cron._execution._trigger_job_run(job, event_due=due)
    previous = services.cron.get_job(job.id)
    services.trigger.trigger_run.reset_mock()
    write = services.cron._write_jobs
    failed = False
    admitted: list[str] = []

    def fail_first_claim(jobs: list[Any]) -> None:
        nonlocal failed
        if not failed:
            failed = True
            raise CronStorageError("temporary write failure")
        write(jobs)

    async def trigger(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal failed
        if failure != "claim" and not failed:
            failed = True
            raise WaitingWorkLimitError("Queue is full")
        run_id = f"run-{len(admitted)}"
        admitted.append(run_id)
        return SimpleNamespace(id=run_id)

    delays: list[float] = []

    async def retry_delay(delay: float) -> None:
        delays.append(delay)
        assert admitted == []
        stored = make_service(tmp_path, tz=_ZONE, calendar=services.calendar)[0].get_job(job.id)
        assert (stored.covered_until, stored.event_progress) == (
            previous.covered_until,
            previous.event_progress,
        )
        assert stored.last_attempt_at == previous.last_attempt_at
        assert (stored.last_outcome, stored.last_run_silent) == ("success", silent)
        assert stored.last_error == (None if failure == "claim" else "Queue is full")
        assert services.cron.can_fire(stored)
        if failure == "queue-until-expired":
            services.clock.now = _local("2030-01-10T10:00")

    if failure == "claim":
        monkeypatch.setattr(services.cron, "_write_jobs", fail_first_claim)
    services.trigger.trigger_run.side_effect = trigger
    monkeypatch.setattr(cron_timing, "_sleep", retry_delay)
    parked = _park_idle_scheduler(monkeypatch)
    services.clock.now = _local("2030-01-10T09:00")
    await services.cron.start()
    try:
        await parked.wait()
        assert len(delays) == 1
        assert len(admitted) == (0 if failure == "queue-until-expired" else 2)
        assert services.trigger.trigger_run.await_count == len(admitted) + (failure != "claim")
        if failure == "queue":
            # The rejected attempt did not change the previous report or invent a failed Run.
            assert _notes(services)[0] == _notes(services)[1]
        assert services.cron.can_fire(services.cron.get_job(job.id)) is False
    finally:
        await services.cron.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["live", "recovered", "calendar-save", "cron-lock"])
async def test_deleting_an_event_deletes_its_jobs(
    services: _Services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    event = services.calendar.create_event(**_SINGLE)
    other = services.calendar.create_event(title="Other", start="2030-01-11T09:00")
    second = await _event_job(services, event.id, "end")
    kept = await _event_job(services, other.id)
    services.clock.now = services.clock.now.replace(minute=5)
    first = await _event_job(services, event.id, "start - 1h")

    if scenario in {"live", "recovered"}:
        calendar = services.calendar
        if scenario == "recovered":
            path = tmp_path / "cron" / "jobs.json"
            saved = path.read_bytes()
            path.write_bytes(b"{")
            calendar = CalendarService(tmp_path, tz=_ZONE)
            cron, _ = make_service(tmp_path, tz=_ZONE, calendar=calendar)
            await cron.load_projection()
            assert cron.catalog_incomplete
            path.write_bytes(saved)
            monkeypatch.setattr("core.automation._cron_catalog.monotonic", lambda: float("inf"))
        removed = await calendar.delete_event(event.id, actor="test")
        # In the order the jobs were created.
        assert removed == (BoundJob(second.id, second.name), BoundJob(first.id, first.name))
    else:
        entered, release = asyncio.Event(), asyncio.Event()
        commit = services.calendar._commit_events

        async def paused_commit(events: Any) -> None:
            if scenario == "calendar-save":
                entered.set()
                await release.wait()
            await commit(events)
            if scenario == "cron-lock":
                entered.set()

        monkeypatch.setattr(services.calendar, "_commit_events", paused_commit)
        if scenario == "cron-lock":
            await services.cron._edits.acquire()
        task = asyncio.create_task(services.calendar.delete_event(event.id, actor="test"))
        try:
            await entered.wait()
            task.cancel()
        finally:
            release.set()
            if scenario == "cron-lock":
                services.cron._edits.release()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert [item.id for item in CalendarService(tmp_path, tz=_ZONE).list_events()] == [other.id]
    restarted, _trigger = make_service(tmp_path, tz=_ZONE)
    assert [job.id for job in restarted.list_jobs()] == [kept.id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_time", "stored", "shown"),
    [
        ("START-30m", ("start", -30), "start - 30m"),
        ("end + 90m", ("end", 90), "end + 90m"),
        ("end+120m", ("end", 120), "end + 2h"),
        ("start - 1440m", ("start", -1440), "start - 1d"),
        ("end", ("end", 0), "end"),
    ],
)
async def test_event_time_is_stored_as_edge_and_offset_and_shown_in_one_form(
    services: _Services, tmp_path: Path, event_time: str, stored: tuple[str, int], shown: str
) -> None:
    event = services.calendar.create_event(**_SINGLE)

    job = await _event_job(services, event.id, event_time)

    reloaded = make_service(tmp_path, tz=_ZONE)[0].get_job(job.id)
    assert (reloaded.event_id, reloaded.event_edge, reloaded.event_offset_minutes) == (
        event.id,
        *stored,
    )
    assert (CronService.format_schedule(reloaded), reloaded.remaining_runs) == (shown, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_id", "event_time", "fields", "message"),
    [
        (None, "start", {"remaining_runs": 2}, "repeat is not available"),
        ("evt_missing", "start", {}, "Calendar event not found: evt_missing"),
        (None, "start - 32d", {}, "must not exceed 31 days"),
        pytest.param(
            None, f"start - {'1' * 4_301}m", {}, "must not exceed 31 days", id="large-offset"
        ),
        (None, "noon", {}, "event time must be start or end"),
    ],
)
async def test_an_invalid_event_job_is_refused(
    services: _Services,
    event_id: str | None,
    event_time: str,
    fields: dict[str, Any],
    message: str,
) -> None:
    event = services.calendar.create_event(**_SINGLE)

    with pytest.raises(CronJobValidationError, match=message):
        await _event_job(services, event_id or event.id, event_time, **fields)
    assert services.cron.list_jobs() == []


@pytest.mark.asyncio
async def test_a_schedule_change_replaces_the_event_binding(services: _Services) -> None:
    event = services.calendar.create_event(**_SINGLE)
    job = await services.cron.create_job(
        agent_id="agent-one",
        prompt=_PROMPT,
        schedule_type="interval",
        interval_seconds=3600,
        remaining_runs=3,
    )

    bound = await services.cron.update_job(job.id, schedule_type="event", event_id=event.id)
    listed = services.cron.list_jobs(event_id=event.id)
    unbound = await services.cron.update_job(
        job.id, schedule_type="cron", cron_expression="0 9 * * *"
    )

    # Without an event time the job runs at each start; the event's occurrences
    # drive the repetition, so the remaining run count goes.
    assert (bound.event_edge, bound.event_offset_minutes) == ("start", 0)
    assert (bound.remaining_runs, bound.interval_seconds) == (None, None)
    assert [item.id for item in listed] == [job.id]
    assert services.cron.list_jobs(event_id=event.id) == []
    assert (unbound.event_id, unbound.event_edge, unbound.event_offset_minutes) == (
        None,
        None,
        None,
    )
    # An event time means nothing without an event.
    with pytest.raises(CronJobValidationError, match="apply only to a job bound"):
        await services.cron.update_job(job.id, event_edge="end", event_offset_minutes=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [None, "agent-one", "work"])
async def test_moving_a_past_event_later_checks_the_target_of_the_job_it_revives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str | None
) -> None:
    clock = _Clock(_local("2030-01-06T13:00"))
    monkeypatch.setattr(cron_timing, "_utc_now", clock)
    removed: set[str] = set()

    def resolve_agent(_project_id: str | None, agent_id: str, **_kwargs: Any) -> Any:
        if agent_id in removed:
            raise ResolutionAgentNotFoundError(f"Agent not found: {agent_id}")
        return SimpleNamespace(id=agent_id)

    def resolve_working_project(_project: Any, _agent: Any, **_kwargs: Any) -> str:
        if "work" in removed:
            raise ResolutionProjectNotFoundError("Project not found: work")
        return "work"

    calendar = CalendarService(tmp_path, tz=_ZONE)
    cron, _trigger = make_service(
        tmp_path,
        tz=_ZONE,
        calendar=calendar,
        agent_resolver=SimpleNamespace(
            resolve_agent=resolve_agent, resolve_working_project=resolve_working_project
        ),
    )
    event = calendar.create_event(**_SINGLE)
    job = await cron.create_job(
        agent_id="agent-one",
        prompt=_PROMPT,
        **_schedule(cron, event.id, "start"),
    )
    # The event passed without a Run, so the job is history and the Agent could go.
    clock.now = _local("2030-01-11T09:00")
    assert cron.can_fire(job) is False
    if missing:
        removed.add(missing)

    if missing is None:
        from core.automation import cron as cron_module

        monkeypatch.setattr(cron_module, "MAX_ACTIVE_CRON_JOBS", 1)
        # The exhausted job released its slot; reviving it needs that slot again.
        blocker = await cron.create_job(
            agent_id="agent-one",
            prompt="Run later",
            schedule_type="cron",
            cron_expression="0 10 * * *",
        )
        with pytest.raises(CalendarValidationError, match="At most 1"):
            await calendar.update_event(event.id, start="2030-01-20T15:00")
        with pytest.raises(CronJobValidationError, match="At most 1"):
            await cron.update_job(job.id, schedule_type="cron", cron_expression="0 9 * * *")
        await cron.disable_job(blocker.id)
    move = calendar.update_event(event.id, start="2030-01-20T15:00", actor="test")

    if missing:
        with pytest.raises(EventJobTargetMissingError) as refused:
            await move
        subject = "Agent agent-one" if missing == "agent-one" else "Project work"
        assert refused.value.problems == ((job.id, f"{subject} no longer exists"),)
        assert calendar.get_event(event.id).start == "2030-01-10T15:00:00"
    else:
        await move
        assert cron.can_fire(job) is True


@pytest.mark.asyncio
async def test_an_unreadable_job_catalog_blocks_only_changes_to_event_times(
    services: _Services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first occurrence falls in the repeated hour. Even a move to the
    # same local time on the second fold changes when its job can run.
    event = services.calendar.create_event(
        title="Review",
        start="2030-10-27T02:15+02:00",
        end="2030-10-27T02:30+02:00",
        rrule="FREQ=DAILY;COUNT=3",
    )
    first = occurrence_id(event.id, event.start)
    second = occurrence_id(event.id, "2030-10-28T02:15:00")
    third = occurrence_id(event.id, "2030-10-29T02:15:00")
    await services.calendar.update_occurrence(second, start="2030-10-28T12:00")
    # The series catches up with a previous exception. Editing its text must
    # still leave the overridden time alone.
    await services.calendar.update_occurrence(third, end="2030-10-29T02:45")
    event = await services.calendar.update_event(event.id, end="2030-10-27T02:45+02:00")
    job = await _event_job(services, event.id)
    services.clock.now = _local("2030-11-01T12:00")
    assert not services.cron.can_fire(job)

    path = tmp_path / "cron" / "jobs.json"
    saved = path.read_bytes()
    path.write_bytes(b"{")
    calendar = CalendarService(tmp_path, tz=_ZONE)
    cron, _ = make_service(tmp_path, tz=_ZONE, calendar=calendar)
    await cron.load_projection()
    assert cron.catalog_incomplete
    await calendar.update_event(event.id, title="Renamed", rrule=event.rrule, timezone=_ZONE)
    await calendar.update_occurrence(first, description="Brief")
    await calendar.update_occurrence(second, location="Office")
    await calendar.update_occurrence(third, title="Exception")
    before = calendar.get_event(event.id)
    assert before.title == "Renamed"
    assert calendar.get_occurrence(first).description == "Brief"
    assert calendar.get_occurrence(second).location == "Office"
    assert calendar.get_occurrence(third).title == "Exception"
    assert before.same_schedule(event)

    for fields in (
        {"start": "2030-11-10T09:00", "title": "Refused"},
        {"end": "2030-10-27T02:30+01:00"},
        {"timezone": "UTC"},
        {"rrule": "FREQ=DAILY"},
    ):
        with pytest.raises(CronStorageError):
            await calendar.update_event(event.id, **fields)
    with pytest.raises(CronStorageError):
        await calendar.update_occurrence(first, start="2030-10-27T02:15+01:00")
    with pytest.raises(CronStorageError):
        await calendar.update_occurrence(second, start="2030-11-10T09:00")
    with pytest.raises(CronStorageError):
        await calendar.delete_occurrence(second)
    assert (
        calendar.get_event(event.id)
        == CalendarService(tmp_path, tz=_ZONE).get_event(event.id)
        == before
    )

    path.write_bytes(saved)
    monkeypatch.setattr("core.automation._cron_catalog.monotonic", lambda: float("inf"))
    await cron.load_projection(allow_degraded=False)
    assert not cron.can_fire(cron.get_job(job.id))
    await calendar.update_event(event.id, start="2030-11-10T09:00")
    assert cron.can_fire(cron.get_job(job.id))


@pytest.mark.asyncio
async def test_resizing_an_event_can_reuse_a_slot_freed_by_another_binding(
    services: _Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.automation import cron as cron_module

    monkeypatch.setattr(cron_module, "MAX_ACTIVE_CRON_JOBS", 1)
    event = services.calendar.create_event(
        title="Workshop", start="2030-01-06T12:00", end="2030-01-06T16:00"
    )
    start = await _event_job(services, event.id, "start")
    before_end = await _event_job(services, event.id, "end - 1h")
    assert not services.cron.can_fire(start)
    assert services.cron.can_fire(before_end)

    # Both jobs were created at 13:00. Only the start is still ahead after this edit.
    await services.calendar.update_event(event.id, start="2030-01-06T13:30", end="2030-01-06T13:45")
    assert services.cron.can_fire(start)
    assert not services.cron.can_fire(before_end)


@pytest.mark.asyncio
async def test_projection_shows_each_due_time_with_its_event_and_occurrence(
    services: _Services,
    tmp_path: Path,
) -> None:
    ongoing = services.calendar.create_event(
        title="Workshop",
        start="2030-01-05T12:00",
        end="2030-01-05T14:00",
        rrule="FREQ=DAILY;COUNT=2",
    )
    await _event_job(services, ongoing.id, "start")
    after = await _event_job(services, ongoing.id, "end + 30m")
    preview = services.cron.project_occurrences(
        _local("2030-01-05T00:00"), _local("2030-01-07T00:00")
    )
    # Both jobs were created at 13:00 on the second day.
    assert not preview.incomplete
    assert [(row.job_id, row.fire_at_utc) for row in preview.occurrences] == [
        (after.id, _local("2030-01-06T14:30"))
    ]

    event = services.calendar.create_event(
        title="Standup", start="2030-01-07T09:00", rrule="FREQ=WEEKLY;BYDAY=MO"
    )
    job = await _event_job(services, event.id, "start - 15m")

    rows = services.cron.project_occurrences(
        _local("2030-01-07T00:00"), _local("2030-01-15T00:00")
    ).occurrences

    assert rows == [
        CronOccurrence(
            job_id=job.id,
            name=job.name,
            fire_at_utc=_local(f"2030-01-{day}T08:45"),
            schedule_type="event",
            event_id=event.id,
            occurrence_id=f"{event.id}_203001{day}T0900",
        )
        for day in ("07", "14")
    ]
    assert services.cron.next_fire_at(job) == _local("2030-01-07T08:45").isoformat()
    earliest = datetime.min.replace(tzinfo=UTC)
    await services.cron.update_job(job.id, event_offset_minutes=15)
    assert (
        services.cron.project_occurrences(earliest, earliest + timedelta(days=1)).occurrences == []
    )

    # Restart with the job still readable while its Calendar is unavailable.
    (tmp_path / "calendar" / "events.json").write_text("{", encoding="utf-8")
    restart, _ = make_service(tmp_path, tz=_ZONE, calendar=CalendarService(tmp_path, tz=_ZONE))
    partial = restart.project_occurrences(_local("2030-01-07T00:00"), _local("2030-01-15T00:00"))
    assert partial.occurrences == []
    assert partial.incomplete


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
@pytest.mark.parametrize(
    "change", ["remove", "later", "expire", "disable", "context", "shutdown", "admitted-shutdown"]
)
async def test_queued_event_is_revalidated_at_actual_run_start(
    services: _Services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    adapter = StubAdapter([{"content": "done", "tool_calls": None}])
    runtime = StubRuntime(
        data_dir=tmp_path / "chat",
        agent=StubAgent(id="agent-one", model="openai/gpt-5.2"),
        adapter=adapter,
    )
    session = runtime.chat_sessions.create("agent-one", session_id="main")
    loop = build_chat_loop(runtime)
    trigger = TriggerService(loop, runtime.chat_runs, cast(Any, runtime))
    services.cron._trigger_service = trigger
    event = services.calendar.create_event(**_DAILY)
    job = await _event_job(services, event.id, session_id=session.id)
    services.clock.now = _local("2030-01-10T09:00")
    due = cron_events.owed_occurrence(services.calendar, event, job, services.clock.now)
    assert due is not None
    released, queued = asyncio.Event(), asyncio.Event()

    async def busy(_run: Any) -> None:
        await released.wait()

    active = await runtime.chat_runs.start(SessionAddress(None, "agent-one", session.id), busy)
    enqueue = loop.queue_run

    async def observe_queue(*args: Any, **kwargs: Any) -> Any:
        item = await enqueue(*args, **kwargs)
        queued.set()
        return item

    monkeypatch.setattr(loop, "queue_run", observe_queue)
    admission = asyncio.get_running_loop().create_future()
    if change == "admitted-shutdown":
        trigger_run = trigger.trigger_run

        async def hold_admission_result(*args: Any, **kwargs: Any) -> Any:
            run = await trigger_run(*args, **kwargs)
            admission.set_result(run)
            await asyncio.Future()

        monkeypatch.setattr(trigger, "trigger_run", hold_admission_result)
    task = asyncio.create_task(services.cron._execution._trigger_job_run(job, event_due=due))
    try:
        await queued.wait()
        occurrence_id = f"{event.id}_20300110T0900"
        if change == "shutdown":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif change == "admitted-shutdown":
            released.set()
            installed = await asyncio.wait_for(admission, timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await installed.wait()
            stored = make_service(tmp_path, tz=_ZONE)[0].get_job(job.id)
            assert stored.event_progress is not None
            assert stored.event_progress.occurrence_ids == (occurrence_id,)
            assert len(adapter.requests) == 1
            return
        elif change == "remove":
            await services.calendar.delete_occurrence(occurrence_id)
        elif change == "later":
            await services.calendar.update_occurrence(occurrence_id, start="2030-01-10T11:00")
        elif change == "expire":
            services.clock.now = _local("2030-01-10T11:00")
        elif change == "disable":
            await services.cron.disable_job(job.id)
        else:
            await services.calendar.update_occurrence(occurrence_id, location="New room")
            services.clock.now = _local("2030-01-10T09:05")
        released.set()
        await active.wait()
        if change != "shutdown":
            outcome = await task
            assert outcome.admitted is (change == "context")
        stored = make_service(tmp_path, tz=_ZONE)[0].get_job(job.id)
        assert stored.consecutive_failures == 0
        if change == "context":
            assert len(adapter.requests) == 1
            notes = [message.content for message in session.load_active() if message.role == "note"]
            assert any(
                "New room" in str(note) and "2030-01-10T09:05" in str(note) for note in notes
            )
        else:
            assert adapter.requests == []
            assert stored.event_progress is None
            if change in ("later", "shutdown"):
                # An occurrence never admitted remains owed, including on restart.
                restarted, _ = make_service(tmp_path, tz=_ZONE, calendar=services.calendar)
                if change == "later":
                    services.clock.now = _local("2030-01-10T11:00")
                moved = cron_events.owed_occurrence(
                    services.calendar,
                    services.calendar.get_event(event.id),
                    restarted.get_job(job.id),
                    services.clock.now,
                )
                assert moved is not None and moved.occurrence.id == occurrence_id
                restarted._trigger_service = trigger
                resumed = await restarted._execution._trigger_job_run(
                    restarted.get_job(job.id), event_due=moved
                )
                assert resumed.admitted is True
                assert len(adapter.requests) == 1
                progress = make_service(tmp_path, tz=_ZONE)[0].get_job(job.id).event_progress
                assert progress is not None and progress.occurrence_ids == (occurrence_id,)
    finally:
        released.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runtime.chat_runs.aclose()
        runtime.chat_sessions.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [True, False], ids=["live", "at-startup"])
async def test_calendar_reminders_follow_an_agent_rename(
    services: _Services, tmp_path: Path, live: bool
) -> None:
    calendar, cron = services.calendar, services.cron
    event, jobs = await create_with_reminders(
        calendar,
        cron,
        _SINGLE,
        (30, 60),
        actor="rpc",
        job_fields={"agent_id": "agent-one"},
    )
    managed, edited = sorted(jobs, key=lambda job: abs(job.event_offset_minutes or 0))
    await cron.update_job(edited.id, name="Independent notification")
    for job in jobs:
        if live:
            await cron.retarget_agent_async(job.id, "agent-two")
        else:
            cron.retarget_agent(job.id, "agent-two")

    restarted, _ = make_service(tmp_path, tz=_ZONE, calendar=calendar)
    assert restarted.get_job(managed.id).is_calendar_reminder
    assert not restarted.get_job(edited.id).is_calendar_reminder

    async def keep_offset(
        candidate: calendar_module.CalendarEvent, prepare: calendar_module.PrepareJobChange
    ) -> None:
        await restarted.set_calendar_reminders(
            candidate, (30,), actor="rpc", agent_id="agent-two", prepare=prepare
        )

    await calendar.update_event_fields(event.id, {}, actor="rpc", change_reminders=keep_offset)
    assert {job.id for job in restarted.list_jobs(event_id=event.id)} == {managed.id, edited.id}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("attempt", "completion", "eligible"),
    [
        ("12:00:00.000001+00:00", "12:00:00Z", False),
        ("12:00:00Z", "12:00:00.000001+00:00", True),
        ("12:00:00Z", "12:00:00+00:00", True),
    ],
)
async def test_reminder_conversion_compares_attempt_and_completion_instants(
    services: _Services, attempt: str, completion: str, eligible: bool
) -> None:
    cron = services.cron
    job = await cron.create_job(
        agent_id="agent-one", prompt=_PROMPT, schedule_type="cron", cron_expression="0 10 * * *"
    )
    job.last_attempt_at = f"2030-01-05T{attempt}"
    job.last_completed_at = f"2030-01-05T{completion}"
    offered = convertible_reminder(cron, job, cron.next_fire_at(job))
    assert (offered is not None) is eligible


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("zone", "date", "expression"),
    [
        ("Pacific/Apia", "2011-12-27", "45 18 * * *"),
        ("Pacific/Kwajalein", "1993-08-18", "45 18 * * *"),
        ("Pacific/Apia", "2011-12-30T02:00", "0 9 * * 5"),
        ("Pacific/Apia", "2011-12-30T02:00", "0 9 30 * *"),
    ],
)
async def test_reminder_conversion_refuses_duplicated_or_lost_ticks_before_writing(
    services: _Services, zone: str, date: str, expression: str
) -> None:
    calendar, cron = services.calendar, services.cron
    calendar.set_timezone(zone)
    cron.set_timezone(zone)
    services.clock.now = datetime.fromisoformat(date).replace(tzinfo=UTC)
    job = await cron.create_job(
        agent_id="agent-one", prompt=_PROMPT, schedule_type="cron", cron_expression=expression
    )
    assert convertible_reminder(cron, job, cron.next_fire_at(job)) is None
    with pytest.raises(CronJobValidationError):
        await convert_to_reminder(calendar, cron, job.id, actor="rpc", operator=True)
    assert not calendar.list_events() and cron.get_job(job.id) == job

    services.clock.now += timedelta(days=365)
    later = await cron.create_job(
        agent_id="agent-one", prompt=_PROMPT, schedule_type="cron", cron_expression=expression
    )
    assert convertible_reminder(cron, later, cron.next_fire_at(later)) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("conversion", [False, True], ids=("new", "converted"))
async def test_reminder_publication_survives_a_failed_job_directory_sync(
    tmp_path: Path, services: _Services, monkeypatch: pytest.MonkeyPatch, conversion: bool
) -> None:
    calendar, cron = services.calendar, services.cron
    original = (
        await cron.create_job(
            agent_id="agent-one", prompt="Call", schedule_type="once", run_at="2031-01-10T09:00:00Z"
        )
        if conversion
        else None
    )
    fail_cron_sync(monkeypatch, tmp_path)
    with pytest.raises(CronDurabilityError) as applied:
        if original:
            await convert_to_reminder(calendar, cron, original.id, actor="rpc", operator=True)
        else:
            await create_with_reminders(
                calendar, cron, _SINGLE, (15, 30), actor="rpc", job_fields={"agent_id": "agent-one"}
            )
    event, binding = applied.value.result
    jobs = cron.list_jobs(event_id=event.id)
    assert (
        event
        == calendar.get_event(event.id)
        == CalendarService(tmp_path, tz=_ZONE).get_event(event.id)
    )
    assert applied.value.event_id == event.id
    assert set(applied.value.job_ids) == {job.id for job in jobs}
    assert binding == (jobs[0] if original else jobs)
    assert jobs == make_service(tmp_path, tz=_ZONE)[0].list_jobs()
    with pytest.raises(CronDurabilityError) as deleted:
        await calendar.delete_event(event.id)
    assert deleted.value.event_id == event.id
    assert deleted.value.result == tuple(BoundJob(job.id, job.name) for job in jobs)
    assert calendar.list_events() == CalendarService(tmp_path, tz=_ZONE).list_events() == []
    assert cron.list_jobs() == make_service(tmp_path, tz=_ZONE)[0].list_jobs() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("conversion", [False, True], ids=("new", "converted"))
async def test_reminder_recovery_uses_only_durable_job_bindings(
    tmp_path: Path,
    services: _Services,
    monkeypatch: pytest.MonkeyPatch,
    conversion: bool,
) -> None:
    """Reopen each durable boundary of the joint edit, including Cron storage outages."""
    calendar = services.calendar
    cron = services.cron
    existing = calendar.create_event(title="Existing", start="2031-01-10")
    calendar_path = tmp_path / "calendar" / "events.json"
    cron_path = tmp_path / "cron" / "jobs.json"
    job = (
        await cron.create_job(
            agent_id="agent-one",
            name="Call",
            prompt="Call",
            schedule_type="once",
            run_at="2031-01-10T09:00:00Z",
        )
        if conversion
        else None
    )
    before = b""
    staged = b""
    write = cron._write_jobs

    def capture(rows: list[Any]) -> None:
        nonlocal before, staged
        before, staged = cron_path.read_bytes(), calendar_path.read_bytes()
        target = json.loads(staged)["pending_event"]["id"]
        assert [item.id for item in calendar.projection().list_events()] == [existing.id]
        assert any(row.get("event_id") == target for row in rows)
        write(rows)

    with monkeypatch.context() as patch:
        patch.setattr(cron, "_write_jobs", capture)
        if job is not None:
            event, _ = await convert_to_reminder(calendar, cron, job.id, actor="rpc", operator=True)
        else:
            event, _ = await create_with_reminders(
                calendar,
                cron,
                {"kind": "reminder", "title": "Call", "start": "2031-01-10T09:00:00Z"},
                (0, 30),
                actor="rpc",
                job_fields={"agent_id": "agent-one"},
            )

    def reopen() -> CalendarService:
        recovered = CalendarService(tmp_path, tz=_ZONE)
        make_service(tmp_path, calendar=recovered, tz=_ZONE)
        return recovered

    committed = cron_path.read_bytes()
    assert "pending_event" not in json.loads(calendar_path.read_bytes())

    calendar_path.write_bytes(staged)
    cron_path.write_bytes(before)
    assert [item.id for item in reopen().list_events()] == [existing.id]
    assert "pending_event" not in json.loads(calendar_path.read_bytes())

    calendar_path.write_bytes(staged)
    cron_path.unlink()
    degraded = reopen()
    await degraded.load(allow_degraded=True)
    assert [item.id for item in degraded.list_events()] == [existing.id]
    with pytest.raises(CalendarStorageError):
        await degraded.update_event(existing.id, title="Changed")
    assert calendar_path.read_bytes() == staged and not cron_path.exists()

    # The scheduler can read the missing catalog before Calendar retries recovery.
    restarted = CalendarService(tmp_path, tz=_ZONE)
    scheduler, _ = make_service(tmp_path, calendar=restarted, tz=_ZONE)
    await scheduler.load_projection()
    await restarted.load(allow_degraded=True)
    assert scheduler.catalog_incomplete and restarted.catalog_incomplete
    assert calendar_path.read_bytes() == staged and not cron_path.exists()

    cron_path.write_bytes(b"{")
    assert [item.id for item in reopen().list_events()] == [existing.id]
    assert calendar_path.read_bytes() == staged

    cron_path.write_bytes(committed)
    # A restart can find the new jobs before it can read the staged entry.
    # Deleting its job must not erase the evidence needed for recovery.
    unavailable = CalendarService(tmp_path, tz=_ZONE)
    guarded, _ = make_service(tmp_path, calendar=unavailable, tz=_ZONE)

    def unreadable(_path: Path) -> None:
        raise CalendarStorageError("Calendar temporarily unavailable")

    with monkeypatch.context() as outage:
        outage.setattr(calendar_document, "_load_events_document", unreadable)
        with pytest.raises(CronStorageError):
            await guarded.delete_job(guarded.list_jobs()[0].id)
    assert calendar_path.read_bytes() == staged and cron_path.read_bytes() == committed
    assert {item.id for item in reopen().list_events()} == {existing.id, event.id}
    assert "pending_event" not in json.loads(calendar_path.read_bytes())
    assert {item.id for item in reopen().list_events()} == {existing.id, event.id}
