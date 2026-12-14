"""Private assignment actions. The owner binding selects the Leader and the assignment."""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.tools import ToolContext, tool_failure, tool_success
from core.tools.arguments import optional_bool, optional_int, optional_string
from core.tools.contracts import ToolContractError
from core.utils.workers import settle_before_cancelling

from ._assignment_decisions import OPTION_FIELDS, publish
from ._assignments import fingerprint
from ._native_records import Json, _text
from ._native_values import INTEGER, B, S
from ._returns import resolve_review
from .store import FactoryError

if TYPE_CHECKING:
    from .extension import FactoryExtension

NAME = "factory_assignments"
DESCRIPTION = (
    "In Project Leader Chat, create hands a substantial request to a separate assignment with you "
    "as Leader. It preserves the current message alongside your brief, or takes a reviewed Job Run "
    "by job_run_id. Use review with a disposition to conclude a Job review without creating work. "
    "In your assignment, commission starts a Specialist, ask opens a decision, and publish records "
    "an outcome. Use finish when the work and required decisions are complete."
)
_ACTIONS = [
    "list",
    "get",
    "create",
    "review",
    "revise",
    "commission",
    "ask",
    "publish",
    "finish",
]
PARAMETERS: Json = {
    "type": "object",
    "required": ["action"],
    "properties": {
        "action": {"type": "string", "enum": _ACTIONS},
        "assignment_id": {
            **S,
            "description": "For get in Project Leader Chat. In an assignment, omit it.",
        },
        "after": {**S, "description": "For list, pass the preceding next_after."},
        "result_revision": {**INTEGER, "description": "For get, omit for the latest result."},
        "title": S,
        "brief": {
            **S,
            "description": "For create or revise, describe the requested outcome and constraints.",
        },
        "job_run_id": S,
        "disposition": S,
        "member_id": {
            **S,
            "description": "For commission, use a permanent Specialist's member id.",
        },
        "purpose": {
            **S,
            "description": "For commission, give the Specialist a specific task and "
            "expected return.",
        },
        "model": S,
        "thinking_effort": S,
        "instructions": S,
        "outcome": {
            **S,
            "description": "For publish, summarize the result and supply evidence or gaps.",
        },
        "options": {
            "type": "array",
            "description": "Alternatives for publish or choices for ask. Omit on ask to "
            "reuse the latest result options.",
            "items": {
                "type": "object",
                "properties": {
                    **dict.fromkeys(OPTION_FIELDS, S),
                    "repository": {
                        **S,
                        "description": "For a manual handoff, supply the repository, both refs "
                        "and full commit SHAs. The user can inspect it or request changes.",
                    },
                },
                "required": ["title"],
            },
        },
        "recommendation": S,
        "tradeoffs": S,
        "assumptions": S,
        "dissent": S,
        "evidence": {
            **S,
            "description": "Give exact revisions, files, checks or launch instructions.",
        },
        "gaps": S,
        "choice": {
            **S,
            "description": "When authorized to choose, record your choice and rationale.",
        },
        "rationale": S,
        "changes": {
            **S,
            "description": "For a revision, say what changed.",
        },
        "feedback": {**S, "description": "After a response, explain how you addressed it."},
        "question": {
            **S,
            "description": "Ask the user with options, separately or alongside publish.",
        },
        "required": {
            **B,
            "description": "Set true only when affected_work needs the answer. Otherwise "
            "give your assumption and what is continuing.",
        },
        "assumption": S,
        "affected_work": S,
        "continuing": S,
        "finish": {
            **B,
            "description": "Set true on publish to close the assignment with this result.",
        },
    },
}


def _get_result(detail: Json, revision: int | None) -> Json:
    item = detail["assignment"]
    results = detail["results"]
    selected = revision or item["result_revision"]
    result = next((entry for entry in results if entry["revision"] == selected), None)
    if selected and result is None:
        raise FactoryError(
            "result_not_found",
            f"No result at revision {selected}. Omit result_revision for the latest.",
        )
    return {
        "assignment_id": item["id"],
        "state": item["state"],
        "brief_revision": item["brief_revision"],
        "brief": item["brief"],
        "original_input_data": item["source"],
        "latest_result_revision": item["result_revision"],
        "result": result,
        "participants": [
            {
                key: worker[key]
                for key in ("id", "member_id", "purpose", "state", "model", "thinking_effort")
            }
            | ({"outcome": worker["outcome"]} if not worker["independent"] else {})
            for worker in detail["participants"]
        ],
        "open_decisions": item["decisions"],
        "operator_feedback_data": detail["responses"][-10:],
    }


