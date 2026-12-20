"""Chat-domain exception types."""

from __future__ import annotations

from core.utils.errors import VBotError


class ChatError(VBotError):
    """Base error for chat domain failures."""


class ModelAccessError(ChatError):
    """A workspace Model cannot run on the requested Provider Accounts."""


class ChatMessageValidationError(ChatError):
    """Raised when a canonical chat message is invalid."""


class ChatSessionError(ChatError):
    """Raised when a chat session operation cannot be completed."""


class QueueItemSteeringError(ChatError):
    """A queued input cannot change while selected or being delivered."""


class QueueItemChangedError(ChatError):
    """Another edit replaced the text this editor started with."""


class CompactionUnavailableError(ChatError):
    """Raised when manual Compaction has no configured execution service."""


class ToolIterationLimitError(ChatError):
    """Raised when a chat run exceeds its configured tool-iteration limit."""
