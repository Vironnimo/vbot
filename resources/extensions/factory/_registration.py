"""Declarations for the bundled Factory; registration acquires no resources."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from core.extensions import ExtensionAPI
from core.tools import ToolContext, ToolDisplay

from ._job_agent_text import JOB_PRIVATE_TOOLS
from ._job_management import (
    JOB_OPERATION_DESCRIPTIONS,
    JOB_OPERATION_SCHEMAS,
    JOB_SECRET_OPERATIONS,
)
from ._native_agent_text import PRIVATE_TOOLS as NATIVE_TOOLS
from ._native_values import OPERATION_DESCRIPTIONS as NATIVE_DESCRIPTIONS
from ._native_values import OPERATION_SCHEMAS as NATIVE_SCHEMAS
from ._public_tool import PUBLIC_DESCRIPTION, PUBLIC_PARAMETERS, PUBLIC_TOOL_NAME

type Json = dict[str, Any]

# Keep previously sent profile, operator and revision choices visible to the owning checks.
_PRIVATE_UNADVERTISED = {
    "factory_members": {
        "model": {"type": "string"},
        "thinking_effort": {"type": "string"},
        "capacity": {"type": "integer"},
        "expected_revision": NATIVE_SCHEMAS["member.update"]["properties"]["expected_revision"],
    },
    "factory_settings": {
        key: value
        for key, value in NATIVE_SCHEMAS["factory.update"]["properties"].items()
        if key not in {"id", "name"}
    },
}

if TYPE_CHECKING:
    from .extension import FactoryExtension


def register(api: ExtensionAPI) -> None:
    from . import _assignment_tools, _board
    from ._assignment_management import OPERATION_DESCRIPTIONS as ASSIGNMENT_DESCRIPTIONS
    from ._assignment_management import OPERATION_SCHEMAS as ASSIGNMENT_SCHEMAS
    from .extension import FactoryExtension

    service = FactoryExtension(api)
    api.operations.startup.append(service.start)
    api.on_shutdown(service.close)
    api.on_config_change(service.config_changed)
    api.register_settings(
        [
            {
                "key": "wip_limit",
                "type": "number",
                "label": "Max concurrent runs",
                "description": (
                    "Maximum Factory runs working at once across all Factories. "
                    "Set to 0 for unlimited."
                ),
                "default": 0,
            },
        ]
    )
    api.register_tool_family("factory", "Software Factory")
    receipt = {
        "factory_id": {"type": "string", "minLength": 1},
        "request_id": {"type": "string", "minLength": 32, "maxLength": 256},
    }
    api.register_resource("assignments", description="An assignment changed.")
    api.register_service(
        "assignment.submit",
        "execute",
        {
            "type": "object",
            "properties": {
                **receipt,
                "brief": {"type": "string", "minLength": 1, "maxLength": 20000},
            },
            "required": ["factory_id", "request_id", "brief"],
            "additionalProperties": False,
        },
        service.management.submit,
        with_caller=True,
        resources=("assignments",),
        description="Submit work to an active Factory. Keep a random, private request_id "
        "for retries and outcome reads.",
    )
    api.register_service(
        "assignment.outcome",
        "query",
        {
            "type": "object",
            "properties": receipt,
            "required": list(receipt),
            "additionalProperties": False,
        },
        service.management.outcome,
        with_caller=True,
        resources=("assignments",),
        description="Read the status and latest outcome of work submitted with this request_id.",
    )
    api.register_tool(
        PUBLIC_TOOL_NAME,
        PUBLIC_DESCRIPTION,
        PUBLIC_PARAMETERS,
        service.public_tool,
        summary="Manage Software Factories, specialist Agents, and Jobs across Projects.",
        family="factory",
        display=ToolDisplay(summary_fields=("action", "name", "factory_id", "job_id")),
    )
    explicit = {
        _assignment_tools.NAME: (_assignment_tools.DESCRIPTION, _assignment_tools.PARAMETERS),
        **_board.BOARD_PRIVATE_TOOLS,
    }
    for name, (description, parameters) in (JOB_PRIVATE_TOOLS | NATIVE_TOOLS | explicit).items():
        api.register_session_tool(
            name,
            description,
            parameters,
            _tool_handler(service, name),
            parallel_safe=False,
            explicit_grant=name in explicit,
            display=ToolDisplay(
                summary_fields=("action", "discussion_id", "entry_id")
                if name == "factory_board"
                else ("action", "title", "assignment_id")
                if name == "factory_assignments"
                else ("action", "status")
            ),
            unadvertised_parameters=_PRIVATE_UNADVERTISED.get(name),
        )
    api.register_session_runtime(
        input_policy=service.native.sessions.input_policy,
        resolve_draft=service.native.sessions.resolve_draft,
        before_request=service.before_request,
        before_tool_call=service.before_tool_call,
        before_model_request=service.before_model_request,
        acknowledge_delivery=service.acknowledge_delivery,
        run_finished=service.run_finished,
        quiesce=service.quiesce,
    )
    api.register_page(
        "board", "Software Factory", "web/page.html", icon="factory", services=("model.list",)
    )
    schemas: dict[str, Json] = {
        "catalog": {"type": "object", "properties": {}, "additionalProperties": False},
        **NATIVE_SCHEMAS,
        **JOB_OPERATION_SCHEMAS,
        **ASSIGNMENT_SCHEMAS,
        **_board.BOARD_OPERATION_SCHEMAS,
        "review.resume": {
            "type": "object",
            "properties": {"job_run_id": {"type": "string"}},
            "required": ["job_run_id"],
            "additionalProperties": False,
        },
    }
    descriptions: dict[str, str] = {
        "catalog": "Read available Projects, Agents, Models, permission profiles, and Factories.",
        **NATIVE_DESCRIPTIONS,
        **JOB_OPERATION_DESCRIPTIONS,
        **ASSIGNMENT_DESCRIPTIONS,
        **_board.BOARD_OPERATION_DESCRIPTIONS,
        "review.resume": "Resume a blocked Job review with the current Project Leader.",
    }
    for name, parameters in schemas.items():
        api.operations.register(
            name,
            descriptions.get(name, name.replace(".", " ")),
            parameters,
            _operation_handler(service, name),
            secret=name in JOB_SECRET_OPERATIONS,
            operator_only=name in ASSIGNMENT_SCHEMAS
            or name in _board.BOARD_OPERATION_SCHEMAS
            or name.startswith("job_run.")
            or name in {"dashboard.get", "review.resume", "job.trigger"},
        )


def _operation_handler(service: FactoryExtension, name: str) -> Callable[[Json], Awaitable[Json]]:
    async def handler(arguments: Json) -> Json:
        return await service.management.operation(name, arguments)

    return handler


def _tool_handler(service: FactoryExtension, name: str) -> Callable[..., Awaitable[Json]]:
    async def handler(context: ToolContext, arguments: Json) -> Json:
        return await service.private_tool(name, context, arguments)

    return handler
