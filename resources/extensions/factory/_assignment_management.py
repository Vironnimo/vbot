"""Operator controls, native Chat intake and assignment-specific Model validation."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from core.agents import AgentError
from core.chat import parse_bare_model
from core.runs import RunNotFoundError
from core.settings import ALLOWED_THINKING_EFFORTS
from core.utils.logging import get_logger
from core.utils.workers import settle_before_cancelling

from ._assignment_decisions import respond
from ._assignments import AssignmentStore, source_reference
from ._conversations import _bootstrap
from ._native_records import Json, _text
from ._native_values import INTEGER, PAGING, S, schema
from .store import FactoryError

if TYPE_CHECKING:
    from .extension import FactoryExtension

_LOGGER = get_logger("extensions.factory")
_ID = {"assignment_id": S}
OPERATION_SCHEMAS = {
    "assignment.create": schema(
        {"factory_id": S, "brief": S, "title": S, "request_id": S, "predecessor": S},
        ("factory_id", "brief", "request_id"),
    ),
    "assignment.list": schema({"factory_id": S, **PAGING}, ("factory_id",)),
    "assignment.get": schema(_ID, ("assignment_id",)),
    **{
        f"assignment.{action}": schema({**_ID, "revision": INTEGER}, ("assignment_id", "revision"))
        for action in ("pause", "resume", "stop")
    },
    "participant.stop": schema({**_ID, "participant_id": S}, ("assignment_id", "participant_id")),
    "decision.respond": schema(
        {
            **_ID,
            "decision_id": S,
            "request_id": S,
            "action": {"type": "string", "enum": ["choose", "request_changes"]},
            "option_id": S,
            "feedback": S,
            "brief_revision": INTEGER,
            "result_revision": {"type": "integer", "minimum": 0},
        },
        ("assignment_id", "action", "request_id", "brief_revision", "result_revision"),
    ),
}
OPERATION_DESCRIPTIONS = {
    "assignment.create": "Start an assignment from a brief, optionally linked to a stopped "
    "predecessor.",
    "assignment.list": "List this Factory's assignments and open choices, newest changes first.",
    "assignment.get": "Inspect the brief, participants, Sessions, results and decisions.",
    "assignment.pause": "Suspend work and keep outstanding inputs.",
    "assignment.resume": "Continue work with the same Leader.",
    "assignment.stop": "Stop this assignment, its participants and linked Job Runs permanently.",
    "participant.stop": "Stop one Specialist in this assignment.",
    "decision.respond": "Choose a presented option or request changes against the viewed revision.",
}


def _message_data(content: Any) -> Json:
    """Keep canonical references. Never expand mentioned files or copy blob contents."""
    parts, references = [], []
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if block.type == "text":
                parts.append(block.text)
            elif block.type == "file_mention":
                references.append({"path": block.path, "status": block.status})
            else:
                references.append(
                    {"attachment_id": block.attachment_id, "filename": block.filename}
                )
    result: Json = {"text": "\n".join(parts), "attachments": references}
    if references:
        result["gap"] = "See the original Session for attachment contents."
    return result


class AssignmentManagement:
    def __init__(self, service: FactoryExtension) -> None:
        self.service = service

    @property
    def store(self) -> AssignmentStore:
        return self.service.records().assignments

    async def draft(self, project_id: str, draft_key: str, request_id: str) -> Json:
        """Under the owner's lock. Only the canonical human input can launch this draft."""
        _text(request_id, "request_id", 500, required=True)
        _text(draft_key, "draft_key", 500, required=True)
        factories = await self.service.records().native.list_factories(project_id=project_id)
        factory = (
            factories[0]
            if factories
            else await _bootstrap(self.service.native_management, project_id)
        )
        item = await self.store.create(
            factory["id"],
            origin="human",
            scope="draft",
            request_id=request_id,
            brief="",
            source={"text": "", "gap": "The initial Chat input has not been captured."},
            draft_key=draft_key,
        )
        return await self.store.participant(item["leader_participant_id"])

    async def chat_source(self, execution: Json, *, first: bool = False) -> Json:
        return await self._source(source_reference(execution), first=first)

    async def _source(self, reference: Json, *, first: bool, historical: bool = False) -> Json:
        run_id = reference.get("run_id")
        query: Json = {"limit": 50}
        candidate: Json | None = None
        reason = "input_missing"
        if run_id and reference.get("generation_id"):
            while True:
                try:
                    snapshot = await self.service.native.groups.inspect(
                        reference["group_id"], reference["participant_id"], query
                    )
                except RunNotFoundError:
                    reason = "session_unavailable"
                    break
                if snapshot.generation_id != reference["generation_id"]:
                    if historical:
                        reason = "generation_changed"
                        break
                    raise FactoryError("stale_execution", "Reopen the original Leader Session.")
                page = snapshot.page
                if not (
                    len(page.record_sequences) == len(page.messages) == len(page.record_run_ids)
                ):
                    reason = "inconsistent_page"
                    break
                rows = list(
                    zip(page.record_sequences, page.record_run_ids, page.messages, strict=True)
                )
                for sequence, record_run, message in rows if first else reversed(rows):
                    if (
                        record_run == run_id
                        and message.role == "user"
                        and message.run_id in (None, run_id)
                        and not (message.sender and message.sender.kind == "session")
                    ):
                        candidate = {
                            **reference,
                            "sequence": sequence,
                            **_message_data(message.content),
                        }
                        break
                # The first visible input in a long Run can itself be a Steer.
                if candidate and (
                    not first
                    or not page.before_cursor
                    or any(
                        sequence < candidate["sequence"] and record_run != run_id
                        for sequence, record_run, _ in rows
                    )
                ):
                    return candidate
                if not page.before_cursor:
                    break
                query["before"] = page.before_cursor
        if historical:
            _LOGGER.warning(
                "Factory assignment source unavailable (run=%s reason=%s)", run_id, reason
            )
        return {
            **reference,
            "text": "",
            "gap": "Original input unavailable. Use the Leader's brief.",
        }

    async def capture_source(self, execution: Json) -> None:
        if execution["kind"] != "participant":
            return
        worker = await self.store.participant(execution["scope_id"])
        item = await self.store.assignment(worker["assignment_id"])
        if (
            item["origin"] == "human"
            and not item["brief_revision"]
            and item["leader_participant_id"] == worker["id"]
            and item["state"] != "draft"
        ):
            # Admission and the first Model request can be separated by a restart or
            # cancellation. A later Run supplies no evidence about the original wording.
            pinned = {
                key: item["source"].get(key)
                for key in ("group_id", "participant_id", "generation_id", "run_id")
            }
            await self.store.record_source(
                item["id"], await self._source(pinned, first=True, historical=True)
            )

    async def validate_models(
        self, assignment_id: str, member_id: str, choices: list[tuple[str, str]]
    ) -> list[FactoryError | None]:
        """Check one commission against one live Specialist profile and catalog."""
        records = self.service.records()
        item = await self.store.assignment(assignment_id)
        factory = await records.native.get_factory(item["factory_id"])
        member = await records.native.get_member(member_id)
        if (
            member["factory_id"] != factory["id"]
            or member["state"] != "active"
            or member_id == factory["leader_member_id"]
        ):
            raise FactoryError(
                "specialist_required", "Choose an active Specialist in this Factory."
            )
        (profile,) = await self.service.native_management.identities.member_profiles([member])
        if not profile["profile_available"]:
            raise FactoryError(
                "member_unavailable", "Choose a Specialist with an available Agent profile."
            )
        host = self.service.host
        assert host and host.catalog
        catalog = await host.catalog()
        allowed = factory.get("config", {}).get("allowed_models")
        models = {entry["id"]: entry for entry in catalog["models"]}
        default = ""
        default_error: FactoryError | None = None
        if any(not model for model, _ in choices):
            # profiles() confirms ownership and incarnation but does not include Model settings.
            assert host.identity_agents is not None
            try:
                identity = await host.identity_agents.get(member["agent_id"])
            except AgentError as error:
                raise FactoryError(
                    "member_unavailable", "Choose an available Specialist."
                ) from error
            if identity.get("incarnation") != member["agent_proof"]:
                raise FactoryError("member_unavailable", "The Specialist's Identity changed.")
            default = identity.get("model") or ""
            if not default:
                try:
                    preview = await self.service.native_management.identities._preview_identity(
                        identity, factory["project_id"], catalog=catalog
                    )
                except FactoryError as error:
                    if error.code != "model_unavailable":
                        raise
                    default_error = error
                else:
                    default = preview["model"]
        return [
            default_error
            if not model and default_error
            else self._model_problem(models, allowed, model or default, effort)
            for model, effort in choices
        ]

    @staticmethod
    def _model_problem(
        models: dict[str, Json], allowed: list[str] | None, selected: str, thinking_effort: str
    ) -> FactoryError | None:
        bare = parse_bare_model(selected)

        def permitted(name: str) -> bool:
            return allowed is None or name in allowed or (name == bare and selected in allowed)

        entry = models.get(bare) if permitted(bare) else None
        # A connection-qualified Model can pin an account after the Connection id.
        _, separator, suffix = selected.rpartition("::")
        connection = suffix.partition(":")[0]
        if not entry or (separator and connection not in entry.get("connections", [])):
            available = [name for name in models if permitted(name)]
            choices = ", ".join(sorted(available)[:20]) or "none"
            return FactoryError(
                "model_unavailable",
                f"Model {selected!r} is unavailable. Available Models include {choices}.",
            )
        if thinking_effort:
            reasoning = entry.get("capabilities", {}).get("reasoning", {})
            levels = reasoning.get("levels") or sorted(ALLOWED_THINKING_EFFORTS)
            if (
                thinking_effort not in ALLOWED_THINKING_EFFORTS
                or thinking_effort not in levels
                or (reasoning.get("supported") is False and thinking_effort != "none")
            ):
                return FactoryError(
                    "reasoning_unavailable",
                    f"Model {selected!r} cannot use {thinking_effort!r}. Omit thinking_effort "
                    "or choose a supported Reasoning level.",
                )
        return None

    async def operation(self, name: str, arguments: Json) -> Json:
        if name == "assignment.get":
            return await self.store.detail(arguments["assignment_id"])
        if name == "assignment.list":
            return await self.list_page(
                arguments["factory_id"], arguments.get("after", ""), arguments.get("limit", 30)
            )
        async with self.service.lock:
            return await settle_before_cancelling(self._write(name, arguments))

    async def list_page(self, factory_id: str, after: str, limit: int) -> Json:
        rows = await self.store.list_assignments(factory_id, after=after, limit=limit + 1)
        return {
            "assignments": rows[:limit],
            "next_after": rows[limit - 1]["id"] if len(rows) > limit else "",
        }

    async def _write(self, name: str, args: Json) -> Json:
        result: Json
        if name == "assignment.create":
            item = await self.store.create(
                args["factory_id"],
                origin="operator",
                scope="operator",
                request_id=args["request_id"],
                title=args.get("title", ""),
                brief=args["brief"],
                predecessor=args.get("predecessor", ""),
            )
            identifier = item["id"]
            result = {"assignment": item}
        else:
            identifier = args["assignment_id"]
            if name == "decision.respond":
                result = await self.store.database.write_async(lambda db: respond(db, args))
            elif name == "participant.stop":
                worker = await self.store.stop_participant(identifier, args["participant_id"])
                worker.pop("agent_proof")
                result = {"participant": worker}
            elif name in {"assignment.pause", "assignment.resume", "assignment.stop"}:
                result = {
                    "assignment": await self.store.change_state(
                        identifier, name.partition(".")[2], args["revision"]
                    )
                }
                if name == "assignment.stop":
                    await self.service.job_execution.cancel_assignment(identifier)
                elif name == "assignment.pause":
                    await self.service.job_execution.pause_assignment(identifier)
            else:
                raise FactoryError("unknown_operation", "Choose an assignment operation.")
        await self.service.assignment_changed(identifier)
        return result
