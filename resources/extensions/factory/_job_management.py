"""Operator management operations and schemas for Simplified Factory Jobs and Dashboard."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from core.tools.arguments import optional_bool, optional_int, optional_string
from core.tools.contracts import ToolContractError
from core.utils.logging import get_logger
from core.utils.workers import settle_before_cancelling

from ._job_agent_text import TRIGGER_SCHEMA
from ._jobs_store import FINAL_JOB_RUN_STATES, _validate_name, _validate_triggers
from ._values import text
from .store import FactoryError

if TYPE_CHECKING:
    from ._job_execution import FactoryJobExecution
    from ._job_triggers import FactoryJobTriggers
    from .extension import FactoryExtension

type Json = dict[str, Any]
_LOGGER = get_logger("extensions.factory")

_S = {"type": "string"}
_B = {"type": "boolean"}
_INT = {"type": "integer", "minimum": 1}


def _schema(properties: Json, required: tuple[str, ...] = ()) -> Json:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


JOB_SECRET_OPERATIONS: frozenset[str] = frozenset({"job.secret"})

JOB_OPERATION_SCHEMAS: dict[str, Json] = {
    "job.list": _schema(
        {"factory_id": _S, "include_triggers_status": _B},
        ("factory_id",),
    ),
    "job.get": _schema({"job_id": _S}, ("job_id",)),
    "job.create": _schema(
        {
            "factory_id": _S,
            "name": _S,
            "prompt": _S,
            "description": _S,
            "agent_member_id": _S,
            "triggers": {"type": "array", "items": TRIGGER_SCHEMA},
            "enabled": _B,
            "activate_leader": _B,
        },
        ("factory_id", "name", "prompt"),
    ),
    "job.update": _schema(
        {
            "job_id": _S,
            "name": _S,
            "prompt": _S,
            "description": _S,
            "agent_member_id": _S,
            "triggers": {"type": "array", "items": TRIGGER_SCHEMA},
            "enabled": _B,
            "activate_leader": _B,
            "expected_revision": _INT,
        },
        ("job_id",),
    ),
    "job.delete": _schema({"job_id": _S}, ("job_id",)),
    "job.trigger": _schema(
        {"job_id": _S, "member_id": _S, "input_note": _S},
        ("job_id",),
    ),
    "job.secret": _schema(
        {"factory_id": _S, "job_id": _S, "trigger_id": _S, "rotate": _B},
        ("factory_id", "job_id", "trigger_id"),
    ),
    "job_run.list": _schema(
        {
            "factory_id": _S,
            "job_id": _S,
            "state": _S,
            "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
        },
        ("factory_id",),
    ),
    "job_run.get": _schema({"run_id": _S}, ("run_id",)),
    "job_run.reply": _schema(
        {"run_id": _S, "text": _S, "attempt": _INT, "request_id": _S},
        ("run_id", "text", "attempt", "request_id"),
    ),
    "job_run.cancel": _schema({"run_id": _S}, ("run_id",)),
    "job_run.dismiss": _schema({"run_id": _S}, ("run_id",)),
    "dashboard.get": _schema(
        {
            "factory_id": _S,
            "recent_limit": {"type": "integer", "minimum": 1, "maximum": 1000},
            "upcoming_limit": {"type": "integer", "minimum": 1, "maximum": 100},
        },
        ("factory_id",),
    ),
}

JOB_OPERATION_DESCRIPTIONS: dict[str, str] = {
    "job.list": "List Jobs for a Factory, optionally enriched with live host trigger status.",
    "job.get": "Read one Job and its live host trigger status.",
    "job.create": "Create a Factory Job, validate and sync its triggers.",
    "job.update": "Update a Factory Job, validate and sync its triggers.",
    "job.delete": "Delete a Factory Job and remove its host triggers.",
    "job.trigger": "Manually queue a new Job Run for a Job.",
    "job.secret": "Read or rotate the webhook signing secret for a Job trigger.",
    "job_run.list": "List Job Runs for a Factory, optionally filtered by job_id or state.",
    "job_run.get": "Read one Job Run.",
    "job_run.reply": (
        "Queue a reply to the waiting or failed Job Run attempt. Reuse request_id only when "
        "retrying the same reply."
    ),
    "job_run.cancel": "Cancel an active or queued Job Run.",
    "job_run.dismiss": (
        "Acknowledge a failed Job Run to clear it from Needs Attention and the badge."
    ),
    "dashboard.get": (
        "Read the Factory dashboard: team, jobs, attention/running/recent runs, and upcoming fires."
    ),
}


def _require_id(arguments: Json, field: str) -> str:
    return text(arguments, field).strip()


def _optional_str(arguments: Json, field: str) -> str | None:
    if field not in arguments or arguments[field] is None:
        return None
    value = arguments[field]
    if not isinstance(value, str):
        raise FactoryError("invalid_value", f"{field} must be a string.")
    return value


def _optional_bool(arguments: Json, field: str, *, default: bool | None = None) -> bool | None:
    if field not in arguments or arguments[field] is None:
        return default
    value = arguments[field]
    if not isinstance(value, bool):
        raise FactoryError("invalid_value", f"{field} must be a boolean.")
    return value


def _optional_int(
    arguments: Json,
    field: str,
    *,
    default: int | None = None,
    minimum: int = 1,
    maximum: int | None = None,
) -> int | None:
    if field not in arguments or arguments[field] is None:
        return default
    try:
        return optional_int(arguments[field], field_name=field, minimum=minimum, maximum=maximum)
    except ToolContractError as error:
        raise FactoryError("invalid_value", str(error)) from error


_READ_OPERATIONS = frozenset(
    {"job.list", "job.get", "job.secret", "job_run.list", "job_run.get", "dashboard.get"}
)


class FactoryJobManagement:
    """Operator operations for Simplified Factory Jobs, Job Runs, and the Dashboard."""

    def __init__(self, service: FactoryExtension) -> None:
        self.service = service

    @property
    def _triggers(self) -> FactoryJobTriggers:
        return self.service.job_triggers

    @property
    def _execution(self) -> FactoryJobExecution:
        return self.service.job_execution

    async def operation(self, name: str, arguments: Json) -> Json | None:
        if name not in JOB_OPERATION_SCHEMAS:
            return None
        if name == "job.secret" and bool(arguments.get("rotate")):
            async with self.service.lock:
                return await settle_before_cancelling(self._read_operation(name, arguments))
        if name in _READ_OPERATIONS:
            return await self._read_operation(name, arguments)
        if name == "job_run.reply":
            attempt = _optional_int(arguments, "attempt")
            if attempt is None:
                raise FactoryError("invalid_job", "Supply the attempt from job_run.get.")
            request_id = _require_id(arguments, "request_id")
            run = await settle_before_cancelling(
                self._execution.reply_run(
                    _require_id(arguments, "run_id"),
                    text(arguments, "text"),
                    attempt=attempt,
                    request_id=request_id,
                )
            )
            return {"run": run, "request_id": request_id, "attempt": attempt}
        if name == "job_run.cancel":
            run_id = _require_id(arguments, "run_id")
            return {"run": await self._execution.cancel_requested_run(run_id)}
        async with self.service.lock:
            return await settle_before_cancelling(self._mutate_operation(name, arguments))

    def _publish_change(self, resource: str, ids: list[str], revision: int) -> None:
        host = self.service.host
        if host is not None and host.publish_change is not None and not self.service._closing:
            host.publish_change(resource, ids, revision)

    async def _list_all_members(self, factory_id: str, state: str | None = None) -> list[Json]:
        native = self.service.records().native
        members: list[Json] = []
        after = ""
        while True:
            page = await native.list_members(factory_id, state=state, after=after, limit=100)
            members.extend(page)
            if len(page) < 100:
                return members
            after = page[-1]["id"]

    async def _read_operation(self, name: str, arguments: Json) -> Json:
        store = self.service.records()
        triggers = self._triggers

        if name == "job.list":
            factory_id = _require_id(arguments, "factory_id")
            await store.native.get_factory(factory_id)
            include_status = _optional_bool(arguments, "include_triggers_status", default=True)
            assert include_status is not None
            jobs = await store.jobs.list_jobs(factory_id)
            if include_status:
                jobs = [triggers.enrich_job(job) for job in jobs]
            return {"jobs": jobs}

        if name == "job.get":
            job = await store.jobs.get_job(_require_id(arguments, "job_id"))
            return {"job": triggers.enrich_job(job)}

        if name == "job.secret":
            factory_id = _require_id(arguments, "factory_id")
            job_id = _require_id(arguments, "job_id")
            trigger_id = _require_id(arguments, "trigger_id")
            rotate = _optional_bool(arguments, "rotate", default=False)
            assert rotate is not None
            return await triggers.secret(factory_id, job_id, trigger_id, rotate=rotate)

        if name == "job_run.list":
            factory_id = _require_id(arguments, "factory_id")
            await store.native.get_factory(factory_id)
            raw_job_id = _optional_str(arguments, "job_id")
            filter_job_id = (
                raw_job_id.strip() if raw_job_id is not None and raw_job_id.strip() else None
            )
            raw_state = _optional_str(arguments, "state")
            state = raw_state.strip() if raw_state is not None and raw_state.strip() else None
            limit = _optional_int(arguments, "limit", default=50, minimum=1, maximum=1000)
            assert limit is not None
            runs = await store.jobs.list_runs(
                factory_id, state=state, job_id=filter_job_id, limit=limit
            )
            return {"runs": runs}

        if name == "job_run.get":
            detail: Json = await store.jobs.run_detail(_require_id(arguments, "run_id"))
            return detail

        # dashboard.get
        factory_id = _require_id(arguments, "factory_id")
        recent_limit = _optional_int(arguments, "recent_limit", default=20, minimum=1, maximum=1000)
        upcoming_limit = _optional_int(
            arguments, "upcoming_limit", default=10, minimum=1, maximum=100
        )
        assert recent_limit is not None and upcoming_limit is not None

        factory = await store.native.get_factory(factory_id)
        members = await self._list_all_members(factory_id)
        native_management = self.service.native_management
        members = await native_management.identities.member_profiles(members)
        leader = next(
            (member for member in members if member["id"] == factory.get("leader_member_id")),
            None,
        )
        factory = {
            **factory,
            "leader_available": bool(
                leader is not None
                and leader.get("state") == "active"
                and leader.get("profile_available")
            ),
        }
        jobs = [triggers.enrich_job(job) for job in await store.jobs.list_jobs(factory_id)]
        needs_attention = await store.jobs.attention_runs(factory_id)
        running_runs = await store.jobs.list_runs(factory_id, state="running", limit=1000)
        queued_runs = await store.jobs.list_runs(factory_id, state="queued", limit=1000)
        running = sorted(
            [*running_runs, *queued_runs],
            key=lambda run: (run["created_at"], run["id"]),
            reverse=True,
        )
        upcoming = await triggers.upcoming(factory_id, limit=upcoming_limit)
        recent_runs = await store.jobs.list_runs(
            factory_id, states=FINAL_JOB_RUN_STATES, limit=recent_limit
        )
        return {
            "factory": factory,
            "members": members,
            "jobs": jobs,
            "needs_attention": needs_attention,
            "running": running,
            "upcoming": upcoming,
            "recent_runs": recent_runs,
        }

    async def _mutate_operation(
        self,
        name: str,
        arguments: Json,
        *,
        origin: str = "manual",
        assignment_id: str = "",
        review_sources: list[str] | None = None,
    ) -> Json:
        store = self.service.records()
        triggers = self._triggers

        if name == "job.create":
            factory_id = _require_id(arguments, "factory_id")
            raw_name = _optional_str(arguments, "name")
            if raw_name is None:
                raise FactoryError("missing_field", "name needs a non-empty text value.")
            clean_name = _validate_name(raw_name)
            raw_prompt = _optional_str(arguments, "prompt")
            if raw_prompt is None:
                raise FactoryError("missing_field", "prompt needs a non-empty text value.")
            description = _optional_str(arguments, "description")
            agent_member_id = _optional_str(arguments, "agent_member_id")
            enabled = _optional_bool(arguments, "enabled", default=True)
            assert enabled is not None
            clean_triggers = (
                _validate_triggers(arguments["triggers"]) if "triggers" in arguments else None
            )
            if clean_triggers:
                triggers.check({"name": clean_name, "triggers": clean_triggers})

            job = await store.jobs.create_job(
                factory_id,
                name=clean_name,
                prompt=raw_prompt,
                description="" if description is None else description,
                enabled=enabled,
                activate_leader=bool(_optional_bool(arguments, "activate_leader")),
                agent_member_id="" if agent_member_id is None else agent_member_id,
                triggers=clean_triggers,
            )
            self.service.native.sessions.invalidate_jobs(job["factory_id"])
            await triggers.sync()
            self._publish_change("jobs", [job["id"]], job["revision"])
            return {"job": triggers.enrich_job(job)}

        if name == "job.update":
            job_id = _require_id(arguments, "job_id")
            existing = await store.jobs.get_job(job_id)
            raw_name = _optional_str(arguments, "name")
            next_name = _validate_name(raw_name) if raw_name is not None else None
            next_prompt = _optional_str(arguments, "prompt")
            next_description = _optional_str(arguments, "description")
            agent_member_id = _optional_str(arguments, "agent_member_id")
            enabled = _optional_bool(arguments, "enabled")
            expected_revision = _optional_int(arguments, "expected_revision", minimum=1)
            clean_triggers = (
                _validate_triggers(arguments["triggers"])
                if "triggers" in arguments and arguments["triggers"] is not None
                else None
            )
            if clean_triggers is not None:
                triggers.check(
                    {
                        "name": next_name if next_name is not None else existing["name"],
                        "triggers": clean_triggers,
                    }
                )

            job = await store.jobs.update_job(
                job_id,
                name=next_name,
                prompt=next_prompt,
                description=next_description,
                enabled=enabled,
                activate_leader=_optional_bool(arguments, "activate_leader"),
                agent_member_id=agent_member_id,
                triggers=clean_triggers,
                expected_revision=expected_revision,
            )
            self.service.native.sessions.invalidate_jobs(job["factory_id"])
            await triggers.sync()
            self._publish_change("jobs", [job["id"]], job["revision"])
            return {"job": triggers.enrich_job(job)}

        if name == "job.delete":
            job_id = _require_id(arguments, "job_id")
            previous = await store.jobs.get_job(job_id)
            await store.jobs.delete_job(job_id)
            self.service.native.sessions.invalidate_jobs(previous["factory_id"])
            await triggers.sync()
            self._publish_change("jobs", [job_id], previous["revision"] + 1)
            return {"deleted": True, "job_id": job_id}

        if name == "job.trigger":
            job_id = _require_id(arguments, "job_id")
            job = await store.jobs.get_job(job_id)
            raw_member_id = _optional_str(arguments, "member_id")
            member_id = (
                raw_member_id.strip()
                if raw_member_id is not None and raw_member_id.strip()
                else None
            )
            input_note = _optional_str(arguments, "input_note") or ""
            run = await store.jobs.create_run(
                job["factory_id"],
                job_id,
                origin=origin,
                assignment_id=assignment_id,
                review_sources=review_sources,
                member_id=await self._resolve_member(job["factory_id"], member_id)
                if member_id
                else None,
                input_note=input_note,
            )
            self._publish_change("job_runs", [run["id"]], run["revision"])
            self.service.request_schedule()
            _LOGGER.info(
                "Factory job queued (origin=%s factory=%s job=%s run=%s)",
                origin,
                job["factory_id"],
                job_id,
                run["id"],
            )
            return {"run": run}

        if name == "job_run.dismiss":
            run_id = _require_id(arguments, "run_id")
            run = await store.jobs.acknowledge_run(run_id)
            self._publish_change("job_runs", [run["id"]], run["revision"])
            await self.service._badge()
            return {"run": run}

        raise AssertionError(f"Unhandled Factory mutation {name!r}")

    async def resolve_job(
        self, factory_id: str, arguments: Json, *, allow_name: bool = True
    ) -> Json:
        jobs_store = self.service.records().jobs
        job_id = optional_string(arguments.get("job_id"), field_name="job_id")
        if job_id:
            job = await jobs_store.get_job(job_id)
            if job["factory_id"] != factory_id:
                raise FactoryError("not_found", f"Job {job_id!r} does not belong to this Factory.")
            name = optional_string(arguments.get("name"), field_name="name") if allow_name else None
            if name and job["name"] != name:
                raise FactoryError(
                    "invalid_arguments",
                    f"Job {job_id!r} is named {job['name']!r}. "
                    "Supply its exact name or just job_id.",
                )
            return job
        if allow_name:
            name = optional_string(arguments.get("name"), field_name="name")
            if name:
                matches = [
                    item for item in await jobs_store.list_jobs(factory_id) if item["name"] == name
                ]
                if len(matches) == 1:
                    return matches[0]
                if len(matches) > 1:
                    ids = ", ".join(item["id"] for item in matches)
                    raise FactoryError(
                        "ambiguous_job",
                        f"Multiple jobs share the name {name!r} ({ids}). Pass job_id instead.",
                    )
                raise FactoryError("not_found", f"No job named {name!r} exists in this Factory.")
        raise FactoryError(
            "invalid_arguments",
            "Supply job_id" + (" or exact name." if allow_name else "."),
        )

    async def _resolve_member(self, factory_id: str, target: str) -> str:
        members = await self._list_all_members(factory_id, state="active")
        for member in members:
            if member["id"] == target:
                return str(member["id"])
        needle = target.casefold()
        matches = [
            member
            for member in members
            if str(member.get("role") or "").strip().casefold() == needle
            or str(member.get("name") or "").strip().casefold() == needle
        ]
        if len(matches) == 1:
            return str(matches[0]["id"])
        if len(matches) > 1:
            ids = ", ".join(f"{m['id']} ({m.get('role') or m.get('name')})" for m in matches)
            raise FactoryError(
                "ambiguous_member",
                f"Multiple active members match {target!r}: {ids}. Pass member_id instead.",
            )
        raise FactoryError(
            "member_unavailable",
            f"No active Factory member matches {target!r}.",
        )

    async def tool_job(
        self,
        action: str,
        factory_id: str,
        arguments: Json,
        *,
        origin: str,
        assignment_id: str = "",
        review_sources: list[str] | None = None,
    ) -> Json:
        """Handle both Tools' scoped Job actions while their caller holds the service lock."""
        if action == "list":
            result = await self._read_operation("job.list", {"factory_id": factory_id})
            return {"text": f"{len(result['jobs'])} job(s).", "factory_id": factory_id, **result}

        args = {key: value for key, value in arguments.items() if value is not None}
        if action == "create" and args.get("job_id"):
            raise FactoryError(
                "invalid_arguments",
                "Creating a Job assigns a new job_id. Use update to change an existing Job.",
            )
        if action in {"create", "update", "trigger"}:
            assignment = "member_id" if action == "trigger" else "agent_member_id"
            alternate = "agent_member_id" if action == "trigger" else "member_id"
            if args.get(alternate):
                selected = await self._resolve_member(factory_id, args[alternate])
                if assignment in args:
                    requested = args[assignment]
                    if action == "trigger" and requested:
                        requested = await self._resolve_member(factory_id, requested)
                    if requested != selected:
                        raise FactoryError(
                            "invalid_arguments",
                            "member_id and agent_member_id select different members. "
                            f"Use {assignment} for this action.",
                        )
                args[assignment] = selected
        if action != "create":
            job = await self.resolve_job(factory_id, args, allow_name=action != "update")
            args["job_id"] = job["id"]
            if action == "trigger" and "activate_leader" in args:
                requested_review = optional_bool(
                    args["activate_leader"], field_name="activate_leader", default=False
                )
                if requested_review != job["activate_leader"]:
                    raise FactoryError(
                        "invalid_arguments",
                        "Nothing was queued. Set activate_leader on the Job before triggering it.",
                    )
            if action == "get":
                return {
                    "text": f"Job {job['id']}: {job['name']}.",
                    "job": self._triggers.enrich_job(job),
                }
            args["expected_revision"] = job["revision"]
        args["factory_id"] = factory_id
        if action in {"create", "update"}:
            for field in ("enabled", "activate_leader"):
                if field in args:
                    args[field] = optional_bool(
                        args[field], field_name=field, default=field == "enabled"
                    )
        result = await self._mutate_operation(
            f"job.{action}",
            args,
            origin=origin,
            assignment_id=assignment_id,
            review_sources=review_sources,
        )
        if action == "delete":
            return {
                "text": f"Deleted job {job['id']} ({job['name']}).",
                "deleted_job_id": job["id"],
            }
        if action == "trigger":
            return {"text": f"Queued job run {result['run']['id']} for {job['name']}.", **result}
        saved = result["job"]
        verb = "Created" if action == "create" else "Updated"
        return {"text": f"{verb} job {saved['id']}: {saved['name']}.", **result}
