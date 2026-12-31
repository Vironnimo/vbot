"""Tests for cron."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

import core.automation.cron as cron_module
from core.automation import _cron_schedule as cron_schedule
from core.automation import _cron_timing as cron_timing
from core.automation.cron import (
    CronDelivery,
    CronDurabilityError,
    CronJobNotFoundError,
    CronJobStatus,
    CronJobValidationError,
    CronService,
    CronStorageError,
    CronTargetAgentNotFoundError,
    CronTargetProjectNotFoundError,
    CronTargetUnavailableError,
)
from core.computers.ssh import SshDirectory
from core.permissions import normalize_permission_rules, permission_rules_to_dict
from core.projects import (
    AgentOverrides,
    AgentResolutionError,
    ResolutionAgentNotFoundError,
    ResolutionProjectNotFoundError,
)
from core.runs import RunCancelledError
from core.secrets import WEBHOOK_SECRETS, SecretStoreError
from core.sessions import AGENT_DEFAULT_PROJECT, ChatSessionManager, SessionAddress
from core.utils.atomic import AtomicWriteSyncError
from tests.core.automation.cron_test_support import (
    FakeChats,
    fail_cron_sync,
    make_service,
    secret_store,
)
from tests.core.sessions.history_fixtures import settle_run
from tests.directory_links import link_directory


@pytest.mark.asyncio
@pytest.mark.usefixtures("current_format_data_directory")
@pytest.mark.parametrize("recover", [False, True])
async def test_scheduler_adopts_only_the_known_last_run_on_catalog_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recover: bool
) -> None:
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    address = sessions.create("agent-one").address
    for run_id in ("older", "known", "newer"):
        settle_run(sessions, address, run_id, run_kind="system")
    setup, _ = make_service(tmp_path)
    job = await setup.create_job(
        agent_id=address.agent_id,
        prompt="Check",
        schedule_type="interval",
        interval_seconds=3600,
        status="paused",
    )
    path = tmp_path / "cron" / "jobs.json"
    catalog = json.loads(path.read_bytes())
    catalog["jobs"][0]["last_run_id"] = "known"
    path.write_bytes(json.dumps(catalog).encode())
    if recover:
        retry = asyncio.Event()

        async def wait_for_retry(_seconds: float) -> None:
            await retry.wait()

        monkeypatch.setattr(cron_timing, "_sleep", wait_for_retry)
        path.write_bytes(b"broken")

    for expected_unread in (1, 0):
        service, trigger = make_service(tmp_path, sessions=sessions)
        try:
            await service.start()
            if recover and expected_unread:
                assert not sessions.notifications.schedule_activity()
                path.write_bytes(json.dumps(catalog).encode())
                retry.set()
                await service.wait_for_startup_catalog()
            history = sessions.notifications.schedule_runs(job.id)
            assert [row["run_id"] for row in history["runs"]] == ["known"]
            assert (
                sessions.notifications.schedule_activity()[job.id]["unread_count"]
                == expected_unread
            )
            sessions.notifications.mark_read(address, ["known"])
            trigger.trigger_run.assert_not_awaited()
        finally:
            await service.aclose()


@pytest.mark.asyncio
async def test_jobs_can_target_only_an_authorized_ssh_directory(tmp_path: Path) -> None:
    remote = SshDirectory("builder", "/srv/app")
    other = SshDirectory("other", remote.path)
    service = CronService(
        cast(Any, SimpleNamespace()),
        tmp_path,
        ssh_target=lambda job: remote if job.project_id == "app" else None,
    )
    fields: dict[str, Any] = {
        "agent_id": "dev",
        "project_id": "app",
        "prompt": "review",
        "schedule_type": "interval",
        "interval_seconds": 3600,
        "status": "paused",
    }
    for denied in (None, other):
        with pytest.raises(CronJobValidationError, match="SSH working directory"):
            await service.create_job(**fields, allowed_ssh_directory=denied)
    with pytest.raises(CronJobValidationError, match="SSH working directory"):
        await service.create_job(**{**fields, "project_id": None}, allowed_ssh_directory=remote)
    assert service.list_jobs() == []
    job = await service.create_job(**fields, allowed_ssh_directory="operator")
    with pytest.raises(CronJobValidationError, match="SSH working directory"):
        await service.update_job(job.id, prompt="another task", allowed_ssh_directory=other)
    with pytest.raises(CronJobValidationError, match="SSH working directory"):
        await service.enable_job(job.id)
    with pytest.raises(CronJobValidationError, match="SSH working directory"):
        await service.update_job(job.id, project_id=None, allowed_ssh_directory=remote)
    assert service.get_job(job.id) == job
    enabled = await service.enable_job(job.id, allowed_ssh_directory=remote)
    assert enabled.status == "active"
    local = await service.create_job(
        **{**fields, "project_id": None}, allowed_ssh_directory="operator"
    )
    with pytest.raises(CronJobValidationError, match="SSH working directory"):
        await service.enable_job(local.id, allowed_ssh_directory=remote)
    assert (await service.enable_job(local.id, allowed_ssh_directory="operator")).status == "active"


@pytest.mark.asyncio
async def test_cron_rechecks_the_default_project_captured_during_resolution(tmp_path: Path) -> None:
    remote = SshDirectory("builder", "/srv/app")
    resolver = SimpleNamespace(
        resolve_agent=Mock(return_value=SimpleNamespace(id="dev")),
        resolve_working_project=Mock(return_value="remote"),
    )
    service = CronService(
        cast(Any, SimpleNamespace()),
        tmp_path,
        agent_resolver=cast(Any, resolver),
        ssh_target=lambda job: remote if job.working_project_id == "remote" else None,
    )
    fields: dict[str, Any] = {
        "agent_id": "dev",
        "prompt": "review",
        "schedule_type": "interval",
        "interval_seconds": 3600,
        "status": "paused",
    }
    with pytest.raises(CronJobValidationError, match="SSH working directory"):
        await service.create_job(**fields)
    assert service.list_jobs() == []
    pinned = await service.create_job(**fields, session_id="pinned")
    with pytest.raises(CronJobValidationError, match="SSH working directory"):
        await service.update_job(pinned.id, session_id=None)
    assert service.get_job(pinned.id) == pinned
    moved = await service.update_job(pinned.id, session_id=None, allowed_ssh_directory="operator")
    assert moved.working_project_id == "remote"
    before = await service.update_job(
        moved.id, prompt="Use $review", allowed_ssh_directory="operator"
    )
    with pytest.raises(CronJobValidationError, match="different Agent"):
        await service.rename_prompt_skill(moved.id, "another", "review", "check")
    await service.rename_prompt_skill(moved.id, "dev", "review", "check")
    after = service.get_job(moved.id)
    assert after.prompt == "Use $check"
    assert (after.working_project_id, after.agent_id, after.status) == (
        before.working_project_id,
        before.agent_id,
        before.status,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "expression",
    [
        "0 0 30 2 *",
        # croniter's random and hashed tokens pick other times at every parse,
        # so live scheduling, catch-up and projection would disagree.
        "R 9 * * *",
        "0 9 * * r",
        "0 9 * * mon,R(0-6)",
        "H 9 * * *",
    ],
)
async def test_impossible_cron_is_rejected_before_mutation(tmp_path, expression):
    service, _ = make_service(tmp_path, tz="Europe/Berlin")
    with pytest.raises(CronJobValidationError):
        service.parse_schedule(expression)
    with pytest.raises(CronJobValidationError):
        await service.create_job(
            agent_id="main", prompt="test", schedule_type="cron", cron_expression=expression
        )
    assert service.list_jobs() == []
    assert json.loads((tmp_path / "cron" / "jobs.json").read_text())["jobs"] == []
    job = await service.create_job(
        agent_id="main", prompt="test", schedule_type="cron", cron_expression="0 0 29 2 *"
    )
    path = tmp_path / "cron" / "jobs.json"
    before = path.read_bytes()
    with pytest.raises(CronJobValidationError):
        await service.update_job(job.id, cron_expression=expression)
    assert path.read_bytes() == before
    assert service.get_job(job.id) == job
    assert service.next_fire_at(job) is not None


@pytest.mark.asyncio
async def test_impossible_stored_cron_is_skipped_without_breaking_siblings(tmp_path, monkeypatch):
    monkeypatch.setattr(cron_timing, "_utc_now", lambda: datetime(2026, 9, 1, tzinfo=UTC))
    service, _ = make_service(tmp_path, tz="Europe/Berlin")
    job = await service.create_job(
        agent_id="main", prompt="test", schedule_type="cron", cron_expression="0 0 * * *"
    )
    path = tmp_path / "cron" / "jobs.json"
    stored = json.loads(path.read_text())
    invalid = {**stored["jobs"][0], "id": "broken", "cron_expression": "0 0 30 2 *"}
    stored["jobs"].append(invalid)
    path.write_text(json.dumps(stored))
    reloaded, _ = make_service(tmp_path, tz="Europe/Berlin")
    assert [item.id for item in reloaded.list_jobs()] == [job.id]
    assert reloaded.next_fire_at(reloaded.get_job(job.id)) is not None
    preview = reloaded.project_occurrences(
        datetime(2026, 9, 10, tzinfo=UTC), datetime(2026, 9, 11, tzinfo=UTC)
    )
    assert [item.job_id for item in preview.occurrences] == [job.id]
    assert preview.incomplete
    await reloaded.update_job(job.id, name="changed")
    assert invalid in json.loads(path.read_text())["jobs"]


@pytest.mark.asyncio
async def test_cron_service_crud_operations(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Arrange
    service, _trigger_service = make_service(tmp_path)
    run_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()

    # Act
    with caplog.at_level(logging.INFO, logger="vbot.automation.cron"):
        created = await service.create_job(
            agent_id="agent-one",
            name="Private status check",
            prompt="private cron prompt",
            schedule_type="once",
            run_at=run_at,
            actor="rpc",
        )
        listed = service.list_jobs()
        loaded = service.get_job(created.id)
        updated = await service.update_job(
            created.id,
            name="Updated status check",
            prompt="private updated prompt",
            actor="tool",
        )
        paused = await service.disable_job(created.id, actor="rpc")
        enabled = await service.enable_job(created.id, actor="rpc")
        await service.delete_job(created.id, actor="rpc")

    # Assert
    assert [job.id for job in listed] == [created.id]
    assert loaded.name == "Private status check"
    assert loaded.prompt == "private cron prompt"
    assert loaded.operator_approved
    assert type(loaded).from_dict(loaded.to_dict()).operator_approved
    assert (
        not type(loaded)
        .from_dict(
            {
                **loaded.to_dict(),
                "prompt": "Changed by an older writer",
            }
        )
        .operator_approved
    )
    assert replace(loaded, remaining_runs=0).operator_approved
    assert not replace(loaded, id="different-job").operator_approved
    inherited = replace(loaded, working_project_id=AGENT_DEFAULT_PROJECT)
    inherited.operator_approval = inherited.approval_scope()
    assert not replace(inherited, working_project_id=None).operator_approved
    assert not updated.operator_approved
    assert not paused.operator_approved
    assert enabled.operator_approved
    assert updated.name == "Updated status check"
    assert updated.prompt == "private updated prompt"
    assert paused.status == "paused"
    assert enabled.status == "active"
    assert service.list_jobs() == []
    with pytest.raises(CronJobNotFoundError, match=created.id):
        service.get_job(created.id)
    messages = [
        record.getMessage() for record in caplog.records if record.name == "vbot.automation.cron"
    ]
    assert any(message.startswith("Cron job created") for message in messages)
    assert any("fields=name,prompt" in message for message in messages)
    # Each mutation says who caused it.
    assert all("actor=" in message for message in messages)
    assert any("actor=tool" in message for message in messages)
    assert any(message.startswith("Cron job disabled") for message in messages)
    assert any(message.startswith("Cron job enabled") for message in messages)
    assert any(message.startswith("Cron job deleted") for message in messages)
    assert "private cron prompt" not in " ".join(messages)
    assert "private updated prompt" not in " ".join(messages)


@pytest.mark.asyncio
async def test_cron_no_op_update_does_not_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    service, _trigger_service = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="unchanged",
        schedule_type="cron",
        cron_expression="0 9 * * *",
    )
    caplog.clear()

    with caplog.at_level(logging.INFO, logger="vbot.automation.cron"):
        result = await service.update_job(job.id, prompt="unchanged")

    assert result.prompt == "unchanged"
    assert not [record for record in caplog.records if record.name == "vbot.automation.cron"]


_CRON = {"schedule_type": "cron", "cron_expression": "0 9 * * *"}
_IN_AN_HOUR = "in-an-hour"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("created", "changes", "outcome"),
    [
        pytest.param(
            {**_CRON, "remaining_runs": 3},
            {"schedule_type": "interval", "interval_seconds": 120},
            ("interval", 3),
            id="kept-when-omitted-on-schedule-change",
        ),
        pytest.param(
            {**_CRON, "remaining_runs": 3},
            {"remaining_runs": None},
            ("cron", None),
            id="explicit-null-makes-recurring-unlimited",
        ),
        pytest.param(
            {**_CRON, "remaining_runs": None},
            {"schedule_type": "once", "run_at": _IN_AN_HOUR},
            CronJobValidationError,
            id="switch-to-once-from-unlimited-needs-explicit-one",
        ),
        pytest.param(
            {**_CRON, "remaining_runs": 2},
            {"schedule_type": "once", "run_at": _IN_AN_HOUR},
            CronJobValidationError,
            id="switch-to-once-from-several-needs-explicit-one",
        ),
        pytest.param(
            {**_CRON, "remaining_runs": 4},
            {"schedule_type": "once", "run_at": _IN_AN_HOUR, "remaining_runs": 1},
            ("once", 1),
            id="switch-to-once-with-explicit-one",
        ),
        pytest.param(
            {**_CRON, "remaining_runs": 1},
            {"schedule_type": "once", "run_at": _IN_AN_HOUR},
            ("once", 1),
            id="switch-to-once-keeps-a-compatible-one",
        ),
        pytest.param(
            {"schedule_type": "once", "run_at": _IN_AN_HOUR},
            {"remaining_runs": None},
            CronJobValidationError,
            id="once-rejects-explicit-null",
        ),
    ],
)
async def test_update_applies_the_remaining_runs_rules(
    tmp_path: Path,
    created: dict[str, Any],
    changes: dict[str, Any],
    outcome: tuple[str, int | None] | type[Exception],
) -> None:
    in_an_hour = (datetime.now(UTC) + timedelta(hours=1)).isoformat()

    def resolved(fields: dict[str, Any]) -> dict[str, Any]:
        values = {**fields}
        if values.get("run_at") == _IN_AN_HOUR:
            values["run_at"] = in_an_hour
        if values.get("schedule_type") == "interval":
            values["interval_anchor_at"] = datetime.now(UTC).isoformat()
        return values

    service, _trigger_service = make_service(tmp_path)
    job = await service.create_job(agent_id="agent-one", prompt="Runs", **resolved(created))

    if isinstance(outcome, tuple):
        updated = await service.update_job(job.id, **resolved(changes))
        assert (updated.schedule_type, updated.remaining_runs) == outcome
    else:
        with pytest.raises(outcome):
            await service.update_job(job.id, **resolved(changes))
        assert service.get_job(job.id) == job


def test_jobs_json_is_created_on_demand(tmp_path: Path) -> None:
    # Arrange
    jobs_path = tmp_path / "cron" / "jobs.json"
    service, _trigger_service = make_service(tmp_path)
    assert not jobs_path.exists()

    # Act
    jobs = service.list_jobs()

    # Assert
    assert jobs == []
    assert jobs_path.exists()
    assert json.loads(jobs_path.read_text(encoding="utf-8")) == {"format_version": 2, "jobs": []}


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", ["completed", "missed"])
@pytest.mark.parametrize(
    "changes",
    [
        {"status": "active"},
        {"run_at": "2099-01-01T09:00:00+00:00"},
        {"schedule_type": "interval", "interval_seconds": 3600},
        {"remaining_runs": 1},
        {"name": "New name"},
        {"prompt": "New instruction"},
        {"agent_id": "agent-two"},
        {"working_project_id": "vbot"},
        {"run_overrides": {"model": "openai/checker"}},
    ],
)
async def test_terminal_jobs_cannot_be_changed_through_update(
    tmp_path: Path, terminal_status: CronJobStatus, changes: dict[str, Any]
) -> None:
    service, _trigger_service = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Historical run",
        schedule_type="once",
        run_at=(datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
    )
    terminal = await service.update_job(job.id, status=terminal_status, remaining_runs=0)
    jobs_path = tmp_path / "cron" / "jobs.json"
    saved = jobs_path.read_bytes()

    with pytest.raises(CronJobValidationError):
        await service.update_job(job.id, **changes)

    assert service.get_job(job.id) == terminal
    assert jobs_path.read_bytes() == saved
    assert service.can_fire(service.get_job(job.id)) is False
    assert await service.update_job(job.id, name=terminal.name) == terminal
    await service.delete_job(job.id)
    assert service.list_jobs() == []


@pytest.mark.asyncio
async def test_active_job_limit_prevents_unbounded_scheduler_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _trigger_service = make_service(tmp_path)
    monkeypatch.setattr(cron_module, "MAX_ACTIVE_CRON_JOBS", 1)
    first = await service.create_job(
        agent_id="agent-one",
        prompt="First",
        schedule_type="cron",
        cron_expression="0 9 * * *",
    )

    with pytest.raises(CronJobValidationError):
        await service.create_job(
            agent_id="agent-two",
            prompt="Second",
            schedule_type="cron",
            cron_expression="0 10 * * *",
        )

    monkeypatch.setattr(cron_module, "MAX_STORED_CRON_JOBS", 1)
    await service.create_job(
        agent_id="agent-one",
        name="Continue update",
        prompt="Continue",
        schedule_type="startup",
        startup_mode="once",
        system_owned=True,
    )
    # A converted catalog may already be larger than the shared capacity.
    monkeypatch.setattr(cron_module, "MAX_ACTIVE_CRON_JOBS", 0)
    assert (await service.update_job(first.id, name="Changed")).name == "Changed"


@pytest.mark.asyncio
async def test_invalid_job_is_skipped_and_preserved_when_valid_jobs_change(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    jobs_path = tmp_path / "cron" / "jobs.json"
    jobs_path.parent.mkdir(parents=True)
    valid_job = {
        "id": "job-one",
        "agent_id": "agent-one",
        "name": "Still runs",
        "prompt": "Still runs",
        "schedule_type": "cron",
        "cron_expression": "0 9 * * *",
    }
    duplicate = {**valid_job, "prompt": "Other run", "future_field": "other"}
    valid_job["future_field"] = "primary"
    invalid_jobs = [
        {"id": "broken", "schedule_type": "daily"},
        {**valid_job, "id": "bad-delivery", "delivery": {"kind": []}},
        {
            **valid_job,
            "id": "bad-time",
            "schedule_type": "once",
            "run_at": "9999-12-31T23:59-01:00",
        },
    ]
    unnamed_job = {**valid_job, "id": "unnamed"}
    del unnamed_job["name"]
    invalid_progress = [
        {**valid_job, "id": f"progress-{index}", "event_progress": progress}
        for index, progress in enumerate(
            [
                {"occurrence_ids": ["evt-occurrence"]},
                {"due_at": "2030-01-10T08:00:00+00:00", "occurrence_ids": []},
                {"due_at": "2030-01-10T08:00:00+00:00", "occurrence_ids": [3]},
            ]
        )
    ]
    jobs_path.write_text(
        json.dumps(
            {
                "format_version": 2,
                "jobs": [valid_job, *invalid_jobs, unnamed_job, *invalid_progress, duplicate],
            }
        ),
        encoding="utf-8",
    )
    service, _trigger_service = make_service(tmp_path)

    with caplog.at_level(logging.WARNING):
        loaded = service.list_jobs()
    assert service.catalog_incomplete
    assert [job.id for job in service.reference_jobs()] == ["job-one"]
    await service.create_job(
        agent_id="agent-two",
        prompt="New job",
        schedule_type="cron",
        cron_expression="0 10 * * *",
    )

    assert [job.id for job in loaded] == ["job-one"]
    assert loaded[0].status == "active"
    assert loaded[0].created_at
    assert caplog.records
    with pytest.raises(CronStorageError):
        await service.delete_job(loaded[0].id)
    persisted = json.loads(jobs_path.read_text(encoding="utf-8"))["jobs"]
    matches = [row for row in persisted if row["id"] == valid_job["id"]]
    assert (matches[0]["future_field"], matches[1]) == ("primary", duplicate)
    assert any(
        d.path == f"$.jobs[{len(persisted) - 1}].id" and d.severity == "error"
        for d in cron_module.validate_cron_jobs_file(jobs_path).diagnostics
    )
    assert all(job in persisted for job in invalid_jobs)
    assert unnamed_job in persisted
    assert all(job in persisted for job in invalid_progress)
    assert len(persisted) == 4 + len(invalid_jobs) + len(invalid_progress)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "message", "obstacle"),
    [
        pytest.param("{", "Invalid JSON", None, id="malformed"),
        pytest.param(
            json.dumps({"format_version": 3, "jobs": []}),
            "written by a newer vBot",
            None,
            id="newer-format",
        ),
        # A file that cannot be checked is not missing: it is never seeded over.
        pytest.param(
            json.dumps({"format_version": 2, "jobs": []}),
            "Cannot initialize cron storage",
            "cron",
            id="access-denied",
        ),
        pytest.param(
            json.dumps({"format_version": 2, "jobs": []}),
            "Cannot initialize cron storage",
            "automation",
            id="legacy-inputs-access-denied",
        ),
        pytest.param(
            json.dumps({"format_version": 2, "jobs": []}),
            "Cannot initialize cron storage",
            "dangling-link",
            id="legacy-bootstrap-dangling-link",
        ),
    ],
)
async def test_unreadable_jobs_file_disables_cron_without_overwriting_it(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    deny_access: Callable[[Path], None],
    content: str,
    message: str,
    obstacle: str | None,
) -> None:
    jobs_path = tmp_path / "cron" / "jobs.json"
    jobs_path.parent.mkdir(parents=True)
    jobs_path.write_text(content, encoding="utf-8")
    if obstacle == "dangling-link":
        target = tmp_path / "removed"
        target.mkdir()
        link_directory(tmp_path / "bootstrap", target)
        target.rmdir()
    elif obstacle:
        deny_access(tmp_path / obstacle)
    service, _trigger_service = make_service(tmp_path)

    with caplog.at_level(logging.ERROR):
        assert service.list_jobs() == []
    start = datetime(2030, 1, 1, tzinfo=UTC)
    preview = service.project_occurrences(start, start + timedelta(days=1))
    assert preview.incomplete and preview.incomplete_reason == "storage"
    with pytest.raises(CronStorageError, match=message):
        service.list_jobs(owner="factory")
    with pytest.raises(CronStorageError, match=message):
        service.reference_jobs()
    with pytest.raises(CronStorageError, match=message):
        await service.create_job(
            agent_id="agent-one",
            prompt="Must not overwrite",
            schedule_type="cron",
            cron_expression="0 9 * * *",
        )

    assert caplog.records
    monkeypatch.undo()
    assert jobs_path.read_text(encoding="utf-8") == content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("known_overrides", "changes"),
    [
        pytest.param({"model": "openai/checker"}, {}, id="known-and-future"),
        pytest.param({}, {}, id="future-only"),
        pytest.param(
            {"model": "openai/checker"}, {"run_overrides": {"model": None}}, id="clear-last-model"
        ),
        pytest.param(
            {"thinking_effort": "high"},
            {"run_overrides": {"thinking_effort": None}},
            id="clear-last-effort",
        ),
        pytest.param(
            {"model": "openai/checker"}, {"run_overrides": None}, id="clear-known-overrides"
        ),
    ],
)
async def test_unknown_fields_are_kept_when_jobs_are_saved(
    tmp_path: Path, known_overrides: dict[str, Any], changes: dict[str, Any]
) -> None:
    jobs_path = tmp_path / "cron" / "jobs.json"
    jobs_path.parent.mkdir(parents=True)
    progress = {
        "due_at": "2030-01-10T08:00:00+00:00",
        "occurrence_ids": ["evt-occurrence"],
        "future_progress": {"kept": True},
    }
    jobs_path.write_text(
        json.dumps(
            {
                "format_version": 2,
                "future_setting": {"kept": True},
                "jobs": [
                    {
                        "id": "job-one",
                        "agent_id": "agent-one",
                        "name": "Morning",
                        "prompt": "Morning schedule",
                        "schedule_type": "cron",
                        "cron_expression": "0 9 * * *",
                        "timezone": "Europe/Paris",
                        "event_progress": progress,
                        "run_overrides": {
                            **known_overrides,
                            "future_option": {"kept": True},
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    service, _trigger_service = make_service(tmp_path)

    loaded = service.list_jobs()
    await service.update_job("job-one", prompt="Changed schedule", **changes)

    assert [job.id for job in loaded] == ["job-one"]
    assert not hasattr(loaded[0], "timezone")
    persisted = json.loads(jobs_path.read_text(encoding="utf-8"))
    assert persisted["format_version"] == 2
    assert persisted["future_setting"] == {"kept": True}
    assert persisted["jobs"][0]["prompt"] == "Changed schedule"
    assert persisted["jobs"][0]["run_overrides"] == {
        "future_option": {"kept": True},
        **({} if changes else known_overrides),
    }
    assert persisted["jobs"][0]["timezone"] == "Europe/Paris"
    assert persisted["jobs"][0]["event_progress"] == progress


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_fails", [False, True])
async def test_a_catalog_sync_retry_keeps_the_published_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retry_fails: bool
) -> None:
    service, _ = make_service(tmp_path)
    first = await service.create_job(
        agent_id="agent-one", prompt="First", schedule_type="interval", interval_seconds=60
    )
    await service.start()
    write = cron_module.write_json_document
    flushed: list[Path] = []
    changed = Mock()
    service.add_changed_callback(changed)

    def publish(*args: Any, **kwargs: Any) -> None:
        write(*args, **kwargs)
        raise AtomicWriteSyncError("directory flush failed")

    def flush(directory: Path) -> None:
        flushed.append(directory)
        if retry_fails:
            raise OSError("still unavailable")

    try:
        with monkeypatch.context() as interrupted:
            interrupted.setattr(cron_module, "write_json_document", publish)
            interrupted.setattr(cron_module, "sync_directory", flush)
            create = service.create_job(
                agent_id="agent-one", prompt="Check", schedule_type="interval", interval_seconds=300
            )
            if retry_fails:
                with pytest.raises(CronDurabilityError) as published:
                    await create
                job = published.value.result
                assert published.value.job_id == job.id
            else:
                job = await create

        assert flushed == [tmp_path / "cron"]
        changed.assert_called_once_with()
        assert service.get_job(job.id) == make_service(tmp_path)[0].get_job(job.id) == job
        assert set(service._job_tasks) == {first.id, job.id}
        third = await service.create_job(
            agent_id="agent-one", prompt="Third", schedule_type="interval", interval_seconds=120
        )
        reopened, _ = make_service(tmp_path)
        assert {item.id for item in reopened.list_jobs()} == {first.id, job.id, third.id}
        assert reopened.list_jobs() == service.list_jobs()
    finally:
        await service.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_kind", ["webhook", "task"])
async def test_published_edits_keep_only_the_selected_trigger_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_kind: Literal["task", "webhook"]
) -> None:
    service, _ = make_service(tmp_path)
    store = secret_store(tmp_path)
    service.set_webhook_secrets(store)
    fail_cron_sync(monkeypatch, tmp_path)
    with pytest.raises(CronDurabilityError) as created:
        await service.create_job(
            agent_id="agent-one",
            prompt="Check" if first_kind == "webhook" else "",
            schedule_type=first_kind,
        )
    job = created.value.result
    first_secret = await service.webhook_secret(job.id)
    assert first_secret == store.entry(WEBHOOK_SECRETS, job.id)
    other = "task" if first_kind == "webhook" else "webhook"
    with pytest.raises(CronDurabilityError) as changed:
        await service.update_job(
            job.id, schedule_type=other, prompt="Check" if other == "webhook" else ""
        )
    reopened, _ = make_service(tmp_path)
    reopened.set_webhook_secrets(secret_store(tmp_path))
    assert changed.value.result == service.get_job(job.id) == reopened.get_job(job.id)
    assert changed.value.result.schedule_type == other
    second_secret = await reopened.webhook_secret(job.id)
    assert second_secret != first_secret and second_secret == await service.webhook_secret(job.id)
    assert store.entry(WEBHOOK_SECRETS, job.id) is None
    with pytest.raises(CronDurabilityError) as removed:
        await service.delete_job(job.id)
    assert removed.value.job_id == job.id and removed.value.result is None
    assert not store.entry_names(WEBHOOK_SECRETS)
    assert service.list_jobs() == make_service(tmp_path)[0].list_jobs() == []


@pytest.mark.asyncio
async def test_a_failed_credential_write_never_publishes_a_program_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _ = make_service(tmp_path)
    store = secret_store(tmp_path)
    service.set_webhook_secrets(store)
    first = await service.create_job(
        agent_id="agent-one", prompt="Check", schedule_type="interval", interval_seconds=60
    )
    issue = service.tasks.issue

    async def issue_then_fail(job: cron_module.CronJob) -> str:
        await issue(job)
        # Another job finishes as the Secret Store reports a directory flush error.
        await service._execution._save_jobs_after_fire(first.id)
        raise SecretStoreError("directory unavailable")

    monkeypatch.setattr(service.tasks, "issue", issue_then_fail)
    with pytest.raises(SecretStoreError):
        await service.create_job(agent_id="agent-one", name="Task", schedule_type="task")
    assert service.list_jobs() == make_service(tmp_path)[0].list_jobs() == [first]
    assert not store.entry_names(WEBHOOK_SECRETS)


@pytest.mark.asyncio
async def test_save_refuses_a_jobs_file_that_stopped_loading(tmp_path: Path) -> None:
    service, _trigger_service = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Loaded before the file broke",
        schedule_type="cron",
        cron_expression="0 9 * * *",
    )
    jobs_path = tmp_path / "cron" / "jobs.json"
    jobs_path.write_text("[]", encoding="utf-8")

    with pytest.raises(CronStorageError, match="Refusing to overwrite Cron jobs"):
        await service.update_job(job.id, prompt="Must not overwrite")

    assert jobs_path.read_text(encoding="utf-8") == "[]"
    assert service.get_job(job.id).prompt == "Loaded before the file broke"


@pytest.mark.asyncio
async def test_create_derives_name_when_none_is_given(tmp_path: Path) -> None:
    service, _trigger_service = make_service(tmp_path)

    created = await service.create_job(
        agent_id="agent-one",
        prompt="  Review   the weekly reports  ",
        schedule_type="cron",
        cron_expression="0 9 * * 1",
    )

    assert created.name == "Review the weekly reports"
    persisted = json.loads((tmp_path / "cron" / "jobs.json").read_text(encoding="utf-8"))
    assert persisted["jobs"][0]["name"] == "Review the weekly reports"


@pytest.mark.asyncio
async def test_explicit_empty_name_is_rejected(tmp_path: Path) -> None:
    service, _trigger_service = make_service(tmp_path)

    with pytest.raises(CronJobValidationError):
        await service.create_job(
            agent_id="agent-one",
            name=" ",
            prompt="Run task",
            schedule_type="cron",
            cron_expression="0 9 * * *",
        )


@pytest.mark.asyncio
async def test_cron_expression_rejects_seconds_field(tmp_path: Path) -> None:
    service, _trigger_service = make_service(tmp_path)

    with pytest.raises(CronJobValidationError):
        await service.create_job(
            agent_id="agent-one",
            prompt="Too frequent",
            schedule_type="cron",
            cron_expression="* * * * * *",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("run_at", "expected"),
    [
        pytest.param("2099-07-18T16:00", "2099-07-18T14:00:00+00:00", id="summer-time"),
        pytest.param("2099-12-18T16:00", "2099-12-18T15:00:00+00:00", id="winter-time"),
    ],
)
async def test_once_local_wall_time_is_stored_as_explicit_utc(
    tmp_path: Path, run_at: str, expected: str
) -> None:
    service, _trigger_service = make_service(tmp_path, tz="Europe/Berlin")

    created = await service.create_job(
        agent_id="agent-one", prompt="Run at local wall time", schedule_type="once", run_at=run_at
    )

    assert service.system_timezone_name() == "Europe/Berlin"
    assert created.run_at == expected
    assert service.next_fire_at(created) == expected


@pytest.mark.asyncio
async def test_timezone_change_reprojects_wall_clock_cron(tmp_path: Path) -> None:
    service, _trigger_service = make_service(tmp_path, tz="UTC")
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Morning run",
        schedule_type="cron",
        cron_expression="0 9 * * *",
    )
    reference = datetime(2026, 1, 1, 8, 30, tzinfo=UTC)

    assert service.next_fire_at(job, reference_time=reference) == "2026-01-01T09:00:00+00:00"

    service.set_timezone("Europe/Berlin")

    assert service.system_timezone_name() == "Europe/Berlin"
    assert service.next_fire_at(job, reference_time=reference) == "2026-01-02T08:00:00+00:00"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expression", "reference", "expected"),
    [
        ("30 2 * * *", "2026-10-25T01:15:00+00:00", "2026-10-26T01:30:00+00:00"),
        ("*/30 * * * *", "2026-10-25T01:15:00+00:00", "2026-10-25T02:00:00+00:00"),
        ("30 2 * * *", "2026-10-25T00:15:00+00:00", "2026-10-25T00:30:00+00:00"),
    ],
)
async def test_next_cron_fire_never_replays_elapsed_overlap(
    tmp_path: Path, expression: str, reference: str, expected: str
) -> None:
    service, _ = make_service(tmp_path, tz="Europe/Berlin")
    job = await service.create_job(
        agent_id="main", prompt="test", schedule_type="cron", cron_expression=expression
    )
    assert service.next_fire_at(job, reference_time=datetime.fromisoformat(reference)) == expected


@pytest.mark.asyncio
async def test_next_fire_keeps_local_wall_clock_across_dst_transitions(tmp_path: Path) -> None:
    service, _trigger_service = make_service(tmp_path, tz="Europe/Berlin")
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Midnight run",
        schedule_type="cron",
        cron_expression="0 0 * * *",
    )
    berlin = ZoneInfo("Europe/Berlin")

    # Spring forward: 2026-03-29 is 23 hours long, so the next local midnight is
    # 2026-03-29T22:00Z — not 23:00 local that evening, which a fixed-offset step
    # after midnight would report.
    assert (
        service.next_fire_at(job, reference_time=datetime(2026, 3, 29, tzinfo=berlin))
        == "2026-03-29T22:00:00+00:00"
    )
    # Fall back: 2026-10-25 is 25 hours long.
    assert (
        service.next_fire_at(job, reference_time=datetime(2026, 10, 25, tzinfo=berlin))
        == "2026-10-25T23:00:00+00:00"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "update"])
async def test_edits_validate_target_and_owned_session_off_the_loop(
    tmp_path: Path, operation: str
) -> None:
    # The target and Session reads block; they run on the Session pool, never on
    # the Event Loop.
    reading_threads: list[threading.Thread] = []

    def reads(result: Any) -> Mock:
        def read(*_args: Any, **_kwargs: Any) -> Any:
            reading_threads.append(threading.current_thread())
            return result

        return Mock(side_effect=read)

    async def on_the_pool(function: Any, *args: Any) -> Any:
        return await asyncio.to_thread(function, *args)

    resolver = SimpleNamespace(
        resolve_agent=reads(SimpleNamespace(id="agent-one")),
        resolve_working_project=Mock(return_value=None),
    )
    sessions = SimpleNamespace(exists=reads(False), run_async=on_the_pool)
    service, _trigger_service = make_service(tmp_path, agent_resolver=resolver, sessions=sessions)
    job = await service.create_job(
        agent_id="agent-one", prompt="Ping", schedule_type="cron", cron_expression="0 9 * * *"
    )
    resolver.resolve_agent.reset_mock()
    fields: dict[str, Any] = {"session_id": "wrong-session", "project_id": "vbot"}

    with pytest.raises(CronJobValidationError):
        if operation == "create":
            await service.create_job(
                agent_id="agent-one",
                prompt="Reuse context",
                schedule_type="cron",
                cron_expression="0 9 * * *",
                **fields,
            )
        else:
            await service.update_job(job.id, **fields)

    resolver.resolve_agent.assert_called_once_with("vbot", "agent-one", session_id="wrong-session")
    sessions.exists.assert_called_once_with(
        SessionAddress(project_id="vbot", agent_id="agent-one", session_id="wrong-session")
    )
    assert len(reading_threads) == 3
    assert threading.current_thread() not in reading_threads
    assert service.list_jobs() == [job]


@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["references", "task_credential"])
async def test_a_fire_while_an_edit_is_prepared_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during: str
) -> None:
    resolver = SimpleNamespace(
        resolve_agent=Mock(return_value=SimpleNamespace(id="agent-one")),
        resolve_working_project=Mock(return_value=None),
    )
    service, _trigger_service = make_service(tmp_path, agent_resolver=resolver)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Ping",
        schedule_type="cron",
        cron_expression="0 9 * * *",
        remaining_runs=3,
    )
    fired_at = "2026-09-30T09:00:00+00:00"

    def fire() -> None:
        stored = service._jobs[job.id]
        stored.last_fired_at, stored.remaining_runs = fired_at, 2

    async def fired_meanwhile(function: Any, *args: Any) -> Any:
        fire()
        return function(*args)

    if during == "references":
        service._sessions = cast(Any, SimpleNamespace(run_async=fired_meanwhile))
        updated = await service.update_job(job.id, prompt="Pong")
        assert updated.prompt == "Pong"
    else:
        service.set_webhook_secrets(secret_store(tmp_path))
        issue = service.tasks.issue

        async def issue_while_firing(candidate: cron_module.CronJob) -> str:
            fire()
            return await issue(candidate)

        monkeypatch.setattr(service.tasks, "issue", issue_while_firing)
        updated = await service.update_job(job.id, schedule_type="task")
        assert updated.schedule_type == "task"
    assert (updated.last_fired_at, updated.remaining_runs) == (fired_at, 2)
    assert service.list_jobs() == make_service(tmp_path)[0].list_jobs() == [updated]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [{"prompt": "Pong"}, {"remaining_runs": 5}],
    ids=["other-field", "remaining-runs"],
)
async def test_a_failed_edit_save_keeps_a_fire_recorded_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    service, _trigger_service = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Ping",
        schedule_type="cron",
        cron_expression="0 9 * * *",
        remaining_runs=3,
    )
    fired_at = "2026-09-30T09:00:00+00:00"

    save = service._save_jobs_async
    checkpoints: list[asyncio.Task[Any]] = []

    async def fire_then_fail() -> None:
        # A fire spends one run of the edited job while the edit's save fails.
        stored = service._jobs[job.id]
        assert stored.remaining_runs is not None
        stored.last_fired_at, stored.remaining_runs = fired_at, stored.remaining_runs - 1
        monkeypatch.setattr(service, "_save_jobs_async", save)
        checkpoints.append(
            asyncio.create_task(service._execution._save_jobs_after_fire(job.id), eager_start=True)
        )
        raise CronStorageError("disk full")

    monkeypatch.setattr(service, "_save_jobs_async", fire_then_fail)
    with pytest.raises(CronStorageError):
        await service.update_job(job.id, **fields)

    await asyncio.gather(*checkpoints)
    restored = service.get_job(job.id)
    assert make_service(tmp_path)[0].get_job(job.id) == restored
    assert (restored.prompt, restored.last_fired_at, restored.remaining_runs) == (
        "Ping",
        fired_at,
        2,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize(
    ("resolver_error", "expected_error", "resolver_base"),
    [
        (
            ResolutionAgentNotFoundError("agent 'ghost' is not on project 'vbot' team"),
            CronTargetAgentNotFoundError,
            ResolutionAgentNotFoundError,
        ),
        (
            ResolutionProjectNotFoundError("Project not found: vbot"),
            CronTargetProjectNotFoundError,
            ResolutionProjectNotFoundError,
        ),
    ],
)
async def test_missing_target_is_a_cron_validation_and_resolver_not_found_error(
    tmp_path: Path,
    operation: str,
    resolver_error: AgentResolutionError,
    expected_error: type[CronJobValidationError],
    resolver_base: type[AgentResolutionError],
) -> None:
    # Cron's own catchers see a validation error; RPC accessors see the precise
    # resolver not-found error and report agent_not_found / project_not_found.
    resolver = SimpleNamespace(
        resolve_agent=Mock(return_value=SimpleNamespace(id="ghost")),
        resolve_working_project=Mock(return_value=None),
    )
    service, _trigger_service = make_service(tmp_path, agent_resolver=resolver)
    job = await service.create_job(
        agent_id="ghost", prompt="Ping", schedule_type="cron", cron_expression="0 9 * * *"
    )
    resolver.resolve_agent.side_effect = resolver_error

    with pytest.raises(expected_error) as raised:
        if operation == "create":
            await service.create_job(
                agent_id="ghost",
                prompt="Ping",
                schedule_type="cron",
                cron_expression="0 9 * * *",
                project_id="vbot",
            )
        else:
            await service.update_job(job.id, project_id="vbot")

    assert isinstance(raised.value, CronJobValidationError)
    assert isinstance(raised.value, resolver_base)
    assert raised.value.__cause__ is resolver_error
    assert [stored.id for stored in service.list_jobs()] == [job.id]
    assert service.list_jobs()[0].project_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "update"])
async def test_target_that_cannot_run_keeps_the_resolver_reason(
    tmp_path: Path, operation: str
) -> None:
    # An existing target without a usable Model must not be reported as missing.
    reason = "agent 'stranded' has no usable model"
    resolver = SimpleNamespace(
        resolve_agent=Mock(return_value=SimpleNamespace(id="stranded")),
        resolve_working_project=Mock(return_value=None),
    )
    service, _trigger_service = make_service(tmp_path, agent_resolver=resolver)
    job = await service.create_job(
        agent_id="stranded", prompt="Ping", schedule_type="cron", cron_expression="0 9 * * *"
    )
    resolver.resolve_agent.side_effect = AgentResolutionError(reason)

    with pytest.raises(CronJobValidationError) as raised:
        if operation == "create":
            await service.create_job(
                agent_id="stranded",
                prompt="Ping",
                schedule_type="cron",
                cron_expression="0 9 * * *",
                project_id="vbot",
            )
        else:
            await service.update_job(job.id, project_id="vbot")

    assert isinstance(raised.value, CronTargetUnavailableError)
    assert not isinstance(
        raised.value, (ResolutionAgentNotFoundError, ResolutionProjectNotFoundError)
    )
    assert reason in str(raised.value)
    assert "stranded@vbot" in str(raised.value)


@pytest.mark.asyncio
async def test_project_id_defaults_to_none_and_round_trips(tmp_path: Path) -> None:
    service, _trigger_service = make_service(tmp_path)
    fields: dict[str, Any] = {"agent_id": "builder", "prompt": "Prompt", "schedule_type": "cron"}
    bare = await service.create_job(**fields, cron_expression="* * * * *")
    blank = await service.create_job(**fields, cron_expression="* * * * *", project_id="   ")
    scoped = await service.create_job(**fields, cron_expression="* * * * *", project_id="vbot")

    # A blank project id means no project.
    assert [job.project_id for job in (bare, blank, scoped)] == [None, None, "vbot"]
    reloaded_service, _ = make_service(tmp_path)
    reloaded = {job.id: job.project_id for job in reloaded_service.list_jobs()}
    assert reloaded == {bare.id: None, blank.id: None, scoped.id: "vbot"}


@pytest.mark.asyncio
async def test_execution_choices_round_trip_and_override_edits_preserve_other_settings(
    tmp_path: Path,
) -> None:
    service, _ = make_service(tmp_path)
    fields: dict[str, Any] = {"agent_id": "builder", "prompt": "Check", **_CRON}
    legacy = await service.create_job(**fields)
    workspace = await service.create_job(**fields, working_project_id=None)
    project = await service.create_job(
        **fields,
        working_project_id="vbot",
        run_overrides=AgentOverrides(model="openai/checker", thinking_effort="low"),
        permission_rules={"write": "scratch"},
    )
    rules = permission_rules_to_dict(normalize_permission_rules({"write": "scratch"}))
    with pytest.raises(CronJobValidationError, match="permission_rules"):
        await service.create_job(**fields, permission_rules={"write": "everywhere"})
    assert legacy.to_dict()["working_project_id"] is None
    # Simulate a pre-feature document: absence remains legacy after unrelated edits.
    legacy_path = tmp_path / "cron/jobs.json"
    legacy_data = json.loads(legacy_path.read_text())
    next(item for item in legacy_data["jobs"] if item["id"] == legacy.id).pop("working_project_id")
    legacy_path.write_text(json.dumps(legacy_data))
    assert workspace.to_dict()["working_project_id"] is None
    assert service.references_project(project, "vbot")
    reloaded, _ = make_service(tmp_path)
    await reloaded.update_job(legacy.id, name="Legacy remains compatible")
    await reloaded.update_job(project.id, run_overrides={"thinking_effort": "high"})
    assert reloaded.get_job(legacy.id).working_project_id is AGENT_DEFAULT_PROJECT
    assert reloaded.get_job(workspace.id).working_project_id is None
    current = reloaded.get_job(project.id)
    assert current.working_project_id == "vbot"
    assert current.run_overrides == AgentOverrides(model="openai/checker", thinking_effort="high")
    # The job's own rules survive the reload and the Model edit, and ride with each Run.
    assert current.permission_rules == rules
    assert current.run_settings() == AgentOverrides(
        model="openai/checker", thinking_effort="high", permission_rules=rules
    )
    current = await reloaded.update_job(project.id, run_overrides={"thinking_effort": None})
    assert current.run_overrides == AgentOverrides(model="openai/checker")
    current = await reloaded.update_job(project.id, run_overrides=None, permission_rules=None)
    assert current.run_overrides is None
    assert current.run_settings() is None
    assert "run_overrides" not in current.to_dict()
    assert "permission_rules" not in current.to_dict()
    assert "run_overrides" not in next(
        item
        for item in json.loads((tmp_path / "cron/jobs.json").read_text())["jobs"]
        if item["id"] == project.id
    )


@pytest.mark.asyncio
async def test_pin_derives_its_project_and_refuses_conflicting_explicit_context(
    tmp_path: Path,
) -> None:
    async def read(function: Any, *args: Any) -> Any:
        return function(*args)

    resolver = SimpleNamespace(
        resolve_agent=Mock(return_value=SimpleNamespace(id="builder")),
        resolve_working_project=Mock(
            side_effect=lambda _project, _agent, *, session_id, requested: (
                "pinned"
                if session_id
                else "current-default"
                if requested is AGENT_DEFAULT_PROJECT
                else requested
            )
        ),
    )
    sessions = SimpleNamespace(
        exists=lambda _address: True,
        working_project=lambda _address: SimpleNamespace(project_id="pinned"),
        run_async=read,
    )
    service, _ = make_service(tmp_path, agent_resolver=resolver, sessions=sessions)
    job = await service.create_job(
        agent_id="builder",
        prompt="Check",
        working_project_id="fresh",
        schedule_type="cron",
        cron_expression="0 9 * * *",
    )
    pinned = await service.update_job(job.id, session_id="session-1")
    assert pinned.working_project_id is AGENT_DEFAULT_PROJECT
    assert service.references_project(pinned, "pinned")
    assert not service.references_project(pinned, "fresh")
    with pytest.raises(CronJobValidationError):
        await service.update_job(job.id, working_project_id="other")
    assert service.get_job(job.id) == pinned
    await service.update_job(job.id, run_overrides={"model": "openai/checker"})
    resolver.resolve_agent.assert_called_with(
        None,
        "builder",
        session_id="session-1",
        run_overrides=AgentOverrides(model="openai/checker"),
    )
    scoped = await service.update_job(job.id, session_id=None, project_id="team")
    assert scoped.working_project_id is AGENT_DEFAULT_PROJECT
    with pytest.raises(CronJobValidationError):
        await service.update_job(job.id, working_project_id=None)
    restored = await service.update_job(job.id, project_id=None)
    assert restored.working_project_id == "current-default"
    await service.update_job(job.id, session_id="session-1")
    unpinned = await service.update_job(job.id, session_id=None)
    assert unpinned.working_project_id == "current-default"


@pytest.mark.asyncio
async def test_a_new_jobs_omitted_project_captures_the_current_default(tmp_path: Path) -> None:
    default = "initial"

    def project(_scope: Any, _agent: Any, *, requested: Any, session_id: Any) -> str | None:
        return default if requested is AGENT_DEFAULT_PROJECT else requested

    resolver = SimpleNamespace(
        resolve_agent=Mock(return_value=SimpleNamespace(id="builder")),
        resolve_working_project=project,
    )
    service, _ = make_service(tmp_path, agent_resolver=resolver)
    job = await service.create_job(
        agent_id="builder", prompt="Check", schedule_type="cron", cron_expression="0 9 * * *"
    )
    default = "changed"
    updated = await service.update_job(job.id, name="Same context")
    assert updated.working_project_id == "initial"
    assert service.references_project(updated, "initial")
    assert not service.references_project(updated, "changed")
    reloaded, _ = make_service(tmp_path)
    assert reloaded.get_job(job.id).working_project_id == "initial"
    retargeted = await service.update_job(job.id, agent_id="another")
    assert retargeted.working_project_id == "changed"


_CHAT = CronDelivery(kind="chat", channel_id="tg-main", platform_target="chat-42")


@pytest.mark.asyncio
async def test_delivery_and_last_answer_round_trip_and_stay_absent_when_unset(
    tmp_path: Path,
) -> None:
    service, _trigger_service = make_service(tmp_path)
    service.set_chat_delivery(FakeChats())
    fields: dict[str, Any] = {
        "agent_id": "agent-one",
        "prompt": "Prompt",
        "schedule_type": "cron",
        "cron_expression": "0 9 * * *",
    }
    bare = await service.create_job(**fields, delivery=CronDelivery(kind="none"))
    app = await service.create_job(**fields, delivery=CronDelivery(kind="app"))
    chat = await service.create_job(**fields, delivery=_CHAT)
    jobs_path = tmp_path / "cron" / "jobs.json"
    document = json.loads(jobs_path.read_text(encoding="utf-8"))
    answer = {"text": "Two new posts.", "at": "2030-01-10T08:00:00+00:00", "run_id": "run-1"}
    document["jobs"][2].update(last_result=answer, last_run_silent=True)
    jobs_path.write_text(json.dumps(document), encoding="utf-8")

    reloaded = {job.id: job for job in make_service(tmp_path)[0].list_jobs()}

    # A job without delivery or answer keeps the format earlier versions wrote.
    assert {"delivery", "last_result", "last_run_silent"}.isdisjoint(document["jobs"][0])
    assert [reloaded[job.id].delivery for job in (bare, app, chat)] == [
        None,
        CronDelivery(kind="app"),
        replace(_CHAT, platform="telegram"),
    ]
    last_result = reloaded[chat.id].last_result
    assert last_result is not None and last_result.to_dict() == answer
    assert reloaded[chat.id].last_run_silent is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chats", "fields", "reason"),
    [
        pytest.param(None, {}, "Channels are not running", id="channels-not-running"),
        pytest.param(
            FakeChats(owners={}), {}, "delivery Channel tg-main is not available", id="no-channel"
        ),
        pytest.param(
            FakeChats(owners={"tg-main": "agent-two"}),
            {},
            "belongs to Agent agent-two",
            id="another-agents-channel",
        ),
        pytest.param(FakeChats(), {"project_id": "vbot"}, "Project Agent", id="project-agent"),
    ],
)
async def test_a_chat_delivery_needs_a_channel_of_the_jobs_identity_agent(
    tmp_path: Path, chats: FakeChats | None, fields: dict[str, Any], reason: str
) -> None:
    service, _trigger_service = make_service(tmp_path)
    service.set_chat_delivery(chats)

    with pytest.raises(CronJobValidationError, match=reason):
        await service.create_job(
            agent_id="agent-one",
            prompt="Prompt",
            schedule_type="cron",
            cron_expression="0 9 * * *",
            delivery=_CHAT,
            **fields,
        )

    assert service.list_jobs() == []


@pytest.mark.asyncio
async def test_only_edits_of_the_delivery_or_agent_check_the_chat_again(tmp_path: Path) -> None:
    service, _trigger_service = make_service(tmp_path)
    chats = FakeChats()
    service.set_chat_delivery(chats)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Prompt",
        schedule_type="cron",
        cron_expression="0 9 * * *",
        delivery=_CHAT,
    )
    chats.owners.clear()

    # The Channel was deleted; pausing the job still works.
    paused = await service.update_job(job.id, status="paused")
    with pytest.raises(CronJobValidationError, match="not available"):
        await service.update_job(job.id, agent_id="agent-two")
    with pytest.raises(CronJobValidationError, match="not available"):
        await service.update_job(
            job.id,
            delivery=CronDelivery(
                kind="chat", channel_id="tg-main", platform_target="chat-42", thread_id="7"
            ),
        )
    moved = await service.update_job(job.id, delivery=CronDelivery(kind="app"))

    assert paused.status == "paused"
    assert moved.delivery == CronDelivery(kind="app")


@pytest.mark.asyncio
async def test_sleep_until_utc_returns_immediately_for_past_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    naps: list[float] = []

    async def record_sleep(delay_seconds: float) -> None:
        naps.append(delay_seconds)

    monkeypatch.setattr(cron_timing, "_sleep", record_sleep)

    # Act
    await cron_timing._sleep_until_utc(datetime.now(UTC) - timedelta(seconds=1))

    # Assert
    assert naps == []


@pytest.mark.parametrize(
    ("schedule", "expected_type"),
    [
        ("2026-07-28T15:00:00+02:00", "once"),
        ("in 30m", "once"),
        ("every 2h", "interval"),
        ("0 9 * * 1-5", "cron"),
    ],
)
def test_parse_schedule_accepts_only_the_supported_forms(
    tmp_path: Path,
    schedule: str,
    expected_type: str,
) -> None:
    service, _trigger_service = make_service(tmp_path)

    parsed = service.parse_schedule(
        schedule,
        reference_time=datetime(2026, 7, 28, 12, 0, tzinfo=UTC),
    )

    assert parsed.schedule_type == expected_type
    if schedule == "in 30m":
        assert parsed.run_at == "2026-07-28T12:30:00+00:00"
    if schedule == "every 2h":
        assert parsed.interval_seconds == 7200
        assert parsed.interval_anchor_at == "2026-07-28T12:00:00+00:00"


@pytest.mark.parametrize(
    "schedule",
    ["2026-07-28", "every 5s", "* * * * * *", "30m", f"every {'1' * 4_301}m"],
    ids=[
        "date-without-time",
        "seconds-interval",
        "six-field-cron",
        "duration-without-in",
        "too-many-duration-digits",
    ],
)
def test_parse_schedule_rejects_ambiguous_or_unsupported_forms(
    tmp_path: Path,
    schedule: str,
) -> None:
    service, _trigger_service = make_service(tmp_path)

    with pytest.raises(CronJobValidationError):
        service.parse_schedule(schedule)


@pytest.mark.asyncio
async def test_unnamed_job_uses_stable_first_prompt_line(tmp_path: Path) -> None:
    service, _trigger_service = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="\n## Daily status\nInclude blockers and next steps.",
        schedule_type="cron",
        cron_expression="0 9 * * *",
    )

    updated = await service.update_job(job.id, prompt="A completely different prompt")

    assert job.name == "Daily status"
    assert updated.name == "Daily status"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reference_hour", "expected_next_hour", "owed_hour", "earlier_missed"),
    [(7, 10, None, 0), (8, 10, None, 0), (9, 10, None, 0), (10, 12, 10, 0), (13, 14, 12, 1)],
)
async def test_interval_next_fire_uses_persisted_anchor_and_skips_missed_ticks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reference_hour: int,
    expected_next_hour: int,
    owed_hour: int | None,
    earlier_missed: int,
) -> None:
    created = datetime(2026, 7, 28, 7, tzinfo=UTC)
    monkeypatch.setattr(cron_timing, "_utc_now", lambda: created)
    service, _trigger_service = make_service(tmp_path, tz="UTC")
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Check status",
        schedule_type="interval",
        interval_seconds=7200,
        interval_anchor_at="2026-07-28T08:00:00+00:00",
    )

    reference = created.replace(hour=reference_hour)
    monkeypatch.setattr(cron_timing, "_utc_now", lambda: reference)
    # A name edit can repeat the existing interval without rearming it.
    job = await service.update_job(
        job.id, name="Renamed", schedule_type="interval", interval_seconds=7200
    )
    next_fire_at = service.next_fire_at(job, reference_time=reference)

    assert next_fire_at == created.replace(hour=expected_next_hour).isoformat()
    assert service.format_schedule(job) == "every 2h"
    owed = cron_schedule.owed_fire(ZoneInfo("UTC"), reference, job)
    if owed_hour is None:
        assert owed is None
    else:
        assert owed is not None
        assert owed.due_at == created.replace(hour=owed_hour)
        assert owed.earlier_missed == earlier_missed
        if earlier_missed:
            assert owed.first_due_at == created.replace(hour=10)
    # Calendar projection and live scheduling share the same first interval.
    projected = service.project_occurrences(created, created.replace(hour=13)).occurrences
    assert [item.fire_at_utc for item in projected] == [
        created.replace(hour=10),
        created.replace(hour=12),
    ]


@pytest.mark.asyncio
async def test_old_interval_anchor_keeps_microsecond_boundaries(tmp_path, monkeypatch):
    created = datetime(2026, 7, 28, 7, tzinfo=UTC)
    monkeypatch.setattr(cron_timing, "_utc_now", lambda: created)
    service, _ = make_service(tmp_path, tz="UTC")
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Interval",
        schedule_type="interval",
        interval_anchor_at="1000-01-01T00:00:00+00:00",
        interval_seconds=7200,
    )
    noon = created.replace(hour=12)
    reference = noon - timedelta(microseconds=1)
    assert service.next_fire_at(job, reference_time=reference) == noon.isoformat()
    owed = cron_schedule.owed_fire(ZoneInfo("UTC"), reference, job)
    assert owed is not None and owed.due_at == noon - timedelta(hours=2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "pause", "extra_runs", "expected_status"),
    [
        ("failed", False, 0, "failed"),
        ("success", True, 0, "completed"),
        ("failed", True, 0, "failed"),
        ("cancelled", True, 0, "failed"),
        ("success", True, 2, "paused"),
    ],
)
async def test_final_run_settles_even_when_paused_after_admission(
    tmp_path: Path, outcome: str, pause: bool, extra_runs: int, expected_status: str
) -> None:
    service, trigger_service = make_service(tmp_path)
    job = await service.create_job(
        agent_id="agent-one",
        prompt="Finite check",
        schedule_type="interval",
        interval_seconds=3600,
        remaining_runs=1,
    )

    async def finish() -> str:
        assert service.get_job(job.id).remaining_runs == 0
        if pause:
            await service.disable_job(job.id)
        if extra_runs:
            await service.update_job(job.id, remaining_runs=extra_runs)
        if outcome == "failed":
            raise RuntimeError("run failed")
        if outcome == "cancelled":
            raise RunCancelledError("Run cancelled")
        return "Done"

    trigger_service.trigger_run.return_value = SimpleNamespace(id="run-one", wait=finish)
    result = await service._execution._trigger_job_run(job)
    assert result.succeeded is (outcome == "success")

    updated = service.get_job(job.id)
    assert updated.remaining_runs == extra_runs
    assert (updated.status, updated.last_outcome) == (expected_status, outcome)
    assert updated.last_run_id == "run-one"
    if expected_status == "failed":
        assert (await service.enable_job(job.id)).remaining_runs == 1
    elif expected_status == "completed":
        with pytest.raises(CronJobValidationError):
            await service.enable_job(job.id)


@pytest.mark.asyncio
async def test_sleep_until_utc_realigns_after_wall_clock_jump(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange: the wall clock jumps past the target after the first bounded nap
    # (e.g. NTP correcting a freshly booted Pi), so the wait must end at the
    # next recheck instead of sleeping out the original full delay.
    start = datetime.now(UTC)
    target = start + timedelta(minutes=10)
    clock = iter([start, target + timedelta(seconds=1)])
    monkeypatch.setattr(cron_timing, "_utc_now", lambda: next(clock))
    naps: list[float] = []

    async def record_sleep(delay_seconds: float) -> None:
        naps.append(delay_seconds)

    monkeypatch.setattr(cron_timing, "_sleep", record_sleep)

    # Act
    await cron_timing._sleep_until_utc(target)

    # Assert
    assert naps == [cron_timing._WALL_CLOCK_RECHECK_SECONDS]


@pytest.mark.asyncio
async def test_short_ids_skip_collisions_after_reload(tmp_path, monkeypatch):
    from core.utils import ids

    values = iter((1, 1, 2))
    monkeypatch.setattr(ids.secrets, "randbits", lambda _bits: next(values))
    service, _ = make_service(tmp_path)
    first = await service.create_job(
        agent_id="agent", prompt="first", schedule_type="interval", interval_seconds=60
    )
    reloaded, _ = make_service(tmp_path)
    second = await reloaded.create_job(
        agent_id="agent", prompt="second", schedule_type="interval", interval_seconds=60
    )
    assert first.id == "cron_000000000001"
    assert second.id == "cron_000000000002"
    assert reloaded.get_job(first.id).prompt == "first"
