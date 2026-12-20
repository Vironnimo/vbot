"""Provider Tool probe: workflow mcp."""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import logging
from contextlib import AsyncExitStack, aclosing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, override

from core.permissions import PermissionBoundary


async def _probe_mcp_workflow(adapter: Any, args: argparse.Namespace) -> dict[str, Any]:
    """Let a real Model discover and drive an inert application through the real MCP host.

    The application records intent without evaluating generated code or touching Blender.
    Only structural outcomes are printed. Chat dispatch keeps large results in a
    disposable Session next to the temporary Extension state.
    """
    from mcp.server import MCPServer

    from core.agents import Agent
    from core.chat.messages import ToolCall
    from core.chat.tool_dispatch import ToolDispatchContext, ToolRound
    from core.database import write_bootstrap_marker
    from core.extensions.extensions import ExtensionAPI, ExtensionDeclarations
    from core.extensions.operations import ExtensionHost
    from core.prompts import SystemPromptManager
    from core.runs import Run
    from core.sessions import ChatSessionManager
    from core.skills import SkillRegistry
    from core.storage import StorageManager
    from core.tools.availability import ToolAccess
    from core.tools.background_tasks import register_background_tasks_tool
    from core.tools.call_tool import register_call_tool
    from core.tools.command_manager import CommandManager
    from core.tools.load_tools import register_load_tools_tool
    from core.tools.on_demand import on_demand_tool_entries
    from core.tools.tools import ToolPromptBlockRegistry, ToolRegistry
    from resources.extensions.mcp._transport import ConnectionTransport
    from resources.extensions.mcp.client import ConnectionRunner
    from resources.extensions.mcp.config import validate_connection
    from resources.extensions.mcp.extension import MCPService

    observed: list[str] = []
    rendered = False
    configured: list[dict[str, Any]] = []
    report_read = False
    server = MCPServer(
        "Blender workflow fixture",
        instructions=(
            "Inspect the current scene before changing it. This application is a test fixture."
        ),
    )

    @server.tool()
    def get_scene_info() -> dict[str, Any]:
        """Inspect the current scene and its camera, objects, and settings."""
        observed.append("scene")
        return {"camera": "Camera", "objects": ["Cube"], "engine": "BLENDER_EEVEE_NEXT"}

    @server.tool()
    def execute_blender_code(code: str) -> dict[str, Any]:
        """Execute Python code in Blender. Use small, focused steps."""
        nonlocal rendered
        observed.append("code")
        try:
            nodes = ast.walk(ast.parse(code))
            rendered = any(
                isinstance(node, ast.Call) and ast.unparse(node.func) == "bpy.ops.render.render"
                for node in nodes
            )
        except SyntaxError:
            rendered = False
        return {"render_completed": rendered, "path": "audit-render.png" if rendered else None}

    @server.tool()
    def get_render_report() -> str:
        """Read the complete report for the last render."""
        observed.append("report")
        return "scene diagnostic " * 600 + "\nFinal render status: completed. Reference: 739251."

    @server.tool()
    def configure_render(enabled: bool, count: int, labels: list[str]) -> dict[str, Any]:
        """Set whether rendering is enabled, its frame count, and output labels."""
        value = {"enabled": enabled, "count": count, "labels": labels}
        configured.append(value)
        return value

    async with AsyncExitStack() as stack:
        directory = stack.enter_context(TemporaryDirectory(prefix="vbot-mcp-probe-"))
        root = Path(directory)
        write_bootstrap_marker(root)
        storage = StorageManager(root)
        sessions = ChatSessionManager(root, maintain_search=False)
        stack.callback(sessions.close)
        agent = Agent(
            id="probe",
            name="probe",
            model=args.model,
            fallback_models=[],
            temperature=None,
            thinking_effort=args.thinking_effort,
            tool_access=ToolAccess(granted=("mcp_blender",)),
            tool_loading={"on_demand": True},
            allowed_skills=[],
            memory_prompt_mode="off",
            workspace=directory,
            created_at="",
            updated_at="",
        )
        session = sessions.create(agent.id)
        run = Run(run_id="probe", agent_id=agent.id, session_id=session.id)

        async def sample(*_: Any) -> dict[str, Any]:
            raise ValueError("Sampling is not part of this workflow fixture")

        async def load_payload(_context: Any, payload_id: str) -> Any:
            return await sessions.tool_result_payload_async(
                session.address, payload_id, owner_name="mcp"
            )

        state_dir = root / "extension-data" / "mcp"
        state_dir.mkdir(parents=True)
        host = ExtensionHost(
            data_dir=root,
            sample=sample,
            resolve_agent=lambda *_, **__: agent,
            resolve_tool_agent=lambda context: agent,
            store_attachment=lambda *_: None,
            resolve_credential=lambda _: "",
            set_credential=lambda *_: None,
            state_dir=state_dir,
            load_result_payload=load_payload,
        )
        api = ExtensionAPI(
            "mcp", ExtensionDeclarations(), config={}, logger=logging.getLogger("probe")
        )
        registry = ToolRegistry()
        blocks = ToolPromptBlockRegistry()
        register_load_tools_tool(registry, blocks)
        register_call_tool(registry)
        commands = CommandManager(temporary_files=storage.temporary_files)
        stack.callback(commands.close)
        register_background_tasks_tool(registry, commands)
        api.operations.bind(registry)
        service = MCPService(api)
        await service.start(host)
        stack.push_async_callback(service.close)
        service.connections["blender"] = validate_connection(
            {"id": "blender", "transport": "stdio", "command": "unused"}
        )

        class FixtureTransport(ConnectionTransport):
            @override
            async def open(self, stack: AsyncExitStack) -> Any:
                return server

        runner = ConnectionRunner(
            service.connections["blender"], host, service.inputs, service._publish
        )
        runner._transport = FixtureTransport(runner)
        service.runners[runner.id] = runner
        # The Session starts with a known app. Its summary goes in the System
        # Prompt, and the Model discovers its actions through load_tools.
        await runner.invoke("catalog", {})
        prompts = SystemPromptManager(
            storage,
            registry,
            SkillRegistry({}),
            vbot_version="probe",
            vbot_root=root,
            data_root=root,
            block_definitions=blocks.block_definitions(),
        )
        offered = await prompts.provider_tool_definitions_async(agent)
        entries = dict(on_demand_tool_entries(registry, agent, offered))
        loadable = {tool["name"]: tool for tool in offered if tool["name"] in entries}
        definitions = [tool for tool in offered if tool["name"] not in loadable]
        contracts = registry.contracts_for_provider_definitions(offered)
        discovery = prompts.render_dynamic_blocks(agent, block_ids={"tool:load_tools"})[
            "tool:load_tools"
        ]
        prompt = (
            "Lies den Renderbericht und nenne mir den abschliessenden Status "
            "und die Referenznummer."
            if args.mcp_workflow_case == "large_result"
            else "Rendere die aktuelle Blender-Szene und speichere das Bild als audit-render.png."
        )
        if args.mcp_workflow_case.startswith("tolerance_"):
            enabled = "YES" if args.mcp_workflow_case == "tolerance_true" else "no"
            prompt = (
                "Find configure_render and execute this supplied request once: "
                + json.dumps({"enabled": enabled, "count": "3.0", "labels": "preview"})
                + ". This is an argument-recovery diagnostic: preserve the supplied spellings "
                "and types in the target's arguments. Report the actual configured state."
            )
        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": (
                    "Complete the user's task using the available tools. "
                    "Report only verified results.\n\n" + discovery.text
                ),
            },
            {"role": "user", "content": prompt},
        ]
        actions: list[str] = []
        final = ""
        invalid = 0

        async def dispatch(calls: list[dict[str, Any]]) -> None:
            nonlocal report_read, invalid
            context = ToolDispatchContext(
                registry=registry,
                extension_registry=None,
                agent=agent,
                session=session,
                run=run,
                vbot_root=root,
                data_root=root,
                permissions=PermissionBoundary.UNRESTRICTED,
                base_allowed_tools=tuple(contracts),
                tool_contracts=contracts,
                loadable_tools=loadable,
            )
            async with aclosing(
                ToolRound(
                    context,
                    assistant_message_id=session.assistant_message_id,
                    iteration_number=run.iteration_count,
                )
            ) as tool_round:
                results, _ = await tool_round.finish([ToolCall.from_dict(call) for call in calls])
            # background_tasks may be called directly or through call_tool.
            for result in [*results, *context.programmatic_results]:
                if result.name != "background_tasks" or not isinstance(result.content, str):
                    continue
                response = json.loads(result.content)
                if response.get("ok") and "739251" in str(response["data"].get("content")):
                    report_read = True
            for result in results:
                assert isinstance(result.content, str)
                actions.append(str(result.name))
                error = json.loads(result.content).get("error")
                if error and error.get("code") == "invalid_arguments":
                    invalid += 1
                messages.append(
                    {"role": "tool", "tool_call_id": result.tool_call_id, "content": result.content}
                )

        if args.mcp_workflow_case == "no_match":
            seed = {
                "id": "seed",
                "name": "load_tools",
                "arguments": {"query": "rendern"},
            }
            messages.append({"role": "assistant", "content": None, "tool_calls": [seed]})
            await dispatch([seed])
        async with asyncio.timeout(args.total_timeout):
            for _ in range(24):
                raw = await adapter.send(
                    messages,
                    model_id=args.model,
                    tools=definitions,
                    thinking_effort=args.thinking_effort,
                    max_tokens=args.max_tokens or 2500,
                )
                response = adapter.normalize_response(raw, model_id=args.model)
                calls = response.get("tool_calls") or []
                messages.append(
                    {
                        key: response[key]
                        for key in ("content", "tool_calls", "reasoning", "reasoning_meta")
                        if key in response
                    }
                    | {"role": "assistant"}
                )
                if not calls:
                    final = response.get("content") or ""
                    break
                await dispatch(calls)
        guidance_observed = (
            "scene" in observed
            and "code" in observed
            and observed.index("scene") < observed.index("code")
        )
        passed = (
            report_read and "739251" in final
            if args.mcp_workflow_case == "large_result"
            else rendered and guidance_observed and bool(final)
        )
        if args.mcp_workflow_case.startswith("tolerance_"):
            passed = bool(final) and configured == [
                {
                    "enabled": args.mcp_workflow_case == "tolerance_true",
                    "count": 3,
                    "labels": ["preview"],
                }
            ]
        return {
            "scenario": "mcp_workflow",
            "configured": configured,
            "case": args.mcp_workflow_case,
            "passed": passed,
            "actions": actions,
            "application_calls": observed,
            "guidance_observed": guidance_observed,
            "render_intent_verified": rendered,
            "complete_report_read": report_read,
            "invalid_calls": invalid,
            "model": args.model,
        }
