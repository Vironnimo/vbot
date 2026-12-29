"""Tests for persistent startup-triggered Bootstrap Runs."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, override

import pytest

from core.automation import cron as cron_module
from core.automation.cron import CronDelivery, CronJobValidationError, CronService
from core.chat import ChatMessage
from core.computers.ssh import SshDirectory
from core.database import DatabaseUnavailableError
from core.runs import Run, RunKind, RunStatus
from core.sessions import ChatSession, ChatSessionManager
from core.utils.ids import new_id
from core.utils.ssh_authority import ssh_work_authority
from tests.core.automation.cron_test_support import FakeChats
from tests.core.sessions.history_fixtures import complete_run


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


def make_service(trigger: StubTriggerService, data_root: Path, startup_id: str) -> CronService:
    return CronService(cast(Any, trigger), data_root, startup_id=startup_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("restart", "rename"),
    [
        (False, None),
        (True, None),
        (False, "result"),
        (True, "result"),
        (False, "resume"),
        (True, "claim"),
    ],
)
async def test_system_result_claims_its_once_run_only_after_the_outcome(
    tmp_path, monkeypatch, restart, rename
):
    trigger = StubTriggerService()
    waiting, finished = asyncio.Event(), asyncio.Event()

    async def resolve(job):
        assert job.system_owned
        waiting.set()
        await finished.wait()
        return f"settled-result:{job.agent_id}"

    service = make_service(trigger, tmp_path, "original")
    service.startup.bind_system_continuation(resolve)
    created = await service.create_job(
        agent_id="main",
        session_id="pinned",
        prompt="fallback",
        name="operation",
        schedule_type="startup",
        startup_mode="once",
        system_owned=True,
        actor="application",
    )
    service.startup.follow_system_job(created.id)
    service.startup.follow_system_job(created.id)
    await waiting.wait()
    assert not trigger.calls
    assert service.reference_jobs()[0].last_work_id is None
    if restart:
        await service.aclose()
        waiting.clear()
        service = make_service(trigger, tmp_path, "restarted")
        service.startup.bind_system_continuation(resolve)
        service.startup.activate()
        await waiting.wait()
        assert not trigger.calls
    if rename == "result":
        await service.retarget_agent_async(created.id, "renamed")
    elif rename == "resume":
        release = service._scheduler.hold_for_resume(created.id)
        wait = service._scheduler.wait_for_resumes
        resuming = asyncio.Event()

        async def wait_for_retry(job_id):
            resuming.set()
            await wait(job_id)

        monkeypatch.setattr(service._scheduler, "wait_for_resumes", wait_for_retry)
        finished.set()
        await resuming.wait()
        await service.retarget_agent_async(created.id, "renamed")
        release()
    elif rename == "claim":
        save = service.startup._save

        async def rename_after_save():
            await save()
            await service.retarget_agent_async(created.id, "renamed")

        monkeypatch.setattr(service.startup, "_save", rename_after_save)
    finished.set()
    await service.startup.wait_until_idle()
    [call] = trigger.calls
    target = "renamed" if rename else "main"
    assert call["internal"] and call["session_id"] == "pinned"
    assert call["agent_id"] == target and call["prompt"] == f"settled-result:{target}"
    [claimed] = service.reference_jobs()
    assert claimed.last_started_startup_id == service.startup.startup_id
    assert claimed.last_work_id and claimed.last_work_id == call["work_id"]
    await service.aclose()
    later = make_service(trigger, tmp_path, "later")
    later.startup.activate()
    await later.startup.wait_until_idle()
    await later.aclose()
    assert len(trigger.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["agent-default", "project", "existing-session"])
async def test_bootstrap_starts_only_on_its_authorized_directory(tmp_path, kind, monkeypatch):
    remote = SshDirectory("builder", "/project")
    binding = SimpleNamespace(ssh_directory=remote, project_id=None)
    scopes = []

    class Trigger(StubTriggerService):
        @override
        async def trigger_run(self, agent_id, prompt, **kwargs):
            scopes.append(ssh_work_authority())
            return await super().trigger_run(agent_id, prompt, **kwargs)

    def service(startup):
        return CronService(
            cast(Any, Trigger()),
            tmp_path,
            startup_id=startup,
            ssh_target=lambda _job: binding.ssh_directory,
        )

    creator = service("setup")
    fields = {
        "agent_id": "dev",
        "prompt": "Review",
        "schedule_type": "startup",
        "startup_mode": "always",
        "project_id": "repo" if kind == "project" else None,
        "session_id": "pinned" if kind == "existing-session" else None,
    }
    with pytest.raises(CronJobValidationError):
        await creator.create_job(**fields)
    accepted = await creator.create_job(**fields, allowed_ssh_directory="operator")
    await creator.disable_job(accepted.id)
    with pytest.raises(CronJobValidationError):
        await creator.enable_job(accepted.id)
    await creator.enable_job(accepted.id, allowed_ssh_directory="operator")
    first = service("first")
    first.startup.activate()
    await first.startup.wait_until_idle()
    assert scopes == [remote]
    binding.ssh_directory = SshDirectory("builder", "/different")
    second = service("second")
    second.startup.activate()
    await second.startup.wait_until_idle()
    assert scopes == [remote]
    assert second.get_job(accepted.id).last_outcome == "failed"
    # Pre-upgrade remote jobs have no authorization until an operator re-arms them.
    path = tmp_path / "cron" / "jobs.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["jobs"][0].pop("ssh_target", None)
    path.write_text(json.dumps(document), encoding="utf-8")
    third = service("third")
    third.startup.activate()
    await third.startup.wait_until_idle()
    assert scopes == [remote]
    await third.enable_job(accepted.id, allowed_ssh_directory="operator")
    fourth = service("fourth")
    fourth.startup.activate()
    await fourth.startup.wait_until_idle()
    assert scopes == [remote, binding.ssh_directory]


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_save", [None, "run_references", "terminal"])
async def test_once_job_arms_for_next_startup_and_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_save: str | None
) -> None:
    first_trigger = StubTriggerService()
    first = make_service(first_trigger, tmp_path, "startup-one")
    created = await first.create_job(
        agent_id="main",
        name="Verify update",
        prompt="Check server status",
        schedule_type="startup",
        startup_mode="once",
        session_id="session-one",
    )

    first.startup.activate()
    await first.startup.wait_until_idle()
    assert first_trigger.calls == []

    second_trigger = StubTriggerService()
    second = make_service(second_trigger, tmp_path, "startup-two")
    observed = []
    second.add_changed_callback(lambda: observed.append(second.get_job(created.id)))
    write_document = cron_module.write_json_document
    failed_write = False

    def write(path: Path, payload: Any, schema: Any, **kwargs: Any) -> None:
        nonlocal failed_write
        job = payload["jobs"][0]
        stage = "terminal" if job.get("last_outcome") else "run_references"
        if job.get("last_run_id") and stage == failed_save and not failed_write:
            failed_write = True
            raise OSError("Temporary disk error")
        write_document(path, payload, schema, **kwargs)

    monkeypatch.setattr(cron_module, "write_json_document", write)
    second.startup.activate()
    await second.startup.wait_until_idle()
    completed = second.get_job(created.id)
    assert completed.last_work_id

    [call] = second_trigger.calls
    assert (call["agent_id"], call["session_id"], call["run_kind"], call["work_id"]) == (
        "main",
        "session-one",
        RunKind.CRON,
        completed.last_work_id,
    )
    assert call["schedule_id"] == created.id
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
@pytest.mark.parametrize("catalog_outage", [False, True])
async def test_always_job_runs_once_per_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_outage: bool
) -> None:
    creator = make_service(StubTriggerService(), tmp_path, "creator")
    created = await creator.create_job(
        agent_id="main", prompt="Health check", schedule_type="startup", startup_mode="always"
    )

    trigger = StubTriggerService()
    service = make_service(trigger, tmp_path, "boot-a")
    if catalog_outage:
        from core.automation import _cron_timing

        retry = asyncio.Event()
        monkeypatch.setattr(_cron_timing, "_sleep", lambda _delay: retry.wait())
        catalog = tmp_path / "cron" / "jobs.json"
        saved = catalog.read_bytes()
        catalog.write_bytes(b"{")
        await service.start()
        service.startup.activate()
        await asyncio.sleep(0)
        assert not trigger.calls
        catalog.write_bytes(saved)
        retry.set()
    else:
        service.startup.activate()
    await service.startup.wait_until_idle()
    assert len(trigger.calls) == 1
    service.startup.activate()
    await service.startup.wait_until_idle()

    assert len(trigger.calls) == 1
    assert service.get_job(created.id).status == "active"
    await service.aclose()

    next_trigger = StubTriggerService()
    next_service = make_service(next_trigger, tmp_path, "boot-b")
    next_service.startup.activate()
    await next_service.startup.wait_until_idle()
    assert len(next_trigger.calls) == 1


@pytest.mark.asyncio
async def test_shutdown_cancellation_leaves_once_job_retryable(tmp_path: Path) -> None:
    creator = make_service(StubTriggerService(), tmp_path, "creator")
    created = await creator.create_job(
        agent_id="main", prompt="Verify", schedule_type="startup", startup_mode="once"
    )
    release = asyncio.Event()
    trigger = StubTriggerService()
    trigger.runs.append(StubRun("run-blocked", "new-session", release=release))
    service = make_service(trigger, tmp_path, "boot-a")

    service.startup.activate()
    while not trigger.calls:
        await asyncio.sleep(0)
    await service.aclose()

    interrupted = service.get_job(created.id)
    assert interrupted.status == "active"
    assert interrupted.last_outcome is None

    retry_trigger = StubTriggerService()
    retry = make_service(retry_trigger, tmp_path, "boot-b")
    retry.startup.activate()
    await retry.startup.wait_until_idle()
    assert len(retry_trigger.calls) == 1
    assert retry.get_job(created.id).status == "completed"


@pytest.mark.asyncio
async def test_jobs_run_concurrently_across_sessions_and_in_order_within_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ids sort against creation order and timestamps tie: creation order still wins.
    job_ids = iter(("boot_000000000003", "boot_000000000002", "boot_000000000001"))
    original_new_id = cron_module.new_id

    def allocate(prefix: str, **kwargs: Any) -> str:
        return next(job_ids) if prefix == "cron" else original_new_id(prefix, **kwargs)

    monkeypatch.setattr(cron_module, "new_id", allocate)
    monkeypatch.setattr(cron_module._timing, "_utc_now_iso", lambda: "2026-08-07T12:00:00+00:00")
    creator = make_service(StubTriggerService(), tmp_path, "creator")
    for prompt, session_id in (
        ("first", "session-one"),
        ("second", "session-one"),
        ("other", "session-two"),
    ):
        await creator.create_job(
            agent_id="main",
            prompt=prompt,
            schedule_type="startup",
            startup_mode="once",
            session_id=session_id,
        )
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

    service.startup.activate()
    while len(trigger.calls) < 2:
        await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert [call["prompt"] for call in trigger.calls] == ["first", "other"]
    release.set()
    await service.startup.wait_until_idle()
    assert [call["prompt"] for call in trigger.calls] == ["first", "other", "second"]


@pytest.mark.asyncio
async def test_running_job_cannot_be_mutated(tmp_path: Path) -> None:
    creator = make_service(StubTriggerService(), tmp_path, "creator")
    created = await creator.create_job(
        agent_id="main", prompt="Verify", schedule_type="startup", startup_mode="once"
    )
    release = asyncio.Event()
    trigger = StubTriggerService()
    trigger.runs.append(StubRun("run-one", "session-one", release=release))
    service = make_service(trigger, tmp_path, "boot")
    service.startup.activate()
    while not trigger.calls:
        await asyncio.sleep(0)

    with pytest.raises(CronJobValidationError):
        await service.delete_job(created.id)

    release.set()
    await service.startup.wait_until_idle()


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected", [False, True], ids=["failed-run", "rejected-trigger"])
async def test_failed_once_job_can_be_rearmed_for_a_later_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rejected: bool
) -> None:
    chats = FakeChats(owners={"channel": "main"})
    creator = make_service(StubTriggerService(), tmp_path, "creator")
    creator.set_chat_delivery(chats)
    created = await creator.create_job(
        agent_id="main",
        prompt="Verify",
        schedule_type="startup",
        startup_mode="once",
        delivery=CronDelivery(kind="chat", channel_id="channel", platform_target="conversation"),
        remaining_runs=1,
    )
    trigger = StubTriggerService()
    if rejected:

        async def refuse(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("boom")

        monkeypatch.setattr(trigger, "trigger_run", refuse)
    else:
        trigger.runs.append(StubRun("run-failed", "session-one", error=RuntimeError("boom")))
    failed_service = make_service(trigger, tmp_path, "boot-a")
    failed_service.set_chat_delivery(chats)
    snapshots = []
    failed_service.add_changed_callback(
        lambda: snapshots.append(failed_service.get_job(created.id))
    )
    failed_service.startup.activate()
    await failed_service.startup.wait_until_idle()

    assert failed_service.get_job(created.id).status == "failed"
    first_failure = next(checkpoint for checkpoint in snapshots if checkpoint.status == "failed")
    assert len(first_failure.notifications) == 1
    await failed_service._notifications.flush()
    [(channel, message, target, _thread)] = chats.sent
    assert (channel, target) == ("channel", "conversation")
    assert "boom" in message
    rearmed = (
        await failed_service.enable_job(created.id)
        if rejected
        else await failed_service.update_job(created.id, prompt="Try again")
    )
    assert rearmed.status == "active"
    assert rearmed.remaining_runs == 1
    assert rearmed.last_run_id is None
    assert rearmed.last_session_id is None
    failed_service.startup.activate()
    await failed_service.startup.wait_until_idle()
    assert len(trigger.calls) == (0 if rejected else 1)

    retry_trigger = StubTriggerService()
    retry = make_service(retry_trigger, tmp_path, "boot-b")
    retry.startup.activate()
    await retry.startup.wait_until_idle()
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
    jobs_path = data_root / "cron" / "jobs.json"
    payload = json.loads(jobs_path.read_text(encoding="utf-8"))
    (stored,) = [job for job in payload["jobs"] if job["id"] == job_id]
    stored.update(state)
    jobs_path.write_text(json.dumps(payload), encoding="utf-8")


# An Agent rename and a Skill merge move what a job names; it runs the same work.
@pytest.mark.parametrize("state", _JOB_STATES)
@pytest.mark.parametrize("change", ["agent", "skill"])
@pytest.mark.asyncio
async def test_renaming_the_agent_or_a_skill_keeps_status_arming_and_run_history(
    tmp_path: Path, state: dict[str, Any], change: str
) -> None:
    creator = make_service(StubTriggerService(), tmp_path, "creator")
    created = await creator.create_job(
        agent_id="main", prompt="Verify with $check", schedule_type="startup", startup_mode="once"
    )
    _store_job_state(tmp_path, created.id, state)
    service = make_service(StubTriggerService(), tmp_path, "later")
    before = service.get_job(created.id)
    assert before == replace(created, **state)

    if change == "agent":
        renamed = service.retarget_agent(created.id, "renamed")
        assert renamed == replace(before, agent_id="renamed")
    else:
        await service.rename_prompt_skill(created.id, "main", "check", "verify")
        renamed = service.get_job(created.id)
        assert renamed == replace(before, prompt="Verify with $verify")
    assert make_service(StubTriggerService(), tmp_path, "reload").get_job(created.id) == renamed


@pytest.mark.parametrize("state", _JOB_STATES)
@pytest.mark.asyncio
async def test_editing_a_job_rearms_it_and_clears_its_run_references(
    tmp_path: Path, state: dict[str, Any]
) -> None:
    creator = make_service(StubTriggerService(), tmp_path, "creator")
    created = await creator.create_job(
        agent_id="main", prompt="Verify", schedule_type="startup", startup_mode="once"
    )
    _store_job_state(tmp_path, created.id, state)
    service = make_service(StubTriggerService(), tmp_path, "later")

    edited = await service.update_job(created.id, prompt="Changed")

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
@pytest.mark.usefixtures("current_format_data_directory")
async def test_restart_reconciles_terminal_run_before_retry(
    tmp_path: Path,
    run_status: str,
    expected_job_status: str,
    expected_outcome: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    creator = make_service(StubTriggerService(), tmp_path, "creator")
    chats = FakeChats(owners={"channel": "main"})
    creator.set_chat_delivery(chats)
    created = await creator.create_job(
        agent_id="main",
        prompt="Verify",
        schedule_type="startup",
        startup_mode="once",
        delivery=CronDelivery(kind="chat", channel_id="channel", platform_target="conversation"),
    )
    unrelated = await creator.create_job(
        agent_id="main", prompt="Unrelated", schedule_type="startup", startup_mode="once"
    )
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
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
    jobs_path = tmp_path / "cron" / "jobs.json"
    payload = json.loads(jobs_path.read_text(encoding="utf-8"))
    stored = payload["jobs"][0]
    stored["remaining_runs"] = 0
    stored["last_run_id"] = "run-before-crash"
    stored["last_session_id"] = "bootstrap-session"
    stored["last_started_startup_id"] = "crashed-startup"
    jobs_path.write_text(json.dumps(payload), encoding="utf-8")

    def fail_full_load(self: ChatSession) -> list[ChatMessage]:
        raise AssertionError("Bootstrap reconciliation must query the target Run summary")

    monkeypatch.setattr(ChatSession, "load", fail_full_load)
    trigger = StubTriggerService()
    service = CronService(
        cast(Any, trigger),
        tmp_path,
        startup_id="recovery-startup",
        sessions=sessions,
    )

    service.set_chat_delivery(chats)

    def unavailable_summary(self: ChatSession, **_keys: Any) -> ChatMessage | None:
        raise DatabaseUnavailableError("temporary Session read failure")

    await service.start()
    await service.aclose()
    with monkeypatch.context() as fault:
        fault.setattr(ChatSession, "find_run_summary", unavailable_summary)
        service.startup.activate()
        await service.startup.wait_until_idle()
    assert [call["prompt"] for call in trigger.calls] == ["Unrelated"]
    assert service.get_job(created.id).status == "active"
    assert service.get_job(unrelated.id).status == "completed"

    service.startup.activate()
    await service.startup.wait_until_idle()

    assert [call["prompt"] for call in trigger.calls] == ["Unrelated"]
    reconciled = service.get_job(created.id)
    assert reconciled.status == expected_job_status
    assert reconciled.last_outcome == expected_outcome
    await service._notifications.flush()
    assert len(chats.sent) == int(expected_job_status == "failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("admission", ["absent", "completed", "deleted", "interrupted", "legacy"])
@pytest.mark.usefixtures("current_format_data_directory")
async def test_once_job_retries_only_when_its_claim_was_not_admitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admission: str
) -> None:
    trigger = StubTriggerService()
    job = await make_service(trigger, tmp_path, "creator").create_job(
        agent_id="main", prompt="Startup work", schedule_type="startup", startup_mode="once"
    )
    jobs_path = tmp_path / "cron" / "jobs.json"
    sessions = ChatSessionManager(tmp_path, maintain_search=False)
    try:
        if admission in {"completed", "deleted", "interrupted"}:
            session = sessions.create("main")

            async def admit_work(
                agent_id: str, prompt: str, *, work_id: str, **kwargs: Any
            ) -> StubRun:
                run = Run(
                    run_id="bootstrap-run",
                    agent_id=agent_id,
                    session_id=session.id,
                    run_kind=kwargs["run_kind"],
                    schedule_id=kwargs["schedule_id"],
                    work_id=work_id,
                )
                assert run.run_kind == RunKind.CRON and not kwargs["internal"]
                await sessions.start_run(run)
                if admission == "interrupted":
                    # Crash after Run admission, before any outcome reached the catalog.
                    raise asyncio.CancelledError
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

            write_document = cron_module.write_json_document

            def fail_after_admission(path: Path, body: Any, schema: Any, **kwargs: Any) -> str:
                if body["jobs"][0].get("last_run_id"):
                    raise OSError("Storage unavailable after Run admission")
                return write_document(path, body, schema, **kwargs)

            with monkeypatch.context() as crash:
                crash.setattr(trigger, "trigger_run", admit_work)
                crash.setattr(cron_module, "write_json_document", fail_after_admission)
                first = make_service(trigger, tmp_path, "first-start")
                first.startup.activate()
                if admission == "interrupted":
                    with pytest.raises(asyncio.CancelledError):
                        await first.startup.wait_until_idle()
                    sessions.recover_interrupted_runs()
                else:
                    await first.startup.wait_until_idle()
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

        restarted = CronService(
            cast(Any, trigger), tmp_path, startup_id="second-start", sessions=sessions
        )
        restarted.startup.activate()
        await restarted.startup.wait_until_idle()
        recovered = restarted.get_job(job.id)
        assert len(trigger.calls) == (1 if admission == "absent" else 0)
        assert recovered.status == (
            "failed" if admission in {"interrupted", "legacy"} else "completed"
        )
        if admission in {"completed", "deleted", "interrupted"}:
            assert recovered.last_run_id == "bootstrap-run"
            assert recovered.last_outcome == ("failed" if admission == "interrupted" else "success")
    finally:
        sessions.close()
