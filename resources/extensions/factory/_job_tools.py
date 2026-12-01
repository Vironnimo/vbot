"""Private session Tools for Simplified Factory Jobs."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from core.tools import ToolContext, tool_failure, tool_success
from core.tools.arguments import optional_int, optional_string
from core.tools.contracts import ToolContractError
from core.utils.workers import settle_before_cancelling

from ._job_agent_text import JOB_STATUS_TOOL_NAME, LEADER_JOBS_TOOL_NAME
from ._jobs_store import FINAL_JOB_RUN_STATES, compact_runs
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
            async with self.service.lock:
                jobs_store = self.service.records().jobs
                run = await jobs_store.get_run_by_group(owner.group_id)
                if run["state"] in FINAL_JOB_RUN_STATES:
                    return tool_failure(
                        "job_run_finished",
                        f"Job run {run['id']} is already {run['state']}.",
                    )
                if run["state"] != "running" or owner.participant_id != run["participant_id"]:
                    return tool_failure(
                        "job_run_inactive",
                        "Only the worker of a running Job Run can report status. "
                        f"Job Run {run['id']} is {run['state']}.",
                    )
                updated = await jobs_store.transition_run(
                    run["id"],
                    status,
                    summary=summary,
                    question=question,
                    reason=reason,
                    expected_revision=run["revision"],
                )
        except FactoryError as error:
            return tool_failure(error.code, str(error))

        context.request_turn_end()
        await self.service.job_execution.publish_run(
            updated, notify_attention=status in {"needs_attention", "failed"}
        )
        return tool_success(
            {
                "text": f"Job run {updated['id']} marked {status}.",
                "run": updated,
            }
        )

    async def _authenticate_leader(self, context: ToolContext) -> tuple[Json, Json]:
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
        return factory, member

    async def _handle_leader_jobs(self, context: ToolContext, arguments: Json) -> Json:
        action = str(arguments.get("action") or "").strip().lower()
        valid_actions = {
            "list",
            "get",
            "create",
            "update",
            "delete",
            "trigger",
            "runs",
            "cancel",
            "reply",
        }
        if action not in valid_actions:
            return tool_failure(
                "invalid_arguments",
                "Unknown action. Use one of: list, get, create, update, delete, trigger, runs, "
                "cancel, reply.",
            )

        try:
            job_execution = self.service.job_execution

            async def authorize(run: Json) -> None:
                factory, _leader = await self._authenticate_leader(context)
                if run["factory_id"] != factory["id"]:
                    raise FactoryError(
                        "not_found", f"Job run {run['id']!r} does not belong to this Factory."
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
                if not run_id or not reply:
                    raise FactoryError(
                        "invalid_arguments", "Supply run_id and reply to resume a Job Run."
                    )

                resumed = await settle_before_cancelling(
                    job_execution.reply_run(run_id, reply, authorize=authorize)
                )
                return tool_success({"text": f"Job run {resumed['id']} resumed.", "run": resumed})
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
                factory, _leader = await self._authenticate_leader(context)
                return await settle_before_cancelling(
                    self._dispatch_leader_action(factory, action, arguments)
                )
        except ToolContractError as error:
            return tool_failure("invalid_arguments", f"Nothing was changed. {error}")
        except FactoryError as error:
            return tool_failure(error.code, str(error))

    async def _dispatch_leader_action(self, factory: Json, action: str, arguments: Json) -> Json:
        jobs_store = self.service.records().jobs
        factory_id = factory["id"]
        if action in {"list", "get", "create", "update", "delete", "trigger"}:
            return tool_success(
                await self.service.job_management.tool_job(
                    action, factory_id, arguments, origin="leader"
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
            job_id=job_id or None,
            limit=limit,
        )
        return tool_success({"text": f"{len(runs)} job run(s).", "runs": compact_runs(runs)})
