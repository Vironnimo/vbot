"""Live approval identity, suppression, cancellation, and Tool scheduling."""

import asyncio
from typing import Any

import pytest

from core.permissions import (
    ApprovalRequirement,
    BoundaryContext,
    PermissionBoundary,
    normalize_permission_rules,
)
from core.runs import ChatRunManager, Run, RunKind
from core.tools import ToolCall, ToolExecutor, ToolRegistry, tool_success
from tests.core.tools.tools_test_support import make_execution_config


@pytest.mark.asyncio
async def test_approval_rejection_is_run_local_and_cancellation_removes_request() -> None:
    manager = ChatRunManager()
    run = Run(run_id="r1", agent_id="a", session_id="s")
    changes: list[dict[str, Any]] = []

    def cancelled_observer(_snapshot: dict[str, Any]) -> None:
        raise asyncio.CancelledError

    manager.add_approvals_changed_callback(cancelled_observer)
    manager.add_approvals_changed_callback(changes.append)
    request = asyncio.create_task(
        manager.request_approval(run, {"tool_call_id": "c"}, ["read"], ["read"])
    )
    await asyncio.sleep(0)
    snapshot = manager.approvals_snapshot()
    assert len(snapshot["requests"]) == 1
    assert manager.resolve_approval(snapshot["requests"][0]["id"], "reject")
    # Resolution retires the notice immediately, before the waiting task resumes.
    assert not run.claim_approval_notice(snapshot["requests"][0]["id"])
    assert not await request
    assert not await manager.request_approval(run, {}, ["read"], ["read"])
    waiting = asyncio.create_task(manager.request_approval(run, {}, ["other"], ["other"]))
    await asyncio.sleep(0)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert manager.approvals_snapshot()["requests"] == []
    assert [snapshot["revision"] for snapshot in changes] == [1, 2, 3, 4]
    # Nobody answers a background Run or a Cron job's Runs, including the
    # follow-up that reports their results: requests are refused unpublished.
    for kind, schedule_id in (
        (RunKind.REFLECTION, None),
        (RunKind.CRON, "job-1"),
        (RunKind.SYSTEM, "job-1"),
    ):
        unattended = Run(
            run_id=f"r-{kind}",
            agent_id="a",
            session_id="s",
            run_kind=kind,
            schedule_id=schedule_id,
        )
        assert not await manager.request_approval(unattended, {}, ["other"], ["other"])
    assert [snapshot["revision"] for snapshot in changes] == [1, 2, 3, 4]


class _WaitRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.refused: list[tuple[str, dict[str, Any]]] = []

    async def record_approval_wait(self, run: Run, request_id: str, wait: Any) -> None:
        self.calls.append((run.id, request_id, wait))

    async def record_refused_approval(self, run: Run, refused: dict[str, Any]) -> None:
        self.refused.append((run.id, refused))


@pytest.mark.asyncio
async def test_published_requests_are_recorded_and_unanswered_ones_stay_until_read() -> None:
    recorder = _WaitRecorder()
    manager = ChatRunManager(persistence=recorder)  # type: ignore[arg-type]
    run = Run(run_id="r1", agent_id="a", session_id="s")
    payload = {
        "tool_call_id": "c",
        "tool_name": "bash",
        "requirements": [{"kind": "command", "access": "command", "shown": "x" * 400}],
        "arguments": {"command": "secret-free but not kept"},
        "ancestors": [],
    }
    request = asyncio.create_task(manager.request_approval(run, payload, ["k"], ["k"]))
    await asyncio.sleep(0)
    [pending] = manager.approvals_snapshot()["requests"]
    assert recorder.calls == [
        (
            "r1",
            pending["id"],
            {
                "tool_call_id": "c",
                "tool_name": "bash",
                "requirements": [{"kind": "command", "access": "command", "shown": "x" * 300}],
                "ancestors": [],
            },
        )
    ]
    assert manager.resolve_approval(pending["id"], "allow")
    assert await request
    await asyncio.sleep(0)
    assert recorder.calls[-1] == ("r1", pending["id"], None)

    # A request the Run refuses without asking is only recorded, never pending.
    await manager.refuse_approval(run, payload)
    assert recorder.refused == [
        (
            "r1",
            {
                "tool_name": "bash",
                "requirements": [{"kind": "command", "access": "command", "shown": "x" * 300}],
            },
        )
    ]
    assert manager.approvals_snapshot()["requests"] == []

    # Requests a restart dropped are reported until the user reads their Run.
    manager.add_unanswered_approvals(
        [{"id": "approval_old", "run_id": "old", "agent_id": "a", "session_id": "s"}]
    )
    assert [row["id"] for row in manager.approvals_snapshot()["unanswered"]] == ["approval_old"]
    manager.forget_unanswered_approval("other")
    manager.forget_unanswered_approval("old")
    assert manager.approvals_snapshot()["unanswered"] == []


