"""Offline replacement of the three automation catalogs, including retry after interruption."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

from core.automation.conversion import convert_automation_documents
from core.automation.cron import CronService, CronStorageError
from core.secrets import WEBHOOK_SECRETS
from tests.core.automation.cron_test_support import secret_store


def _write(root: Path, name: str, **fields: Any) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"format_version": 1, **fields}), encoding="utf8")
    return path


@pytest.mark.asyncio
async def test_migrated_jobs_keep_their_credentials_and_startup_receipts(tmp_path, monkeypatch):
    catalog = _write(tmp_path, "cron/jobs.json", jobs=[], future_field=42)
    inputs = _write(
        tmp_path,
        "automation/inputs.json",
        inputs=[
            {
                "id": "old-input",
                "name": "Build",
                "enabled": False,
                "agent_id": "main",
                "future_input_setting": 42,
            }
        ],
    )
    startup = _write(
        tmp_path,
        "bootstrap/jobs.json",
        jobs=[
            {
                "id": "old-startup",
                "agent_id": "main",
                "name": "Resume",
                "prompt": "Resume",
                "mode": "once",
                "session_id": "session",
                "last_work_id": "work",
                "armed_after_startup_id": "before",
                "last_run_id": "run",
                "last_session_id": "session",
                "last_started_startup_id": "after",
                "future_options": [{"retry": True}],
            }
        ],
    )
    receipts = tmp_path / "runtime/update-continuations"
    receipts.mkdir(parents=True)
    (receipts / "update-id.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "operation_id": "update-id",
                "ticket_id": "ticket",
                "bootstrap_job_id": "old-startup",
            }
        ),
        encoding="utf8",
    )
    store = secret_store(tmp_path)
    store.set_entry(WEBHOOK_SECRETS, "old-input", "old-secret")
    service = CronService(cast(Any, None), tmp_path)
    with pytest.raises(CronStorageError, match="convert"):
        service.get_job("old-input")
    original = Path.unlink

    def interrupt(path, **kwargs):
        if path == startup:
            raise OSError("interrupted after publication")
        return original(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            convert_automation_documents(tmp_path)
    assert not inputs.exists() and startup.exists()
    published = catalog.read_bytes()
    modified = json.loads(published)
    modified["jobs"][-1]["future_options"][0]["retry"] = 1
    catalog.write_text(json.dumps(modified), encoding="utf8")
    with pytest.raises(ValueError, match="already exists"):
        convert_automation_documents(tmp_path)
    assert startup.exists() and json.loads(catalog.read_bytes()) == modified
    catalog.write_bytes(published)
    assert convert_automation_documents(tmp_path)
    assert not convert_automation_documents(tmp_path)
    reopened = CronService(cast(Any, None), tmp_path)
    reopened.set_webhook_secrets(store)
    assert [job.id for job in reopened.list_jobs()] == ["old-input"]
    assert await reopened.webhook_secret("old-input") == "old-secret"
    assert reopened.get_job("old-input").status == "paused"
    resumed = next(job for job in reopened.reference_jobs() if job.id == "old-startup")
    assert (resumed.last_work_id, resumed.last_run_id, resumed.last_session_id) == (
        "work",
        "run",
        "session",
    )
    assert resumed.session_rule == "pinned" and resumed.system_owned
    config = json.loads(catalog.read_text(encoding="utf8"))
    assert config["future_field"] == 42
    assert config["jobs"][0]["future_input_setting"] == 42
    assert not startup.exists()


@pytest.mark.parametrize(
    "conflict",
    ["already exists", "format_version", "Duplicate JSON key", "conflicting catalog field"],
)
def test_conflicting_catalogs_remain_untouched(tmp_path, conflict):
    old = {"id": "same-id", "name": "Configured", "agent_id": "main"}
    catalog = _write(tmp_path, "cron/jobs.json", jobs=[old])
    if conflict == "format_version":
        catalog.write_text('{"format_version":99,"format_version":1,"jobs":[]}', encoding="utf8")
    source = _write(tmp_path, "automation/inputs.json", inputs=[old])
    if conflict == "conflicting catalog field":
        catalog = _write(tmp_path, "cron/jobs.json", jobs=[], future={"values": [False]})
        source = _write(tmp_path, "automation/inputs.json", inputs=[], future={"values": [0]})
    if conflict == "Duplicate JSON key":
        source.write_text(
            '{"format_version":1,"inputs":[{"id":"one","id":"two"}]}', encoding="utf8"
        )
    before = [path.read_bytes() for path in (catalog, source)]
    with pytest.raises(ValueError, match=conflict):
        convert_automation_documents(tmp_path)
    assert [path.read_bytes() for path in (catalog, source)] == before


def test_missing_update_receipts_keep_exact_internal_continuations_hidden(tmp_path):
    from core.tools.update_handoff import UPDATE_CONTINUATION_PROMPT

    row = {
        "id": "pending",
        "name": "Update continuation update_42",
        "agent_id": "main",
        "mode": "once",
        "session_id": "origin",
        "armed_after_startup_id": "before",
        "prompt": UPDATE_CONTINUATION_PROMPT.format(operation_id="update_42"),
    }
    _write(
        tmp_path,
        "bootstrap/jobs.json",
        jobs=[
            row,
            {**row, "id": "user", "prompt": "Check status of update_42"},
            {**row, "id": "other", "name": "Update continuation other"},
        ],
    )
    assert convert_automation_documents(tmp_path)
    service = CronService(cast(Any, None), tmp_path)
    assert {job.id for job in service.list_jobs()} == {"user", "other"}
    assert {job.id for job in service.reference_jobs() if job.system_owned} == {"pending"}


@pytest.mark.asyncio
async def test_existing_schedule_keeps_its_authorized_ssh_project(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from core.computers.ssh import SshDirectory
    from core.projects import ProjectStore

    directory = SshDirectory("build-host", "/repo")
    ProjectStore(tmp_path).create("build", "Build", "/repo", ssh_directory=directory, sources=[])
    retained = {"id": "invalid", "agent_id": "main", "working_project_id": "build"}
    catalog = _write(
        tmp_path,
        "cron/jobs.json",
        jobs=[
            {
                "id": "existing",
                "agent_id": "main",
                "name": "Check",
                "prompt": "Check the build",
                "working_project_id": "build",
                "schedule_type": "interval",
                "interval_seconds": 60,
                "created_at": "2026-11-30T00:00:00+00:00",
                "interval_anchor_at": "2026-11-30T00:00:00+00:00",
            },
            retained,
        ],
    )
    assert convert_automation_documents(tmp_path)
    assert json.loads(catalog.read_text(encoding="utf8"))["jobs"][1] == retained
    trigger = AsyncMock()
    service = CronService(
        cast(Any, SimpleNamespace(trigger_run=trigger)), tmp_path, ssh_target=lambda job: None
    )
    [job] = service.list_jobs()
    assert job.id == "existing"
    assert job.ssh_target == directory
    # The registered Project now points at the local server instead of the authorized host.
    assert not (await service._execution._trigger_job_run(job)).admitted
    trigger.assert_not_called()
    await service.aclose()
