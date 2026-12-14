"""The registered Board Tool, its operator projection and delayed assignment returns."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from core.extensions.operations import ExtensionOperationError
from core.runs import RunExecutionOwner
from core.tools import ToolContext
from resources.extensions.factory import _board, _board_events, _returns
from resources.extensions.factory.store import FactoryStore
from tests.resources.extensions.factory.factory_test_support import FactoryHarness, build_factory

type Json = dict[str, Any]

pytestmark = pytest.mark.asyncio


@dataclass
class Board:
    harness: FactoryHarness
    assignment_id: str
    specialist: str
    leader: str

    async def session(self, target: str, *, actual: str = "test/worker") -> ToolContext:
        store = self.harness.store
        worker = await store.assignments.participant(target)
        member = await store.native.get_member(worker["member_id"])
        factory = await store.native.get_factory(worker["factory_id"])
        session = f"session-{target}"
        run = f"run-{target}"
        generation = f"gen-{target}"
        execution = await store.native.create_execution(
            factory["id"],
            "participant",
            target,
            member["id"],
            worker["epoch"],
            participant_id=target,
            group_id="",
            state="running",
            runtime={
                "member_revision": member["revision"],
                "factory_revision": factory["revision"],
                "address": {"agent_id": member["agent_id"], "session_id": session},
                "group_epoch": "epoch",
                "generation_id": generation,
                "run_id": run,
                "model": actual,
                "model_request_id": f"request-{target}",
            },
        )
        return self.harness.context(
            tool_name="factory_board",
            session_tool_grants=("factory_board",),
            execution_owner=RunExecutionOwner(
                extension="factory",
                group_id=execution["group_id"],
                participant_id=target,
                generation_id=generation,
                epoch="epoch",
            ),
            agent_id=member["agent_id"],
            session_id=session,
            run_id=run,
            request_turn_end_hook=lambda _call: None,
        )

    async def call(self, actor: ToolContext, action: str, **fields: Any) -> Json:
        reply = await self.harness.call({"action": action, **fields}, context=actor)
        assert reply["ok"], reply
        data: Json = reply["data"]
        return dict(data.get("board", data))

    async def commission(self, actor: ToolContext, *models: str) -> Json:
        return await self.call(
            actor,
            "commission",
            member_id=self.specialist,
            purpose="Suggest a design",
            criteria="Explain latency",
            evidence="SLO under 100ms",
            candidates=[{"model": model} for model in models],
        )

    async def notices(self, target: str) -> list[tuple[str, bool]]:
        return await self.harness.store.database.read_async(
            lambda conn: [
                (source, _board.board_delivery_allowed(conn, target, source.removeprefix("board:")))
                for (source,) in conn.execute(
                    "SELECT source FROM factory_returns WHERE participant_id=? "
                    "AND source LIKE 'board:%' ORDER BY id",
                    (target,),
                )
            ]
        )


@pytest_asyncio.fixture
async def board(
    factory_store: FactoryStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Board:
    harness = await build_factory(tmp_path, factory_store)
    monkeypatch.setattr(harness.service, "request_schedule", lambda: None)

    async def profiles(ids: list[str]) -> Json:
        available = {
            "leader": {"incarnation": "leader-proof", "model": "test/worker"},
            "worker": {"incarnation": "proof", "model": "test/worker"},
        }
        return {key: available[key] for key in ids if key in available}

    monkeypatch.setattr(
        harness.host, "identity_agents", SimpleNamespace(profiles=profiles), raising=False
    )
    factory = await factory_store.native.create_factory(
        "project",
        name="Team",
        leader_agent_id="leader",
        leader_agent_proof="leader-proof",
        remit="",
    )
    worker = await factory_store.native.add_member(
        factory["id"], "worker", name="Reviewer", role="reviewer", agent_proof="proof"
    )
    item = await factory_store.assignments.create(
        factory["id"],
        origin="chat",
        scope="test",
        request_id="initial",
        brief="Compare designs",
        source={
            "text": "What could our app look like?",
            "attachments": [{"attachment_id": "secret"}],
        },
    )
    return Board(harness, item["id"], worker["id"], item["leader_participant_id"])


async def test_proposals_stay_private_until_exact_reveal_and_report_missing_models(
    board: Board,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = board.harness
    leader = await board.session(board.leader)
    unavailable = await board.commission(leader, "test/offline")
    assert not unavailable["queued"] and not leader._turn_end_requested
    assert not await board.notices(board.leader)
    catalog = AsyncMock(wraps=h.host.catalog)
    monkeypatch.setattr(h.host, "catalog", catalog)
    assert h.service.host and h.service.host.identity_agents
    monkeypatch.setattr(
        h.service.host.identity_agents,
        "get",
        AsyncMock(return_value={"agent_id": "worker", "incarnation": "proof"}),
        raising=False,
    )
    preview = AsyncMock(side_effect=ValueError("No default Model"))
    monkeypatch.setattr(h.host, "inspect_prompt", preview)
    period = await board.commission(leader, "test/worker", "test/reviewer", "")
    catalog.assert_awaited_once()
    preview.assert_awaited_once()
    assert leader._turn_end_requested
    first, second, absent = [c["participant_id"] for c in period["candidates"]]
    assert period["candidates"][2]["status"] == "unavailable" and not await board.notices(absent)
    a = await board.session(first)
    b = await board.session(second, actual="test/reviewer")
    scope = {"discussion_id": period["discussion_id"]}
    await h.store.assignments.revise(board.assignment_id, "New brief")
    draft = await board.call(a, "submit", **scope, text="Private draft A")
    assert a._turn_end_requested
    assert (await board.call(a, "read", **scope))["entries"][0]["id"] == draft["entry_id"]
    other = await board.call(b, "read", **scope)
    assert (
        other["brief"] == "Compare designs" and other["original"] == "What could our app look like?"
    )
    assert other["entries"] == [] and "participants" not in other
    assert first not in str(other) and "secret" not in str(other) and "ready" not in other
    assert not await board.notices(board.leader)
    for selector in ("entry_id", "after"):
        denied = await h.call({"action": "read", **scope, selector: draft["entry_id"]}, context=b)
        assert denied["error"]["code"] == "board_unavailable"
    with pytest.raises(ExtensionOperationError) as denied_op:
        await h.api.operations.invoke("board.get", {"assignment_id": board.assignment_id})
    assert denied_op.value.code == "access_denied"
    view = await h.api.operations.invoke_from_rpc(
        "board.get", {"assignment_id": board.assignment_id}, operator=True
    )
    assert "Private draft A" not in str(view)
    revision = await board.call(a, "submit", **scope, text="New revision")
    peer = await board.call(b, "submit", **scope, text="Peer text")
    tracked = await board.call(leader, "read", **scope)
    assert tracked["ready"] and len(tracked["revisions"]) == 3 and tracked["entries"] == []
    assert "New revision" not in str(tracked) and not tracked["duplicate_models"]
    assert len(await board.notices(board.leader)) == 1
    reveal = {
        "action": "reveal",
        **scope,
        "participants": [first, second],
        "entry_ids": [peer["entry_id"], revision["entry_id"]],
    }
    assert (await h.call(reveal, context=a))["error"]["code"] == "leader_required"
    assert (await h.call(reveal, context=leader))["error"]["code"] == "missing_alternatives"
    reveal["gaps"] = "One Model was unavailable."
    bad_grant = {**reveal, "participants": [first, absent]}
    assert not (await h.call(bad_grant, context=leader))["ok"]
    assert not (await board.call(leader, "read", **scope))["entries"]
    assert len(await board.notices(first)) == 1
    await board.call(leader, **reveal)
    assert not (await h.call(reveal, context=leader))["ok"]
    assert not (await h.call({"action": "submit", **scope, "text": "Late"}, context=a))["ok"]
    for actor in [leader, a, b]:
        entries = (await board.call(actor, "read", **scope))["entries"]
        assert [e["id"] for e in entries] == reveal["entry_ids"]
        assert entries[0]["run_id"] == b.run_id and entries[0]["model"] == "test/reviewer"
        assert entries[1]["model_request_id"] == f"request-{first}"
    feedback = await board.call(a, "post", **scope, reply_to=peer["entry_id"], text="I disagree")
    assert feedback["notified"] == [second]
    assert (await board.call(b, "read", **scope, entry_id=feedback["entry_id"]))["entries"][0][
        "reply_to"
    ] == peer["entry_id"]
    assert [live for _, live in await board.notices(board.leader)] == [False]
    published = await h.api.operations.invoke_from_rpc(
        "board.get", {"assignment_id": board.assignment_id, **scope}, operator=True
    )
    last = published["discussions"][0]["entries"][-1]
    assert last["quote"] == "Peer text" and last["quoted_author_id"] == second
    assert "Private draft A" not in str(published)


async def test_membership_revocation_fences_cached_mentions_replies_and_cursors(
    board: Board,
) -> None:
    h = board.harness
    leader = await board.session(board.leader)
    workers = [
        await h.store.assignments.commission(
            board.assignment_id, board.specialist, purpose="Review"
        )
        for _ in range(2)
    ]
    first, second = [p["id"] for p in workers]
    a, b = await board.session(first), await board.session(second)
    direct = await board.call(leader, "open", purpose="Inspect evidence", participants=[first])
    scope = {"discussion_id": direct["discussion_id"]}
    assert (await board.call(b, "list"))["discussions"] == []
    for action, fields in (("read", scope), ("list", {"after": direct["discussion_id"]})):
        assert not (await h.call({"action": action, **fields}, context=b))["ok"]
    spoof = replace(a, session_id=b.session_id)
    assert not (await h.call({"action": "read", **scope}, context=spoof))["ok"]
    original = "Not for late readers " * 20 + "end"
    history = await board.call(a, "post", **scope, text=original, mentions=[first])
    assert not history["notified"]
    await board.call(leader, "invite", **scope, participants=[second], history="new")
    prior = history["entry_id"]
    for args in [
        {"action": "post", "reply_to": prior, "text": "Guessed reply"},
        {"action": "read", "entry_id": prior},
        {"action": "read", "after": prior},
    ]:
        assert (await h.call({**args, **scope}, context=b))["error"]["code"] == "board_unavailable"
    reply = await board.call(
        leader, "post", **scope, text="Take a look", reply_to=prior, mentions=[second]
    )
    page = await board.call(b, "read", **scope)
    assert [entry["id"] for entry in page["entries"]] == [reply["entry_id"]]
    assert prior not in str(page) and "Not for late readers" not in str(page)
    assert await board.call(replace(b, programmatic=True), "read", **scope) == page
    thread = await board.call(replace(a, programmatic=True), "read", **scope)
    assert thread["entries"][-1]["quote"] == original
    assert [live for _, live in await board.notices(second)] == [True, True]
    await board.call(leader, "revoke", **scope, participants=[second])
    assert not (await h.call({"action": "read", **scope}, context=b))["ok"]
    await board.call(leader, "invite", **scope, participants=[second], history="all")
    assert [live for _, live in await board.notices(second)] == [False, False, True]
    assert not (await h.call({"action": "verify", **scope, "text": "Fixed"}, context=b))["ok"]
    await board.call(b, "verify", **scope, text="Fixed", evidence="Reran check, no errors.")
    for index in range(4):
        post = await board.call(leader, "post", **scope, text=f"Update {index}", mentions=[second])
    assert post["automatic_notice_limit_reached"] == [second]
    assert (await board.call(b, "read", **scope, entry_id=post["entry_id"]))["entries"]
    await board.call(leader, "close", **scope)
    assert not any(live for _, live in await board.notices(second))
    assert not (await h.call({"action": "post", **scope, "text": "Too late"}, context=a))["ok"]


async def test_cutoff_wakes_once_and_distinguishes_waiting_from_failed_work(
    board: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    leader = await board.session(board.leader)
    period = await board.commission(leader, "test/worker", "test/reviewer", "test/worker")
    first, second, third = [c["participant_id"] for c in period["candidates"]]
    db = board.harness.store.database
    assignments = board.harness.store.assignments
    active = await assignments.assignment(board.assignment_id)
    paused = await assignments.change_state(board.assignment_id, "pause", active["revision"])
    assert await _board.next_cutoff(db) is None
    await db.write_async(_returns.retire_revoked)
    await assignments.change_state(board.assignment_id, "resume", paused["revision"])
    pending = await db.read_async(_returns.ready)
    assert {first, second, third} <= {p["participant_id"] for p in pending}
    await board.session(first)
    await board.session(second)
    await db.write_async(lambda c: _board.missing_proposal(c, first, "error"))
    assert await _board.next_cutoff(db) == period["cutoff"]
    assert await db.read_async(lambda c: _board.waiting_on_round(c, board.assignment_id))
    monkeypatch.setattr(_board_events, "utc_now_timestamp", lambda: period["cutoff"])
    assert await _board.expire_rounds(db) == [board.assignment_id]
    assert await _board.expire_rounds(db) == [] and await _board.next_cutoff(db) is None
    assert not await db.read_async(lambda c: _board.waiting_on_round(c, board.assignment_id))
    assert [live for _, live in await board.notices(board.leader)] == [True]
    assert [live for _, live in await board.notices(third)] == [False]
    await db.write_async(_returns.retire_revoked)
    assert third not in {p["participant_id"] for p in await db.read_async(_returns.ready)}
    snapshot = await board.call(leader, "read", discussion_id=period["discussion_id"])
    statuses = {m["participant_id"]: m["status"] for m in snapshot["participants"]}
    assert (statuses[first], statuses[second], statuses[third]) == (
        "failed",
        "overdue",
        "not_started",
    )


async def test_reveal_discloses_duplicate_fallback_and_keeps_declines_private(
    board: Board,
) -> None:
    h = board.harness
    h.host.catalog_data["models"].append({"id": "test/designer"})
    leader = await board.session(board.leader)
    period = await board.commission(leader, "test/worker", "test/reviewer", "test/designer")
    first, second, third = [c["participant_id"] for c in period["candidates"]]
    scope = {"discussion_id": period["discussion_id"]}
    a, b, c = await board.session(first), await board.session(second), await board.session(third)
    left = await board.call(a, "submit", **scope, text="Independent option")
    right = await board.call(b, "submit", **scope, text="Another option")
    await board.call(c, "decline", **scope, text="Internal candidate reason")
    info = await board.call(leader, "read", **scope)
    assert info["duplicate_models"] == ["test/worker"]
    assert info["participants"][-1]["status"] == "declined"
    assert "Internal candidate reason" not in str(info)
    result = await board.call(
        leader,
        "reveal",
        **scope,
        entry_ids=[left["entry_id"], right["entry_id"]],
        participants=[first, second],
        gaps="One candidate declined and two used the same fallback.",
    )
    assert result["duplicate_models"] == ["test/worker"]
    assert "Internal candidate reason" not in str(await board.call(a, "read", **scope))
    assert not (await h.call({"action": "read", **scope}, context=c))["ok"]
