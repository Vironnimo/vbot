"""Project conversation entry, backed by a native Topic and its member Session."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any, cast

from core.utils.timestamps import utc_now_timestamp

from ._values import text
from .store import FactoryError

if TYPE_CHECKING:
    from ._native_management import NativeFactoryManagement

type Json = dict[str, Any]


def _session_binding(execution: Json | None) -> Json | None:
    if execution is None or not execution["runtime"].get("address"):
        return None
    return {
        "group_id": execution["group_id"],
        "participant_id": execution["participant_id"],
        "generation_id": execution["runtime"]["generation_id"],
    }


async def _bootstrap(management: NativeFactoryManagement, project_id: str) -> Json:
    host = management.service.host
    assert host is not None
    request_id = f"project-leader:{project_id}"
    prior = await management.store.identity_reservation(request_id)
    if prior:
        args = prior["payload"]
        if args.get("project_id") != project_id or not args.get("leader_name"):
            raise FactoryError(
                "receipt_conflict",
                "The reserved Project Leader request belongs to another creation.",
            )
    else:
        if host.services is None:
            raise FactoryError("model_required", "Choose a Leader or configure a Project Model.")
        projects = (await host.services.query("project.list", {}))["projects"]
        project = next((row for row in projects if row["project_id"] == project_id), None)
        if project is None:
            raise FactoryError("project_missing", "Choose a registered Project.")
        model = project.get("default_model")
        if not model:
            setting = await host.services.query(
                "settings.get_path", {"path": "defaults.agent.model", "allow_missing": True}
            )
            model = setting["setting"].get("value")
        if not model:
            raise FactoryError(
                "model_required", "Choose a Leader or set a default Model for this Project."
            )
        args = {
            "project_id": project_id,
            "leader_name": f"{project.get('display_name') or project_id} Leader"[:200],
            "leader_model": model,
            "request_id": request_id,
        }
    factory: Json = (await management._operation("factory.create", args, None))["factory"]
    return factory


async def _stop_discussion(management: NativeFactoryManagement, args: Json) -> Json:
    store = management.store
    topic = await store.get_topic(text(args, "topic_id"))
    factory = await store.get_factory(topic["factory_id"])
    if factory["project_id"] != text(args, "project_id") or not topic.get("direct_member_id"):
        raise FactoryError("conversation_mismatch", "Choose a discussion in this Project.")
    if topic.get("task_id"):
        raise FactoryError("task_linked", "Pause the linked task or stop the team.")
    if topic["state"] == "open":
        closed = await store.update_topic(
            topic["id"], {"state": "closed"}, expected_revision=topic["revision"], actor="user"
        )
        await management.service.native.changed("topics", closed, topic)
    return {"topic_id": topic["id"], "state": "closed"}


async def conversation(management: NativeFactoryManagement, name: str, args: Json) -> Json:
    store = management.store
    if name == "conversation.stop":
        return await _stop_discussion(management, args)
    sending = name == "conversation.send"
    project_id = text(args, "project_id")
    body = text(args, "text", maximum=20000).strip() if sending else ""
    receipt = text(args, "request_id", maximum=500) if sending else ""
    task_id = str(args.get("task_id") or "")
    card_id = str(args.get("card_id") or "")
    topic_id = str(args.get("topic_id") or "")
    if (task_id and card_id) or (args.get("new_topic") and (topic_id or card_id or task_id)):
        raise FactoryError(
            "ambiguous_conversation", "Choose one conversation or start a new topic."
        )
    factories = await store.list_factories(project_id=project_id)
    factory = factories[0] if factories else None
    if not factory:
        if args.get("member_id") or topic_id or task_id:
            raise FactoryError(
                "factory_not_found", "This Project has no team for that conversation."
            )
        if not sending:
            return {
                "topic": None,
                "posts": [],
                "topics": [],
                "factory_id": None,
                "draft_target": json.dumps({"project_id": project_id}),
                "writable": False,
                "historical": False,
            }
        factory = await _bootstrap(management, project_id)
    factory_id = factory["id"]
    if sending and factory["state"] != "active":
        raise FactoryError("factory_inactive", "Resume this Factory before sending a message.")
    member_id = args.get("member_id") or factory["leader_member_id"]
    member = await store.get_member(member_id)
    if member["factory_id"] != factory_id or (sending and member["state"] != "active"):
        raise FactoryError("outside_factory", "Choose an active member of this Project.")
    topic = None
    if topic_id:
        topic = await store.get_topic(topic_id)
    elif not args.get("new_topic"):
        topic = await store.direct_topic(factory_id, member_id, task_id=task_id, card_id=card_id)
    prior = None
    if receipt:
        prior = await store.conversation_receipt(factory_id, member_id, receipt)
    if receipt and not topic_id:
        first = prior or await store.direct_topic(factory_id, member_id, receipt=receipt)
        if first:
            if first["direct_member_id"] != member_id or (first.get("card_id") or "") != card_id:
                raise FactoryError(
                    "receipt_conflict", "This message receipt belongs to a different conversation."
                )
            topic = first
    legacy_topic = None
    if (
        not args.get("new_topic")
        and not task_id
        and not card_id
        and (not topic or not topic.get("direct_member_id"))
    ):
        previous = await store.previous_direct_discussion(factory_id, member_id, topic_id)
        if previous:
            topic = {**previous, "direct_member_id": member_id}
            legacy_topic = previous
    if topic and (
        topic["factory_id"] != factory_id
        or not topic.get("direct_member_id")
        or (args.get("member_id") and topic["direct_member_id"] != member_id)
        or (task_id and topic["task_id"] != task_id)
        or (card_id and topic.get("card_id") != card_id)
    ):
        raise FactoryError(
            "conversation_mismatch", "Open the conversation for this Project and member."
        )
    recipient = topic["direct_member_id"] if topic else member_id
    recipient_member = member if recipient == member_id else await store.get_member(recipient)
    if recipient_member["factory_id"] != factory_id:
        raise FactoryError("outside_factory", "Open the conversation in its own Factory.")
    (profile,) = await management.identities.member_profiles([recipient_member])
    participant = {
        "factory_id": factory_id,
        "agent_id": recipient_member["agent_id"],
        "agent_model": profile.get("agent_model"),
        "agent_proof": recipient_member.get("agent_proof"),
        "profile_available": profile["profile_available"],
        "member_name": profile["agent_name"]
        or recipient_member.get("name")
        or recipient_member["role"],
    }
    native = management.service.native
    leader_chat = (
        recipient == factory["leader_member_id"]
        and not task_id
        and not card_id
        and not (topic and (topic.get("task_id") or topic.get("card_id")))
    )
    if leader_chat:
        participant["topics"] = await store.intake_history(factory_id, recipient)
    if sending:
        if not profile["profile_available"]:
            raise FactoryError(
                "member_profile_unavailable", "Choose a member with an available Agent profile."
            )
        if recipient_member["state"] != "active":
            raise FactoryError("member_retired", "This member is retired. Choose an active member.")
        if legacy_topic:
            topic = await store.update_topic(
                legacy_topic["id"],
                {"direct_member_id": member_id},
                expected_revision=legacy_topic["revision"],
            )
        if prior and topic and prior["id"] == topic["id"]:
            # Replay the original receipt, including a pre-cutover message.
            await store.add_post(topic["id"], body, recipients=[recipient], receipt=receipt)
        elif leader_chat and (not topic or topic.get("native_chat")):
            execution = await native.prepare_intake(
                factory, topic_id=topic["id"] if topic else "", receipt=receipt if not topic else ""
            )
            await store.enqueue_conversation(execution, body, receipt)
            topic = await store.get_topic(execution["scope_id"])
        elif topic:
            await store.add_post(topic["id"], body, recipients=[recipient], receipt=receipt)
            topic = await store.get_topic(topic["id"])
        else:
            topic = await store.create_topic(
                factory_id,
                body.splitlines()[0][:120],
                task_id=task_id,
                participants=[member_id],
                initial_text=body,
                direct_member_id=member_id,
                start_receipt=receipt,
                card_id=card_id,
            )
        await management.service.native.changed("topics", topic)
    if not topic:
        return {
            "topic": None,
            "posts": [],
            "writable": False,
            "historical": False,
            "draft_target": json.dumps(
                {"project_id": project_id, "new_topic": bool(args.get("new_topic"))}
            )
            if leader_chat and factory["state"] == "active"
            else None,
            **participant,
        }
    history = await store.conversation_history(topic, args.get("before", ""))
    discussion = await store.latest_execution("topic", topic["id"], recipient_member["id"])
    current = discussion if discussion and await native._valid(discussion) else None
    writable = bool(
        current
        and _session_binding(current)
        and profile["profile_available"]
        and await native.writable(current)
    )
    eligible = (
        leader_chat
        and topic["state"] == "open"
        and factory["state"] == "active"
        and profile["profile_available"]
    )
    draft = eligible and not writable and (topic.get("native_chat") or legacy_topic)
    previous = topic.get("previous_session_binding")
    if discussion and not current and _session_binding(discussion):
        previous = _session_binding(discussion)
    return {
        "session": discussion["runtime"].get("address") if discussion else None,
        "task_session": None,
        "session_binding": _session_binding(discussion),
        "previous_session_binding": previous,
        "writable": writable,
        "historical": bool(history["posts"])
        and (not topic.get("native_chat") or topic.get("historical", False)),
        "draft_target": json.dumps({"project_id": project_id, "topic_id": topic["id"]})
        if draft
        else None,
        "task_session_binding": None,
        "replying": bool(current and current["state"] in {"admitting", "running"}),
        "topic": topic,
        **history,
        **participant,
        "task": None,
        "failure": topic.get("delivery_error")
        or (discussion["runtime"].get("failure", "") if discussion else ""),
    }


async def cutover(native: Any, topic: Json, member: Json, execution: Json | None) -> Json | None:
    """Finish accepted posts before replacing an incompatible legacy binding."""
    if topic.get("native_chat"):
        return topic
    if execution and (
        execution["state"] in {"admitting", "running", "draining"}
        or execution["runtime"].get("pending")
    ):
        return None
    participants = await native.store.topic_participants(topic["id"])
    if len(participants) != 1 or participants[0]["member_id"] != member["id"]:
        return None
    tail = await native.store.recent_posts(topic["id"], limit=1)
    if tail and tail[0]["sequence"] > participants[0]["read_sequence"]:
        return None
    compatible = False
    if execution and execution["state"] == "idle":
        # A Session built after upgrade may have finished the remaining
        # legacy work with the same grants needed for writable Leader Chat.
        compatible = bool(
            "factory_assignments" in execution["runtime"].get("private_tools", [])
            and await native._valid(execution)
        )
        if compatible:
            await native.store.change_execution(execution["id"], {"runtime": {"native_chat": True}})
    result: Json = await native.store.update_topic(
        topic["id"],
        {
            "native_chat": True,
            "named": True,
            "historical": bool(tail),
            "previous_session_binding": None if compatible else _session_binding(execution),
        },
        actor="factory",
        expected_revision=topic["revision"],
    )
    if execution and not compatible and execution["state"] == "idle":
        await native.sessions.drain(execution)
    await native._publish("topics", result)
    return result


async def prepare_topic(
    native: Any,
    factory: Json,
    *,
    topic_id: str,
    receipt: str,
) -> Json:
    if factory["state"] != "active":
        raise FactoryError("factory_inactive", "Resume this Factory before sending a message.")
    store = native.store
    leader = factory["leader_member_id"]
    topic = (
        await store.get_topic(topic_id)
        if topic_id
        else await store.direct_topic(
            factory["id"],
            leader,
            receipt=receipt,
        )
    )
    if not topic and not receipt:
        topic = await store.previous_direct_discussion(factory["id"], leader)
    if not topic:
        topic = await store.create_topic(
            factory["id"],
            "Leader Chat",
            participants=[leader],
            direct_member_id=leader,
            native_chat=True,
            last_user_message_at=utc_now_timestamp(),
            **({"start_receipt": receipt} if receipt else {}),
        )
        await native._publish("topics", topic)
    if not topic.get("direct_member_id") and await store.previous_direct_discussion(
        factory["id"], leader, topic["id"]
    ):
        topic = await store.update_topic(topic["id"], {"direct_member_id": leader}, actor="factory")
    if (
        topic["factory_id"] != factory["id"]
        or topic.get("direct_member_id") != leader
        or topic["state"] != "open"
        or topic.get("task_id")
        or topic.get("card_id")
        or topic["participants"] != [leader]
    ):
        raise FactoryError("conversation_mismatch", "Choose an open Project Leader Chat.")
    if not topic.get("native_chat"):
        converted = await cutover(
            native,
            topic,
            await store.get_member(leader),
            await store.latest_execution("topic", topic["id"], leader),
        )
        if converted is None:
            native.service.request_schedule()
            raise FactoryError(
                "conversation_pending", "Wait for the remaining conversation messages."
            )
        return converted
    return cast(Json, topic)


async def resolve_draft(
    native: Any, page_id: str, target: str, draft_key: str, request_id: str
) -> Json:
    """Pin a first-send receipt before returning any writable binding to Chat."""
    if page_id != "board" or not request_id or not draft_key or native.quiescing:
        raise FactoryError("invalid_draft", "Choose a Factory Leader Chat.")
    try:
        args = json.loads(target)
    except (TypeError, ValueError) as error:
        raise FactoryError("invalid_draft", "Choose a Factory Leader Chat.") from error
    if (
        not isinstance(args, dict)
        or args.keys() - {"project_id", "topic_id", "assignment_id", "new_topic", "new_assignment"}
        or sum(
            bool(args.get(key))
            for key in ("topic_id", "assignment_id", "new_topic", "new_assignment")
        )
        > 1
        or any(
            type(args[key]) is not bool for key in ("new_topic", "new_assignment") if key in args
        )
        or any(
            not isinstance(args[key], str)
            for key in ("project_id", "topic_id", "assignment_id")
            if key in args
        )
    ):
        raise FactoryError("invalid_draft", "Choose one Factory conversation.")
    key = "chat:" + hashlib.sha256(request_id.encode()).hexdigest()
    payload = {"draft_key": draft_key, "target": args}
    previous = await native.store.delivery_by_receipt(key)
    if previous:
        if previous["payload"] != payload:
            raise FactoryError(
                "receipt_conflict", "This request belongs to a different conversation."
            )
        execution = await native.store.get_execution(previous["execution_id"])
    else:
        if assignment_id := args.get("assignment_id"):
            assignment = await native.assignments.assignment(assignment_id)
            factory = await native.store.get_factory(assignment["factory_id"])
            if args.get("project_id", factory["project_id"]) != factory["project_id"]:
                raise FactoryError("conversation_mismatch", "Choose the assignment's Project.")
            participant = await native.assignments.participant(assignment["leader_participant_id"])
            execution = await native.prepare_participant(participant)
        else:
            project_id = text(args, "project_id")
            factories = await native.store.list_factories(project_id=project_id)
            if args.get("topic_id") and not factories:
                raise FactoryError("conversation_mismatch", "Choose the conversation's Project.")
            factory = (
                factories[0]
                if factories
                else await _bootstrap(native.service.native_management, project_id)
            )
            if args.get("new_assignment"):
                participant = await native.service.assignments.draft(
                    project_id, draft_key, request_id
                )
                execution = await native.prepare_participant(participant)
            else:
                execution = await native.prepare_intake(
                    factory,
                    topic_id=args.get("topic_id", ""),
                    receipt=key if args.get("new_topic") else "",
                )
        await native.store.add_delivery(execution["id"], key, payload=payload, state="draft")
    if not await native.writable(execution):
        raise FactoryError(
            "stale_execution", "This conversation is no longer available for writing."
        )
    execution, _ = await native.sessions.prepare(execution)
    await native.publish_scope(execution)
    binding = _session_binding(execution)
    assert binding is not None
    if execution["kind"] == "participant":
        return {**binding, "assignment_id": execution["runtime"]["assignment_id"]}
    return {**binding, "topic_id": execution["scope_id"]}