@pytest.mark.asyncio
async def test_waiting_approval_releases_execution_slots() -> None:
    manager = ChatRunManager()
    run = Run(run_id="r", agent_id="a", session_id="s")
    started = asyncio.Event()
    sibling_ran = asyncio.Event()
    registry = ToolRegistry()

    async def approval(context, reason, requirements, arguments, cwd):
        started.set()
        return await manager.request_approval(
            run, {"tool_call_id": context.tool_call_id}, ["x"], ["x"]
        )

    async def preflight(context, arguments):
        if arguments["wait"]:

            async def review(target):
                return await context.request_approval(
                    "review", [ApprovalRequirement.review(target)], arguments=arguments
                )

            assert all(await asyncio.gather(review("a"), review("b")))

    def handler(context, arguments):
        if not arguments["wait"]:
            sibling_ran.set()
        return tool_success({})

    registry.register(
        "probe",
        "Probe.",
        {
            "type": "object",
            "properties": {"wait": {"type": "boolean"}},
            "required": ["wait"],
            "additionalProperties": False,
        },
        handler,
        preflight=preflight,
    )
    config = make_execution_config(approval_hook=approval)
    batch = ToolExecutor(registry, per_run_limit=1).start_batch(config)
    batch.add(ToolCall(id="one", name="probe", arguments={"wait": True}))
    await started.wait()
    batch.add(ToolCall(id="two", name="probe", arguments={"wait": False}))
    await asyncio.wait_for(sibling_ran.wait(), timeout=1)
    snapshot = manager.approvals_snapshot()
    assert len(snapshot["requests"]) == 2
    for request in snapshot["requests"]:
        assert manager.resolve_approval(request["id"], "allow")
    results = await batch.results()
    assert all(item["ok"] for item in results)


@pytest.mark.asyncio
@pytest.mark.parametrize("handoff", ["before_review", "while_pending", "while_resuming"])
async def test_background_approval_outlives_the_shells_execution_slot(handoff: str) -> None:
    registry = ToolRegistry()
    shell_context = asyncio.get_running_loop().create_future()
    shell_exits, sibling_started, sibling_exits = asyncio.Event(), asyncio.Event(), asyncio.Event()
    requested, answer, answered = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def handler(context, _arguments):
        if context.tool_call_id == "shell":
            shell_context.set_result(context)
            await shell_exits.wait()
        elif context.tool_call_id == "occupy":
            sibling_started.set()
            await sibling_exits.wait()
        return tool_success({})

    async def decision():
        requested.set()
        await answer.wait()
        answered.set()
        return True

    registry.register("probe", "Probe.", {"type": "object"}, handler)
    executor = ToolExecutor(registry, per_run_limit=1)
    config = make_execution_config()
    shell = executor.start_batch(config)
    shell.add(ToolCall(id="shell", name="probe", arguments={}))
    context = await shell_context
    if handoff == "before_review":
        shell_exits.set()
        assert (await shell.result(0))["ok"]
    review = asyncio.create_task(context.approval_wait_hook(decision()))
    try:
        await requested.wait()
        shell.add(ToolCall(id="occupy", name="probe", arguments={}))
        await asyncio.wait_for(sibling_started.wait(), timeout=1)
        if handoff == "while_resuming":
            answer.set()
            await answered.wait()
            # The decision is ready but the sibling still owns the batch's only slot.
            await asyncio.sleep(0)
            assert not review.done()
        shell_exits.set()
        assert (await shell.result(0))["ok"]
        answer.set()
        assert await asyncio.wait_for(review, timeout=1)
    finally:
        shell_exits.set()
        sibling_exits.set()
        review.cancel()
        await asyncio.gather(review, return_exceptions=True)
        await shell.aclose()
    shell.add(ToolCall(id="next", name="probe", arguments={}))
    assert (await asyncio.wait_for(shell.result(2), timeout=1))["ok"]