class AssignmentTools:
    def __init__(self, service: FactoryExtension) -> None:
        self.service = service

    async def call(self, context: ToolContext, arguments: Json) -> Json:
        try:
            async with self.service.lock:
                return tool_success(
                    await settle_before_cancelling(self._dispatch(context, arguments))
                )
        except (FactoryError, ToolContractError) as error:
            return tool_failure(
                error.code if isinstance(error, FactoryError) else "invalid_arguments",
                f"Nothing was changed. {error}",
            )

    async def _dispatch(self, context: ToolContext, args: Json) -> Json:
        service = self.service
        manager = service.assignments
        store = manager.store
        actor = await service.native.actor(context)
        execution = actor["execution"]
        factory = actor["factory"]
        factory_id = factory["id"]
        if actor["member"]["id"] != factory["leader_member_id"]:
            raise FactoryError("leader_required", "Use this Tool as the Leader of this Factory.")
        identifier = actor.get("assignment_id", "")
        supplied = optional_string(args.get("assignment_id"), field_name="assignment_id")
        if identifier:
            if (
                execution["kind"] != "participant"
                or execution["scope_id"] != actor["assignment"]["leader_participant_id"]
                or (supplied and supplied != identifier)
            ):
                raise FactoryError("assignment_mismatch", "Use only this Leader's assignment.")
        elif execution["kind"] != "topic":
            raise FactoryError("leader_required", "Use Project Leader Chat to start work.")
        action = (optional_string(args.get("action"), field_name="action") or "").lower()
        if action == "get":
            target = identifier or supplied
            if not target or (await store.assignment(target))["factory_id"] != factory_id:
                raise FactoryError("assignment_not_found", "Choose an assignment from list.")
            detail = await store.detail(target)
            return _get_result(
                detail,
                optional_int(args.get("result_revision"), field_name="result_revision", minimum=1),
            )
        if action == "list":
            if identifier:
                rows = [actor["assignment"]]
                next_after = ""
            else:
                page = await manager.list_page(factory_id, args.get("after", ""), 20)
                rows, next_after = page["assignments"], page["next_after"]
            return {
                "assignments": [
                    {
                        key: item[key]
                        for key in ("id", "title", "state", "result_revision", "waiting_reason")
                    }
                    | {
                        "outcome": item["outcome"]
                        if context.programmatic
                        else item["outcome"][:250]
                    }
                    for item in rows
                ],
                **({"next_after": next_after} if next_after else {}),
            }
        if not identifier:
            if supplied or action not in {"create", "review"}:
                raise FactoryError(
                    "assignment_required",
                    "In Project Leader Chat use list, get, create or review. Continue "
                    "existing work in its assignment.",
                )
            return await self._intake(context, execution, action, args)
        if action == "commission":
            member_id = _text(args.get("member_id", ""), "member_id", 200, required=True)
            model = _text(args.get("model", ""), "model", 500)
            effort = _text(args.get("thinking_effort", ""), "thinking_effort", 100)
            (problem,) = await manager.validate_models(identifier, member_id, [(model, effort)])
            if problem:
                raise problem
            worker = await store.commission(
                identifier,
                member_id,
                model=model,
                thinking_effort=effort,
                purpose=args.get("purpose", ""),
                instructions=args.get("instructions", ""),
            )
            result: Json = {
                "participant_id": worker["id"],
                "text": "Specialist queued. End your turn when ready. The outcome returns "
                "here automatically.",
            }
        elif action == "revise":
            item = await store.revise(identifier, args.get("brief", ""))
            result = {"assignment_id": identifier, "brief_revision": item["brief_revision"]}
        elif action in {"ask", "publish", "finish"}:
            values = dict(args)
            values["required"] = optional_bool(
                args.get("required"), field_name="required", default=False
            )
            values["finish"] = action == "publish" and optional_bool(
                args.get("finish"), field_name="finish", default=False
            )
            runtime = execution["runtime"]
            origin = {
                "participant_id": execution["scope_id"],
                "group_id": execution["group_id"],
                "generation_id": runtime["generation_id"],
                "run_id": context.run_id,
            }
            result = await store.database.write_async(
                lambda db: publish(db, identifier, action, values, origin)
            )
            if result["state"] == "done":
                context.request_turn_end()
            elif result.get("decision_id"):
                result["text"] = "Question published. The reply returns here automatically."
        else:
            raise FactoryError(
                "invalid_action",
                f"Unknown assignment action {action!r}. Use get, revise, commission, ask, "
                "publish or finish.",
            )
        await service.assignment_changed(identifier)
        return result

    async def _intake(self, context: ToolContext, execution: Json, action: str, args: Json) -> Json:
        service = self.service
        manager = service.assignments
        factory_id, topic_id = execution["factory_id"], execution["scope_id"]
        job_run_id = _text(
            args.get("job_run_id", ""), "job_run_id", 200, required=action == "review"
        )
        if action == "review":
            disposition = _text(args.get("disposition", ""), "disposition", 2000, required=True)
            if not await manager.store.database.write_async(
                lambda db: resolve_review(
                    db, factory_id, job_run_id, disposition, topic_id=topic_id
                )
            ):
                raise FactoryError(
                    "review_closed", "Choose a pending Job review on this Leader topic."
                )
            service.request_schedule()
            return {"job_run_id": job_run_id, "text": "Job review concluded."}
        if job_run_id:
            run = await service.records().jobs.get_run(job_run_id)
            if run["factory_id"] != factory_id or run["state"] != "done" or run["assignment_id"]:
                raise FactoryError(
                    "review_required", "Choose a completed Job Run under review in this Factory."
                )
            source: Json = {
                "job_run_id": job_run_id,
                "group_id": run["group_id"],
                "participant_id": run["participant_id"],
                "text": run["prompt"],
                "summary": run["summary"],
            }
        else:
            if not execution["runtime"].get("human_input") and await service.review_sources(
                execution
            ):
                raise FactoryError(
                    "review_required",
                    "Supply the reviewed job_run_id to transfer its follow-up to this assignment.",
                )
            source = await manager.chat_source(execution)
        item = await manager.store.create(
            factory_id,
            origin="job" if job_run_id else "chat",
            scope=f"leader:{topic_id}",
            request_id=fingerprint([execution["id"], context.run_id, context.tool_call_id]),
            brief=args.get("brief", ""),
            title=args.get("title", ""),
            source=source,
            topic_id=topic_id,
        )
        await service.assignment_changed(item["id"])
        return {
            "assignment_id": item["id"],
            "route": f"/assignment/{item['id']}",
            "text": "Assignment queued in its own Leader Chat. End this turn when ready to "
            "free capacity.",
            **({"gap": source["gap"]} if source.get("gap") else {}),
        }
