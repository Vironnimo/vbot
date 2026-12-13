"""Public cross-Factory CRUD Tool (``factory``) for managing Factories, Specialists, and Jobs."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any

from core.tools import ToolContext, tool_failure, tool_success
from core.tools.arguments import optional_int, optional_string, required_string
from core.tools.contracts import ToolContractError
from core.utils.ids import new_id
from core.utils.workers import settle_before_cancelling

from ._job_agent_text import ACTIVATE_LEADER_SCHEMA, TRIGGER_SCHEMA
from ._jobs_store import compact_runs
from .store import FactoryError

if TYPE_CHECKING:
    from .extension import FactoryExtension

type Json = dict[str, Any]

PUBLIC_TOOL_NAME = "factory"

PUBLIC_DESCRIPTION = "Manage Software Factories, Specialists, Jobs, and Job Runs across Projects."


_FACTORY_ACTIONS = (
    "list_factories",
    "get_factory",
    "create_factory",
    "update_factory",
    "archive_factory",
    "restore_factory",
)
_MEMBER_ACTIONS = (
    "list_members",
    "create_member",
    "update_member",
    "retire_member",
)
_JOB_ACTIONS = (
    "list_jobs",
    "get_job",
    "create_job",
    "update_job",
    "delete_job",
    "trigger_job",
    "list_runs",
)
_ALL_ACTIONS = (*_FACTORY_ACTIONS, *_MEMBER_ACTIONS, *_JOB_ACTIONS)
_VALID_ACTIONS = frozenset(_ALL_ACTIONS)
_READ_ACTIONS = frozenset(
    {"list_factories", "get_factory", "list_members", "list_jobs", "get_job", "list_runs"}
)

PUBLIC_PARAMETERS: Json = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": list(_ALL_ACTIONS),
            "description": (
                "update_factory, update_member, and update_job change only the fields you send. "
                "trigger_job queues a Job Run. "
                "list_runs lists recent Job Runs with short outcome previews. "
                "restore_factory reopens an archived Factory in the paused state."
            ),
        },
        "factory_id": {
            "type": "string",
            "description": (
                "Factory id from list_factories or create_factory. With list_factories, show "
                "only that Factory. Omit when selecting by project_id, member_id or job_id."
            ),
        },
        "project_id": {
            "type": "string",
            "description": (
                "Required for create_factory. Also identifies a Project's Factory when "
                "factory_id is omitted, or filters list_factories."
            ),
        },
        "member_id": {
            "type": "string",
            "description": (
                "Member id from list_members. Required for update_member and retire_member, "
                "optional for list_members. For trigger_job, use an id, role, or name to run "
                "this execution instead of the Job default."
            ),
        },
        "job_id": {
            "type": "string",
            "description": (
                "Required for update_job; identifies the job for get_job, delete_job, "
                "trigger_job, or filters list_runs."
            ),
        },
        "name": {
            "type": "string",
            "description": (
                "Required for create_member and create_job. Optional display name for "
                "create_factory or update_factory. An exact Job name can select a Job for "
                "get_job, delete_job, trigger_job, or list_runs within a Factory."
            ),
        },
        "role": {
            "type": "string",
            "description": "For create_member or update_member: specialist role label.",
        },
        "instructions": {
            "type": "string",
            "description": (
                "For create_member or update_member: standing instructions for the specialist."
            ),
        },
        "model": {
            "type": "string",
            "description": (
                "For create_member: model id for the new specialist. Omit for the default model."
            ),
        },
        "prompt": {
            "type": "string",
            "description": "Required for create_job. Instructions executed when the job runs.",
        },
        "description": {
            "type": "string",
            "description": "For create_job or update_job: short summary of when to use the job.",
        },
        "agent_member_id": {
            "type": "string",
            "description": (
                "For create_job or update_job: Factory member id assigned to run this job. "
                "The default is the Leader. Send an empty string to restore that default."
            ),
        },
        "triggers": {
            "type": "array",
            "items": TRIGGER_SCHEMA,
            "description": (
                "For create_job or update_job: schedule (cron expression) or webhook triggers. "
                "On update, [] removes all triggers."
            ),
        },
        "enabled": {
            "type": "boolean",
            "description": (
                "Enable automatic triggers (default on create). A manual trigger can still run "
                "a disabled Job."
            ),
        },
        "activate_leader": ACTIVATE_LEADER_SCHEMA,
        "input_note": {
            "type": "string",
            "description": "For trigger_job: extra context passed to this run. Omit if none.",
        },
        "remit": {
            "type": "string",
            "description": (
                "For create_factory or update_factory: scope and purpose of the Factory."
            ),
        },
        "leader_agent_id": {
            "type": "string",
            "description": (
                "For create_factory: existing personal Agent id to link as Leader. "
                "Omit to create a new Leader."
            ),
        },
        "leader_name": {
            "type": "string",
            "description": (
                "For create_factory: name for a new Leader when leader_agent_id is omitted."
            ),
        },
        "leader_model": {
            "type": "string",
            "description": (
                "For create_factory: model id for a newly created Leader when leader_agent_id "
                "is omitted."
            ),
        },
        "after": {
            "type": "string",
            "description": "For list_factories and list_members, pass the previous next_after.",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": 100,
            "description": (
                "For list_factories, list_members, or list_runs: maximum records to return (1-100)."
            ),
        },
    },
    "required": ["action"],
    "additionalProperties": False,
}


class FactoryPublicTool:
    """Handler for the public cross-Factory ``factory`` Tool."""

    def __init__(self, service: FactoryExtension) -> None:
        self.service = service

    async def handle(self, context: ToolContext, arguments: Json) -> Json:
        owner = getattr(context, "execution_owner", None)
        if owner is not None and getattr(owner, "extension", None) == "factory":
            return tool_failure(
                "forbidden",
                "Factory sessions cannot use the public factory tool. "
                "Use your Factory session tools instead.",
            )

        action = str(arguments.get("action") or "").strip().lower()
        if action not in _VALID_ACTIONS:
            valid = ", ".join(_ALL_ACTIONS)
            if not action:
                return tool_failure(
                    "invalid_arguments", f"action is required. Use one of: {valid}."
                )
            return tool_failure(
                "invalid_arguments",
                f"Unknown action {action!r}. Use one of: {valid}.",
            )

        if action not in _READ_ACTIONS:
            host = getattr(self.service, "host", None)
            input_authority = getattr(host, "input_authority", None) if host is not None else None
            if input_authority is None or await input_authority(context) not in {
                "user",
                "authorized_task",
            }:
                return tool_failure(
                    "forbidden",
                    "Mutating Factory actions require user or authorized task authority.",
                )

        try:
            return await self._dispatch(context, action, arguments)
        except ToolContractError as error:
            return tool_failure("invalid_arguments", f"Nothing was changed. {error}")
        except FactoryError as error:
            return tool_failure(error.code, str(error))

    async def _dispatch(self, context: ToolContext, action: str, arguments: Json) -> Json:
        if action in _FACTORY_ACTIONS:
            return await self._handle_factory_action(context, action, arguments)
        if action in _MEMBER_ACTIONS:
            return await self._handle_member_action(context, action, arguments)
        return await self._handle_job_action(context, action, arguments)

    async def _handle_factory_action(
        self, context: ToolContext, action: str, arguments: Json
    ) -> Json:
        management = self.service.native_management

        if action == "list_factories":
            op_args: Json = {}
            if project_id := optional_string(arguments.get("project_id"), field_name="project_id"):
                op_args["project_id"] = project_id
            if after := optional_string(arguments.get("after"), field_name="after"):
                op_args["after"] = after
            if (
                limit := optional_int(
                    arguments.get("limit"), field_name="limit", minimum=1, maximum=100
                )
            ) is not None:
                op_args["limit"] = limit
            if arguments.get("factory_id"):
                selected = await self._resolve_factory(arguments)
                result: Json = {
                    "factories": [selected] if selected["id"] > op_args.get("after", "") else [],
                    "next_after": "",
                }
            else:
                result = await management.operation("factory.list", op_args)
            factories = result["factories"]
            return tool_success(
                {
                    "text": f"{len(factories)} factory record(s).",
                    **result,
                }
            )

        if action == "get_factory":
            factory = await self._resolve_factory(arguments)
            result = await management.operation("factory.get", {"id": factory["id"]})
            detail = result["factory"]
            return tool_success(
                {
                    "text": (
                        f"Factory {detail['id']} ({detail['name']}, "
                        f"project {detail['project_id']}): {detail['state']}."
                    ),
                    "factory": detail,
                }
            )

        if action == "create_factory":
            if arguments.get("factory_id"):
                raise FactoryError(
                    "invalid_arguments",
                    "create_factory assigns its own factory_id. "
                    "Use update_factory to change an existing Factory.",
                )
            project_id = required_string(arguments.get("project_id"), field_name="project_id")
            op_args = {"project_id": project_id}
            name = optional_string(arguments.get("name"), field_name="name")
            if name:
                op_args["name"] = name
            remit = optional_string(arguments.get("remit"), field_name="remit")
            if remit is not None:
                op_args["remit"] = remit
            leader_agent_id = optional_string(
                arguments.get("leader_agent_id"), field_name="leader_agent_id"
            )
            leader_name = optional_string(arguments.get("leader_name"), field_name="leader_name")
            leader_model = optional_string(arguments.get("leader_model"), field_name="leader_model")
            if leader_agent_id:
                op_args["leader_agent_id"] = leader_agent_id
                if leader_name:
                    op_args["leader_name"] = leader_name
                if leader_model:
                    op_args["leader_model"] = leader_model
            else:
                op_args["request_id"] = self._request_id(context)
                op_args["leader_name"] = leader_name or (f"{name} Leader" if name else "Leader")
                if leader_model:
                    op_args["leader_model"] = leader_model
            result = await management.operation("factory.create", op_args)
            created = result["factory"]
            return tool_success(
                {
                    "text": (
                        f"Created factory {created['id']} ({created['name']}) "
                        f"for project {created['project_id']}."
                    ),
                    "factory": created,
                }
            )

        if action == "update_factory":
            factory = await self._resolve_factory(arguments)
            op_args = {"id": factory["id"], "expected_revision": factory["revision"]}
            if "name" in arguments and arguments.get("name") is not None:
                op_args["name"] = required_string(arguments.get("name"), field_name="name")
            if "remit" in arguments and arguments.get("remit") is not None:
                op_args["remit"] = optional_string(arguments.get("remit"), field_name="remit") or ""
            result = await management.operation("factory.update", op_args)
            updated = result["factory"]
            return tool_success(
                {
                    "text": f"Updated factory {updated['id']} ({updated['name']}).",
                    "factory": updated,
                }
            )

        factory = await self._resolve_factory(arguments)
        restore = action == "restore_factory"
        result = await management.operation(
            "factory.restore" if restore else "factory.archive",
            {"id": factory["id"], "expected_revision": factory["revision"]},
        )
        saved = result["factory"]
        return tool_success(
            {"text": f"Factory {saved['id']} is {saved['state']}.", "factory": saved}
        )

    async def _handle_member_action(
        self, context: ToolContext, action: str, arguments: Json
    ) -> Json:
        management = self.service.native_management

        if action == "list_members":
            member_id = optional_string(arguments.get("member_id"), field_name="member_id")
            selected = (
                await self._resolve_member_record(member_id, arguments) if member_id else None
            )
            factory_id = (
                selected["factory_id"]
                if selected
                else (await self._resolve_factory(arguments))["id"]
            )
            op_args: Json = {"factory_id": factory_id}
            if after := optional_string(arguments.get("after"), field_name="after"):
                op_args["after"] = after
            if (
                limit := optional_int(
                    arguments.get("limit"), field_name="limit", minimum=1, maximum=100
                )
            ) is not None:
                op_args["limit"] = limit
            if selected:
                page = [selected] if selected["id"] > op_args.get("after", "") else []
                result: Json = {
                    "members": await management.identities.member_profiles(page),
                    "next_after": "",
                }
            else:
                result = await management.operation("member.list", op_args)
            members = result["members"]
            return tool_success(
                {
                    "text": f"{len(members)} member(s) in factory {factory_id}.",
                    "factory_id": factory_id,
                    "members": members,
                    "next_after": result.get("next_after", ""),
                }
            )

        if action == "create_member":
            if arguments.get("member_id"):
                raise FactoryError(
                    "invalid_arguments",
                    "create_member assigns its own member_id. "
                    "Use update_member to change an existing membership.",
                )
            factory = await self._resolve_factory(arguments)
            name = required_string(arguments.get("name"), field_name="name")
            op_args = {
                "factory_id": factory["id"],
                "name": name,
                "request_id": self._request_id(context),
            }
            if (role := optional_string(arguments.get("role"), field_name="role")) is not None:
                op_args["role"] = role
            if (
                instructions := optional_string(
                    arguments.get("instructions"), field_name="instructions"
                )
            ) is not None:
                op_args["instructions"] = instructions
            if model := optional_string(arguments.get("model"), field_name="model"):
                op_args["model"] = model
            result = await management.operation("member.create", op_args)
            created = result["member"]
            return tool_success(
                {
                    "text": (
                        f"Created member {created['id']} ({created['name']}) "
                        f"in factory {factory['id']}."
                    ),
                    "member": created,
                }
            )

        if action == "update_member":
            if arguments.get("name") or arguments.get("model"):
                raise FactoryError(
                    "agent_settings", "Change the member's name or Model in its Agent profile."
                )
            member_id = required_string(arguments.get("member_id"), field_name="member_id")
            current = await self._resolve_member_record(member_id, arguments)
            op_args = {"id": member_id, "expected_revision": current["revision"]}
            if "role" in arguments and arguments.get("role") is not None:
                op_args["role"] = optional_string(arguments.get("role"), field_name="role") or ""
            if "instructions" in arguments and arguments.get("instructions") is not None:
                op_args["instructions"] = (
                    optional_string(arguments.get("instructions"), field_name="instructions") or ""
                )
            result = await management.operation("member.update", op_args)
            updated = result["member"]
            return tool_success(
                {
                    "text": f"Updated member {updated['id']} ({updated['name']}).",
                    "member": updated,
                }
            )

        # retire_member
        member_id = required_string(arguments.get("member_id"), field_name="member_id")
        current = await self._resolve_member_record(member_id, arguments)
        result = await management.operation(
            "member.retire",
            {"id": member_id, "expected_revision": current["revision"]},
        )
        retired = result["member"]
        return tool_success(
            {
                "text": f"Retired member {retired['id']} ({retired['name']}).",
                "member": retired,
            }
        )

    async def _handle_job_action(self, context: ToolContext, action: str, arguments: Json) -> Json:
        if action != "list_runs":
            job_action = "list" if action == "list_jobs" else action.removesuffix("_job")
            async with self.service.lock:
                if (
                    job_action in {"create", "list"}
                    or arguments.get("factory_id")
                    or arguments.get("project_id")
                    or not arguments.get("job_id")
                ):
                    factory_id = (await self._resolve_factory(arguments))["id"]
                else:
                    target = required_string(arguments.get("job_id"), field_name="job_id")
                    factory_id = (await self.service.records().jobs.get_job(target))["factory_id"]
                result = await settle_before_cancelling(
                    self.service.job_management.tool_job(
                        job_action, factory_id, arguments, origin="public_tool"
                    )
                )
            return tool_success(result)

        # list_runs
        limit = optional_int(
            arguments.get("limit"), field_name="limit", default=20, minimum=1, maximum=100
        )
        job_id = optional_string(arguments.get("job_id"), field_name="job_id")
        has_factory_hint = bool(
            optional_string(arguments.get("factory_id"), field_name="factory_id")
            or optional_string(arguments.get("project_id"), field_name="project_id")
        )
        async with self.service.lock:
            jobs_store = self.service.records().jobs
            if has_factory_hint:
                factory = await self._resolve_factory(arguments)
                factory_id = factory["id"]
            elif job_id:
                job = await jobs_store.get_job(job_id)
                factory_id = job["factory_id"]
            else:
                raise FactoryError(
                    "invalid_arguments",
                    "Supply factory_id, project_id, or job_id for list_runs.",
                )
            name = optional_string(arguments.get("name"), field_name="name")
            if name:
                job_id = (await self.service.job_management.resolve_job(factory_id, arguments))[
                    "id"
                ]
            runs = await jobs_store.list_runs(factory_id, job_id=job_id or None, limit=limit)
            if has_factory_hint and job_id and not name and not runs:
                # A retained Run proves the id belonged to this Factory, even after Job deletion.
                # Without such history, distinguish a wrong id from a Job which has not run yet.
                await self.service.job_management.resolve_job(factory_id, {"job_id": job_id})
        return tool_success(
            {
                "text": f"{len(runs)} job run(s).",
                "factory_id": factory_id,
                "runs": compact_runs(runs, programmatic=context.programmatic),
            }
        )

    async def _resolve_factory(self, arguments: Json) -> Json:
        native = self.service.records().native
        factory_id = optional_string(arguments.get("factory_id"), field_name="factory_id")
        project_id = optional_string(arguments.get("project_id"), field_name="project_id")
        if factory_id:
            factory = await native.get_factory(factory_id)
            if project_id and factory["project_id"] != project_id:
                raise FactoryError(
                    "invalid_arguments",
                    f"Factory {factory_id!r} belongs to project {factory['project_id']!r}, "
                    f"not {project_id!r}.",
                )
            return factory
        if project_id:
            factories = await native.list_factories(project_id=project_id)
            if not factories:
                raise FactoryError(
                    "not_found",
                    f"No Factory exists for project {project_id!r}. "
                    "Use list_factories to see existing Factories or create_factory to create one.",
                )
            return factories[0]
        raise FactoryError("invalid_arguments", "Supply factory_id or project_id.")

    async def _resolve_member_record(self, member_id: str, arguments: Json) -> Json:
        native = self.service.records().native
        member = await native.get_member(member_id)
        has_factory_hint = bool(
            optional_string(arguments.get("factory_id"), field_name="factory_id")
            or optional_string(arguments.get("project_id"), field_name="project_id")
        )
        if has_factory_hint:
            factory = await self._resolve_factory(arguments)
            if member["factory_id"] != factory["id"]:
                raise FactoryError(
                    "not_found",
                    f"Member {member_id!r} does not belong to factory {factory['id']!r}.",
                )
        for key in ("name", "role"):
            if key == "role" and str(arguments.get("action")).strip().lower() == "update_member":
                continue
            choice = optional_string(arguments.get(key), field_name=key)
            if choice and member.get(key) != choice:
                raise FactoryError(
                    "invalid_arguments",
                    f"Member {member_id!r} has {key} {member.get(key)!r}. "
                    "Use matching selectors or just member_id.",
                )
        return member

    @staticmethod
    def _request_id(context: ToolContext) -> str:
        if context.run_id or context.tool_call_id:
            return hashlib.sha256(f"{context.run_id}:{context.tool_call_id}".encode()).hexdigest()
        return new_id("req")