@pytest.mark.asyncio
async def test_rejected_subtree_suppresses_descendant_read_and_write(tmp_path) -> None:
    boundary = PermissionBoundary.build(
        normalize_permission_rules({"read": "work_area"}),
        BoundaryContext(workdir=tmp_path / "work", home=tmp_path, data_dir=tmp_path / "data"),
    )
    subtree = ApprovalRequirement.path(
        boundary, tmp_path / "outside", "read", subtree=True, filtered=True
    )
    child = ApprovalRequirement.path(boundary, tmp_path / "outside" / "file", "write")
    manager = ChatRunManager()
    run = Run(run_id="scope", agent_id="a", session_id="s")
    pending = asyncio.create_task(
        manager.request_approval(run, {}, subtree.suppression_keys(), [subtree.suppression_key])
    )
    await asyncio.sleep(0)
    request = manager.approvals_snapshot()["requests"][0]
    assert manager.resolve_approval(request["id"], "reject")
    assert not await pending
    assert not await manager.request_approval(
        run, {}, child.suppression_keys(), [child.suppression_key]
    )
    assert manager.approvals_snapshot()["requests"] == []


@pytest.mark.asyncio
async def test_rejection_settles_other_pending_calls_for_same_access() -> None:
    manager = ChatRunManager()
    run = Run(run_id="r", agent_id="a", session_id="s")
    tasks = [
        asyncio.create_task(manager.request_approval(run, {}, [key], [key]))
        for key in ("same", "same", "other")
    ]
    await asyncio.sleep(0)
    snapshot = manager.approvals_snapshot()
    assert len(snapshot["requests"]) == 3
    assert manager.resolve_approval(snapshot["requests"][0]["id"], "reject")
    assert not await tasks[0]
    assert not await tasks[1]
    assert not tasks[2].done()
    assert len(manager.approvals_snapshot()["requests"]) == 1
    assert manager.approvals_snapshot()["revision"] == 4
    tasks[2].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("folder_read", [False, True])
@pytest.mark.parametrize("save_fails", [False, True])
async def test_subtree_rejection_respects_a_claimed_grant(
    tmp_path, folder_read, save_fails
) -> None:
    boundary = PermissionBoundary.build(
        normalize_permission_rules({"read": "work_area"}),
        BoundaryContext(workdir=tmp_path / "work", home=tmp_path, data_dir=tmp_path / "data"),
    )
    subtree = ApprovalRequirement.path(boundary, tmp_path / "outside", "read", subtree=True)
    child = ApprovalRequirement.path(boundary, tmp_path / "outside" / "file", "read")
    manager = ChatRunManager()
    run = Run(run_id="r", agent_id="a", session_id="s")
    tasks = [
        asyncio.create_task(
            manager.request_approval(run, {}, item.suppression_keys(), [item.suppression_key])
        )
        for item in (subtree, child, child)
    ]
    await asyncio.sleep(0)
    broad, claimed, _ = manager.approvals_snapshot()["requests"]

    async def save(request: dict[str, Any]) -> None:
        assert manager.resolve_approval(broad["id"], "reject")
        assert manager.approvals_snapshot()["requests"] == [claimed]
        if save_fails:
            raise OSError

    decision = manager.remember_approval(claimed["id"], save, folder_read=folder_read)
    if save_fails:
        with pytest.raises(OSError):
            await decision
    else:
        assert await decision
    expected = "permitted" if folder_read else True
    assert await asyncio.gather(*tasks) == [False, False if save_fails else expected, False]
    assert not manager.approvals_snapshot()["requests"]
    assert not await manager.request_approval(
        run, {}, child.suppression_keys(), [child.suppression_key]
    )


