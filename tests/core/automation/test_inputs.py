"""Concrete program tasks through durable Chat acceptance and the shared Queue."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override

import pytest

from core.automation import TriggerService
from core.automation._cron_progress import Checkpoint
from core.automation.cron import CronDelivery, CronDurabilityError, CronService, CronStorageError
from core.automation.inputs import (
    DirectInputNotFoundError,
    DirectInputUnavailableError,
    credential_key,
)
from core.computers.ssh import SshDirectory
from core.projects import AgentOverrides
from core.projects.projects import SshProjectAccessError
from core.runs import ChatRunManager
from core.secrets import SecretStoreError
from core.sessions import ChatSession, SessionAddress
from core.sessions.errors import AccessorInputConflictError, SessionNotFoundError
from core.utils.ssh_authority import ssh_work_authority, ssh_work_scope
from tests.core.automation.cron_test_support import FakeChats, fail_cron_sync, secret_store
from tests.core.chat.chat_loop_support import (
    StubAdapter,
    StubAgent,
    StubProject,
    StubRuntime,
    build_chat_loop,
)


class HeldAdapter(StubAdapter):
    def __init__(self) -> None:
        super().__init__([{"content": "first"}, {"content": "second"}, {"content": "third"}])
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    @override
    async def send(self, messages: Any, *, model_id: str, **kwargs: Any) -> Any:
        if not self.requests:
            self.entered.set()
            await self.release.wait()
        return await super().send(messages, model_id=model_id, **kwargs)


def make_service(tmp_path, runtime, loop, store):
    def resolve(job):
        return runtime.agent_resolver.run_target_ssh_directory(
            job.project_id,
            job.agent_id,
            working_project_id=job.working_project_id,
            session_id=job.session_id,
        )

    service = CronService(
        runtime.trigger_service,
        tmp_path,
        agent_resolver=runtime.agent_resolver,
        sessions=runtime.chat_sessions,
        ssh_target=resolve,
    )
    service.tasks.bind_chat(loop)
    service.set_webhook_secrets(store)
    return service


@asynccontextmanager
async def harness(tmp_path, adapter=None):
    runtime: Any = StubRuntime(
        data_dir=tmp_path,
        agent=StubAgent(id="coder", model="openai/base"),
        adapter=adapter or StubAdapter([{"content": "answer"}]),
    )
    runtime.chat_runs = ChatRunManager(
        persistence=runtime.chat_sessions,
        input_withdrawer=runtime.chat_sessions.remove_accessor_input_async,
    )
    runtime.chat_run_manager = runtime.chat_runs
    loop = build_chat_loop(runtime)
    runtime.trigger_service = TriggerService(loop, runtime.chat_runs, runtime)
    store = secret_store(tmp_path)
    service = runtime.cron_service = make_service(tmp_path, runtime, loop, store)
    runtime.chat_runs.add_queue_changed_callback(service.tasks.queue_changed)
    runtime.stop_task_observer = runtime.chat_runs.add_run_started_callback(
        service.tasks.run_started
    )
    try:
        yield runtime, service, store, loop
    finally:
        await runtime.trigger_service.aclose()
        await runtime.chat_runs.aclose()
        await service.aclose()
        runtime.chat_sessions.close()


@pytest.mark.asyncio
async def test_program_receipt_and_additional_delivery_agree_on_silent_answers(tmp_path):
    shown = "Answer [SILENT] when idle."
    answers = ["[silent]", "Nothing new.\n[SILENT]", shown]
    async with harness(tmp_path, StubAdapter([{"content": text} for text in answers])) as (
        _runtime,
        service,
        _store,
        _loop,
    ):
        chats = FakeChats(owners={"tg-main": "coder"})
        service.set_chat_delivery(chats)
        job = await service.create_job(
            name="Check",
            agent_id="coder",
            schedule_type="task",
            working_project_id=None,
            delivery=CronDelivery(kind="chat", channel_id="tg-main", platform_target="chat"),
        )
        for i, expected in enumerate(["", "", shown]):
            await service.tasks.submit(job.id, {"prompt": "Check"}, request_id=str(i))
            receipt = await service.tasks.wait(job.id, str(i), 2)
            assert receipt["status"] == "completed" and receipt["content"] == expected
            assert service.get_job(job.id).last_run_silent is (not expected)
        await service._notifications.flush()
        assert [text for _, text, *_ in chats.sent] == [shown]


@pytest.mark.asyncio
async def test_tasks_queue_continue_and_use_run_overrides_without_changing_defaults(
    tmp_path, monkeypatch
):
    adapter = HeldAdapter()
    async with harness(tmp_path, adapter) as (runtime, service, _store, loop):
        inputs = service.tasks
        inlet = await service.create_job(
            name="Build",
            agent_id="coder",
            schedule_type="task",
            run_overrides=AgentOverrides(model="openai/input", thinking_effort="low"),
            working_project_id=None,
        )
        identity = inlet.id
        first = await inputs.submit(
            identity,
            {
                "prompt": "First",
                "run_overrides": {"model": "openai/request", "thinking_effort": "high"},
            },
            request_id="one",
        )
        await asyncio.wait_for(adapter.entered.wait(), 2)
        chats = FakeChats(owners={"tg-main": "coder"})
        service.set_chat_delivery(chats)
        await service.update_job(
            identity,
            delivery=CronDelivery(kind="chat", channel_id="tg-main", platform_target="chat"),
        )
        second_body = {"prompt": "Follow up", "session_id": first["session_id"]}
        second = await inputs.submit(identity, second_body, request_id="two")
        assert second["session_id"] == first["session_id"]
        assert second["status"] == "queued"
        # Waiting for the HTTP result must not cancel admitted work.
        deadline = await inputs.wait(identity, "one", 0)
        assert deadline["status"] == "running" and "content" not in deadline
        active_run = next(
            run for run in runtime.chat_runs.active_runs() if run.session_id == first["session_id"]
        )
        entered_wait = asyncio.Event()
        original_wait = active_run.wait

        async def observed_wait():
            entered_wait.set()
            return await original_wait()

        monkeypatch.setattr(active_run, "wait", observed_wait)
        waiting = asyncio.create_task(inputs.wait(identity, "one", 30))
        await asyncio.wait_for(entered_wait.wait(), 2)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        # Queue drain has removed the item but its Run id is not durable yet.
        starting = asyncio.Event()
        admit = asyncio.Event()
        start_run = runtime.chat_sessions.start_run

        async def hold_admission(run):
            starting.set()
            await admit.wait()
            await start_run(run)

        monkeypatch.setattr(runtime.chat_sessions, "start_run", hold_admission)
        adapter.release.set()
        try:
            await asyncio.wait_for(starting.wait(), 2)
            receipt = await runtime.chat_sessions.lookup_accessor_input_async(
                f"{credential_key(inlet)}:two"
            )
            starting_input = await loop.lookup_accessor_input(
                receipt.input_id, request_hash=receipt.request_hash
            )
            assert starting_input.record.state == "queued" and starting_input.queued_item is None
            assert starting_input.run.accessor_input_id == receipt.input_id
        finally:
            admit.set()
        result = await inputs.wait(identity, "two", 2)
        assert result["status"] == "completed" and result["content"] == "second"
        assert (await inputs.result(identity, "one"))["content"] == "first"
        await service._notifications.flush()
        assert chats.sent == [("tg-main", "second", "chat", None)]
        assert [request["model_id"] for request in adapter.requests] == ["request", "input"]
        assert "program behind the automation" in str(adapter.requests[0]["messages"])
        assert [request["kwargs"]["thinking_effort"] for request in adapter.requests] == [
            "high",
            "low",
        ]
        metadata = await runtime.chat_sessions.get_metadata_async(
            (
                await runtime.chat_sessions.lookup_accessor_input_async(
                    f"{credential_key(inlet)}:one"
                )
            ).address
        )
        assert metadata["agent_overrides"]["model"] == "openai/base"
        third = await inputs.submit(identity, {"prompt": "Independent"}, request_id="three")
        assert third["session_id"] != first["session_id"]
        await inputs.wait(identity, "three", 2)


@asynccontextmanager
async def parallel_failures(tmp_path, monkeypatch, budget):
    """Two admitted tasks with distinct destinations. Pause the first outcome write."""
    entered, release = asyncio.Event(), asyncio.Event()
    fail_chat = asyncio.Event()

    class ParallelTasks(StubAdapter):
        @override
        async def send(self, messages: Any, *, model_id: str, **kwargs: Any) -> Any:
            if "Second program request" in str(messages):
                await fail_chat.wait()
                raise RuntimeError("Request failed")
            await asyncio.Future()

    async with harness(tmp_path, ParallelTasks([])) as (runtime, service, _store, _loop):
        chats = FakeChats(owners={"tg-main": "coder"})
        service.set_chat_delivery(chats)
        job = await service.create_job(
            name="Build",
            agent_id="coder",
            schedule_type="task",
            remaining_runs=budget,
            working_project_id=None,
            delivery=CronDelivery(kind="app"),
        )
        first = await service.tasks.submit(
            job.id, {"prompt": "First program request"}, request_id="first"
        )
        await service.update_job(
            job.id, delivery=CronDelivery(kind="chat", channel_id="tg-main", platform_target="chat")
        )
        save = service._execution._save_terminal

        async def hold_first_failure(current):
            if not entered.is_set():
                entered.set()
                await release.wait()
            return await save(current)

        monkeypatch.setattr(service._execution, "_save_terminal", hold_first_failure)
        try:
            second = await service.tasks.submit(
                job.id, {"prompt": "Second program request"}, request_id="second"
            )
            yield SimpleNamespace(
                app=runtime.chat_runs.get(first["run_id"]),
                chat=runtime.chat_runs.get(second["run_id"]),
                fail_chat=fail_chat,
                saving=entered,
                save=release,
                latest=lambda: service.get_job(job.id),
                chats=chats,
            )
        finally:
            release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [None, 2])
async def test_overlapping_failures_do_not_send_another_tasks_error_to_chat(
    tmp_path, monkeypatch, budget
):
    async with parallel_failures(tmp_path, monkeypatch, budget) as tasks:
        tasks.fail_chat.set()
        await asyncio.wait_for(tasks.saving.wait(), 2)
        tasks.app.request_cancel()
        await asyncio.wait_for(tasks.app.wait_settled(), 2)
        tasks.save.set()
        await asyncio.wait_for(tasks.chat.wait_settled(), 2)
        latest = tasks.latest()
        assert latest.last_run_id == tasks.app.id
        assert latest.last_error == "Program task cancelled"
        assert latest.consecutive_failures == 2
        assert latest.status == ("failed" if budget else "active")
        assert not latest.notifications and not tasks.chats.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("delayed", ["first", "last"])
async def test_final_task_alert_follows_session_finish_order(tmp_path, monkeypatch, delayed):
    observing, observe = asyncio.Event(), asyncio.Event()
    async with parallel_failures(tmp_path, monkeypatch, 2) as tasks:
        # Both outcomes commit to Chat before either observer settles the job.
        # Hold one observer before accounting and the other during persistence.
        waiting = tasks.app if delayed == "first" else tasks.chat
        notify = waiting.notify_completion

        async def delayed_observer(status):
            observing.set()
            await observe.wait()
            return await notify(status)

        monkeypatch.setattr(waiting, "notify_completion", delayed_observer)
        tasks.app.request_cancel()
        try:
            await asyncio.wait_for((observing if delayed == "first" else tasks.saving).wait(), 2)
            tasks.fail_chat.set()
            await asyncio.wait_for((tasks.saving if delayed == "first" else observing).wait(), 2)
            (observe if delayed == "first" else tasks.save).set()
            await asyncio.wait_for(tasks.app.wait_settled(), 2)
        finally:
            observe.set()
            tasks.save.set()
        await asyncio.wait_for(tasks.chat.wait_settled(), 2)
        latest = tasks.latest()
        assert latest.status == "failed" and latest.last_run_id == tasks.chat.id
        assert latest.last_error == "Program task failed" and latest.consecutive_failures == 2
        [warning] = latest.notifications
        assert warning.platform_target == "chat"
        assert "failed and will not run again. Last error: Program task failed" in warning.text


@pytest.mark.asyncio
async def test_manual_retry_keeps_the_program_request_and_its_receipt_separate(tmp_path):
    adapter = StubAdapter([RuntimeError("provider unavailable"), {"content": "finished"}])
    async with harness(tmp_path, adapter) as (runtime, service, _store, _loop):
        chats = FakeChats(owners={"tg-main": "coder"})
        service.set_chat_delivery(chats)
        job = await service.create_job(
            name="Build",
            agent_id="coder",
            schedule_type="task",
            remaining_runs=1,
            working_project_id=None,
            delivery=CronDelivery(kind="chat", channel_id="tg-main", platform_target="chat"),
        )
        await service.tasks.submit(
            job.id,
            {"prompt": "Build", "run_overrides": {"model": "openai/request"}},
            request_id="one",
        )
        failed = await service.tasks.wait(job.id, "one", 2)
        assert failed["status"] == "failed"
        address = SessionAddress(None, "coder", failed["session_id"])
        session = await runtime.chat_sessions.get_async(address)
        retry = await runtime.trigger_service.retry_run(
            address, run_id=failed["run_id"], generation_id=session.generation_id
        )
        assert (await retry.wait()).content == "finished"
        assert retry.schedule_id == job.id and retry.accessor_input_id is None
        assert [request["model_id"] for request in adapter.requests] == ["request", "request"]
        assert await service.tasks.result(job.id, "one") == failed
        assert service.get_job(job.id).last_run_id == failed["run_id"]
        assert service.get_job(job.id).remaining_runs == 0
        assert not any(n.text == "finished" for n in service.get_job(job.id).notifications)


@pytest.mark.asyncio
async def test_wait_returns_the_durable_status_when_the_queue_entry_is_removed(
    tmp_path, monkeypatch
):
    adapter = HeldAdapter()
    async with harness(tmp_path, adapter) as (runtime, service, _store, loop):
        inputs = service.tasks
        inlet = await service.create_job(
            name="Tasks", agent_id="coder", schedule_type="task", working_project_id=None
        )
        identity = inlet.id
        first = await inputs.submit(identity, {"prompt": "first"}, request_id="one")
        await adapter.entered.wait()
        second = await inputs.submit(
            identity, {"prompt": "second", "session_id": first["session_id"]}, request_id="two"
        )
        assert second["status"] == "queued"
        entered_wait = asyncio.Event()
        original_lookup = loop.lookup_accessor_input

        async def lookup(*args, **kwargs):
            submission = await original_lookup(*args, **kwargs)
            entered_wait.set()
            return submission

        monkeypatch.setattr(loop, "lookup_accessor_input", lookup)
        waiting = asyncio.create_task(inputs.wait(identity, "two", 30))
        try:
            await entered_wait.wait()
            await runtime.chat_runs.clear_queued_async(
                "coder", first["session_id"], project_id=None
            )
            assert (await waiting)["status"] == "removed"
        finally:
            adapter.release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["archived", "replaced", "replaced-during-read"])
async def test_terminal_result_becomes_unavailable_if_its_session_is_gone(
    tmp_path, monkeypatch, change
):
    async with harness(tmp_path) as (runtime, service, _store, _loop):
        inputs = service.tasks
        inlet = await service.create_job(
            name="Tasks", agent_id="coder", schedule_type="task", working_project_id=None
        )
        identity = inlet.id
        accepted = await inputs.submit(identity, {"prompt": "One task"}, request_id="one")
        assert (await inputs.wait(identity, "one", 2))["content"] == "answer"

        async def changed_session(*_args, **_kwargs):
            if change == "archived":
                raise SessionNotFoundError("Archived while reading the receipt")
            return SimpleNamespace(generation_id="replacement")

        if change == "replaced-during-read":
            load_result = ChatSession.load_run_result_async

            async def replace_then_read(session: ChatSession, **kwargs: Any):
                await runtime.chat_sessions.archive(session.address)
                await runtime.chat_sessions.run_async(
                    runtime.chat_sessions.create, "coder", accepted["session_id"]
                )
                return await load_result(session, **kwargs)

            monkeypatch.setattr(ChatSession, "load_run_result_async", replace_then_read)
        else:
            monkeypatch.setattr(runtime.chat_sessions, "get_async", changed_session)
        result = await inputs.result(identity, "one")

        assert result["status"] == "unavailable"
        assert result["session_id"] == accepted["session_id"]
        assert "content" not in result


@pytest.mark.asyncio
async def test_receipts_are_scoped_retryable_and_survive_a_service_restart(tmp_path):
    async with harness(tmp_path) as (runtime, service, store, loop):
        inputs = service.tasks
        first = await service.create_job(
            name="First", agent_id="coder", schedule_type="task", working_project_id=None
        )
        second = await service.create_job(
            name="Second", agent_id="coder", schedule_type="task", working_project_id=None
        )
        body = {"prompt": "Do this"}
        receipt = await inputs.submit(first.id, body, request_id="retry")
        await inputs.wait(first.id, "retry", 2)
        reopened_service = make_service(tmp_path, runtime, loop, store)
        await reopened_service.load_projection()
        reopened = reopened_service.tasks
        replay = await reopened.submit(first.id, {**body, "wait": True}, request_id="retry")
        assert replay["run_id"] == (await inputs.result(first.id, "retry"))["run_id"]
        assert replay["session_id"] == receipt["session_id"]
        with pytest.raises(AccessorInputConflictError):
            await reopened.submit(first.id, {"prompt": "Different"}, request_id="retry")
        with pytest.raises(DirectInputNotFoundError):
            await reopened.result(second.id, "retry")
        with pytest.raises(DirectInputNotFoundError):
            await reopened.submit(
                second.id,
                {"prompt": "Continue", "session_id": receipt["session_id"]},
                request_id="other",
            )


@pytest.mark.asyncio
async def test_task_input_credentials_and_requests_follow_only_the_authorized_directory(
    tmp_path, monkeypatch
):
    remote = SshDirectory("builder", "/project")
    async with harness(tmp_path) as (runtime, service, store, loop):
        inputs = service.tasks
        project = SimpleNamespace(ssh_directory=remote)
        runtime.projects._projects["remote"] = project
        runtime.agents._agent = replace(runtime.agents._agent, root_project_id="remote")
        fields = {"name": "Tasks", "agent_id": "coder", "schedule_type": "task"}
        local = await service.create_job(**fields, working_project_id=None)
        identity = local.id
        local_secret = await service.webhook_secret(identity)
        session = runtime.chat_sessions.create(
            "coder",
            working_project_id="remote",
            metadata={"input_source_id": credential_key(local)},
        )
        with pytest.raises(SshProjectAccessError):
            await inputs.submit(
                identity, {"prompt": "Continue", "session_id": session.id}, request_id="other"
            )
        changed = await service.update_job(
            identity, working_project_id="remote", allowed_ssh_directory="operator"
        )
        assert changed.ssh_target == remote
        with ssh_work_scope(False):
            for call in (service.webhook_secret, service.rotate_webhook_secret):
                with pytest.raises(SshProjectAccessError):
                    await call(identity)
        assert not await inputs.authenticate(identity, f"Bearer {local_secret}", submitting=True)
        secret = await service.webhook_secret(identity)
        key = await inputs.authenticate(identity, f"Bearer {secret}", submitting=True)
        assert key == credential_key(changed) and key != credential_key(local)
        accepted = []

        async def accept(*_args, **options):
            accepted.append((options["input_source_id"], ssh_work_authority()))
            return SimpleNamespace(
                record=SimpleNamespace(address=SimpleNamespace(session_id="session"), run_id=None)
            )

        async def result(*_args, **_options):
            return {}

        monkeypatch.setattr(loop, "submit_accessor_input", accept)
        monkeypatch.setattr(inputs, "result", result)
        await inputs.submit(identity, {"prompt": "first"}, request_id="first")
        assert accepted == [(key, remote)]
        project.ssh_directory = SshDirectory("builder", "/different")
        assert not await inputs.authenticate(identity, f"Bearer {secret}", submitting=True)
        with pytest.raises(SshProjectAccessError):
            await inputs.submit(identity, {"prompt": "second"}, request_id="second")
        assert accepted == [(key, remote)]


@pytest.mark.asyncio
async def test_task_secret_rotation_pause_and_revocation(tmp_path, monkeypatch):
    async with harness(tmp_path) as (_runtime, service, store, _loop):
        job = await service.create_job(
            name="Tasks", agent_id="coder", schedule_type="task", working_project_id=None
        )
        identity = job.id
        inputs = service.tasks
        original = await service.webhook_secret(identity)
        assert await inputs.authenticate(identity, f"Bearer {original}", submitting=True)
        replacement = await service.rotate_webhook_secret(identity)
        assert not await inputs.authenticate(identity, f"Bearer {original}", submitting=True)
        await service.disable_job(identity)
        assert not await inputs.authenticate(identity, f"Bearer {replacement}", submitting=True)
        assert await inputs.authenticate(identity, f"Bearer {replacement}", submitting=False)

        def unavailable(*_args):
            raise SecretStoreError("credentials unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(store, "entry", unavailable)
            for candidate in (identity, "unknown"):
                assert not await inputs.authenticate(
                    candidate, f"Bearer {replacement}", submitting=False
                )
        await service.delete_job(identity)
        assert not await inputs.authenticate(identity, f"Bearer {replacement}", submitting=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("published", [False, True])
async def test_task_claim_and_budget_follow_the_published_catalog(tmp_path, monkeypatch, published):
    def interrupt(patch):
        if published:
            fail_cron_sync(patch, tmp_path)
        else:

            def unavailable(_jobs):
                raise CronStorageError("unavailable")

            patch.setattr(service, "_write_jobs", unavailable)

    adapter = HeldAdapter()
    async with harness(tmp_path, adapter) as (runtime, service, store, loop):
        job = await service.create_job(
            name="Tasks",
            agent_id="coder",
            schedule_type="task",
            session_rule="same",
            remaining_runs=2,
            working_project_id=None,
        )
        tasks = service.tasks
        with monkeypatch.context() as interrupted:
            interrupt(interrupted)
            with pytest.raises(DirectInputUnavailableError):
                await tasks.submit(job.id, {"prompt": "First"}, request_id="one")
        pending = service.get_job(job.id)
        assert (pending.pending_task_id is not None) is published and pending.remaining_runs == 2
        assert pending == make_service(tmp_path, runtime, loop, store).get_job(job.id)
        with pytest.raises(DirectInputNotFoundError):
            await tasks.result(job.id, "one")

        if published:
            # Even a no-op edit can publish a pending claim's reconciliation.
            with monkeypatch.context() as interrupted:
                interrupt(interrupted)
                with pytest.raises(CronDurabilityError) as edited:
                    await service.update_job(job.id, name=job.name)
                assert edited.value.result.pending_task_id is None
                assert edited.value.result.remaining_runs == 2
                with pytest.raises(DirectInputUnavailableError):
                    await tasks.submit(job.id, {"prompt": "First"}, request_id="one")
                # While the previous claim cannot be cleared durably, the next
                # request must not introduce another claim.
                with pytest.raises(DirectInputUnavailableError):
                    await tasks.submit(job.id, {"prompt": "Second"}, request_id="two")
                assert service.get_job(job.id).pending_task_id is None

        # A missing receipt allows the next submission. Interrupt the next
        # catalog write only after Chat has accepted that request.
        submit = tasks.chat.submit_accessor_input
        with monkeypatch.context() as interrupted:

            async def accept_then_interrupt(*args, **kwargs):
                result = await submit(*args, **kwargs)
                interrupt(interrupted)
                return result

            interrupted.setattr(tasks.chat, "submit_accessor_input", accept_then_interrupt)
            with pytest.raises(CronDurabilityError) as accepted:
                await tasks.submit(job.id, {"prompt": "First"}, request_id="one")
            if not published:
                with pytest.raises(CronDurabilityError) as repeated:
                    await tasks.submit(job.id, {"prompt": "First"}, request_id="one")
                assert repeated.value.result["session_id"] == accepted.value.result["session_id"]
                with pytest.raises(DirectInputUnavailableError):
                    await tasks.submit(job.id, {"prompt": "Second"}, request_id="two")
        if not published:
            await tasks.submit(job.id, {"prompt": "First"}, request_id="one")
        adapter.release.set()
        settled = service.get_job(job.id)
        assert settled.pending_task_id is None and settled.remaining_runs == 1
        assert settled.same_session_id == accepted.value.result["session_id"]
        assert (await tasks.wait(job.id, "one", 2))["status"] == "completed"
        await service.update_job(job.id, name="Updated")
        assert make_service(tmp_path, runtime, loop, store).get_job(job.id).remaining_runs == 1
        assert len(adapter.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("rule", ["same", "pinned"])
async def test_task_retry_recovers_its_session_and_budget_from_the_accepted_receipt(
    tmp_path, monkeypatch, rule
):
    adapter = StubAdapter([{"content": "first result"}, {"content": "second result"}])
    async with harness(tmp_path, adapter) as (runtime, service, store, loop):
        pinned = runtime.chat_sessions.create("coder") if rule == "pinned" else None
        job = await service.create_job(
            name="Tasks",
            agent_id="coder",
            schedule_type="task",
            session_rule=rule,
            working_project_id=None,
            session_id=pinned.id if pinned else None,
            remaining_runs=2,
            permission_rules={"write": "scratch"},
        )

        async def interrupted(current):
            if current.pending_task_id:
                raise OSError("process stopped after Chat accepted the request")

        # A lost completion observer models a process that died after admission.
        runtime.stop_task_observer()
        with monkeypatch.context() as crash:
            crash.setattr(service.tasks, "reconcile", interrupted)
            with pytest.raises(OSError):
                await service.tasks.submit(job.id, {"prompt": "first"}, request_id="one")
        first = await service.tasks.wait(job.id, "one", 2)
        assert first["content"] == "first result"
        recovered = make_service(tmp_path, runtime, loop, store)
        runtime.chat_runs.add_run_started_callback(recovered.tasks.run_started)
        await recovered.start()
        try:
            restored_job = recovered.get_job(job.id)
            assert restored_job.remaining_runs == 1 and restored_job.pending_task_id is None
            assert (
                restored_job.last_outcome == "success"
                and restored_job.last_run_id == first["run_id"]
            )
        finally:
            await recovered.aclose()
        replay = await recovered.tasks.submit(job.id, {"prompt": "first"}, request_id="one")
        assert replay == first
        second = await recovered.tasks.submit(job.id, {"prompt": "second"}, request_id="two")
        assert second["session_id"] == first["session_id"]
        assert (await recovered.tasks.wait(job.id, "two", 2))["content"] == "second result"
        assert recovered.get_job(job.id).remaining_runs == 0
        assert recovered.get_job(job.id).status == "completed"
        assert (
            await recovered.tasks.submit(job.id, {"prompt": "first"}, request_id="one")
        ) == first
        with pytest.raises(DirectInputNotFoundError):
            await recovered.tasks.submit(job.id, {"prompt": "third"}, request_id="three")
        assert len(adapter.requests) == 2
        session = runtime.chat_sessions.get(SessionAddress(None, "coder", first["session_id"]))
        assert [
            run["automation"]["id"] for run in session.read_chat_history_snapshot(limit=None).runs
        ] == [job.id, job.id]
        if pinned is not None:
            assert pinned.id == first["session_id"]
            assert runtime.chat_sessions.metadata_value(pinned.address, "input_source_id") is None


@pytest.mark.asyncio
async def test_same_program_session_cannot_cross_an_ssh_project_rebinding(tmp_path):
    original = SshDirectory("builder", "/one")
    replacement = SshDirectory("builder", "/two")
    adapter = StubAdapter([{"content": "old result"}, {"content": "new result"}])
    async with harness(tmp_path, adapter) as (runtime, service, _store, _loop):

        @dataclass(frozen=True)
        class RemoteProject(StubProject):
            source_snapshot: Path | None = None
            ssh_directory: Any = None

        project = RemoteProject("remote", str(tmp_path), [], ssh_directory=original)
        runtime.projects._projects["remote"] = project
        job = await service.create_job(
            name="Build",
            agent_id="coder",
            working_project_id="remote",
            schedule_type="task",
            session_rule="same",
            allowed_ssh_directory="operator",
        )
        first = await service.tasks.submit(
            job.id, {"prompt": "Old private context"}, request_id="one"
        )
        assert (await service.tasks.wait(job.id, "one", 2))["content"] == "old result"
        old_job = service.get_job(job.id)
        assert old_job.same_session_id == first["session_id"]
        old_secret = await service.webhook_secret(job.id)

        runtime.projects._projects["remote"] = replace(project, ssh_directory=replacement)
        changed = await service.update_job(
            job.id, working_project_id="remote", allowed_ssh_directory="operator"
        )
        assert changed.ssh_target == replacement
        new_secret = await service.webhook_secret(job.id)
        assert new_secret != old_secret
        assert await service.tasks.authenticate(job.id, f"Bearer {new_secret}", submitting=True)
        with pytest.raises(DirectInputNotFoundError):
            await service.tasks.submit(
                job.id,
                {"prompt": "Continue", "session_id": first["session_id"]},
                request_id="explicit",
            )
        # Also cover a binding recovered from older state after reauthorization.
        service._jobs[job.id].same_session_id = first["session_id"]
        service._jobs[job.id].same_session_generation = old_job.same_session_generation
        second = await service.tasks.submit(job.id, {"prompt": "New task"}, request_id="two")
        assert (await service.tasks.wait(job.id, "two", 2))["content"] == "new result"
        assert second["session_id"] != first["session_id"]
        assert service.get_job(job.id).same_session_id == second["session_id"]
        assert "Old private context" not in str(adapter.requests[-1]["messages"])
        assert runtime.chat_sessions.metadata_value(
            SessionAddress(None, "coder", second["session_id"]), "input_source_id"
        ) == credential_key(changed)


@pytest.mark.asyncio
@pytest.mark.parametrize(("rule", "pause"), [("new", False), ("same", False), ("same", True)])
async def test_finite_tasks_wait_for_every_accepted_run_before_finishing(
    tmp_path, monkeypatch, rule, pause
):
    first_gate, second_gate = asyncio.Event(), asyncio.Event()

    class TasksAdapter(StubAdapter):
        @override
        async def send(self, messages: Any, *, model_id: str, **kwargs: Any) -> Any:
            if "Second program request" in str(messages):
                await second_gate.wait()
                raise RuntimeError("The final request could not finish")
            await first_gate.wait()
            return await super().send(messages, model_id=model_id, **kwargs)

    async with harness(tmp_path, TasksAdapter([{"content": "first answer"}])) as (
        runtime,
        service,
        store,
        loop,
    ):
        job = await service.create_job(
            name="Finite tasks",
            agent_id="coder",
            schedule_type="task",
            session_rule=rule,
            remaining_runs=2,
            working_project_id=None,
        )
        await service.tasks.submit(job.id, {"prompt": "First program request"}, request_id="first")
        await service.tasks.submit(
            job.id, {"prompt": "Second program request"}, request_id="second"
        )
        if pause:
            await service.disable_job(job.id)
        pending_status = "paused" if pause else "active"
        first_gate.set()
        assert (await service.tasks.wait(job.id, "first", 2))["status"] == "completed"
        assert (
            service.get_job(job.id).remaining_runs == 0
            and service.get_job(job.id).status == pending_status
        )
        # Restart after admission of the final request still sees Chat's pending work.
        reopened = make_service(tmp_path, runtime, loop, store)
        await reopened.start()
        assert reopened.get_job(job.id).status == pending_status
        await reopened.aclose()

        # The Session commits its terminal receipt, but the catalog write is lost.
        with monkeypatch.context() as crash:

            async def skip_last_checkpoint(*_args, **_kwargs):
                return Checkpoint.FAILED

            crash.setattr(service._execution, "_save_jobs_after_fire", skip_last_checkpoint)
            second_gate.set()
            assert (await service.tasks.wait(job.id, "second", 3))["status"] == "failed"
            assert service.get_job(job.id).status == "failed"
        restored = make_service(tmp_path, runtime, loop, store)
        await restored.start()
        try:
            assert restored.get_job(job.id).status == "failed"
            assert restored.get_job(job.id).last_outcome == "failed"
        finally:
            await restored.aclose()
