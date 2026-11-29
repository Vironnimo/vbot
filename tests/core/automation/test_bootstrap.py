"""Tests for persistent startup-triggered Bootstrap Runs."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, override

import pytest

from core.automation import bootstrap as bootstrap_module
from core.automation.bootstrap import (
    BootstrapJobValidationError,
    BootstrapService,
    BootstrapStorageError,
    validate_bootstrap_jobs_data,
)
from core.chat import ChatMessage
from core.computers.ssh import SshDirectory
from core.database import DatabaseUnavailableError
from core.projects import AgentResolver
from core.projects.projects import SshProjectAccessError
from core.runs import Run, RunKind, RunStatus
from core.sessions import ChatSession, ChatSessionManager
from core.utils.ids import new_id
from core.utils.ssh_authority import ssh_work_authority, ssh_work_scope
from tests.core.sessions.history_fixtures import complete_run

pytestmark = pytest.mark.usefixtures("current_format_data_directory")


class StubRun:
    def __init__(
        self,
        run_id: str,
        session_id: str,
        *,
        error: Exception | None = None,
        release: asyncio.Event | None = None,
    ) -> None:
        self.id = run_id
        self.session_id = session_id
        self.status = RunStatus.RUNNING
        self._error = error
        self._release = release

    async def wait(self) -> None:
        if self._release is not None:
            await self._release.wait()
        if self._error is not None:
            self.status = RunStatus.FAILED
            raise self._error
        self.status = RunStatus.COMPLETED


class StubTriggerService:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.runs: list[StubRun] = []

    async def trigger_run(self, agent_id: str, prompt: str, **kwargs: Any) -> StubRun:
        self.calls.append({"agent_id": agent_id, "prompt": prompt, **kwargs})
        run = (
            self.runs.pop(0)
            if self.runs
            else StubRun(
                f"run-{len(self.calls)}", kwargs.get("session_id") or f"session-{len(self.calls)}"
            )
        )
        return run


def make_service(trigger: StubTriggerService, data_root: Path, startup_id: str) -> BootstrapService:
    return BootstrapService(cast(Any, trigger), data_root, startup_id=startup_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["agent-default", "project", "existing-session"])
async def test_bootstrap_starts_only_on_its_authorized_directory(tmp_path, kind, monkeypatch):
    remote = SshDirectory("builder", "/project")
    binding = SimpleNamespace(ssh_directory=remote, project_id=None)
    agents = SimpleNamespace(get_raw=lambda _id: SimpleNamespace(root_project_id="repo"))
    projects = SimpleNamespace(get=lambda _id: binding)
    sessions = SimpleNamespace(working_project=lambda _address: binding)
    resolver = AgentResolver(
        cast(Any, agents), cast(Any, projects), cast(Any, None), dict, sessions=cast(Any, sessions)
    )
    monkeypatch.setattr(resolver, "resolve_agent", lambda *_args: object())
    scopes = []

    class Trigger(StubTriggerService):
        @override
        async def trigger_run(self, agent_id, prompt, **kwargs):
            scopes.append(ssh_work_authority())
            return await super().trigger_run(agent_id, prompt, **kwargs)

    def service(startup):
        return BootstrapService(
            cast(Any, Trigger()), tmp_path, startup_id=startup, agent_resolver=resolver
        )

    creator = service("setup")
    fields = {
        "agent_id": "dev",
        "prompt": "Review",
        "mode": "always",
        "project_id": "repo" if kind == "project" else None,
        "session_id": "pinned" if kind == "existing-session" else None,
    }
    with ssh_work_scope(False), pytest.raises(SshProjectAccessError):
        creator.create_job(**fields)
    accepted = creator.create_job(**fields)
    creator.disable_job(accepted.id)
    with ssh_work_scope(False):
        for mutate in (
            lambda: creator.update_job(accepted.id, prompt="Changed"),
            lambda: creator.enable_job(accepted.id),
        ):
            with pytest.raises(SshProjectAccessError):
                mutate()
    creator.enable_job(accepted.id)
    first = service("first")
    first.activate()
    await first.wait_until_idle()
    assert scopes == [remote]
    binding.ssh_directory = SshDirectory("builder", "/different")
    second = service("second")
    second.activate()
    await second.wait_until_idle()
    assert scopes == [remote]
    assert second.get_job(accepted.id).last_outcome == "failed"
    # Pre-upgrade remote jobs have no authorization until an operator re-arms them.
    path = tmp_path / "bootstrap" / "jobs.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["jobs"][0].pop("ssh_target")
    path.write_text(json.dumps(document), encoding="utf-8")
    third = service("third")
    third.activate()
    await third.wait_until_idle()
    assert scopes == [remote]
    third.enable_job(accepted.id)
    fourth = service("fourth")
    fourth.activate()
    await fourth.wait_until_idle()
    assert scopes == [remote, binding.ssh_directory]


def test_change_subscriptions_observe_only_committed_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = make_service(StubTriggerService(), tmp_path, "startup-one")
    observed: list[list[dict[str, Any]]] = []

    def record() -> None:
        observed.append([job.to_dict() for job in service.list_jobs()])

    def broken_callback() -> None:
        raise RuntimeError("Observer failure must not fail a committed change")

    unsubscribe = service.add_changed_callback(record)
    remove_broken = service.add_changed_callback(broken_callback)
    job = service.create_job(agent_id="main", prompt="Startup work", mode="once")
    assert observed[-1] == [job.to_dict()]
    remove_broken()

    service.update_job(job.id, prompt="Changed work")
    assert observed[-1][0]["prompt"] == "Changed work"
    service.update_job(job.id, prompt="Changed work")
    assert len(observed) == 2
    service.disable_job(job.id)
    assert observed[-1][0]["status"] == "paused"
    service.enable_job(job.id)
    assert observed[-1][0]["status"] == "active"
    service.retarget_agent(job.id, "other")
    assert observed[-1][0]["agent_id"] == "other"
    service.rename_prompt_skill(job.id, "Renamed Skill")
    assert observed[-1][0]["prompt"] == "Renamed Skill"

    def failed_write(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("Storage unavailable")

    with monkeypatch.context() as failed:
        failed.setattr(bootstrap_module, "write_json_document", failed_write)
        with pytest.raises(BootstrapStorageError):
            service.update_job(job.id, prompt="Not committed")
    assert len(observed) == 6
    assert service.get_job(job.id).prompt == "Renamed Skill"
    service.delete_job(job.id)
    assert observed[-1] == []
    assert len(observed) == 7
    unsubscribe()
    unsubscribe()
    service.create_job(agent_id="main", prompt="After unsubscribe", mode="once")
    assert len(observed) == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_save", [None, "run_references", "terminal"])
async def test_once_job_arms_for_next_startup_and_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_save: str | None
) -> None:
    first_trigger = StubTriggerService()
    first = make_service(first_trigger, tmp_path, "startup-one")
    created = first.create_job(
        agent_id="main",
        name="Verify update",
        prompt="Check server status",
        mode="once",
        session_id="session-one",
    )

    first.activate()
    await first.wait_until_idle()
    assert first_trigger.calls == []

    second_trigger = StubTriggerService()
    second = make_service(second_trigger, tmp_path, "startup-two")
    observed = []
    second.add_changed_callback(lambda: observed.append(second.get_job(created.id)))
    write_document = bootstrap_module.write_json_document
    failed_write = False

    def write(path: Path, payload: Any, schema: Any) -> None:
        nonlocal failed_write
        job = payload["jobs"][0]
        stage = "terminal" if job.get("last_outcome") else "run_references"
        if job.get("last_run_id") and stage == failed_save and not failed_write:
            failed_write = True
            raise OSError("Temporary disk error")
        write_document(path, payload, schema)

    monkeypatch.setattr(bootstrap_module, "write_json_document", write)
    second.activate()
    await second.wait_until_idle()
    completed = second.get_job(created.id)
    assert completed.last_work_id

    assert second_trigger.calls == [
        {
            "agent_id": "main",
            "prompt": "Check server status",
            "session_id": "session-one",
            "internal": True,
            "project_id": None,
            "run_kind": "system",
            "work_id": completed.last_work_id,
            "contributes_to_agent_activity": False,
        }
    ]
    assert completed.status == "completed"
    assert completed.last_outcome == "success"
    assert completed.last_run_id == "run-1"
    assert failed_write == (failed_save is not None)
    assert observed[-1] == completed
    assert (
        make_service(StubTriggerService(), tmp_path, "startup-three").get_job(created.id)
        == completed
    )
    assert any(job.last_started_startup_id == "startup-two" for job in observed)


@pytest.mark.asyncio
async def test_always_job_runs_once_per_startup(tmp_path: Path) -> None:
    creator = make_service(StubTriggerService(), tmp_path, "creator")
    created = creator.create_job(agent_id="main", prompt="Health check", mode="always")

    trigger = StubTriggerService()
    service = make_service(trigger, tmp_path, "boot-a")
    service.activate()
    await service.wait_until_idle()
    service.activate()
    await service.wait_until_idle()

    assert len(trigger.calls) == 1
    assert service.get_job(created.id).status == "active"

    next_trigger = StubTriggerService()
    next_service = make_service(next_trigger, tmp_path, "boot-b")
    next_service.activate()
    await next_service.wait_until_idle()
    assert len(next_trigger.calls) == 1


@pytest.mark.asyncio
async def test_shutdown_cancellation_leaves_once_job_retryable(tmp_path: Path) -> None:
    creator = make_service(StubTriggerService(), tmp_path, "creator")
    created = creator.create_job(agent_id="main", prompt="Verify", mode="once")
    release = asyncio.Event()
    trigger = StubTriggerService()
    trigger.runs.append(StubRun("run-blocked", "new-session", release=release))
    service = make_service(trigger, tmp_path, "boot-a")

    service.activate()
    while not trigger.calls:
        await asyncio.sleep(0)
    await service.aclose()

    interrupted = service.get_job(created.id)
    assert interrupted.status == "active"
    assert interrupted.last_outcome is None

    retry_trigger = StubTriggerService()
    retry = make_service(retry_trigger, tmp_path, "boot-b")
    retry.activate()
    await retry.wait_until_idle()
    assert len(retry_trigger.calls) == 1
    assert retry.get_job(created.id).status == "completed"


@pytest.mark.asyncio
async def test_jobs_run_concurrently_across_sessions_and_in_order_within_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ids sort against creation order and timestamps tie: creation order still wins.
    job_ids = iter(("boot_000000000003", "boot_000000000002", "boot_000000000001"))
    original_new_id = bootstrap_module.new_id

    def allocate(prefix: str, **kwargs: Any) -> str:
        return next(job_ids) if prefix == "boot" else original_new_id(prefix, **kwargs)

    monkeypatch.setattr(bootstrap_module, "new_id", allocate)
    monkeypatch.setattr(bootstrap_module, "_utc_now_iso", lambda: "2026-08-07T12:00:00+00:00")
    creator = make_service(StubTriggerService(), tmp_path, "creator")
    for prompt, session_id in (
        ("first", "session-one"),
        ("second", "session-one"),
        ("other", "session-two"),
    ):
        creator.create_job(agent_id="main", prompt=prompt, mode="once", session_id=session_id)
    release = asyncio.Event()
    trigger = StubTriggerService()
    trigger.runs.extend(
        [
            StubRun("run-one", "session-one", release=release),
            StubRun("run-other", "session-two", release=release),
            StubRun("run-two", "session-one"),
        ]
    )
    service = make_service(trigger, tmp_path, "boot")

    service.activate()
    while len(trigger.calls) < 2:
        await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert [call["prompt"] for call in trigger.calls] == ["first", "other"]
    release.set()
    await service.wait_until_idle()
    assert [call["prompt"] for call in trigger.calls] == ["first", "other", "second"]


@pytest.mark.asyncio
async def test_running_job_cannot_be_mutated(tmp_path: Path) -> None:
    creator = make_service(StubTriggerService(), tmp_path, "creator")
    created = creator.create_job(agent_id="main", prompt="Verify", mode="once")
    release = asyncio.Event()
    trigger = StubTriggerService()
    trigger.runs.append(StubRun("run-one", "session-one", release=release))
    service = make_service(trigger, tmp_path, "boot")
    service.activate()
    while not trigger.calls:
        await asyncio.sleep(0)

    with pytest.raises(BootstrapJobValidationError):
        service.delete_job(created.id)

    release.set()
    await service.wait_until_idle()


@pytest.mark.asyncio
async def test_failed_once_job_can_be_rearmed_for_a_later_startup(tmp_path: Path) -> None:
    creator = make_service(StubTriggerService(), tmp_path, "creator")
    created = creator.create_job(agent_id="main", prompt="Verify", mode="once")
    trigger = StubTriggerService()
    trigger.runs.append(StubRun("run-failed", "session-one", error=RuntimeError("boom")))
    failed_service = make_service(trigger, tmp_path, "boot-a")
    failed_service.activate()
    await failed_service.wait_until_idle()

    assert failed_service.get_job(created.id).status == "failed"
    rearmed = failed_service.enable_job(created.id)
    assert rearmed.status == "active"
    assert rearmed.last_run_id is None
    assert rearmed.last_session_id is None
    failed_service.activate()
    await failed_service.wait_until_idle()
    assert len(trigger.calls) == 1

    retry_trigger = StubTriggerService()
    retry = make_service(retry_trigger, tmp_path, "boot-b")
    retry.activate()
    await retry.wait_until_idle()
    assert len(retry_trigger.calls) == 1
    assert retry.get_job(created.id).status == "completed"


_EARLIER_RUN: dict[str, Any] = {
    "last_started_startup_id": "creator",
    "last_run_id": "run-before",
    "last_session_id": "session-before",
    "last_error": "boom",
}
_JOB_STATES = [
    pytest.param({"status": "paused", **_EARLIER_RUN}, id="paused"),
    pytest.param({"status": "failed", "last_outcome": "failed", **_EARLIER_RUN}, id="failed"),
    pytest.param(_EARLIER_RUN, id="active-with-unreconciled-run"),
]


def _store_job_state(data_root: Path, job_id: str, state: dict[str, Any]) -> None:
    """Leave one stored job in ``state``, as an earlier Runtime's Runs did."""
    jobs_path = data_root / "bootstrap" / "jobs.json"
    payload = json.loads(jobs_path.read_text(encoding="utf-8"))
    (stored,) = [job for job in payload["jobs"] if job["id"] == job_id]
    stored.update(state)
    jobs_path.write_text(json.dumps(payload), encoding="utf-8")


