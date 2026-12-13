"""Private session Tools for Simplified Factory Jobs."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any

from core.tools import ToolContext, tool_failure, tool_success
from core.tools.arguments import optional_int, optional_string
from core.tools.contracts import ToolContractError
from core.utils.workers import settle_before_cancelling

from ._job_agent_text import JOB_PRIVATE_TOOLS, JOB_STATUS_TOOL_NAME, LEADER_JOBS_TOOL_NAME
from ._jobs_store import compact_runs
from ._native_agent_text import _data
from .store import FactoryError

if TYPE_CHECKING:
    from .extension import FactoryExtension

type Json = dict[str, Any]
_JOB_STATUS_VALUES = frozenset({"needs_attention", "failed", "done"})


class FactoryJobTools:
    """Handlers for factory_job_status and factory_jobs private session Tools."""

    def __init__(self, service: FactoryExtension) -> None:
        self.service = service

    async def handle(self, name: str, context: ToolContext, arguments: Json) -> Json:
        if name == JOB_STATUS_TOOL_NAME:
            return await self._handle_job_status(context, arguments)
        if name == LEADER_JOBS_TOOL_NAME:
            return await self._handle_leader_jobs(context, arguments)
        return tool_failure("unknown_tool", f"Unknown Factory job tool: {name}.")

    async def _handle_job_status(self, context: ToolContext, arguments: Json) -> Json:
        owner = context.execution_owner
        if owner is None or owner.extension != "factory" or not owner.group_id.startswith("fjob."):
            return tool_failure(
                "job_run_required",
                "Use factory_job_status only inside an active Factory job run session.",
            )

        status = str(arguments.get("status") or "").strip()
        if status not in _JOB_STATUS_VALUES:
            return tool_failure(
                "invalid_arguments",
                "status must be one of: needs_attention, failed, done.",
            )

        try:
            summary = optional_string(arguments.get("summary"), field_name="summary")
            question = optional_string(arguments.get("question"), field_name="question")
            reason = optional_string(arguments.get("reason"), field_name="reason")
        except ToolContractError as error:
            return tool_failure("invalid_arguments", str(error))

        if status == "needs_attention" and not question:
            return tool_failure(
                "invalid_arguments",
                "question is required when status is needs_attention.",
            )
        if status == "failed" and not reason:
            return tool_failure(
                "invalid_arguments",
                "reason is required when status is failed.",
            )
        if (question and status != "needs_attention") or (reason and status == "done"):
            return tool_failure(
                "invalid_arguments",
                "Use needs_attention to ask a question, failed with a reason for failure, "
                "or done with a summary of the outcome.",
            )

        try:
            updated = await settle_before_cancelling(
                self.service.job_execution.report(
                    context,
                    {
                        "state": status,
                        "question": question or "",
                        "reason": reason or "",
                        "summary": summary or "",
                    },
                )
            )
        except FactoryError as error:
            return tool_failure(error.code, str(error))
        return tool_success(
            {
                "text": f"Reported {status} for Job Run {updated['id']}. The turn is ending.",
                "run": updated,
            }
        )

    async def _authenticate_leader(self, context: ToolContext) -> Json:
        try:
            actor = await self.service.native.actor(context)
        except FactoryError as error:
            if error.code == "participant_required":
                raise FactoryError(
                    "leader_required",
                    "Only the active Factory Leader session can use factory_jobs.",
                ) from error
            raise
        factory = actor["factory"]
        member = actor["member"]
        if factory.get("leader_member_id") != member["id"]:
            raise FactoryError(
                "leader_required",
                "Only the active Factory Leader can manage Factory jobs.",
            )
        return actor

    async def _handle_leader_jobs(self, context: ToolContext, arguments: Json) -> Json:
        action = str(arguments.get("action") or "").strip().lower()
        valid_actions = JOB_PRIVATE_TOOLS[LEADER_JOBS_TOOL_NAME][1]["properties"]["action"]["enum"]
        if action not in valid_actions:
            return tool_failure(
                "invalid_arguments",
                f"Nothing was changed. Unknown action {action!r}. "
                f"Choose from {', '.join(valid_actions)}.",
            )

        try:
            job_execution = self.service.job_execution

            async def authorize(run: Json) -> None:
                actor = await self._authenticate_leader(context)
                assignment_id = actor["assignment_id"]
                scoped = not assignment_id or assignment_id == run["assignment_id"]
                if not scoped and action == "result":
                    scoped = await self.service.records().database.read_async(
                        lambda conn: bool(
                            conn.execute(
                                "SELECT 1 FROM factory_returns WHERE review=1 AND transferred_to=? "
                                "AND job_run_id=? AND state='resolved'",
                                (assignment_id, run["id"]),
                            ).fetchone()
                        )
                    )
                if run["factory_id"] != actor["factory"]["id"] or not scoped:
                    raise FactoryError(
                        "not_found",
                        f"Job Run {run['id']!r} is unavailable. Use runs to list accessible Jobs.",
                    )
                for key, field in (("job_id", "job_id"), ("name", "job_name")):
                    selector = optional_string(arguments.get(key), field_name=key)
                    if selector and run[field] != selector:
                        raise FactoryError(
                            "invalid_arguments",
                            f"Job Run {run['id']!r} has {key} {run[field]!r}. Supply matching "
                            "selectors or just run_id.",
                        )

            if action == "reply":
                run_id = optional_string(arguments.get("run_id"), field_name="run_id")
                reply = optional_string(arguments.get("reply"), field_name="reply")
                attempt = optional_int(arguments.get("attempt"), field_name="attempt", minimum=1)
                if not run_id or not reply or not attempt:
                    raise FactoryError(
                        "invalid_arguments",
                        "Nothing was queued. Supply run_id, reply and the attempt from runs.",
                    )
                request_id = hashlib.sha256(
                    f"{context.run_id}:{context.tool_call_id}".encode()
                ).hexdigest()
                resumed = await settle_before_cancelling(
                    job_execution.reply_run(
                        run_id,
                        reply,
                        attempt=attempt,
                        request_id=request_id,
                        authorize=authorize,
                    )
                )
                context.request_turn_end()
                return tool_success(
                    {"text": f"Reply accepted for Job Run {resumed['id']}.", "run": resumed}
                )
            if action == "result":
                run_id = optional_string(arguments.get("run_id"), field_name="run_id")
                if not run_id:
                    raise FactoryError(
                        "invalid_arguments", "Supply the run_id from runs or trigger."
                    )
                offset = optional_int(
                    arguments.get("offset"), field_name="offset", minimum=0, default=0
                )
                async with self.service.lock:
                    run = await self.service.records().jobs.get_run(run_id)
                    await authorize(run)
                answer = await job_execution.answer(run)
                async with self.service.lock:
                    await authorize(run)
                part = answer[offset:] if context.programmatic else answer[offset : offset + 8000]
                result: Json = {
                    "run": compact_runs([run], programmatic=context.programmatic)[0],
                    "text": _data("Job worker result", part)
                    if part
                    else "No answer at this offset.",
                }
                if offset + len(part) < len(answer):
                    result["next_offset"] = offset + len(part)
                return tool_success(result)
            if action == "cancel":
                run_id = optional_string(arguments.get("run_id"), field_name="run_id")
                if not run_id:
                    raise FactoryError("invalid_arguments", "run_id is required for cancel.")

                async def read_authorized(identifier: str) -> Json:
                    existing = await self.service.records().jobs.get_run(identifier)
                    await authorize(existing)
                    return existing

                cancelled = await job_execution.cancel_requested_run(
                    run_id, read_authorized=read_authorized
                )
                return tool_success(
                    {
                        "text": f"Job run {cancelled['id']} is {cancelled['state']}.",
                        "run": cancelled,
                    }
                )
            async with self.service.lock:
                actor = await self._authenticate_leader(context)
                response = await settle_before_cancelling(
                    self._dispatch_leader_action(context, actor, action, arguments)
                )
                if action == "trigger":
                    context.request_turn_end()
                return response
        except ToolContractError as error:
            return tool_failure("invalid_arguments", f"Nothing was changed. {error}")
        except FactoryError as error:
            return tool_failure(error.code, str(error))

    async def _dispatch_leader_action(
        self, context: ToolContext, actor: Json, action: str, arguments: Json
    ) -> Json:
        jobs_store = self.service.records().jobs
        factory_id = actor["factory"]["id"]
        if action in {"list", "get", "create", "update", "delete", "trigger"}:
            return tool_success(
                await self.service.job_management.tool_job(
                    action,
                    factory_id,
                    arguments,
                    origin="leader",
                    assignment_id=actor["assignment_id"],
                    review_sources=await self.service.review_sources(actor["execution"])
                    if action == "trigger"
                    else None,
                )
            )

        # action == "runs"
        job_id = optional_string(arguments.get("job_id"), field_name="job_id")
        if optional_string(arguments.get("name"), field_name="name"):
            job_id = (await self.service.job_management.resolve_job(factory_id, arguments))["id"]
        state_filter = optional_string(arguments.get("state"), field_name="state")
        limit = optional_int(
            arguments.get("limit"), field_name="limit", default=20, minimum=1, maximum=100
        )
        runs = await jobs_store.list_runs(
            factory_id,
            state=state_filter or None,
            assignment_id=actor["assignment_id"] or None,
            job_id=job_id or None,
            limit=limit,
        )
        return tool_success(
            {
                "text": f"{len(runs)} job run(s).",
                "runs": compact_runs(runs, programmatic=context.programmatic),
            }
        )
