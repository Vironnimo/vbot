"""Chat domain public API."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from core.chat._accessor_inputs import AccessorChatSubmission
    from core.chat._effort_epoch import EffortState
    from core.chat._external_run import ExternalRun
    from core.chat._message_history import (
        checkpoint_ordinal,
        compaction_projection_without_active_skills,
        effective_compaction_messages,
        has_unconsumed_skill_activation,
        latest_compaction_checkpoint,
        project_compaction_messages,
        reply_surface_from_note,
    )
    from core.chat._output_speed import output_measurements
    from core.chat._plan_followup import is_compaction_plan_note
    from core.chat._run_permissions import SessionPermissions, session_permissions
    from core.chat._run_state import (
        ChatLoopDependencies,
        RequestState,
        combine_tool_denials,
    )
    from core.chat.chat import (
        ChatLoop,
    )
    from core.chat.commands import (
        AgentArgument,
        CommandAccessorInput,
        CommandDispatcher,
        CommandExecutionContext,
        CommandFeedback,
        CommandNavigation,
        CommandOutcome,
        CommandResourceChange,
        CommandRun,
        CommandSpec,
        CommandUnavailability,
        ExtensionCommandContext,
        HandoffArgument,
        NewSessionCommandContext,
        NewSessionCommandResult,
        PreparedCommand,
        parse_agent_argument,
        parse_handoff_argument,
    )
    from core.chat.errors import (
        ChatError,
        ChatMessageValidationError,
        ChatSessionError,
        CompactionUnavailableError,
        ToolIterationLimitError,
    )
    from core.chat.messages import (
        INPUT_ORIGIN_LIVE_VOICE,
        INPUT_ORIGIN_SPEECH_TRANSCRIPTION,
        ChatMessage,
        InputOrigin,
        MessageSender,
        ReplySurface,
        ToolCall,
        ToolCallRejection,
        queue_content_is_editable,
    )
    from core.chat.model_resolution import (
        parse_bare_model,
    )
    from core.chat.usage import (
        aggregate_session_usage,
        latest_session_context_usage,
    )
    from core.chat.wire_shaping import note_request_messages, system_reminder_request_message
    from core.sessions import (
        ChatSession,
        ChatSessionManager,
    )


_EXPORT_MODULES = {
    "AccessorChatSubmission": "core.chat._accessor_inputs",
    "output_measurements": "core.chat._output_speed",
    "EffortState": "core.chat._effort_epoch",
    "note_request_messages": "core.chat.wire_shaping",
    "system_reminder_request_message": "core.chat.wire_shaping",
    "RequestState": "core.chat._run_state",
    "combine_tool_denials": "core.chat._run_state",
    "compaction_projection_without_active_skills": "core.chat._message_history",
    "effective_compaction_messages": "core.chat._message_history",
    "is_compaction_plan_note": "core.chat._plan_followup",
    "latest_compaction_checkpoint": "core.chat._message_history",
    "project_compaction_messages": "core.chat._message_history",
    "checkpoint_ordinal": "core.chat._message_history",
    "has_unconsumed_skill_activation": "core.chat._message_history",
    "reply_surface_from_note": "core.chat._message_history",
    "AgentArgument": "core.chat.commands",
    "ChatError": "core.chat.errors",
    "ChatLoop": "core.chat.chat",
    "ChatLoopDependencies": "core.chat._run_state",
    "ChatMessage": "core.chat.messages",
    "ChatMessageValidationError": "core.chat.errors",
    "ChatSession": "core.sessions",
    "ChatSessionError": "core.chat.errors",
    "ChatSessionManager": "core.sessions",
    "CompactionUnavailableError": "core.chat.errors",
    "CommandDispatcher": "core.chat.commands",
    "CommandAccessorInput": "core.chat.commands",
    "CommandExecutionContext": "core.chat.commands",
    "CommandFeedback": "core.chat.commands",
    "CommandNavigation": "core.chat.commands",
    "CommandOutcome": "core.chat.commands",
    "CommandResourceChange": "core.chat.commands",
    "CommandRun": "core.chat.commands",
    "CommandSpec": "core.chat.commands",
    "CommandUnavailability": "core.chat.commands",
    "ExtensionCommandContext": "core.chat.commands",
    "ExternalRun": "core.chat._external_run",
    "HandoffArgument": "core.chat.commands",
    "NewSessionCommandContext": "core.chat.commands",
    "NewSessionCommandResult": "core.chat.commands",
    "INPUT_ORIGIN_LIVE_VOICE": "core.chat.messages",
    "INPUT_ORIGIN_SPEECH_TRANSCRIPTION": "core.chat.messages",
    "InputOrigin": "core.chat.messages",
    "MessageSender": "core.chat.messages",
    "ReplySurface": "core.chat.messages",
    "PreparedCommand": "core.chat.commands",
    "parse_agent_argument": "core.chat.commands",
    "parse_bare_model": "core.chat.model_resolution",
    "parse_handoff_argument": "core.chat.commands",
    "queue_content_is_editable": "core.chat.messages",
    "ToolCall": "core.chat.messages",
    "ToolCallRejection": "core.chat.messages",
    "ToolIterationLimitError": "core.chat.errors",
    "aggregate_session_usage": "core.chat.usage",
    "latest_session_context_usage": "core.chat.usage",
    "SessionPermissions": "core.chat._run_permissions",
    "session_permissions": "core.chat._run_permissions",
}

__all__ = [
    "AccessorChatSubmission",
    "output_measurements",
    "EffortState",
    "note_request_messages",
    "system_reminder_request_message",
    "RequestState",
    "combine_tool_denials",
    "compaction_projection_without_active_skills",
    "effective_compaction_messages",
    "is_compaction_plan_note",
    "latest_compaction_checkpoint",
    "project_compaction_messages",
    "checkpoint_ordinal",
    "has_unconsumed_skill_activation",
    "reply_surface_from_note",
    "AgentArgument",
    "ChatError",
    "ChatLoop",
    "ChatLoopDependencies",
    "ChatMessage",
    "ChatMessageValidationError",
    "ChatSession",
    "ChatSessionError",
    "ChatSessionManager",
    "CompactionUnavailableError",
    "CommandDispatcher",
    "CommandAccessorInput",
    "CommandExecutionContext",
    "CommandFeedback",
    "CommandNavigation",
    "CommandOutcome",
    "CommandResourceChange",
    "CommandRun",
    "CommandSpec",
    "CommandUnavailability",
    "ExtensionCommandContext",
    "ExternalRun",
    "HandoffArgument",
    "NewSessionCommandContext",
    "NewSessionCommandResult",
    "INPUT_ORIGIN_LIVE_VOICE",
    "INPUT_ORIGIN_SPEECH_TRANSCRIPTION",
    "InputOrigin",
    "MessageSender",
    "ReplySurface",
    "PreparedCommand",
    "parse_agent_argument",
    "parse_bare_model",
    "parse_handoff_argument",
    "queue_content_is_editable",
    "ToolCall",
    "ToolCallRejection",
    "ToolIterationLimitError",
    "aggregate_session_usage",
    "latest_session_context_usage",
    "SessionPermissions",
    "session_permissions",
]


def __getattr__(name: str) -> Any:
    try:
        module_name = _EXPORT_MODULES[name]
    except KeyError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc

    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value