# An Agent rename and a Skill merge move what a job names; it runs the same work.
@pytest.mark.parametrize("state", _JOB_STATES)
@pytest.mark.parametrize("change", ["agent", "skill"])
def test_renaming_the_agent_or_a_skill_keeps_status_arming_and_run_history(
    tmp_path: Path, state: dict[str, Any], change: str
) -> None:
    creator = make_service(StubTriggerService(), tmp_path, "creator")
    created = creator.create_job(agent_id="main", prompt="Verify with $check", mode="once")
    _store_job_state(tmp_path, created.id, state)
    service = make_service(StubTriggerService(), tmp_path, "later")
    before = service.get_job(created.id)
    assert before == replace(created, **state)

    if change == "agent":
        renamed = service.retarget_agent(created.id, "renamed")
        assert renamed == replace(before, agent_id="renamed")
    else:
        renamed = service.rename_prompt_skill(created.id, "Verify with $verify")
        assert renamed == replace(before, prompt="Verify with $verify")
    assert make_service(StubTriggerService(), tmp_path, "reload").get_job(created.id) == renamed


@pytest.mark.parametrize("state", _JOB_STATES)
def test_editing_a_job_rearms_it_and_clears_its_run_references(
    tmp_path: Path, state: dict[str, Any]
) -> None:
    creator = make_service(StubTriggerService(), tmp_path, "creator")
    created = creator.create_job(agent_id="main", prompt="Verify", mode="once")
    _store_job_state(tmp_path, created.id, state)
    service = make_service(StubTriggerService(), tmp_path, "later")

    edited = service.update_job(created.id, prompt="Changed")

    assert edited.status == "active"
    assert edited.armed_after_startup_id == "later"
    assert edited.last_started_startup_id is None
    assert (edited.last_run_id, edited.last_session_id, edited.last_error) == (None, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("run_status", "expected_job_status", "expected_outcome"),
    [
        ("completed", "completed", "success"),
        ("interrupted", "failed", "failed"),
    ],
)
async def test_restart_reconciles_terminal_run_before_retry(
    tmp_path: Path,
    run_status: str,
    expected_job_status: str,
    expected_outcome: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    creator = make_service(StubTriggerService(), tmp_path, "creator")
    created = creator.create_job(agent_id="main", prompt="Verify", mode="once")
    unrelated = creator.create_job(agent_id="main", prompt="Unrelated", mode="once")
    sessions = ChatSessionManager(tmp_path)
    session = sessions.create("main", session_id="bootstrap-session")
    session = session.start_run("run-before-crash")
    complete_run(
        session,
        ChatMessage.run_summary(
            run_id="run-before-crash",
            status=run_status,
            iteration_count=1,
            timing={
                "started_at": "2026-08-02T12:00:00+00:00",
                "completed_at": "2026-08-02T12:00:01+00:00",
                "duration_ms": 1000,
            },
        ),
    )
    jobs_path = tmp_path / "bootstrap" / "jobs.json"
    payload = json.loads(jobs_path.read_text(encoding="utf-8"))
    stored = payload["jobs"][0]
    stored["last_run_id"] = "run-before-crash"
    stored["last_session_id"] = "bootstrap-session"
    stored["last_started_startup_id"] = "crashed-startup"
    jobs_path.write_text(json.dumps(payload), encoding="utf-8")

    def fail_full_load(self: ChatSession) -> list[ChatMessage]:
        raise AssertionError("Bootstrap reconciliation must query the target Run summary")

    monkeypatch.setattr(ChatSession, "load", fail_full_load)
    trigger = StubTriggerService()
    service = BootstrapService(
        cast(Any, trigger),
        tmp_path,
        startup_id="recovery-startup",
        sessions=sessions,
    )

    def unavailable_summary(self: ChatSession, **_keys: Any) -> ChatMessage | None:
        raise DatabaseUnavailableError("temporary Session read failure")

    with monkeypatch.context() as fault:
        fault.setattr(ChatSession, "find_run_summary", unavailable_summary)
        service.activate()
        await service.wait_until_idle()
    assert [call["prompt"] for call in trigger.calls] == ["Unrelated"]
    assert service.get_job(created.id).status == "active"
    assert service.get_job(unrelated.id).status == "completed"

    service.activate()
    await service.wait_until_idle()

    assert [call["prompt"] for call in trigger.calls] == ["Unrelated"]
    reconciled = service.get_job(created.id)
    assert reconciled.status == expected_job_status
    assert reconciled.last_outcome == expected_outcome


@pytest.mark.asyncio
@pytest.mark.parametrize("admission", ["absent", "completed", "deleted", "legacy"])
async def test_once_job_retries_only_when_its_claim_was_not_admitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admission: str
) -> None:
    trigger = StubTriggerService()
    job = make_service(trigger, tmp_path, "creator").create_job(
        agent_id="main", prompt="Startup work", mode="once"
    )
    jobs_path = tmp_path / "bootstrap" / "jobs.json"
    sessions = ChatSessionManager(tmp_path)
    try:
        if admission in {"completed", "deleted"}:
            session = sessions.create("main")

            async def admit_work(
                agent_id: str, prompt: str, *, work_id: str, **kwargs: Any
            ) -> StubRun:
                run = Run(
                    run_id="bootstrap-run",
                    agent_id=agent_id,
                    session_id=session.id,
                    run_kind=RunKind.SYSTEM,
                    work_id=work_id,
                )
                await sessions.start_run(run)
                complete_run(
                    session,
                    ChatMessage.run_summary(
                        run_id=run.id,
                        work_id=work_id,
                        status="completed",
                        iteration_count=1,
                        timing={
                            "started_at": "2026-08-02T12:00:00Z",
                            "completed_at": "2026-08-02T12:00:01Z",
                            "duration_ms": 1000,
                        },
                    ),
                )
                return StubRun(run.id, session.id)

            write_document = bootstrap_module.write_json_document

            def fail_after_admission(path: Path, body: Any, schema: Any) -> str:
                if body["jobs"][0].get("last_run_id"):
                    raise OSError("Storage unavailable after Run admission")
                return write_document(path, body, schema)

            with monkeypatch.context() as crash:
                crash.setattr(trigger, "trigger_run", admit_work)
                crash.setattr(bootstrap_module, "write_json_document", fail_after_admission)
                first = make_service(trigger, tmp_path, "first-start")
                first.activate()
                await first.wait_until_idle()
            assert first.get_job(job.id).last_run_id == "bootstrap-run"
            assert (
                json.loads(jobs_path.read_text(encoding="utf-8"))["jobs"][0]["last_run_id"] is None
            )
            if admission == "deleted":
                sessions.delete(session.address)
        else:
            document = json.loads(jobs_path.read_text(encoding="utf-8"))
            row = document["jobs"][0]
            row["last_started_startup_id"] = "first-start"
            if admission == "absent":
                row["last_work_id"] = new_id("boot_work")
            jobs_path.write_text(json.dumps(document), encoding="utf-8")

        restarted = BootstrapService(
            cast(Any, trigger), tmp_path, startup_id="second-start", sessions=sessions
        )
        restarted.activate()
        await restarted.wait_until_idle()
        recovered = restarted.get_job(job.id)
        assert len(trigger.calls) == (1 if admission == "absent" else 0)
        assert recovered.status == ("failed" if admission == "legacy" else "completed")
        if admission in {"completed", "deleted"}:
            assert recovered.last_run_id == "bootstrap-run"
            assert recovered.last_outcome == "success"
    finally:
        sessions.close()


