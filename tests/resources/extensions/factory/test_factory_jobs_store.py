"""Contracts for Simplified Software Factory Jobs, Runs, and Trigger Receipts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from core.database import open_offline_database
from core.extensions.databases import extension_database_spec
from resources.extensions.factory._jobs_schema import SCHEMA_SQL as JOBS_SCHEMA_SQL
from resources.extensions.factory.store import (
    DATABASE_NAME,
    MIGRATIONS,
    SCHEMA_SQL,
    FactoryError,
    FactoryStore,
)

type Json = dict[str, Any]
pytestmark = pytest.mark.asyncio


async def _team(store: FactoryStore, project: str = "project") -> tuple[Json, Json, Json]:
    factory = await store.native.create_factory(
        project, leader_agent_id="leader", leader_agent_proof="inc-1"
    )
    leader = await store.native.get_member(factory["leader_member_id"])
    worker = await store.native.add_member(
        factory["id"], "worker", agent_proof="inc-2", role="Implementer"
    )
    return factory, leader, worker


async def test_job_crud_validation_and_revision_conflicts(factory_store: FactoryStore) -> None:
    factory, _, worker = await _team(factory_store)
    jobs = factory_store.jobs

    with pytest.raises(FactoryError) as exc:
        await jobs.create_job(factory["id"], name="   ", prompt="Do work")
    assert exc.value.code == "invalid_job"

    with pytest.raises(FactoryError) as exc:
        await jobs.create_job(factory["id"], name="x" * 201, prompt="Do work")
    assert exc.value.code == "invalid_job"

    with pytest.raises(FactoryError) as exc:
        await jobs.create_job(factory["id"], name="Nightly", prompt="   ")
    assert exc.value.code == "invalid_job"

    with pytest.raises(FactoryError) as exc:
        await jobs.create_job(
            factory["id"],
            name="Nightly",
            prompt="Run tests",
            agent_member_id="fmb_missing",
        )
    assert exc.value.code == "member_unavailable"

    created = await jobs.create_job(
        factory["id"],
        name="  Nightly Suite  ",
        prompt="  Run full test suite  ",
        description="Runs every night",
        agent_member_id=worker["id"],
        triggers=[
            {"type": "schedule", "title": "Midnight", "schedule": "0 0 * * *", "enabled": True},
            {
                "id": "trg_custom",
                "type": "webhook",
                "title": "Hook",
                "schedule": "",
                "enabled": False,
            },
        ],
    )
    assert created["id"].startswith("fjob_")
    assert created["name"] == "Nightly Suite"
    assert created["prompt"] == "Run full test suite"
    assert created["description"] == "Runs every night"
    assert created["enabled"] is True
    assert created["agent_member_id"] == worker["id"]
    assert created["revision"] == 1
    assert len(created["triggers"]) == 2
    assert created["triggers"][0]["id"].startswith("trg_")
    assert created["triggers"][1]["id"] == "trg_custom"

    fetched = await jobs.get_job(created["id"])
    assert fetched == created

    listed = await jobs.list_jobs(factory["id"])
    assert listed == [created]

    all_jobs = await jobs.list_all_jobs()
    assert len(all_jobs) == 1
    assert all_jobs[0]["id"] == created["id"]
    assert all_jobs[0]["factory_state"] == "active"

    updated = await jobs.update_job(
        created["id"],
        name="Updated Nightly",
        enabled=False,
        expected_revision=created["revision"],
    )
    assert updated["revision"] == 2
    assert updated["name"] == "Updated Nightly"
    assert updated["enabled"] is False
    assert updated["prompt"] == "Run full test suite"

    with pytest.raises(FactoryError) as conflict:
        await jobs.update_job(
            created["id"],
            name="Stale",
            expected_revision=created["revision"],
        )
    assert conflict.value.code == "revision_conflict"

    await jobs.delete_job(created["id"])
    assert await jobs.list_jobs(factory["id"]) == []
    with pytest.raises(FactoryError) as missing:
        await jobs.get_job(created["id"])
    assert missing.value.code == "not_found"


async def test_run_member_resolution_and_fallbacks(factory_store: FactoryStore) -> None:
    factory, leader, worker = await _team(factory_store, "proj-a")
    other_factory, _, other_worker = await _team(factory_store, "proj-b")
    jobs = factory_store.jobs

    job_default = await jobs.create_job(factory["id"], name="Leader Job", prompt="Triage")
    job_assigned = await jobs.create_job(
        factory["id"],
        name="Worker Job",
        prompt="Implement",
        agent_member_id=worker["id"],
    )

    # 1. Leader fallback when job has no agent_member_id
    run_leader = await jobs.create_run(factory["id"], job_default["id"], origin="manual")
    assert run_leader["member_id"] == leader["id"]
    assert run_leader["group_id"] == f"fjob.{run_leader['id']}"
    assert run_leader["participant_id"] == "worker"
    assert run_leader["state"] == "queued"

    # 2. Job's agent_member_id used when no explicit override
    run_worker = await jobs.create_run(factory["id"], job_assigned["id"], origin="leader")
    assert run_worker["member_id"] == worker["id"]

    # 3. Explicit member_id override wins over job's agent_member_id
    run_override = await jobs.create_run(
        factory["id"],
        job_assigned["id"],
        origin="public_tool",
        member_id=leader["id"],
        input_note="Urgent override",
    )
    assert run_override["member_id"] == leader["id"]
    assert run_override["input_note"] == "Urgent override"

    # Cross-factory or retired member fails with member_unavailable
    with pytest.raises(FactoryError) as cross:
        await jobs.create_run(
            factory["id"],
            job_default["id"],
            origin="manual",
            member_id=other_worker["id"],
        )
    assert cross.value.code == "member_unavailable"

    await factory_store.native.update_member(worker["id"], {"state": "retired"})
    reassigned = await jobs.get_job(job_assigned["id"])
    assert reassigned["agent_member_id"] == ""
    assert reassigned["revision"] == job_assigned["revision"] + 1
    assert (await jobs.create_run(factory["id"], job_assigned["id"], origin="manual"))[
        "member_id"
    ] == leader["id"]
    assert (await jobs.get_run(run_worker["id"]))["member_id"] == worker["id"]
    with pytest.raises(FactoryError) as retired:
        await jobs.create_run(
            factory["id"], job_assigned["id"], origin="manual", member_id=worker["id"]
        )
    assert retired.value.code == "member_unavailable"

    # Archived factory rejects new jobs and runs
    await factory_store.native.update_factory(other_factory["id"], {"state": "archived"})
    with pytest.raises(FactoryError) as archived_job:
        await jobs.create_job(other_factory["id"], name="Blocked", prompt="Nope")
    assert archived_job.value.code == "factory_archived"
    with pytest.raises(FactoryError) as archived_run:
        await jobs.create_run(other_factory["id"], "", origin="manual", prompt="Nope")
    assert archived_run.value.code == "factory_archived"


async def test_run_transitions_queries_and_revisions(factory_store: FactoryStore) -> None:
    factory, _, worker = await _team(factory_store)
    jobs = factory_store.jobs
    job = await jobs.create_job(
        factory["id"], name="Build", prompt="Build app", agent_member_id=worker["id"]
    )
    run = await jobs.create_run(factory["id"], job["id"], origin="manual")
    assert run["id"].startswith("jrun_")
    assert run["finished_at"] is None

    running = await jobs.transition_run(
        run["id"],
        "running",
        session_address={"session_id": "ses_1", "group_id": run["group_id"]},
        expected_revision=run["revision"],
    )
    assert running["state"] == "running"
    assert running["revision"] == 2
    assert running["session_address"] == {"session_id": "ses_1", "group_id": run["group_id"]}
    assert running["finished_at"] is None

    attention = await jobs.transition_run(
        run["id"],
        "needs_attention",
        question="Approve deploy?",
        expected_revision=running["revision"],
    )
    assert attention["state"] == "needs_attention"
    assert attention["question"] == "Approve deploy?"
    assert attention["finished_at"] is None

    assert [item["id"] for item in await jobs.list_active_runs()] == [run["id"]]
    assert await jobs.get_run_by_group(run["group_id"]) == attention

    done = await jobs.transition_run(
        run["id"],
        "done",
        summary="Build succeeded",
        expected_revision=attention["revision"],
    )
    assert done["state"] == "done"
    assert done["summary"] == "Build succeeded"
    assert done["finished_at"] is not None
    assert await jobs.list_active_runs() == []

    with pytest.raises(FactoryError) as conflict:
        await jobs.update_run(run["id"], reason="stale", expected_revision=attention["revision"])
    assert conflict.value.code == "revision_conflict"

    assert [item["id"] for item in await jobs.list_runs(factory["id"], state="done")] == [run["id"]]
    assert await jobs.list_runs(factory["id"], state="queued") == []
    assert [item["id"] for item in await jobs.list_runs(factory["id"], job_id=job["id"])] == [
        run["id"]
    ]


async def test_atomic_trigger_receipt_deduplication(factory_store: FactoryStore) -> None:
    factory, _, worker = await _team(factory_store)
    jobs = factory_store.jobs
    job = await jobs.create_job(
        factory["id"],
        name="Webhook Job",
        activate_leader=True,
        prompt="Handle event",
        agent_member_id=worker["id"],
        triggers=[
            {"id": "trg_1", "type": "webhook", "title": "GH", "schedule": "", "enabled": True}
        ],
    )

    receipt = "wh:delivery-123"
    await factory_store.native.update_factory(factory["id"], {"state": "paused"})

    first = await jobs.create_triggered_run(
        factory["id"],
        job["id"],
        origin="webhook",
        trigger_id="trg_1",
        receipt=receipt,
        trigger_event={"event": "push", "ref": "refs/heads/main"},
        input_note="Triggered by push",
    )
    assert first is not None
    assert first["origin"] == "webhook"
    assert first["trigger_id"] == "trg_1"
    assert first["trigger_event"] == {"event": "push", "ref": "refs/heads/main"}
    assert first["state"] == "queued"

    await jobs.update_job(job["id"], activate_leader=False, enabled=False)
    assert (await jobs.get_run(first["id"]))["activate_leader"]
    duplicate = await jobs.create_triggered_run(
        factory["id"],
        job["id"],
        origin="webhook",
        trigger_id="trg_1",
        receipt=receipt,
    )
    assert duplicate is None
    assert len(await jobs.list_runs(factory["id"], job_id=job["id"])) == 1
    for seq in range(25):
        assert await jobs.create_triggered_run(
            factory["id"],
            job["id"],
            origin="webhook",
            trigger_id="trg_1",
            receipt=f"cron-test:request:{seq}",
        )
    assert (
        await jobs.create_triggered_run(
            factory["id"],
            job["id"],
            origin="webhook",
            trigger_id="trg_1",
            receipt="cron-test:request:0",
        )
        is None
    )
    assert (
        await factory_store.database.read_async(
            lambda conn: conn.execute(
                "SELECT COUNT(*) FROM factory_job_trigger_receipts WHERE source='cron-test:request'"
            ).fetchone()[0]
        )
        == 20
    )


async def test_jobs_schema_coexists_additively_with_legacy_tables(tmp_path: Path) -> None:
    before = extension_database_spec(
        tmp_path,
        "factory",
        DATABASE_NAME,
        SCHEMA_SQL.replace(JOBS_SCHEMA_SQL, ""),
        migrations=tuple(
            m
            for m in MIGRATIONS
            if m.name
            not in {"trigger_receipt_progress", "retired_job_assignments", "factory.job_attempts"}
        ),
    )
    database = open_offline_database(before)
    try:
        old = FactoryStore(database)
        factory = await old.native.create_factory(
            "project", leader_agent_id="leader", leader_agent_proof="inc-1"
        )
        await database.write_async(
            lambda conn: conn.execute(
                "INSERT INTO cards (id, project_id, title, description, origin, origin_session, "
                "origin_run, state, waiting_reason, position, summary, group_id, runtime_json, "
                "revision, created_at, updated_at, finished_at, workflow_id, parent_id) "
                "VALUES ('legacy-1', 'project', 'Legacy Card', 'Keep me', 'operator', '', '', "
                "'done', '', 1, '', '', '{}', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', "
                "NULL, '', '')"
            )
        )
    finally:
        database.close()

    after = extension_database_spec(
        tmp_path, "factory", DATABASE_NAME, SCHEMA_SQL, migrations=MIGRATIONS
    )
    database = open_offline_database(after)
    try:
        store = FactoryStore(database)
        legacy_title = await database.read_async(
            lambda conn: conn.execute("SELECT title FROM cards WHERE id = 'legacy-1'").fetchone()[0]
        )
        assert legacy_title == "Legacy Card"
        assert (await store.native.get_factory(factory["id"]))["id"] == factory["id"]

        job = await store.jobs.create_job(factory["id"], name="New Job", prompt="Work")
        run = await store.jobs.create_run(factory["id"], job["id"], origin="manual")
        assert run["member_id"] == factory["leader_member_id"]

        failed = await store.jobs.transition_run(run["id"], "failed", reason="Boom")
        assert failed.get("acknowledged") is False
        dismissed = await store.jobs.acknowledge_run(run["id"])
        assert dismissed["acknowledged"] is True
    finally:
        database.close()


async def test_upgrade_repairs_retired_jobs_and_retains_delivery_progress(tmp_path: Path) -> None:
    old_jobs = JOBS_SCHEMA_SQL.replace(" assignment_id TEXT NOT NULL DEFAULT '',\n", "")
    old_jobs = (
        old_jobs[: old_jobs.index("CREATE INDEX factory_runs_assignment")]
        + old_jobs[old_jobs.index("CREATE TABLE factory_job_trigger_receipts") :]
    )
    old_schema = SCHEMA_SQL.replace(JOBS_SCHEMA_SQL, old_jobs)
    old_schema = old_schema.replace(" source TEXT,\n position ANY,\n", "").replace(
        "CREATE INDEX factory_receipts_progress ON "
        "factory_job_trigger_receipts(source, position DESC)"
        "\n WHERE source IS NOT NULL;",
        "",
    )
    old_spec = extension_database_spec(
        tmp_path,
        "factory",
        DATABASE_NAME,
        old_schema,
        migrations=tuple(
            m
            for m in MIGRATIONS
            if m.name
            not in {"trigger_receipt_progress", "retired_job_assignments", "factory.job_attempts"}
        ),
    )
    database = open_offline_database(old_spec)
    try:
        old = FactoryStore(database)
        factory, leader, worker = await _team(old)
        job = await old.jobs.create_job(
            factory["id"], name="Build", prompt="Build", agent_member_id=worker["id"]
        )
        await database.write_async(
            lambda conn: conn.execute(
                "UPDATE factory_jobs SET body_json=json_remove(body_json,'$.activate_leader')"
            )
        )
        await database.write_async(
            lambda conn: conn.execute(
                "INSERT INTO factory_job_runs "
                "(id,factory_id,job_id,member_id,state,origin,group_id,participant_id,"
                "created_at,updated_at,body_json) "
                "VALUES ('prior',?,?,?,'done','manual','fjob.prior','worker',?,?,'{}')",
                (factory["id"], job["id"], worker["id"], job["created_at"], job["updated_at"]),
            )
        )
        await database.write_async(
            lambda conn: conn.execute(
                "UPDATE native_members SET state='retired' WHERE id=?", (worker["id"],)
            )
        )
        await database.write_async(
            lambda conn: conn.executemany(
                "INSERT INTO factory_job_trigger_receipts(receipt,created_at) VALUES (?, ?)",
                [(f"host:request:{seq}", "2026-11-25T12:00:00Z") for seq in range(35)],
            )
        )
    finally:
        database.close()

    current = extension_database_spec(
        tmp_path, "factory", DATABASE_NAME, SCHEMA_SQL, migrations=MIGRATIONS
    )
    database = open_offline_database(current)
    try:
        store = FactoryStore(database)
        fixed = await store.jobs.get_job(job["id"])
        assert fixed["revision"] == job["revision"] + 1
        assert fixed["agent_member_id"] == ""
        original = await store.jobs.get_run("prior")
        assert original["member_id"] == worker["id"]
        assert not fixed["activate_leader"] and not original["activate_leader"]
        assert not original["assignment_id"] and original["state"] == "done"
        assert not await store.jobs.attempts.due(startup=True)
        assert not await database.read_async(
            lambda conn: conn.execute("SELECT id FROM factory_returns WHERE review=1").fetchall()
        )
        assert (await store.jobs.create_run(factory["id"], job["id"], origin="manual"))[
            "member_id"
        ] == leader["id"]
        assert await database.read_async(
            lambda conn: conn.execute(
                "SELECT COUNT(*), MIN(position), MAX(position) FROM factory_job_trigger_receipts"
            ).fetchone()[:]
        ) == (20, 15, 34)
        assert (
            await store.jobs.create_triggered_run(
                factory["id"],
                job["id"],
                origin="webhook",
                trigger_id="trg",
                receipt="host:request:2",
            )
            is None
        )
    finally:
        database.close()
