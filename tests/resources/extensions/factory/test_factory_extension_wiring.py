"""End-to-end wiring tests for the Simplified Factory Jobs extension."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from core.agents.temporary import TemporaryAgentRegistry
from core.automation.cron import CronStorageError
from core.database import DatabaseUnavailableError, open_offline_database
from core.extensions import ExtensionAPI, SessionRequestContext
from core.extensions.databases import extension_database_spec
from core.extensions.extensions import ExtensionDeclarations
from core.extensions.operations import ExtensionHost
from core.sessions import SessionAddress
from resources.extensions.factory import register
from resources.extensions.factory.extension import FactoryExtension
from resources.extensions.factory.store import (
    DATABASE_NAME,
    MIGRATIONS,
    SCHEMA_SQL,
    FactoryError,
    FactoryStore,
)
from tests.resources.extensions.factory.factory_test_support import FakeHost, FakeTriggers

type Json = dict[str, Any]


class _FakeTemporaryAgents:
    def __init__(self, initial_groups: list[str] | None = None) -> None:
        self._groups = list(initial_groups or [])
        self._bindings: dict[str, Any] = {}
        self.closed: list[str] = []
        self.archived: list[str] = []
        self.created: list[tuple[str, str, Any, str | None]] = []
        self.started: list[tuple[str, str, Any]] = []

    async def groups(self, *, after: str = "", limit: int = 100) -> list[str]:
        items = [g for g in sorted(self._groups) if g > after]
        return items[:limit]

    async def close_group(
        self, group_id: str, reason: str = "extension", *, withdraw_inputs: bool = False
    ) -> dict[str, Any]:
        self.closed.append(group_id)
        return {"closed": True}

    async def archive_group(self, group_id: str) -> int:
        self.archived.append(group_id)
        return 1

    async def create(
        self,
        group_id: str,
        participant_id: str,
        config: Any,
        *,
        project_id: str | None = None,
    ) -> Any:
        self.created.append((group_id, participant_id, config, project_id))
        binding = SimpleNamespace(
            config={
                **TemporaryAgentRegistry._config_values(config),
                "working_project_id": project_id,
            },
            address=SessionAddress(None, config.identity_agent, "session-" + group_id),
            owner_name="factory",
            group_id=group_id,
            participant_id=participant_id,
            generation_id="gen-1",
        )
        self._bindings[group_id] = binding
        return binding

    async def open_group(self, group_id: str) -> Any:
        return SimpleNamespace(group_id=group_id, epoch="ep-1")

    async def start(self, handle: Any, participant_id: str, run_input: Any) -> Any:
        self.started.append((handle.group_id, participant_id, run_input))
        return SimpleNamespace(run_id=f"run-{len(self.started)}", existing=False, status="running")

    def has_descendants(self, *args: Any) -> bool:
        return False

    async def owned_runs(self, group_id: str, run_ids: list[str]) -> dict[str, Any]:
        return {}

    async def list(self, group_id: str, *, limit: int = 100) -> list[Any]:
        return [self._bindings[group_id]] if group_id in self._bindings else []


class _FakeIdentitiesHost(FakeHost):
    def __init__(self, directory: Path, initial_groups: list[str] | None = None) -> None:
        super().__init__(directory)
        self.temporary_agents = _FakeTemporaryAgents(initial_groups)
        self.services = SimpleNamespace(query=self._query)
        self.identity_agents = SimpleNamespace(
            get=self._get_identity,
            create=self._create_identity,
            profiles=self._profiles,
        )
        self.database: Any = None
        (directory / "project").mkdir(parents=True, exist_ok=True)
        self.catalog_data = {
            "tools": [],
            "tool_activations": [],
            "projects": [
                {
                    "id": "project",
                    "display_name": "Project",
                    "cwd": str(directory / "project"),
                    "agent_profiles": [],
                }
            ],
            "agents": [
                {
                    "id": "leader",
                    "name": "Leader",
                    "placement": "personal",
                    "model": "test/leader",
                }
            ],
            "models": [{"id": "test/leader"}],
            "permission_profiles": [],
            "default_model": "test/leader",
        }

    async def open_database(self, name: str, schema: str, migrations: tuple[Any, ...] = ()) -> Any:
        spec = extension_database_spec(
            self.data_dir, "factory", name, schema, migrations=migrations
        )
        self.database = open_offline_database(spec)
        return self.database

    async def _query(self, method: str, params: Json) -> Json:
        if method == "agent.describe_profiles":
            return {
                "profiles": [
                    {
                        "agent_id": aid,
                        "agent_name": "Leader",
                        "agent_placement": "personal",
                        "profile_available": True,
                        "created_by_factory": False,
                        "incarnation": "inc-1",
                    }
                    for aid in params.get("agent_ids", [])
                ]
            }
        if method == "agent.acknowledge_profiles":
            return {"acknowledged": len(params.get("assignments", []))}
        raise AssertionError(f"Unexpected service query: {method}")

    async def _profiles(self, agent_ids: list[str]) -> Json:
        return {
            aid: {
                "agent_id": aid,
                "agent_name": "Leader",
                "agent_placement": "personal",
                "profile_available": True,
                "created_by_factory": False,
                "incarnation": "inc-1",
            }
            for aid in agent_ids
        }

    async def _get_identity(self, agent_id: str) -> Json:
        return {
            "agent_id": agent_id,
            "name": "Leader",
            "placement": "personal",
            "model": "test/leader",
            "created_by_owner": False,
            "extension_owner": "",
            "incarnation": "inc-1",
        }

    async def _create_identity(self, agent_id: str, **config: Any) -> Json:
        return {
            "id": agent_id,
            "name": config.get("name", agent_id),
            "placement": "personal",
            "model": config.get("model", "test/leader"),
            "created_by_owner": True,
            "extension_owner": "factory",
            "incarnation": "inc-1",
        }


def _build_service() -> tuple[ExtensionAPI, ExtensionDeclarations, FactoryExtension]:
    declarations = ExtensionDeclarations()
    config: Json = {"wip_limit": 2}
    api = ExtensionAPI(
        "factory", declarations, config={}, logger=None, config_provider=lambda: dict(config)
    )
    register(api)
    handler = next(tool.handler for tool in declarations.tools if tool.name == "factory")
    service = handler.__self__  # type: ignore[attr-defined]
    assert isinstance(service, FactoryExtension)
    return api, declarations, service


def test_registration_surfaces() -> None:
    api, declarations, _service = _build_service()

    assert "model.list" in declarations.pages[0].services
    assert [tool.name for tool in declarations.tools if not tool.session_scoped] == ["factory"]
    assert {tool.name for tool in declarations.tools if tool.session_scoped} == {
        "factory_job_status",
        "factory_jobs",
        "factory_members",
        "factory_settings",
        "factory_assignments",
        "factory_board",
    }
    assert declarations.settings_schema is not None
    assert [setting.key for setting in declarations.settings_schema] == ["wip_limit"]

    assert declarations.operations is not None
    op_names = set(declarations.operations.operations)
    assert "catalog" in op_names
    assert {
        "factory.list",
        "factory.get",
        "factory.create",
        "factory.update",
        "factory.archive",
        "member.list",
        "member.add",
        "member.create",
        "member.update",
        "member.retire",
        "agent.profile_targets",
        "conversation.get",
        "conversation.send",
        "conversation.stop",
        "job.list",
        "job.get",
        "job.create",
        "job.update",
        "job.delete",
        "job.trigger",
        "job.secret",
        "job_run.list",
        "job_run.get",
        "job_run.reply",
        "job_run.cancel",
        "dashboard.get",
        "assignment.get",
        "board.get",
        "review.resume",
    }.issubset(op_names)
    for legacy_prefix in ("workflow.", "card.", "task.", "topic.", "work."):
        assert not any(name.startswith(legacy_prefix) for name in op_names)
    assert declarations.operations.operations["job.secret"].secret is True
    assert declarations.operations.operations["job.list"].secret is False


@pytest.mark.asyncio
async def test_startup_archives_legacy_groups_and_syncs_triggers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api, _decl, service = _build_service()
    host = _FakeIdentitiesHost(
        tmp_path,
        initial_groups=["card-legacy-1", "fjob.run-1", "native.exec-active"],
    )
    # Seed an active native execution so native.exec-active is preserved.
    db = await host.open_database(DATABASE_NAME, SCHEMA_SQL, MIGRATIONS)
    store = FactoryStore(db)
    fac = await store.native.create_factory(
        "project", leader_agent_id="leader", name="Test Factory"
    )
    topic = await store.native.create_topic(
        fac["id"],
        "Chat",
        participants=[fac["leader_member_id"]],
        direct_member_id=fac["leader_member_id"],
    )
    await store.native.create_execution(
        fac["id"],
        "topic",
        topic["id"],
        fac["leader_member_id"],
        1,
        group_id="native.exec-active",
        participant_id=fac["leader_member_id"],
    )
    job = await store.jobs.create_job(
        fac["id"],
        name="Nightly",
        prompt="Run checks",
        triggers=[{"id": "trg1", "type": "schedule", "schedule": "0 9 * * *", "enabled": True}],
    )
    broken = await store.jobs.create_job(fac["id"], name="Broken record", prompt="Keep")
    await store.jobs.database.write_async(
        lambda conn: conn.execute(
            "UPDATE factory_jobs SET body_json=? WHERE id=?", ("[]", broken["id"])
        )
    )
    db.close()

    # The optional scheduler may still be recovering when the Factory starts.
    assert isinstance(host.triggers, FakeTriggers)
    retained_key = f"job:{fac['id']}:{broken['id']}:retained"
    await host.triggers.create(retained_key, name="Retained", schedule="webhook", enabled=True)
    list_triggers = host.triggers.list
    available = asyncio.Event()
    waiting = asyncio.Event()

    def inventory() -> list[Json]:
        if not available.is_set():
            raise CronStorageError("Cron storage is unreadable")
        return list_triggers()

    async def wait_for_repair(delay: float) -> None:
        assert delay > 0
        waiting.set()
        await available.wait()

    monkeypatch.setattr(host.triggers, "list", inventory)
    monkeypatch.setattr(
        "resources.extensions.factory._job_triggers._wait_for_retry", wait_for_repair
    )
    await service.start(cast(ExtensionHost, host))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=5)
        assert (await api.operations.invoke("job.get", {"job_id": job["id"]}))["job"][
            "name"
        ] == "Nightly"
        assert host.triggers.handler == service.job_triggers.fire
        assert list(host.triggers.items) == [retained_key]
        available.set()
        retry = service.job_triggers._retry_task
        assert retry is not None
        await asyncio.wait_for(retry, timeout=5)
        assert "card-legacy-1" in host.temporary_agents.archived
        assert "fjob.run-1" not in host.temporary_agents.archived
        assert "native.exec-active" not in host.temporary_agents.archived
        assert isinstance(host.triggers, FakeTriggers)
        assert host.triggers.handler == service.job_triggers.fire
        assert f"job:{fac['id']}:{job['id']}:trg1" in host.triggers.items
        assert retained_key in host.triggers.items
        assert host.badges[-1] == ("board", 0)

        catalog_res = await api.operations.invoke("catalog", {})
        assert "projects" in catalog_res["catalog"]
        assert "agents" in catalog_res["catalog"]
        assert "models" in catalog_res["catalog"]
        assert "permission_profiles" in catalog_res["catalog"]
        assert "default_model" in catalog_res["catalog"]
        assert len(catalog_res["catalog"]["factories"]) == 1
        assert catalog_res["triggers_available"] is True
    finally:
        await service.close()
        if host.database is not None:
            host.database.close()


@pytest.mark.asyncio
async def test_leader_conversation_injects_jobs_context_and_tools(tmp_path: Path) -> None:
    api, _decl, service = _build_service()
    host = _FakeIdentitiesHost(tmp_path)
    await service.start(cast(ExtensionHost, host))
    try:
        created = await api.operations.invoke(
            "factory.create",
            {"project_id": "project", "leader_agent_id": "leader", "name": "Ops Factory"},
        )
        factory_id = created["factory"]["id"]
        job = (
            await api.operations.invoke(
                "job.create",
                {
                    "factory_id": factory_id,
                    "name": "Deploy Check",
                    "prompt": "Verify staging health",
                    "description": "Checks staging endpoints.",
                },
            )
        )["job"]
        await api.operations.invoke(
            "conversation.send",
            {"project_id": "project", "text": "Hi Leader", "request_id": "req-1"},
        )
        # Drain background launch task
        while tasks := [t for t in service._tasks if not t.done()]:
            await tasks[0]
        assert len(host.temporary_agents.created) == 1
        group_id, _pid, config, _proj = host.temporary_agents.created[0]
        assert group_id.startswith("native.")
        assert "factory_jobs" not in config.tool_access.denied
        assert "factory_members" not in config.tool_access.denied
        assert "factory_settings" not in config.tool_access.denied
        assert "factory_job_status" in config.tool_access.denied
        assert "Deploy Check" in config.instructions
        assert "Checks staging endpoints." in config.instructions
        execution = (await service.native.all_executions())[0]
        runtime = execution["runtime"]
        ctx = SimpleNamespace(
            binding=SimpleNamespace(
                owner_name="factory",
                participant_id=execution["participant_id"],
                group_id=group_id,
                address=SessionAddress(**runtime["address"]),
                generation_id="gen-1",
            ),
            agent_id=runtime["address"]["agent_id"],
            session_id=runtime["address"]["session_id"],
            run_id=runtime["run_id"],
            execution_owner=SimpleNamespace(
                extension="factory",
                group_id=group_id,
                epoch=runtime["group_epoch"],
                participant_id=execution["participant_id"],
                generation_id="gen-1",
            ),
        )
        assert await service.before_request(ctx) is None
        await api.operations.invoke("job.update", {"job_id": job["id"], "name": "Renamed"})
        changed = await service.before_request(ctx)
        assert changed is not None and "Renamed" in changed.entries[0]
        assert "Deploy Check" not in changed.entries[0]
        assert await service.before_request(ctx) == changed

        async def receipt(*args: Any) -> Any:
            return SimpleNamespace(
                content_hash=changed.content_hash,
                effect_kind=changed.effect_kind,
                carrier_location={"kind": "note"},
            )

        host.temporary_agents.delivery_receipt = receipt  # type: ignore[attr-defined]
        await service.acknowledge_delivery(ctx, changed)
        assert await service.before_request(ctx) is None
        await api.operations.invoke("job.delete", {"job_id": job["id"]})
        empty = await service.before_request(ctx)
        assert empty is not None and "Renamed" not in empty.entries[0]
    finally:
        await service.close()
        if host.database is not None:
            host.database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["startup", "config", "config_during_retry"])
async def test_direct_schedule_retries_storage_failure_in_background(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    _, _, service = _build_service()
    host = _FakeIdentitiesHost(tmp_path)
    calls: list[str] = []
    recheck = service.job_execution.recheck
    waiting = asyncio.Event()

    async def busy_once() -> None:
        if not calls:
            calls.append("busy")
            raise DatabaseUnavailableError("Factory database temporarily busy")
        await recheck()
        calls.append("recovered")

    async def retry(recovered: asyncio.Event, delay: float) -> None:
        assert delay > 0
        calls.append("waiting")
        waiting.set()
        if source == "config_during_retry":
            await recovered.wait()

    try:
        if source != "startup":
            await service.start(cast(ExtensionHost, host))
        monkeypatch.setattr(service.job_execution, "recheck", busy_once)
        monkeypatch.setattr("resources.extensions.factory.extension._wait_for_scheduler", retry)
        if source == "startup":
            await service.start(cast(ExtensionHost, host))
        else:
            await service.config_changed({}, {"wip_limit": 2})
        assert calls == ["busy"]
        if source == "config_during_retry":
            await waiting.wait()
            await service.config_changed({"wip_limit": 2}, {"wip_limit": 3})
            service.request_schedule()
            await asyncio.wait_for(_flush_work(service), 2)
            assert calls == ["busy", "waiting", "recovered", "recovered"]
        else:
            await _flush_work(service)
            assert calls == ["busy", "waiting", "recovered"]
    finally:
        await service.close()
        if host.database is not None:
            host.database.close()


@pytest.mark.asyncio
async def test_paused_factory_keeps_automatic_fires_until_resumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api, _, service = _build_service()
    host = _FakeIdentitiesHost(tmp_path)
    await service.start(cast(ExtensionHost, host))
    try:
        factory = (
            await api.operations.invoke(
                "factory.create",
                {
                    "project_id": "project",
                    "leader_agent_id": "leader",
                },
            )
        )["factory"]
        await api.operations.invoke(
            "job.create",
            {
                "factory_id": factory["id"],
                "name": "Build",
                "prompt": "Build",
                "triggers": [{"type": "schedule", "schedule": "every 1h"}, {"type": "webhook"}],
            },
        )
        paused = (
            await api.operations.invoke(
                "factory.update",
                {"id": factory["id"], "expected_revision": factory["revision"], "state": "paused"},
            )
        )["factory"]
        assert host.triggers is not None
        for trigger in host.triggers.list():
            assert trigger["enabled"]
            event = {
                "trigger_id": trigger["id"],
                "key": trigger["key"],
                "due_at": "2026-11-25T12:00:00Z",
                "requests": [{"seq": 1, "body": "delivery"}],
            }
            await service.job_triggers.fire(event)
            await service.job_triggers.fire(event)
        while tasks := [t for t in service._tasks if not t.done()]:
            await tasks[0]
        runs = await service.records().jobs.list_runs(factory["id"])
        assert len(runs) == 2
        assert {r["origin"] for r in runs} == {"schedule", "webhook"}
        assert {r["state"] for r in runs} == {"queued"}
        assert not host.temporary_agents.started

        job_store = service.records().jobs
        read_queue = job_store.queued_run_ids
        waiting = asyncio.Event()

        async def busy_once() -> list[str]:
            monkeypatch.setattr(job_store, "queued_run_ids", read_queue)
            raise DatabaseUnavailableError("Factory database temporarily busy")

        async def retry(_recovered: asyncio.Event, delay: float) -> None:
            assert delay > 0
            waiting.set()

        monkeypatch.setattr(job_store, "queued_run_ids", busy_once)
        monkeypatch.setattr("resources.extensions.factory.extension._wait_for_scheduler", retry)
        await api.operations.invoke(
            "factory.update",
            {"id": factory["id"], "expected_revision": paused["revision"], "state": "active"},
        )
        while tasks := [t for t in service._tasks if not t.done()]:
            await tasks[0]
        assert waiting.is_set()
        # Both Jobs can write the same checkout even with two free WIP places.
        assert len(host.temporary_agents.started) == 1
        first_group = host.temporary_agents.started[0][0]
        await service.job_execution.cancel_run(
            next(r["id"] for r in runs if r["group_id"] == first_group)
        )
        await _flush_work(service)
        assert len(host.temporary_agents.started) == len(runs)
        assert {group for group, _, _ in host.temporary_agents.started} == {
            r["group_id"] for r in runs
        }
    finally:
        await service.close()
        if host.database is not None:
            host.database.close()


async def _flush_work(service: FactoryExtension) -> None:
    while tasks := [task for task in service._tasks if not task.done()]:
        await asyncio.gather(*tasks)


def _session_context(execution: Json) -> Any:
    runtime = execution["runtime"]
    binding = SimpleNamespace(
        owner_name="factory",
        group_id=execution["group_id"],
        participant_id=execution["participant_id"],
        generation_id=runtime["generation_id"],
        address=SessionAddress(**runtime["address"]),
    )
    return SimpleNamespace(
        binding=binding,
        agent_id=binding.address.agent_id,
        session_id=binding.address.session_id,
        run_id=runtime["run_id"],
        execution_owner=SimpleNamespace(
            extension="factory",
            group_id=binding.group_id,
            epoch=runtime["group_epoch"],
            participant_id=binding.participant_id,
            generation_id=binding.generation_id,
        ),
    )


@pytest.mark.asyncio
async def test_assignment_services_require_the_original_receipt_and_expose_only_outcome(
    tmp_path: Path,
) -> None:
    api, declarations, service = _build_service()
    host = _FakeIdentitiesHost(tmp_path)
    invalidated: list[str] = []
    host.services.publish = invalidated.append
    await service.start(cast(ExtensionHost, host))
    try:
        factory = (
            await api.operations.invoke(
                "factory.create",
                {
                    "project_id": "project",
                    "leader_agent_id": "leader",
                    "name": "Design",
                },
            )
        )["factory"]
        handlers = {item.name: item.handler for item in declarations.services}
        receipt = {"factory_id": factory["id"], "request_id": "a" * 32}
        request = {**receipt, "brief": "Compare the layouts."}
        submitted = await handlers["assignment.submit"](request, "client")
        assert await handlers["assignment.submit"](request, "client") == submitted
        assert "assignments" in invalidated
        outcome = await handlers["assignment.outcome"](receipt, "client")
        assert outcome["assignment_id"] == submitted["assignment_id"]
        assert set(outcome) == {"assignment_id", "state", "result_revision", "outcome"}
        with pytest.raises(FactoryError, match="original Factory"):
            await handlers["assignment.outcome"]({**receipt, "request_id": "b" * 32}, "client")
        with pytest.raises(FactoryError, match="original Factory"):
            await handlers["assignment.outcome"](receipt, "other")
        await _flush_work(service)
        assert len(host.temporary_agents.started) == 1
    finally:
        await service.close()
        if host.database is not None:
            host.database.close()


@pytest.mark.asyncio
async def test_assignment_handoffs_survive_duplicates_and_stop_after_unproductive_turns(
    tmp_path: Path,
) -> None:
    api, _, service = _build_service()
    host = _FakeIdentitiesHost(tmp_path)
    await service.start(cast(ExtensionHost, host))
    try:
        ops = api.operations
        factory = (
            await ops.invoke(
                "factory.create",
                {
                    "project_id": "project",
                    "leader_agent_id": "leader",
                    "name": "Design",
                },
            )
        )["factory"]
        create = {"factory_id": factory["id"], "brief": "Compare two designs", "request_id": "one"}
        first = await ops.invoke_from_rpc("assignment.create", create, operator=True)
        aid = first["assignment"]["id"]
        await ops.invoke_from_rpc("assignment.create", create, operator=True)
        await _flush_work(service)
        groups = host.temporary_agents
        assert len(groups.started) == 1
        group_id, _, initial = groups.started[0]
        assert initial.kind == "initial" and create["brief"] in initial.content
        for _ in range(3):
            execution = (await service.native.all_executions())[0]
            context = _session_context(execution)
            await service.run_finished(context, outcome="success")
            await service.run_finished(context, outcome="success")
            await _flush_work(service)
        assert [x[0] for x in groups.started] == [group_id] * 3
        assert len({x[2].request_id for x in groups.started}) == 3
        dashboard = await ops.invoke_from_rpc(
            "dashboard.get", {"factory_id": factory["id"]}, operator=True
        )
        item = dashboard["assignments"][0]
        assert item["state"] == "blocked" and item["waiting_reason"]
        assert host.badges[-1] == ("board", 1)
        resumed = await ops.invoke_from_rpc(
            "assignment.resume", {"assignment_id": aid, "revision": item["revision"]}, operator=True
        )
        await _flush_work(service)
        assert len(groups.started) == 4
        late = _session_context((await service.native.all_executions())[0])
        await ops.invoke_from_rpc(
            "assignment.stop",
            {"assignment_id": aid, "revision": resumed["assignment"]["revision"]},
            operator=True,
        )
        await service.run_finished(late, outcome="success")
        await _flush_work(service)
        assert len(groups.started) == 4
        assert (await service.records().assignments.assignment(aid))["state"] == "stopped"
    finally:
        await service.close()
        if host.database is not None:
            host.database.close()


@pytest.mark.asyncio
async def test_runtime_routing_and_quiesce(tmp_path: Path) -> None:
    _api, _decl, service = _build_service()
    host = _FakeIdentitiesHost(tmp_path)
    await service.start(cast(ExtensionHost, host))
    try:
        fjob_ctx = SimpleNamespace(binding=SimpleNamespace(group_id="fjob.run-1"))
        native_ctx = SimpleNamespace(binding=SimpleNamespace(group_id="native.exec-1"))
        assert (
            service._runtime_owner(cast(SessionRequestContext, fjob_ctx)) is service.job_execution
        )
        assert (
            service._runtime_owner(cast(SessionRequestContext, native_ctx))
            is service.native.sessions
        )

        await service.quiesce("test")
        assert service.native.quiescing is True
        assert service.job_execution._quiescing is True
    finally:
        await service.close()
        if host.database is not None:
            host.database.close()


@pytest.mark.asyncio
async def test_leader_discussion_does_not_replay_read_posts_after_factory_revision_change(
    tmp_path: Path,
) -> None:
    api, _decl, service = _build_service()
    host = _FakeIdentitiesHost(tmp_path)
    await service.start(cast(ExtensionHost, host))
    try:
        created = await api.operations.invoke(
            "factory.create",
            {"project_id": "project", "leader_agent_id": "leader", "name": "Ops Factory"},
        )
        factory = created["factory"]
        store = service.records().native
        topic = await store.create_topic(
            factory["id"],
            "hi",
            participants=[factory["leader_member_id"]],
            direct_member_id=factory["leader_member_id"],
        )
        post = await store.add_post(
            topic["id"],
            "old message",
            author="user",
            recipients=[factory["leader_member_id"]],
            receipt="old-1",
        )
        await store.mark_topic_read(topic["id"], factory["leader_member_id"], post["sequence"])

        # Bump factory revision (changes topic_epoch so no current execution exists).
        await api.operations.invoke(
            "factory.update",
            {
                "id": factory["id"],
                "expected_revision": factory["revision"],
                "name": "Ops Factory Renamed",
            },
        )
        while tasks := [t for t in service._tasks if not t.done()]:
            await tasks[0]
        assert host.temporary_agents.created == []

        # A genuinely new unread post still wakes the Leader with context.
        await api.operations.invoke(
            "conversation.send",
            {"project_id": "project", "text": "New question", "request_id": "req-new"},
        )
        while tasks := [t for t in service._tasks if not t.done()]:
            await tasks[0]
        assert len(host.temporary_agents.created) == 1
    finally:
        await service.close()
        if host.database is not None:
            host.database.close()
