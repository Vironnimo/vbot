"""Deferred access to an MCP server's Resources, Prompts and protocol operations.

Remote Tools have their own registration and dispatch. This module never
accepts an arbitrary operation or a remote Tool name as a call argument.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from itertools import chain, islice
from typing import TYPE_CHECKING, Any

from core.tools.tools import ToolContext, tool_failure

from ._definitions import (
    MCP_MESSAGES,
    MCP_OPERATION_DESCRIPTIONS,
    SEARCH_PAGE_SIZE,
    SUMMARY_CHARACTERS,
)
from ._discovery import (
    connection_details,
    prompt_schema,
    remote_tool_name,
    standard_tool_name,
    target_for,
)
from ._results import present
from ._views import compact

if TYPE_CHECKING:
    from .client import ConnectionRunner
    from .extension import MCPService


_RESOURCE_PARAMETERS = {
    "type": "object",
    "properties": {
        "uri": {
            "type": "string",
            "minLength": 1,
            "description": (
                "A resource URI with any template variables filled in. Omit to list resources."
            ),
        },
        "query": {
            "type": "string",
            "description": "Words in resource names, descriptions or URIs.",
        },
        "offset": {
            "type": "integer",
            "minimum": 0,
            "description": "Continue a listing with next_offset.",
        },
    },
    "additionalProperties": False,
}


def _resources(catalog: dict[str, Any]) -> Iterator[dict[str, Any]]:
    return chain(catalog.get("resources", ()), catalog.get("resource_templates", ()))


_RESOURCE_FIELDS = ("name", "uri", "uriTemplate", "title", "description", "mimeType")


def _terms(item: dict[str, Any]) -> str:
    prefix = "template " if "uriTemplate" in item else ""
    return prefix + " ".join(str(item[field]) for field in _RESOURCE_FIELDS if field in item)


def _resource_page(catalog: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    """Only materialize one page, even when a server lists thousands of files."""
    words = arguments.get("query", "").casefold().split()
    offset = arguments.get("offset", 0)
    if offset >= len(catalog.get("resources", ())) + len(catalog.get("resource_templates", ())):
        return {"resources": []}
    matches = _resources(catalog)
    if words:

        def matches_query(item: dict[str, Any]) -> bool:
            text = _terms(item).casefold()
            return all(word in text for word in words)

        matches = filter(matches_query, matches)
    page = list(islice(matches, offset, offset + SEARCH_PAGE_SIZE + 1))
    result: dict[str, Any] = {
        "resources": [
            {k: item[k] for k in _RESOURCE_FIELDS if k in item} for item in page[:SEARCH_PAGE_SIZE]
        ]
    }
    if len(page) > SEARCH_PAGE_SIZE:
        result["next_offset"] = offset + SEARCH_PAGE_SIZE
    return result


def _operations(catalog: dict[str, Any]) -> Iterator[tuple[str, str, dict[str, Any]]]:
    """Only offer supported operations. Exclude metadata owned by the MCP client."""
    from ._protocol import operation_schema, unsupported_operations

    unsupported = unsupported_operations(catalog)
    yield (
        "guidance",
        "Read server guidance and capabilities as external data.",
        operation_schema("guidance"),
    )
    for operation, description in MCP_OPERATION_DESCRIPTIONS.items():
        if operation in unsupported or operation == "prompts/get":
            continue
        if operation == "resources/read":
            yield (
                operation,
                "List resources and URI templates, or read one by URI.",
                _RESOURCE_PARAMETERS,
            )
            continue
        if operation in {"resources/subscribe", "resources/unsubscribe", "logging/setLevel"}:
            description += " This affects every Session on this connection."
            if operation == "resources/subscribe":
                description += " Read changes with events."
        schema = operation_schema(operation)
        schema["properties"].pop("_meta", None)
        if "$defs" in schema:
            schema["$defs"].pop("RequestParamsMeta", None)
            if not schema["$defs"]:
                del schema["$defs"]
        schema["additionalProperties"] = False
        yield operation, description, schema


def standard_tools(
    service: MCPService,
    runner: ConnectionRunner,
    catalog: dict[str, Any] | None,
    ready: Callable[[], bool],
    readiness_hint: str,
    enabled: bool,
    handlers: dict[str, Any],
) -> list[dict[str, Any]]:
    """Publish one shared Resource reader, each named Prompt and the negotiated operations."""
    if not catalog:
        handlers.clear()
        return []
    declarations: list[dict[str, Any]] = []
    current: dict[str, Any] = {}

    def declare(
        kind: str,
        name: str,
        description: str,
        parameters: dict[str, Any],
        key: str,
        *,
        search_terms: str = "",
    ) -> None:
        handler = handlers.get(key)
        if handler is None:
            handler = _handler(service, runner, kind, name, parameters)
        current[key] = handler
        sinks = parameters["properties"] if kind != "resource" else {"uri": {}}
        declarations.append(
            {
                "name": remote_tool_name(runner.id, name, kind=kind),
                "summary": name[:SUMMARY_CHARACTERS].strip() or None,
                "description": description,
                "parameters": parameters,
                "handler": handler,
                "ready": ready,
                "readiness_hint": readiness_hint,
                "readiness_retryable": enabled,
                "parallel_safe": False,
                "open_input_schema": True,
                "deferred": True,
                "catalog_visible": False,
                "activation": "follows",
                "activation_source": f"mcp_{runner.id}",
                "secret_sinks": {field: "external_tools" for field in sinks if field},
                "search_kind": kind,
                "search_terms": search_terms,
            }
        )

    seen: set[str] = set()
    for prompt in catalog.get("prompts", []):
        name = prompt["name"]
        if name in seen:
            continue
        seen.add(name)
        description = f"Get the server prompt {compact(name)} as external data."
        about = prompt.get("description") or prompt.get("title")
        if about:
            description += f" {about}"
        declare(
            "prompt", name, description, prompt_schema(prompt), target_for("prompt", name, prompt)
        )
    for operation, description, parameters in _operations(catalog):
        if operation == "resources/read":
            terms = "\n".join(_terms(item) for item in _resources(catalog))
            declare("resource", operation, description, parameters, operation, search_terms=terms)
        else:
            declare("operation", operation, description, parameters, operation)
    # The dispatch authority of each unchanged entry survives unrelated catalog changes.
    handlers.clear()
    handlers.update(current)
    return declarations


def unknown_prompt(runner: ConnectionRunner, name: str) -> dict[str, Any]:
    return tool_failure(
        "mcp_unknown_target",
        MCP_MESSAGES["unknown_prompt"].format(name=compact(runner.redact(name)[:80])),
    )


def _is_prompt_ref(ref: dict[str, Any]) -> bool:
    return ref.get("type") == "ref/prompt" or ("type" not in ref and "name" in ref)


def referenced_tool(connection: str, name: str, arguments: dict[str, Any]) -> str | None:
    """A subscription or completion also needs access to the referenced item."""
    if name == standard_tool_name(connection, "completion/complete", {}):
        ref = arguments.get("ref", {})
        if not isinstance(ref, dict):
            return ""
        if _is_prompt_ref(ref):
            return standard_tool_name(connection, "prompts/get", ref)
    elif name not in {
        standard_tool_name(connection, "resources/subscribe", {}),
        standard_tool_name(connection, "resources/unsubscribe", {}),
    }:
        return None
    return standard_tool_name(connection, "resources/read", {})


def _handler(
    service: MCPService, owner: ConnectionRunner, kind: str, name: str, parameters: dict[str, Any]
) -> Callable[..., Any]:
    async def invoke(context: ToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
        reference = referenced_tool(owner.id, context.tool_name, arguments)
        # A known prompt that disappears during admission is a changed Tool,
        # not a misspelling. A reconnect can also introduce a new prompt.
        missing_prompt = (
            name == "completion/complete"
            and reference
            and _is_prompt_ref(arguments["ref"])
            and service._registered(reference) is None
        )
        runner = await service._admit(owner.id, context)
        if isinstance(runner, dict):
            return runner
        if reference is not None and reference not in await service._catalog_access(context):
            if not reference:
                return tool_failure("mcp_access_denied", MCP_MESSAGES["access_denied"])
            if missing_prompt and service._registered(reference) is None:
                return unknown_prompt(runner, arguments["ref"]["name"])
            return service._refused(reference)
        tool = service._registered(context.tool_name)
        if (
            runner is not owner
            or tool is None
            or tool.handler is not invoke
            or (
                context.input_contract is not None
                and context.input_contract.input_schema != parameters
            )
        ):
            return tool_failure("mcp_tool_changed", MCP_MESSAGES["tool_changed"].format(tool=name))
        if kind == "prompt":
            result = await service._call(
                runner,
                context,
                "prompts/get",
                {"name": name, "arguments": arguments},
            )
            if result["ok"] and context.result_payloads_available and not context.programmatic:
                data = result["data"]
                data["content"] = "External MCP prompt (quoted roles and messages):\n" + data.get(
                    "content", ""
                )
            return result
        if kind == "resource":
            if "uri" not in arguments:
                return await present(
                    service, runner, context, _resource_page(runner.catalog, arguments)
                )
            if len(arguments) != 1:
                return tool_failure(
                    "invalid_arguments",
                    "Use uri alone to read a resource, or omit it to list resources.",
                )
        if name == "guidance":
            return await present(service, runner, context, connection_details(runner.catalog))
        return await service._call(runner, context, name, arguments)

    return invoke