_JOB = {
    "id": "job",
    "agent_id": "main",
    "name": "Check",
    "prompt": "Check",
    "mode": "sometimes",
    "status": "active",
    "created_at": "2026-08-02T00:00:00+00:00",
    "armed_after_startup_id": "startup",
}


@pytest.mark.parametrize(
    ("document", "paths"),
    [
        pytest.param([], ["$"], id="not-an-object"),
        pytest.param({"jobs": []}, ["$.format_version"], id="unversioned"),
        pytest.param({"format_version": 1, "jobs": [_JOB]}, ["$.jobs[0].mode"], id="invalid-mode"),
    ],
)
def test_validation_reports_the_faulty_path(document: object, paths: list[str]) -> None:
    diagnostics = validate_bootstrap_jobs_data(document)
    assert [diagnostic.path for diagnostic in diagnostics] == paths


def test_save_keeps_invalid_entries_and_unknown_fields(tmp_path: Path) -> None:
    creator = make_service(StubTriggerService(), tmp_path, "creator")
    created = creator.create_job(agent_id="main", prompt="Verify", mode="always")
    jobs_path = tmp_path / "bootstrap" / "jobs.json"
    payload = json.loads(jobs_path.read_text(encoding="utf-8"))
    payload["future_setting"] = 1
    payload["jobs"][0]["future_field"] = "kept"
    invalid = {"id": "broken", "mode": "sometimes"}
    payload["jobs"].append(invalid)
    duplicate = {**payload["jobs"][0], "prompt": "Duplicate", "future_field": "other"}
    payload["jobs"].append(duplicate)
    jobs_path.write_text(json.dumps(payload), encoding="utf-8")

    service = make_service(StubTriggerService(), tmp_path, "later")
    assert [job.id for job in service.list_jobs()] == [created.id]
    service.update_job(created.id, prompt="Changed")
    with pytest.raises(BootstrapStorageError):
        service.delete_job(created.id)

    rewritten = json.loads(jobs_path.read_text(encoding="utf-8"))
    assert rewritten["format_version"] == 1
    assert rewritten["future_setting"] == 1
    assert rewritten["jobs"][0]["prompt"] == "Changed"
    assert rewritten["jobs"][0]["future_field"] == "kept"
    assert rewritten["jobs"][1] == invalid
    assert rewritten["jobs"][2] == duplicate


@pytest.mark.parametrize(
    "blocked_directory", [False, True], ids=["newer-format", "blocked-directory"]
)
def test_unavailable_storage_disables_activation_and_protects_jobs(
    tmp_path: Path, blocked_directory: bool
) -> None:
    directory = tmp_path / "bootstrap"
    path = directory if blocked_directory else directory / "jobs.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    original = "preserved" if blocked_directory else json.dumps({"format_version": 2, "jobs": []})
    path.write_text(original, encoding="utf-8")
    service = make_service(StubTriggerService(), tmp_path, "startup")

    service.activate()
    assert service.list_jobs() == []
    with pytest.raises(BootstrapStorageError):
        service.create_job(agent_id="main", prompt="Must not overwrite", mode="once")

    assert path.read_text(encoding="utf-8") == original