@pytest.mark.asyncio
async def test_a_folder_decision_rechecks_only_the_requesting_sessions_waiters() -> None:
    manager = ChatRunManager()
    child = Run(run_id="child", agent_id="a", session_id="same", project_id="child-project")
    other = Run(run_id="other", agent_id="a", session_id="same", project_id="other-project")
    saved = False

    async def covered() -> bool:
        return saved

    async def outside() -> bool:
        return False

    async def remember(request: dict[str, Any]) -> None:
        nonlocal saved
        assert request["run_id"] == "child"
        assert not manager.resolve_approval(request["id"], "reject")
        saved = True

    tasks = [
        asyncio.create_task(manager.request_approval(run, {}, [], [], recheck=check))
        for run, check in [(child, covered), (child, covered), (child, outside), (other, covered)]
    ]
    try:
        await asyncio.sleep(0)
        ids = [r["id"] for r in manager.approvals_snapshot()["requests"]]
        assert len(ids) == 4
        assert await manager.remember_approval(ids[0], remember, folder_read=True)
        assert await tasks[0] == "permitted"
        assert await tasks[1] == "permitted"
        assert {r["id"] for r in manager.approvals_snapshot()["requests"]} == set(ids[2:])
        # A sibling that prepared against the old rules finishes without publishing a card.
        revision = manager.approvals_snapshot()["revision"]
        assert await manager.request_approval(child, {}, [], [], recheck=covered) == "permitted"
        assert manager.approvals_snapshot()["revision"] == revision
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelling_one_waiting_approval_does_not_cancel_sibling() -> None:
    manager = ChatRunManager()
    run = Run(run_id="r", agent_id="a", session_id="s")
    sibling_started, sibling_finish = asyncio.Event(), asyncio.Event()
    registry = ToolRegistry()

    async def approval(context, reason, requirements, arguments, cwd):
        return await manager.request_approval(run, {}, ["x"], ["x"])

    async def handler(context, arguments):
        if arguments["wait"]:
            await context.request_approval(
                "review", [ApprovalRequirement.review("x")], arguments=arguments
            )
        else:
            sibling_started.set()
            await sibling_finish.wait()
        return tool_success({})

    registry.register(
        "probe",
        "Probe.",
        {
            "type": "object",
            "properties": {"wait": {"type": "boolean"}},
            "required": ["wait"],
            "additionalProperties": False,
        },
        handler,
    )
    config = make_execution_config(
        approval_hook=approval,
        cancellation_hook=lambda: run.cancel_requested,
        tool_call_cancel_registrar=run.register_tool_cancel,
        tool_call_cancel_check=run.tool_call_cancelled,
    )
    batch = ToolExecutor(registry).start_batch(config)
    run.begin_tool_call("one")
    run.begin_tool_call("two")
    batch.add(ToolCall(id="one", name="probe", arguments={"wait": True}))
    batch.add(ToolCall(id="two", name="probe", arguments={"wait": False}))
    await sibling_started.wait()
    while not manager.approvals_snapshot()["requests"]:
        await asyncio.sleep(0)
    assert run.cancel_tool_call("one")
    sibling_finish.set()
    results = await batch.results()
    assert results[0]["error"]["code"] == "cancelled_by_user"
    assert results[1]["ok"] and not run.cancel_requested
    assert manager.approvals_snapshot()["requests"] == []


@pytest.mark.asyncio
async def test_rejected_file_blocks_later_recursive_and_wildcard_access(tmp_path) -> None:
    boundary = PermissionBoundary.build(
        normalize_permission_rules({"read": "work_area"}),
        BoundaryContext(workdir=tmp_path / "work", home=tmp_path, data_dir=tmp_path / "data"),
    )
    folder = tmp_path / "private"
    child = ApprovalRequirement.path(boundary, folder / "a.txt", "read")
    recursive = ApprovalRequirement.path(boundary, folder, "read", subtree=True, filtered=True)
    wildcard = ApprovalRequirement.path(boundary, folder, "read", glob="*.txt")
    manager = ChatRunManager()
    run = Run(run_id="r", agent_id="a", session_id="s")
    pending = asyncio.create_task(
        manager.request_approval(run, {}, child.suppression_keys(), [child.suppression_key])
    )
    await asyncio.sleep(0)
    assert manager.resolve_approval(manager.approvals_snapshot()["requests"][0]["id"], "reject")
    assert not await pending
    for wider in (recursive, wildcard):
        assert not await manager.request_approval(
            run, {}, wider.suppression_keys(), [wider.suppression_key]
        )
    assert not manager.approvals_snapshot()["requests"]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_kind", ["host", "url"])
