"""Concrete program tasks through durable Chat acceptance and the shared Queue."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, override

import pytest

from core.automation.inputs import DirectInputError, DirectInputNotFoundError, DirectInputService
from core.computers.ssh import SshDirectory
from core.projects.projects import SshProjectAccessError
from core.runs import ChatRunManager
from core.secrets import SecretStoreError
from core.sessions import ChatSession
from core.sessions.errors import AccessorInputConflictError, SessionNotFoundError
from core.utils.ssh_authority import ssh_work_authority, ssh_work_scope
from tests.core.automation.cron_test_support import secret_store
from tests.core.chat.chat_loop_support import StubAdapter, StubAgent, StubRuntime, build_chat_loop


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
    store = secret_store(tmp_path)
    service = DirectInputService(
        tmp_path,
        chat=loop,
        sessions=runtime.chat_sessions,
        resolver=runtime.agent_resolver,
        secret_store=store,
    )
    try:
        yield runtime, service, store, loop
    finally:
        await runtime.chat_runs.aclose()
        runtime.chat_sessions.close()


@pytest.mark.asyncio
async def test_tasks_queue_continue_and_use_run_overrides_without_changing_defaults(
    tmp_path, monkeypatch
):
    adapter = HeldAdapter()
    async with harness(tmp_path, adapter) as (runtime, inputs, _store, _loop):
        inlet = await inputs.configure(
            None,
            {
                "name": "Build",
                "agent_id": "coder",
                "run_overrides": {"model": "openai/input", "thinking_effort": "low"},
            },
        )
        identity = inlet["id"]
        first = await inputs.submit(
            identity,
            {
                "prompt": "First",
                "run_overrides": {"model": "openai/request", "thinking_effort": "high"},
            },
            request_id="one",
        )
        await asyncio.wait_for(adapter.entered.wait(), 2)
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
        adapter.release.set()
        result = await inputs.wait(identity, "two", 2)
        assert result["status"] == "completed" and result["content"] == "second"
        assert (await inputs.result(identity, "one"))["content"] == "first"
        assert [request["model_id"] for request in adapter.requests] == ["request", "input"]
        assert "program behind the Task input" in str(adapter.requests[0]["messages"])
        assert [request["kwargs"]["thinking_effort"] for request in adapter.requests] == [
            "high",
            "low",
        ]
        metadata = await runtime.chat_sessions.get_metadata_async(
            (await runtime.chat_sessions.lookup_accessor_input_async(f"{identity}:one")).address
        )
        assert metadata["agent_overrides"]["model"] == "openai/base"
        third = await inputs.submit(identity, {"prompt": "Independent"}, request_id="three")
        assert third["session_id"] != first["session_id"]
        await inputs.wait(identity, "three", 2)


@pytest.mark.asyncio
async def test_wait_returns_the_durable_status_when_the_queue_entry_is_removed(
    tmp_path, monkeypatch
):
    adapter = HeldAdapter()
    async with harness(tmp_path, adapter) as (runtime, inputs, _store, loop):
        inlet = await inputs.configure(None, {"name": "Tasks", "agent_id": "coder"})
        identity = inlet["id"]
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
    async with harness(tmp_path) as (runtime, inputs, _store, _loop):
        inlet = await inputs.configure(None, {"name": "Tasks", "agent_id": "coder"})
        identity = inlet["id"]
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
    async with harness(tmp_path) as (runtime, inputs, store, loop):
        first = await inputs.configure(None, {"name": "First", "agent_id": "coder"})
        second = await inputs.configure(None, {"name": "Second", "agent_id": "coder"})
        body = {"prompt": "Do this"}
        receipt = await inputs.submit(first["id"], body, request_id="retry")
        await inputs.wait(first["id"], "retry", 2)
        reopened = DirectInputService(
            tmp_path,
            chat=loop,
            sessions=runtime.chat_sessions,
            resolver=runtime.agent_resolver,
            secret_store=store,
        )
        replay = await reopened.submit(first["id"], {**body, "wait": True}, request_id="retry")
        assert replay["run_id"] == (await inputs.result(first["id"], "retry"))["run_id"]
        assert replay["session_id"] == receipt["session_id"]
        with pytest.raises(AccessorInputConflictError):
            await reopened.submit(first["id"], {"prompt": "Different"}, request_id="retry")
        with pytest.raises(DirectInputNotFoundError):
            await reopened.result(second["id"], "retry")
        with pytest.raises(DirectInputNotFoundError):
            await reopened.submit(
                second["id"],
                {"prompt": "Continue", "session_id": receipt["session_id"]},
                request_id="other",
            )


@pytest.mark.asyncio
async def test_task_input_credentials_and_requests_follow_only_the_authorized_directory(
    tmp_path, monkeypatch
):
    remote = SshDirectory("builder", "/project")
    async with harness(tmp_path) as (runtime, inputs, store, loop):
        project = SimpleNamespace(ssh_directory=remote)
        runtime.projects._projects["remote"] = project
        runtime.agents._agent = replace(runtime.agents._agent, root_project_id="remote")
        fields = {"name": "Tasks", "agent_id": "coder"}
        with ssh_work_scope(False):
            with pytest.raises(SshProjectAccessError):
                await inputs.configure(None, {**fields, "working_project_id": "remote"})
            local = await inputs.configure(None, fields)
            assert local["working_project_id"] is None
            identity = local["id"]
            local_secret = await inputs.secret(identity)
            with pytest.raises(SshProjectAccessError):
                await inputs.configure(identity, {"working_project_id": "remote"})
            session = runtime.chat_sessions.create(
                "coder", working_project_id="remote", metadata={"input_source_id": identity}
            )
        with pytest.raises(SshProjectAccessError):
            await inputs.submit(
                identity,
                {"prompt": "Continue", "session_id": session.id},
                request_id="continuation",
            )
        # A remote selection from an older configuration requires a fresh credential.
        path = tmp_path / "automation" / "inputs.json"
        legacy = json.loads(path.read_text(encoding="utf-8"))
        legacy["inputs"][0].pop("ssh_target")
        legacy["inputs"][0]["working_project_id"] = "remote"
        path.write_text(json.dumps(legacy), encoding="utf-8")
        inputs = DirectInputService(
            tmp_path,
            chat=loop,
            sessions=runtime.chat_sessions,
            resolver=runtime.agent_resolver,
            secret_store=store,
        )
        assert not await inputs.authenticate(identity, f"Bearer {local_secret}", submitting=False)
        with pytest.raises(DirectInputError, match="Update the Task input"):
            await inputs.rotate_secret(identity)
        await inputs.configure(identity, {"working_project_id": "remote"})
        inputs = DirectInputService(
            tmp_path,
            chat=loop,
            sessions=runtime.chat_sessions,
            resolver=runtime.agent_resolver,
            secret_store=store,
        )
        with ssh_work_scope(False):
            for call in (inputs.secret, inputs.rotate_secret):
                with pytest.raises(SshProjectAccessError):
                    await call(identity)
            with pytest.raises(SshProjectAccessError):
                await inputs.configure(identity, {"working_project_id": None})
        assert not await inputs.authenticate(identity, f"Bearer {local_secret}", submitting=True)
        secret = await inputs.secret(identity)
        key = await inputs.authenticate(identity, f"Bearer {secret}", submitting=True)
        assert key and key != identity
        accepted = []

        async def accept(*_args, **options):
            accepted.append((options["input_source_id"], ssh_work_authority()))

        async def result(*_args, **_options):
            return {}

        monkeypatch.setattr(loop, "submit_accessor_input", accept)
        monkeypatch.setattr(inputs, "result", result)
        await inputs.submit(identity, {"prompt": "first"}, request_id="first")
        assert accepted == [(key, remote)]
        project.ssh_directory = SshDirectory("builder", "/different")
        with pytest.raises(SshProjectAccessError):
            await inputs.submit(identity, {"prompt": "second"}, request_id="second")
        assert accepted == [(key, remote)]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_overrides", [False, True])
async def test_configuration_preserves_future_fields_and_revokes_secrets(
    tmp_path, missing_overrides, monkeypatch
):
    async with harness(tmp_path) as (runtime, inputs, store, loop):
        row = await inputs.configure(None, {"name": "Tasks", "agent_id": "coder"})
        identity = row["id"]
        original = await inputs.secret(identity)
        assert await inputs.authenticate(identity, f"Bearer {original}", submitting=True)
        replacement = await inputs.rotate_secret(identity)
        assert not await inputs.authenticate(identity, f"Bearer {original}", submitting=True)
        assert await inputs.authenticate(identity, f"Bearer {replacement}", submitting=True)
        path = tmp_path / "automation" / "inputs.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        document["future"] = {"keep": True}
        document["inputs"][0]["future"] = 42
        if missing_overrides:
            del document["inputs"][0]["run_overrides"]
        path.write_text(json.dumps(document), encoding="utf-8")
        if missing_overrides:
            inputs = DirectInputService(
                tmp_path,
                chat=loop,
                sessions=runtime.chat_sessions,
                resolver=runtime.agent_resolver,
                secret_store=store,
            )
        await inputs.configure(identity, {"enabled": False})
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["future"] == {"keep": True} and saved["inputs"][0]["future"] == 42
        assert saved["inputs"][0]["enabled"] is False
        assert saved["inputs"][0].get("run_overrides", {}) == {}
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
        with pytest.raises(DirectInputError):
            await inputs.configure(identity, {"run_overrides": {"permission_ceiling": {}}})
        await inputs.delete(identity)
        assert not await inputs.authenticate(identity, f"Bearer {replacement}", submitting=False)
