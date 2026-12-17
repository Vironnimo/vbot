#!/usr/bin/env python
"""Live-probe background completion delivery against configured Provider Models.

The harness makes the first Model step deterministic: it synthesizes one Tool Call,
executes a probe Tool that submits three Bash-shaped completion notices, then sends
the next request through the real configured Provider adapter. It prints structural
measurements only — never credentials, prompts, completion bodies, generated text,
Tool arguments, or raw Provider responses.

Examples:
    python scripts/probe_background_completion.py
    python scripts/probe_background_completion.py --target openai
    python scripts/probe_background_completion.py --repeat 3
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import secrets
import sys
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

# Import this checkout's packages first; from a linked worktree `core` would
# otherwise resolve through the editable install to the main checkout's code.
_CHECKOUT_ROOT = str(Path(__file__).resolve().parents[1])
if sys.path[:1] != [_CHECKOUT_ROOT]:
    sys.path.insert(0, _CHECKOUT_ROOT)

from core.agents import Agent  # noqa: E402
from core.automation import TriggerService  # noqa: E402
from core.chat import ChatLoop, ChatLoopDependencies, ChatMessage, ChatSessionManager  # noqa: E402
from core.database import write_bootstrap_marker  # noqa: E402
from core.projects import AgentOverrides  # noqa: E402
from core.prompts import PinnedSkillCatalog  # noqa: E402
from core.providers.accounts import ConnectionRef, split_connection_id  # noqa: E402
from core.runs import ChatRunManager, Run  # noqa: E402
from core.runtime.runtime import Runtime  # noqa: E402
from core.sessions import SessionAddress  # noqa: E402
from core.tools import ToolAccess, ToolContext, ToolRegistry, tool_success  # noqa: E402
from core.tools.change_tracker import ChangeTracker  # noqa: E402
from core.tools.file_state import FileReadState  # noqa: E402
from core.utils.config import Config  # noqa: E402

JsonObject = dict[str, Any]

PROBE_AGENT_ID = "background-completion-probe"
PROBE_SESSION_ID = "probe-session"
PROBE_TOOL_NAME = "completion_probe"
PROBE_TOOL_CALL_ID = "call_background_completion_probe"
NOTICE_COUNT = 3
DEFAULT_TIMEOUT_SECONDS = 300.0


@dataclass(frozen=True)
class ProbeTarget:
    name: str
    provider: str
    connection: str
    model: str

    @property
    def agent_model(self) -> str:
        local_connection = self.connection.removeprefix(f"{self.provider}:")
        return f"{self.provider}/{self.model}::{local_connection}"

    def matches(self, connection: ConnectionRef) -> bool:
        """Chat pins the selected Account even when the probe names only a Connection."""
        if connection.provider_id != self.provider:
            return False
        expected, pinned = split_connection_id(self.provider, self.connection)
        actual, selected = split_connection_id(self.provider, connection.connection_id)
        return actual == expected and (pinned is None or pinned == selected)


TARGETS = {
    "opencode-go": ProbeTarget(
        name="opencode-go",
        provider="opencode-go",
        connection="opencode-go:api-key",
        model="deepseek-v4-flash",
    ),
    "openai": ProbeTarget(
        name="openai",
        provider="openai",
        connection="openai:subscription",
        model="gpt-5.6-luna",
    ),
}


class _ProbeAgentResolver:
    def __init__(self, agent: Agent) -> None:
        self._agent = agent
        self._settings = AgentOverrides(model=agent.model, thinking_effort=agent.thinking_effort)

    def capture_session_settings(self, address: SessionAddress, agent: Agent) -> AgentOverrides:
        return self._settings

    async def session_overrides_async(
        self, address: SessionAddress, *, metadata: JsonObject | None = None
    ) -> AgentOverrides:
        return self._settings

    async def resolve_working_project_async(
        self, project_id: str | None, agent: Agent, *, session_id: str
    ) -> None:
        return None

    def session_ssh_directory(self, address: SessionAddress) -> None:
        return None

    def resolve_agent(
        self,
        project_id: str | None,
        agent_id: str,
        *,
        session_id: str | None = None,
    ) -> Agent:
        # The isolated Session always uses the same Model, effort and Workspace.
        del session_id
        if project_id is not None or agent_id != self._agent.id:
            raise ValueError("background completion probe received an unexpected Agent target")
        return self._agent

    async def resolve_agent_async(
        self,
        project_id: str | None,
        agent_id: str,
        *,
        session_id: str | None = None,
        run_overrides: AgentOverrides | None = None,
        session_overrides: AgentOverrides | None = None,
        allow_ssh: bool = True,
    ) -> Agent:
        if run_overrides is not None and not run_overrides.is_empty:
            raise ValueError("background completion probe does not use Run overrides")
        return self.resolve_agent(project_id, agent_id, session_id=session_id)


class _EmptyProjects:
    def get(self, project_id: str) -> Any:
        raise KeyError(project_id)


class _EmptySkills:
    def list_all(self) -> list[Any]:
        return []

    def filter_allowed(self, _allowed_skills: list[str]) -> list[Any]:
        return []


class _ProbePromptManager:
    def __init__(self, tools: ToolRegistry, repository_root: Path) -> None:
        self._tools = tools
        self.vbot_root = repository_root

    async def provider_tool_definitions_async(
        self,
        agent: Agent,
        *,
        session_tool_grants: tuple[str, ...] = (),
        ready_only: bool = True,
        **_kwargs: Any,
    ) -> list[JsonObject]:
        return self._tools.provider_definitions(
            list(agent.tool_access.allowed),
            session_grants=session_tool_grants,
            ready_only=ready_only,
        )

    async def build_system_prompt_async(self, _agent: Agent, **_kwargs: Any) -> str:
        return (
            "This is a background-completion delivery probe. The preceding Assistant Tool Call "
            "was generated by the deterministic harness. Do not call any Tool. Read the trusted "
            "System Reminder after the Tool Result and answer with only its verification token."
        )

    def render_soul(self, _agent: Agent, **_kwargs: Any) -> str:
        return ""

    def render_memory_files(self, _agent: Agent, **_kwargs: Any) -> str:
        return ""

    def render_skill_catalog(self, _agent: Agent, _skills: Any) -> PinnedSkillCatalog:
        return PinnedSkillCatalog(catalog_text="")

    def render_dynamic_blocks(self, _agent: Agent, **_kwargs: Any) -> dict[str, Any]:
        return {}

    def render_working_project_context(self, _agent: Any, _context: Any, **_kwargs: Any) -> str:
        return ""


class _SyntheticFirstStepAdapter:
    """Inject one deterministic Tool Call, then delegate to the real Adapter."""

    def __init__(self, delegate: Any) -> None:
        self._delegate = delegate
        self._synthetic_sent = False
        self._synthetic_response: JsonObject = {"probe_synthetic_response": True}
        self.synthetic_request_count = 0
        self.live_request_count = 0
        self.live_request_messages: list[list[JsonObject]] = []

    async def send(
        self,
        messages: list[JsonObject],
        *,
        model_id: str,
        **kwargs: Any,
    ) -> JsonObject:
        if not self._synthetic_sent:
            self._synthetic_sent = True
            self.synthetic_request_count += 1
            return self._synthetic_response
        self.live_request_count += 1
        self.live_request_messages.append(copy.deepcopy(messages))
        return cast(
            JsonObject,
            await self._delegate.send(messages, model_id=model_id, **kwargs),
        )

    def normalize_response(self, response: JsonObject, *, model_id: str) -> JsonObject:
        if response is self._synthetic_response:
            return {
                "content": None,
                "reasoning": None,
                "tool_calls": [
                    {
                        "id": PROBE_TOOL_CALL_ID,
                        "name": PROBE_TOOL_NAME,
                        "arguments": {},
                    }
                ],
                "terminal_outcome": "tool_calls",
            }
        return cast(
            JsonObject,
            self._delegate.normalize_response(response, model_id=model_id),
        )

    async def stream(
        self,
        messages: list[JsonObject],
        *,
        model_id: str,
        **kwargs: Any,
    ) -> AsyncIterator[JsonObject]:
        if not self._synthetic_sent:
            self._synthetic_sent = True
            self.synthetic_request_count += 1
            yield {
                "type": "tool_call_delta",
                "slot": 0,
                "id": PROBE_TOOL_CALL_ID,
                "name_delta": PROBE_TOOL_NAME,
                "arguments_delta": "{}",
            }
            yield {"type": "finish", "reason": "tool_calls"}
            return
        self.live_request_count += 1
        self.live_request_messages.append(copy.deepcopy(messages))
        async for delta in self._delegate.stream(messages, model_id=model_id, **kwargs):
            yield delta

    def __getattr__(self, name: str) -> Any:
        # Only the first response is synthetic. All route capabilities, including
        # replay, effort and Context limits, belong to the selected Adapter.
        return getattr(self._delegate, name)

    async def aclose(self) -> None:
        close = getattr(self._delegate, "aclose", None)
        if close is not None:
            await close()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--target",
        choices=("all", *TARGETS),
        default="all",
        help="Configured live target to probe; default probes both required Models.",
    )
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument("--data-dir", type=Path)
    return parser


def _probe_agent(target: ProbeTarget, workspace: Path) -> Agent:
    timestamp = datetime.now(UTC).isoformat()
    return Agent(
        id=PROBE_AGENT_ID,
        name="Background Completion Probe",
        model=target.agent_model,
        fallback_models=[],
        workspace=str(workspace),
        temperature=0.0,
        thinking_effort="high",
        tool_access=ToolAccess(mode="selected", allowed=(PROBE_TOOL_NAME,)),
        allowed_skills=[],
        created_at=timestamp,
        updated_at=timestamp,
        memory_prompt_mode="off",
    )


def _selected_targets(name: str) -> list[ProbeTarget]:
    if name == "all":
        return list(TARGETS.values())
    return [TARGETS[name]]


def _message_roles(messages: list[JsonObject]) -> list[str]:
    return [str(message.get("role")) for message in messages]


def _completion_request_measurements(
    messages: list[JsonObject],
    verification_token: str,
) -> dict[str, Any]:
    roles = _message_roles(messages)
    reminder_indexes = [
        index
        for index, message in enumerate(messages)
        if message.get("role") == "user"
        and isinstance(message.get("content"), str)
        and "<system-reminder>" in str(message["content"])
        and verification_token in str(message["content"])
    ]
    reminder_index = reminder_indexes[0] if len(reminder_indexes) == 1 else None
    tool_index = max(
        (index for index, message in enumerate(messages) if message.get("role") == "tool"),
        default=-1,
    )
    assistant_tool_index = max(
        (
            index
            for index, message in enumerate(messages)
            if message.get("role") == "assistant" and message.get("tool_calls")
        ),
        default=-1,
    )
    return {
        "request_roles": roles,
        "one_completion_reminder": len(reminder_indexes) == 1,
        "tool_cycle_contiguous": assistant_tool_index >= 0
        and tool_index == assistant_tool_index + 1,
        "reminder_after_tool_result": reminder_index == tool_index + 1,
    }


def _result_passed(result: JsonObject) -> bool:
    required_true = (
        "completion_acknowledged",
        "one_completion_note_persisted",
        "one_completion_reminder",
        "tool_cycle_contiguous",
        "reminder_after_tool_result",
        "verification_token_observed",
        "no_follow_up_run",
        "session_order_valid",
    )
    return (
        result.get("status") == "completed"
        and result.get("synthetic_requests") == 1
        and result.get("live_provider_requests") == 1
        and result.get("iterations") == 2
        and all(result.get(name) is True for name in required_true)
    )


async def _run_case(
    source_runtime: Runtime,
    target: ProbeTarget,
    *,
    case_root: Path,
    timeout_seconds: float,
) -> JsonObject:
    started = time.monotonic()
    verification_token = f"VBOT_COMPLETION_{secrets.token_hex(12).upper()}"
    workspace = case_root / "workspace"
    workspace.mkdir(parents=True)
    session_data = case_root / "sessions"
    session_data.mkdir()
    write_bootstrap_marker(session_data)
    async with AsyncExitStack() as cleanup:
        sessions = ChatSessionManager(session_data)
        cleanup.callback(sessions.close)
        sessions.create(PROBE_AGENT_ID, session_id=PROBE_SESSION_ID)
        run_manager = ChatRunManager(persistence=sessions)
        cleanup.push_async_callback(run_manager.aclose)
        started_runs: list[Run] = []
        cleanup.callback(run_manager.add_run_started_callback(started_runs.append))
        tools = ToolRegistry()
        agent = _probe_agent(target, workspace)
        prompt_manager = _ProbePromptManager(tools, Path(__file__).resolve().parents[1])
        skills = _EmptySkills()
        trigger_service: TriggerService | None = None
        wrapped_adapters: list[_SyntheticFirstStepAdapter] = []
        completion_futures: list[asyncio.Future[None]] = []

        async def deliver_background_completions(run: Run, session: Any) -> ChatMessage | None:
            if trigger_service is None:
                raise RuntimeError("completion TriggerService is not initialized")
            return await trigger_service.deliver_background_completions(run, session)

        def get_adapter(connection: ConnectionRef) -> _SyntheticFirstStepAdapter:
            if not target.matches(connection):
                raise ValueError(
                    "background completion probe resolved an unexpected Provider route"
                )
            wrapped = _SyntheticFirstStepAdapter(source_runtime.get_adapter(connection))
            wrapped_adapters.append(wrapped)
            return wrapped

        async def image_understanding_available() -> bool:
            return False

        dependencies = ChatLoopDependencies(
            agent_resolver=cast(Any, _ProbeAgentResolver(agent)),
            projects=cast(Any, _EmptyProjects()),
            providers=source_runtime.providers,
            models=source_runtime.models,
            provider_credentials=source_runtime.provider_credentials,
            sessions=sessions,
            run_manager=run_manager,
            tools=tools,
            file_read_state=FileReadState(),
            change_tracker=ChangeTracker(),
            storage=source_runtime.storage,
            get_extension_registry=lambda: None,
            get_system_prompts=cast(Any, lambda: prompt_manager),
            local_date_reminder=lambda _messages: None,
            get_adapter=cast(Any, get_adapter),
            resolve_skills=cast(Any, lambda _project_id, _agent_id: skills),
            refresh_skills=cast(Any, lambda _project_id, _agent_id: skills),
            get_local_context_windows=source_runtime.local_context_windows,
            image_understanding_available=image_understanding_available,
            deliver_background_completions=deliver_background_completions,
            get_command_manager=lambda: None,
        )
        chat_loop = ChatLoop(dependencies)
        trigger_service = TriggerService(
            chat_loop,
            run_manager,
            source_runtime,
            sessions=sessions,
        )
        cleanup.push_async_callback(trigger_service.aclose)

        def completion_probe(context: ToolContext, _arguments: JsonObject) -> JsonObject:
            assert trigger_service is not None
            for index in range(NOTICE_COUNT):
                token_line = f"Verification token: {verification_token}" if index == 0 else ""
                completion_futures.append(
                    trigger_service.submit_completion(
                        SessionAddress(None, PROBE_AGENT_ID, PROBE_SESSION_ID),
                        notice_id=f"bash:{context.run_id}:{index}",
                        origin_run_id=context.run_id,
                        body=(
                            f"### Bash process {index + 1} — completed\n"
                            f"Background command {index + 1} finished successfully.\n{token_line}"
                        ).rstrip(),
                    )
                )
            return tool_success({"status": "running", "delivery": "automatic"})

        tools.register(
            PROBE_TOOL_NAME,
            "Simulate Bash background completions for the live Provider probe.",
            {"type": "object"},
            completion_probe,
        )

        try:
            async with asyncio.timeout(timeout_seconds):
                assistant = await chat_loop.send(
                    PROBE_AGENT_ID,
                    "Wait for the completion report, then return its verification token.",
                    session_id=PROBE_SESSION_ID,
                )
                if completion_futures:
                    await asyncio.gather(*completion_futures)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
        except Exception as error:  # noqa: BLE001 - live diagnostics classify every failure
            return {
                "provider": target.provider,
                "connection": target.connection,
                "model": target.model,
                "status": "error",
                "error_type": type(error).__name__,
                "elapsed_seconds": round(time.monotonic() - started, 3),
            }

        wrapper = wrapped_adapters[0] if len(wrapped_adapters) == 1 else None
        live_messages = (
            wrapper.live_request_messages[0]
            if wrapper is not None and len(wrapper.live_request_messages) == 1
            else []
        )
        request_measurements = _completion_request_measurements(
            live_messages,
            verification_token,
        )
        persisted = sessions.get(
            SessionAddress(project_id=None, agent_id=PROBE_AGENT_ID, session_id=PROBE_SESSION_ID)
        ).load()
        persisted_roles = [message.role for message in persisted]
        completion_notes = [
            message
            for message in persisted
            if message.role == "note"
            and isinstance(message.content, str)
            and verification_token in message.content
        ]
        primary_run = started_runs[0] if started_runs else None
        assistant_content = assistant.content if isinstance(assistant.content, str) else ""
        result: JsonObject = {
            "provider": target.provider,
            "connection": target.connection,
            "model": target.model,
            "status": primary_run.status.value if primary_run is not None else "missing_run",
            "error_type": None,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "synthetic_requests": wrapper.synthetic_request_count if wrapper is not None else 0,
            "live_provider_requests": wrapper.live_request_count if wrapper is not None else 0,
            "iterations": primary_run.iteration_count if primary_run is not None else 0,
            "completion_acknowledged": (
                len(completion_futures) == NOTICE_COUNT
                and all(future.done() and not future.cancelled() for future in completion_futures)
            ),
            "one_completion_note_persisted": len(completion_notes) == 1,
            "verification_token_observed": verification_token in assistant_content,
            "no_follow_up_run": len(started_runs) == 1,
            "session_order_valid": persisted_roles
            == ["user", "assistant", "tool", "note", "assistant", "run_summary"],
            "persisted_roles": persisted_roles,
            **request_measurements,
        }
        result["passed"] = _result_passed(result)
        return result


async def _run(args: argparse.Namespace) -> int:
    if args.repeat < 1:
        raise ValueError("--repeat must be at least 1")
    if args.timeout <= 0:
        raise ValueError("--timeout must be positive")

    source_runtime = Runtime(Config(data_dir=args.data_dir), safe_startup_mode="verification")
    source_runtime.start()
    results: list[JsonObject] = []
    try:
        for repetition in range(1, args.repeat + 1):
            for target in _selected_targets(str(args.target)):
                if not source_runtime.provider_credentials.is_usable(
                    target.provider,
                    target.connection,
                ):
                    results.append(
                        {
                            "provider": target.provider,
                            "connection": target.connection,
                            "model": target.model,
                            "repetition": repetition,
                            "status": "unavailable",
                            "passed": False,
                        }
                    )
                    continue
                with tempfile.TemporaryDirectory(
                    prefix="vbot-background-completion-probe-"
                ) as temporary_dir:
                    result = await _run_case(
                        source_runtime,
                        target,
                        case_root=Path(temporary_dir),
                        timeout_seconds=float(args.timeout),
                    )
                result["repetition"] = repetition
                results.append(result)
    finally:
        await source_runtime.aclose()

    passed = bool(results) and all(result.get("passed") is True for result in results)
    report = {
        "probe": "background_completion_request_boundary",
        "passed": passed,
        "cases": len(results),
        "results": results,
    }
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if passed else 1


def main() -> int:
    return asyncio.run(_run(_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
