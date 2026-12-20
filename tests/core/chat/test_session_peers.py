"""Peer discovery, reads and waits through production Tool dispatch."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from core.activity import SessionActivityState
from core.chat import ChatMessage
from core.chat.messages import MessageSender
from core.chat.session_peers import PeerReplyForwarding
from core.database import DatabaseUnavailableError
from core.permissions import BoundaryContext, PermissionBoundary, normalize_permission_rules
from core.runs import (
    ASSISTANT_OUTPUT_EVENT,
    MODEL_STEP_USAGE_EVENT,
    Run,
    RunAdmission,
    RunCancelledError,
    RunKind,
)
from core.sessions import SessionWriteLeaseScope
from core.subagents.links import link_session
from tests.core.chat.session_peers_support import PeerHarness
from tests.core.chat.session_peers_support import peer_harness as peer_harness

pytestmark = pytest.mark.asyncio


async def test_peer_reply_reaches_each_sender_when_the_title_lookup_fails(
    peer_harness: PeerHarness, monkeypatch: pytest.MonkeyPatch
):
    h = peer_harness
    peer = h.create("reviewer", "review")
    senders = [h.caller, h.create("coder", "other")]
    run = Run(run_id="review-run", agent_id="reviewer", session_id=peer.id)
    peer.start_run(run.id).append_many([ChatMessage.assistant(model="test", content="Done.")])
    received = []
    delivered = asyncio.Event()

    def submit(address, *, body, expected_session_generation_id=None, **kwargs):
        received.append((address, expected_session_generation_id, body))
        if len(received) == len(senders):
            delivered.set()
        done = asyncio.get_running_loop().create_future()
        done.set_result(None)
        return done

    def unavailable(address):
        raise DatabaseUnavailableError("busy")

    monkeypatch.setattr(h.sessions, "summary", unavailable)
    replies = PeerReplyForwarding(h.sessions, submit, h.peers.address_of, h.peers.reference)
    try:
        for sender in senders:
            replies.peer_message_committed(
                run, MessageSender(h.reference(sender), "coder", kind="session")
            )
        run.mark_completed(None)
        await asyncio.wait_for(delivered.wait(), 2)
        assert [(a, g) for a, g, _ in received] == [(s.address, s.generation_id) for s in senders]
        assert all("Done." in body and h.reference(peer) in body for _, _, body in received)
    finally:
        await replies.close()


async def test_unfinished_peer_reply_returns_only_visible_progress(peer_harness: PeerHarness):
    h = peer_harness
    peer = h.create("reviewer", "review")
    run = Run(run_id="review-run", agent_id="reviewer", session_id=peer.id)
    peer.start_run(run.id).append_many(
        [
            ChatMessage.assistant(model="test", content="Earlier progress", phase="commentary"),
            ChatMessage.assistant(model="test", content=" [SILENT] ", interrupted=True),
        ]
    )
    delivered: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    def submit(address, *, body, **kwargs):
        delivered.set_result(body)
        done = asyncio.get_running_loop().create_future()
        done.set_result(None)
        return done

    replies = PeerReplyForwarding(h.sessions, submit, h.peers.address_of, h.peers.reference)
    try:
        replies.peer_message_committed(
            run, MessageSender(h.reference(h.caller), "coder", kind="session")
        )
        run.mark_cancelled()
        body = await asyncio.wait_for(delivered, 2)
        assert "[SILENT]" not in body
        assert "Earlier progress" in body
    finally:
        await replies.close()


@pytest.mark.parametrize("action", ["read", "wait"])
async def test_peers_can_observe_each_other_while_both_hold_caller_write_leases(
    peer_harness: PeerHarness, action: str
):
    h = peer_harness
    peer = h.create("reviewer", "review")
    peer.append(ChatMessage.user("Review the change"))
    barrier = asyncio.Barrier(2)

    async def observe(caller, target):
        with SessionWriteLeaseScope():
            async with h.sessions.write_lock(caller.address):
                await barrier.wait()
                arguments: dict[str, str | int] = {"action": action, "id": h.reference(target)}
                if action == "wait":
                    arguments["timeout"] = 0
                return await h.call(arguments, context=h.context(caller))

    results = await asyncio.wait_for(
        asyncio.gather(observe(h.caller, peer), observe(peer, h.caller)), timeout=2
    )
    assert all(result["ok"] for result in results), results


async def test_peers_span_projects_without_subagents_generation_bound_and_working_first(
    peer_harness: PeerHarness,
):
    h = peer_harness
    active = h.create("reviewer", "same")
    active.append(ChatMessage.user("Old but active", timestamp=datetime(2026, 1, 1, tzinfo=UTC)))
    h.activity.states[active.address] = SessionActivityState("working")
    other_owner = h.create("builder", "same")
    other_owner.append(ChatMessage.user("Current builder work"))

    started, hold = asyncio.Event(), asyncio.Event()

    async def _cancelled(_run):
        started.set()
        await hold.wait()

    cancelled_run = await h.runs.start(other_owner.address, _cancelled)
    await started.wait()
    await h.runs.cancel(cancelled_run.id, reason="stopped by user", initiator="user")
    with pytest.raises(RunCancelledError):
        await cancelled_run.wait()
    outsider = h.create("outsider", "outside", project="elsewhere")
    outsider.append(ChatMessage.user("Other Project"))
    home = h.create("helper", "home", project=None)
    home.append(ChatMessage.user("Workspace task"))
    child = h.create("coder", "child")
    child.append(ChatMessage.user("Delegated task"))
    link_session(
        h.sessions,
        child.address,
        subagent_id="sub_child",
        parent=h.caller.address,
        run_id="run",
        tool_call_id=None,
        tool_call_index=None,
    )
    # User follow-ups put these Sessions in Chat without making them peer targets.
    linked = h.create(
        "coder",
        "linked",
        metadata={
            "subagent_parent": {
                "id": "sub_linked",
                "agent_id": h.caller.address.agent_id,
                "session_id": h.caller.id,
            },
        },
    )
    by_kind = h.create("coder", "kind", run_kind=RunKind.SUBAGENT)
    review = h.create("coder", "review", run_kind=RunKind.REFLECTION)
    for target in (child, linked, by_kind, review):
        target.start_run("manual").append_many(
            [ChatMessage.user("My follow-up")],
            subagent_reply_target="user" if target in (child, linked) else None,
        )
        summary = h.sessions.summary(target.address)
        assert summary and summary["is_personal_chat"] is True
    h.create("reviewer", "ephemeral", metadata={"ephemeral": True})
    h.create("reviewer", "system", run_kind=RunKind.SYSTEM)
    cron_idle = h.create("scout", "cron-idle", run_kind=RunKind.CRON)
    cron_idle.append(ChatMessage.user("Scheduled sweep"))
    cron_active = h.create("scout", "cron-active", run_kind=RunKind.CRON)
    cron_active.append(ChatMessage.user("Running scheduled sweep"))
    h.activity.states[cron_active.address] = SessionActivityState("working")
    mixed = h.create("helper", "mixed", project=None, run_kind=RunKind.USER)
    mixed.start_run("manual").append(ChatMessage.user("User chat with a scheduled check-in"))

    async def _noop(_run):
        return None

    mixed_run = await h.runs.start(
        mixed.address, _noop, admission=RunAdmission(run_kind=RunKind.CRON)
    )
    await mixed_run.wait()
    h.create("live-voice", "live")
    others = {
        h.reference(other_owner),
        h.reference(outsider),
        h.reference(home),
        h.reference(mixed),
    }

    first = await h.call({"action": "list", "limit": 1})
    assert first["ok"], first
    [row] = first["data"]["items"]
    assert row["id"] == h.reference(active)
    assert row["activity"] == "working"
    active_summary = h.sessions.summary(active.address)
    assert active_summary is not None
    assert row["last_active_at"] == active_summary["last_active_at"]
    next_page = await h.call({"action": "list", "cursor": first["data"]["next_cursor"]})
    assert {item["id"] for item in next_page["data"]["items"]} == others
    prefix, _, position = first["data"]["next_cursor"].partition(":")
    cursor = json.loads(base64.urlsafe_b64decode(position + "=" * (-len(position) % 4)))
    cursor["after"][1] = None
    invalid_cursor = prefix + ":" + base64.urlsafe_b64encode(json.dumps(cursor).encode()).decode()
    refused = await h.call({"action": "list", "cursor": invalid_cursor})
    assert refused["error"]["code"] == "invalid_cursor"
    assert all(
        isinstance(item["last_active_at"], str) and item["last_active_at"]
        for item in next_page["data"]["items"]
    )
    cancelled_item = next(
        item for item in next_page["data"]["items"] if item["id"] == h.reference(other_owner)
    )
    assert cancelled_item["last_run_status"] == "cancelled"
    other_summary = h.sessions.summary(other_owner.address)
    assert other_summary is not None and other_summary["latest_completion_status"] == "cancelled"
    in_project = await h.call({"action": "list", "project": "elsewhere"})
    assert [(item["id"], item["project"]) for item in in_project["data"]["items"]] == [
        (h.reference(outsider), "elsewhere")
    ]
    missing_project = await h.call({"action": "list", "project": "no-such-project"})
    assert missing_project["ok"] and missing_project["data"]["items"] == []
    assert "Omit project" in missing_project["data"]["content"]
    for hidden in (child, linked, by_kind, review, cron_idle, cron_active):
        refused = await h.call({"action": "read", "id": h.reference(hidden)})
        assert refused["error"]["code"] == "session_unavailable"
        assert "excluded" in refused["error"]["message"]
    # A Cron Session can still call peer_session itself when it holds the Tool.
    cron_caller = await h.call({"action": "list"}, context=h.context(cron_idle))
    assert cron_caller["ok"], cron_caller
    assert h.reference(active) in {item["id"] for item in cron_caller["data"]["items"]}
    # Neither a missing Working Project nor Permission Rules narrow the reach.
    restricted = PermissionBoundary.build(
        normalize_permission_rules({"read": "work_area"}),
        BoundaryContext(workdir=h.root / "work", home=h.root / "home", data_dir=h.root),
    )
    for context in (
        replace(h.context(), working_project_id=None),
        replace(h.context(), permissions=restricted),
    ):
        listing = await h.call({"action": "list"}, context=context)
        assert {item["id"] for item in listing["data"]["items"]} == {
            h.reference(active),
            *others,
        }

    old_ref = h.reference(other_owner)
    h.sessions.delete(other_owner.address)
    h.create("builder", "same").append(ChatMessage.user("REPLACEMENT"))
    old = await h.call({"action": "read", "id": old_ref})
    assert old["error"]["code"] == "session_unavailable"
    # A Session id from another Tool, such as session_search, is no reference at all.
    foreign = await h.call({"action": "read", "id": other_owner.id})
    assert foreign["error"]["code"] == "invalid_session_reference"
    assert other_owner.id in foreign["error"]["message"]
    old_caller = h.context()
    h.sessions.delete(h.caller.address)
    h.create("coder", "caller")
    for action in ("list", "read", "wait", "send"):
        refused = await h.call(
            {"action": action, "id": h.reference(active), "content": "hello", "timeout": 0},
            context=old_caller,
        )
        assert refused["error"]["code"] == "session_unavailable", refused


async def test_peer_read_paginates_and_keeps_the_human_task(peer_harness: PeerHarness):
    h = peer_harness
    peer = h.create("reviewer", "review")
    peer.append_many(
        [
            ChatMessage.user("Human task"),
            ChatMessage.assistant(model="test", content="Progress", reasoning="PRIVATE REASONING"),
            ChatMessage.user(
                "Peer request",
                sender=MessageSender(h.reference(h.caller), "coder", "member", kind="session"),
            ),
            ChatMessage.assistant(model="test", content="Result " + "x" * 2500),
        ]
    )
    read = await h.call({"action": "read", "id": h.reference(peer), "limit": 2, "cursor": "none"})
    assert read["ok"], read
    data = read["data"]
    assert data["task"]["text"] == "Human task"
    assert data["messages"][0]["source_session"] == h.reference(h.caller)
    assert data["messages"][1]["truncated"] is True
    assert len(data["messages"][1]["text"]) == 2000
    assert "send" in data["note"]
    for action, wrong, expected in (
        ("read", data["cursor"], "next_cursor"),
        ("wait", data["next_cursor"], "cursor"),
    ):
        refused = await h.call({"action": action, "id": h.reference(peer), "cursor": wrong})
        assert refused["error"]["code"] == "invalid_cursor"
        assert expected in refused["error"]["message"]
    older = await h.call(
        {"action": "read", "id": h.reference(peer), "cursor": data["next_cursor"], "limit": 2}
    )
    assert [message["text"] for message in older["data"]["messages"]] == ["Human task", "Progress"]
    assert "next_cursor" not in older["data"]
    assert "note" not in older["data"]


async def test_peer_program_keeps_complete_messages_on_the_requested_page(
    peer_harness: PeerHarness, monkeypatch: pytest.MonkeyPatch
):
    h = peer_harness
    peer = h.create("reviewer", "review")
    task = "Human task " * 300
    answer = "答" * 25_000 + " end"
    peer.append(ChatMessage.user(task))
    context = h.context(programmatic=True)
    [row] = (await h.call({"action": "list"}, context=context))["data"]["items"]
    assert row["progress"] == task
    peer.append(ChatMessage.assistant(model="test", content=answer, reasoning="PRIVATE"))

    read = {"action": "read", "id": row["id"], "limit": 1}
    page = (await h.call(read, context=context))["data"]
    assert page["task"]["text"] == task and "next_cursor" in page
    [message] = page["messages"]
    assert message["text"] == answer and "truncated" not in message
    assert "PRIVATE" not in json.dumps(page)
    wait = {"action": "wait", "id": row["id"], "cursor": row["cursor"], "timeout": 0}
    changed = (await h.call(wait, context=context))["data"]
    assert changed["messages"] == [message]

    # Even though the text fits by character count, it exceeds the UTF-8 byte limit.
    monkeypatch.setattr("core.tools.peer_session.MAX_RESPONSE_BYTES", len(answer.encode()) - 1)
    assert (await h.call(read, context=context))["error"]["code"] == "code_result_too_large"


async def test_peer_wait_ignores_old_results_and_own_sent_input_without_skipping_pages(
    peer_harness: PeerHarness,
):
    h = peer_harness
    peer = h.create("reviewer", "review")
    peer.append(ChatMessage.assistant(model="test", content="Old answer"))
    baseline = (await h.call({"action": "read", "id": h.reference(peer)}))["data"]["cursor"]
    peer.append(
        ChatMessage.user(
            "Our outgoing message",
            sender=MessageSender(h.reference(h.caller), "coder", "member", kind="session"),
        )
    )
    unchanged = await h.call(
        {"action": "wait", "id": h.reference(peer), "cursor": baseline, "timeout": 0}
    )
    assert unchanged["data"]["status"] == "unchanged"
    assert "messages" not in unchanged["data"]
    peer.append_many(
        [ChatMessage.assistant(model="test", content=f"Answer {index}") for index in range(25)]
    )
    first = await h.call(
        {"action": "wait", "id": h.reference(peer), "cursor": baseline, "timeout": 0}
    )
    assert first["data"]["status"] == "changed"
    assert len(first["data"]["messages"]) == 20
    second = await h.call(
        {"action": "wait", "id": h.reference(peer), "cursor": first["data"]["cursor"], "timeout": 0}
    )
    assert [message["text"] for message in second["data"]["messages"]] == [
        f"Answer {index}" for index in range(20, 25)
    ]
    final = await h.call(
        {
            "action": "wait",
            "id": h.reference(peer),
            "cursor": second["data"]["cursor"],
            "timeout": 0,
        }
    )
    assert final["data"]["status"] == "unchanged"
    assert h.activity.callbacks == []


async def test_peer_wait_wakes_for_persisted_output_and_cleans_up_subscriptions(
    peer_harness: PeerHarness, monkeypatch: pytest.MonkeyPatch
):
    h = peer_harness
    peer = h.create("reviewer", "review")
    preview, scanned, persist, finish = (asyncio.Event() for _ in range(4))
    original_page = h.peers._page

    async def observe_page(peer, **kwargs):
        page = await original_page(peer, **kwargs)
        if "after_sequence" in kwargs:
            scanned.set()
        return page

    monkeypatch.setattr(h.peers, "_page", observe_page)

    async def execute(run):
        message = ChatMessage.assistant(model="test", content="New result")
        run.emit(ASSISTANT_OUTPUT_EVENT, {"message": message.to_dict()})
        preview.set()
        await persist.wait()
        await h.sessions.get(peer.address).for_run(run.id).append_async(message)
        run.emit(MODEL_STEP_USAGE_EVENT, {"message_id": message.id})
        await finish.wait()

    run = await h.runs.start(peer.address, execute)
    await preview.wait()
    baseline = (await h.call({"action": "read", "id": h.reference(peer)}))["data"]["cursor"]
    wait = asyncio.create_task(
        h.call({"action": "wait", "id": h.reference(peer), "cursor": baseline, "timeout": 60})
    )
    try:
        await scanned.wait()
        persist.set()
        result = await asyncio.wait_for(wait, timeout=1)
    finally:
        finish.set()
        await run.wait()
    assert result["data"]["status"] == "changed", result
    assert result["data"]["messages"][0]["text"] == "New result"
    assert run.subscriber_count == 0
    assert h.activity.callbacks == []


async def test_peer_wait_releases_for_new_caller_input_only_after_admission(
    peer_harness: PeerHarness,
):
    h = peer_harness
    peer = h.create("reviewer", "review")
    hold = asyncio.Event()
    caller_run = await h.runs.start(h.caller.address, lambda _run: hold.wait())
    await caller_run.wait_admitted()
    wait = asyncio.create_task(h.call({"action": "wait", "id": h.reference(peer)}))
    await h.activity.subscribed.wait()
    persisted = asyncio.Event()
    observations = []
    remove = h.runs.add_input_queued_callback(
        lambda _address: observations.append(persisted.is_set())
    )

    async def refused():
        raise ValueError("admission failed")

    with pytest.raises(ValueError):
        await h.runs.enqueue(h.caller.address, lambda _run: hold.wait(), persist_input=refused)
    assert observations == []

    async def persist():
        persisted.set()

    await h.runs.enqueue(h.caller.address, lambda _run: hold.wait(), persist_input=persist)
    result = await asyncio.wait_for(wait, timeout=2)
    assert persisted.is_set()
    assert observations == [True]
    assert result["data"]["status"] == "input_received", result
    hold.set()
    await caller_run.wait()
    remove()
    assert h.activity.callbacks == []


async def test_peer_wait_is_cancelled_without_leaving_observers(peer_harness: PeerHarness):
    h = peer_harness
    peer = h.create("reviewer", "review")
    callbacks: list[Callable[[], None]] = []
    context = h.context(cancel_registration_hook=callbacks.append)
    wait = asyncio.create_task(h.call({"action": "wait", "id": h.reference(peer)}, context=context))
    await h.activity.subscribed.wait()
    callbacks[0]()
    with pytest.raises(asyncio.CancelledError):
        await wait
    assert h.activity.callbacks == []
    assert h.runs._input_queued_callbacks == []