async def test_rejected_host_matches_dns_and_idna_representations(first_kind: str) -> None:
    manager = ChatRunManager()
    run = Run(run_id="hosts", agent_id="a", session_id="s")
    first = (
        ApprovalRequirement.host("BÜCHER.example.", "connect")
        if first_kind == "host"
        else ApprovalRequirement.url("https://BÜCHER.example./a")
    )
    pending = asyncio.create_task(
        manager.request_approval(run, {}, first.suppression_keys(), [first.suppression_key])
    )
    await asyncio.sleep(0)
    assert manager.resolve_approval(manager.approvals_snapshot()["requests"][0]["id"], "reject")
    assert not await pending
    for equivalent in (
        ApprovalRequirement.host("xn--bcher-kva.example", "connect"),
        ApprovalRequirement.url("https://xn--bcher-kva.example/b"),
        ApprovalRequirement.url("http://BÜCHER.example:8080/a?q=1"),
    ):
        assert not await manager.request_approval(
            run, {}, equivalent.suppression_keys(), [equivalent.suppression_key]
        )
    assert not manager.approvals_snapshot()["requests"]
    for different in (
        ApprovalRequirement.url("https://other.example/a"),
        ApprovalRequirement.url("https://BÜCHER.example./a", computer_id="desktop"),
    ):
        pending = asyncio.create_task(
            manager.request_approval(
                run, {}, different.suppression_keys(), [different.suppression_key]
            )
        )
        await asyncio.sleep(0)
        request = manager.approvals_snapshot()["requests"][0]
        assert manager.resolve_approval(request["id"], "allow")
        assert await pending


@pytest.mark.asyncio
async def test_cancellation_while_approved_call_reacquires_slot_is_local() -> None:
    manager = ChatRunManager()
    run = Run(run_id="r", agent_id="a", session_id="s")
    sibling_started, sibling_finish = asyncio.Event(), asyncio.Event()
    registry = ToolRegistry()
    effects: list[str] = []

    async def approval(context, reason, requirements, arguments, cwd):
        return await manager.request_approval(run, {}, ["x"], ["x"])

    async def handler(context, arguments):
        if arguments["wait"]:
            await context.request_approval(
                "review", [ApprovalRequirement.review("x")], arguments=arguments
            )
            await context.revalidate_permissions()
            effects.append("approved")
        else:
            sibling_started.set()
            await sibling_finish.wait()
            effects.append("sibling")
        return tool_success({})

    registry.register(
        "probe",
        "Probe.",
        {
            "type": "object",
            "properties": {"wait": {"type": "boolean"}},
            "required": ["wait"],
            "additionalProperties": False,
        },
        handler,
    )
    config = make_execution_config(
        approval_hook=approval,
        cancellation_hook=lambda: run.cancel_requested,
        tool_call_cancel_registrar=run.register_tool_cancel,
        tool_call_cancel_check=run.tool_call_cancelled,
    )
    batch = ToolExecutor(registry, per_run_limit=1).start_batch(config)
    run.begin_tool_call("one")
    run.begin_tool_call("two")
    batch.add(ToolCall(id="one", name="probe", arguments={"wait": True}))
    while not manager.approvals_snapshot()["requests"]:
        await asyncio.sleep(0)
    batch.add(ToolCall(id="two", name="probe", arguments={"wait": False}))
    await sibling_started.wait()
    assert manager.resolve_approval(manager.approvals_snapshot()["requests"][0]["id"], "allow")
    await asyncio.sleep(0)
    assert run.cancel_tool_call("one")
    result = await asyncio.wait_for(batch.result(0), timeout=1)
    assert result["error"]["code"] == "cancelled_by_user"
    assert not sibling_finish.is_set() and not run.cancel_requested
    sibling_finish.set()
    assert (await batch.result(1))["ok"]
    assert effects == ["sibling"]
