"""Bounded shared-post dispatch into native canonical participant Sessions."""

from __future__ import annotations

import hashlib
from typing import Any

from core.runs import RunNotFoundError
from core.sessions import SessionAddress
from core.utils.ids import new_id

from ._conversations import _session_binding, cutover
from ._native_agent_text import discussion_input

type Json = dict[str, Any]

_POST_PAGE_SIZE = 100


class NativeDiscussions:
    def __init__(self, native: Any) -> None:
        self.native = native

    async def _recover_submission(self, item: Json, execution: Json) -> Json | None:
        """A retired binding can only yield input proven never to have reached History."""
        store = self.native.store
        runtime = execution["runtime"]
        factory, member, topic = await self.native._scope(execution)
        if topic["state"] == "closed" or factory["state"] == "archived":
            await store.change_delivery(item["id"], {"state": "retired"})
            return None
        if factory["state"] != "active":
            return None
        if execution["input_id"] == item["id"] and runtime.get("run_id"):
            await store.acknowledge_delivery(item["id"], run_id=runtime["run_id"])
            return None
        pending = runtime.get("pending") or {}
        uncertain = execution["state"] != "closed" or (
            member["state"] != "active"
            or member["id"] != factory["leader_member_id"]
            or runtime.get("agent_proof") != member.get("agent_proof")
        )
        if pending.get("id") == item["id"] and runtime.get("address"):
            generation = runtime["generation_id"]
            delivery = pending.get("delivery")
            start_receipt = (
                f"initial:{generation}"
                if pending["kind"] == "initial"
                else f"continuation:{generation}:{pending['id']}"
            )
            address = SessionAddress(**runtime["address"])
            try:
                if delivery:
                    note = await self.native.groups.delivery_receipt(
                        address, generation, pending["id"]
                    )
                    if note:
                        if (
                            note.effect_kind == "factory_native"
                            and note.carrier_location.get("kind") == "note"
                            and note.content_hash
                            == hashlib.sha256(pending["content"].encode()).hexdigest()
                        ):
                            await store.acknowledge_delivery(
                                item["id"], run_id=runtime.get("run_id")
                            )
                            return None
                        uncertain = True
                # A note missed by the running root may already have launched a
                # continuation. Check its separate receipt before rebinding.
                if await self.native.groups.delivery_receipt(address, generation, start_receipt):
                    uncertain = True
            except RunNotFoundError:
                uncertain = True
        if uncertain:
            topic = await store.update_topic(
                topic["id"],
                {
                    "delivery_error": "delivery_uncertain",
                    "historical": True,
                    "previous_session_binding": _session_binding(execution),
                },
                actor="factory",
            )
            await store.change_delivery(item["id"], {"state": "uncertain"})
            await self.native._publish("topics", topic)
            return None
        replacement: Json = await self.native.prepare_intake(factory, topic_id=topic["id"])
        await store.change_delivery(item["id"], {"recipient_execution_id": replacement["id"]})
        return replacement

    async def schedule(self, limit: int | None) -> None:
        native = self.native
        # Converted topics have no post cursor. Each programmatic submission
        # carries one durable Extension input, independent of the human Queue.
        for item in await native.store.queued_conversations():
            execution = await native.store.get_execution(
                item.get("recipient_execution_id") or item["execution_id"]
            )
            if execution["state"] in {"closed", "failed", "cancelled"}:
                execution = await self._recover_submission(item, execution)
                if not execution:
                    continue
            if execution["state"] not in {"idle", "running"} or execution["runtime"].get("pending"):
                continue
            topic = await native.store.get_topic(execution["scope_id"])
            member = await native.store.get_member(execution["member_id"])
            content, _ = discussion_input(topic, member, [item["payload"]["post"]])
            await native.sessions.submit(
                execution,
                {
                    "id": item["id"],
                    "content": content,
                    "conversation_id": item["id"],
                },
            )

        for topic in await native.store.legacy_discussions():
            factory = await native.store.get_factory(topic["factory_id"])
            if factory["state"] != "active":
                continue
            for participant in await native.store.topic_participants(topic["id"]):
                member = await native.store.get_member(participant["member_id"])
                if member["state"] != "active":
                    continue
                previous = await native.store.latest_execution("topic", topic["id"], member["id"])
                if (
                    previous
                    and previous["state"] in {"closed", "failed", "cancelled"}
                    and previous["runtime"].get("pending")
                ):
                    topic = await native.store.interrupt_discussion(previous["id"])
                    await native._publish("topics", topic)
                    native.service.request_schedule()
                    continue
                current = previous if previous and await native._valid(previous) else None
                if previous and (
                    previous["state"] in {"admitting", "draining"}
                    or previous["runtime"].get("pending")
                ):
                    continue
                read_sequence = participant["read_sequence"]
                posts = await native.store.list_posts(
                    topic["id"], after=read_sequence, limit=_POST_PAGE_SIZE
                )
                addressed = [
                    post
                    for post in posts
                    if post["author"] != f"member:{member['id']}"
                    and (
                        (post["author"] == "user" and not post["recipients"])
                        or member["id"] in post["recipients"]
                    )
                ]
                if not addressed:
                    if posts:
                        await native.store.mark_topic_read(
                            topic["id"], member["id"], posts[-1]["sequence"]
                        )
                        if len(posts) == _POST_PAGE_SIZE:
                            native.service.request_schedule()
                            continue
                    if (
                        member["id"] == topic["direct_member_id"] == factory["leader_member_id"]
                        and not topic.get("task_id")
                        and not topic.get("card_id")
                    ):
                        await cutover(native, topic, member, previous)
                    continue
                if not (
                    current and current["state"] == "running"
                ) and not await native.has_run_slot(limit):
                    continue
                content, sequence = discussion_input(topic, member, addressed)
                execution = current or await native._prepare("topic", topic, member)
                await native.sessions.submit(
                    execution,
                    {
                        "id": new_id("fin"),
                        "content": content,
                        "topic_sequence": sequence,
                    },
                )

    async def publish_answer(self, execution: Json) -> None:
        """A natural final answer is visible in the same direct conversation."""
        from core.runs import is_silent_answer

        native = self.native
        if execution["kind"] != "topic":
            return
        topic = await native.store.get_topic(execution["scope_id"])
        if topic.get("native_chat") and not execution["runtime"].get("conversation_input"):
            return
        if not topic.get("direct_member_id"):
            return
        if topic["state"] != "open" or execution["member_id"] not in topic["participants"]:
            return
        runtime = execution["runtime"]
        run_id = runtime.get("run_id")
        if not run_id:
            return
        snapshot = await native.groups.inspect(
            execution["group_id"], execution["participant_id"], {"limit": 12}
        )
        if snapshot.generation_id != runtime.get("generation_id"):
            return
        messages = [msg for msg in snapshot.page.messages if msg.run_id == run_id]
        answer = next(
            (
                msg.content
                for msg in reversed(messages)
                if msg.role == "assistant"
                and not msg.tool_calls
                and isinstance(msg.content, str)
                and msg.content.strip()
            ),
            None,
        )
        if answer and not is_silent_answer(answer):
            await native.store.record_answer(topic["id"], execution["member_id"], run_id, answer)
            await native._publish("topics", await native.store.get_topic(topic["id"]))

    async def acknowledged(self, execution: Json, pending: Json) -> None:
        if pending.get("conversation_id"):
            await self.native.store.acknowledge_delivery(
                pending["conversation_id"], run_id=execution["runtime"].get("run_id")
            )
        if execution["kind"] == "topic" and "topic_sequence" in pending:
            await self.native.store.mark_topic_read(
                execution["scope_id"], execution["member_id"], pending["topic_sequence"]
            )
