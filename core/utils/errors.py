"""vBot exception hierarchy.

Base classes for all vBot-specific errors.
"""

from typing import Any, ClassVar, Literal, Self

# Why a Model attempt failed, as the Usage ledger persists it (``usage.md`` ->
# Failures). A stable Generation 1 vocabulary: add values, never rename them.
type FailureClass = Literal[
    "rate_limit",
    "usage_limit",
    "auth",
    "timeout",
    "limit",
    "network",
    "server",
    "rejected",
    "refused",
    "incomplete",
    "outcome_unknown",
    "provider",
    "internal",
]


class VBotError(Exception):
    """Base exception for vBot errors, including shared retry-attempt metadata.

    ``failure_class`` names the failure an error stands for when it ends a
    Model attempt; ``None`` leaves the classification to its cause or HTTP
    status.
    """

    attempts_made: int | None = None
    failure_class: ClassVar[FailureClass | None] = None


class ConfigError(VBotError):
    """Configuration-related errors.

    Raised for missing keys, invalid values, malformed config files,
    or any other configuration problem.
    """


class StorageError(VBotError):
    """Raised for invalid storage data or unsafe storage paths.

    Lives here (not in ``core/storage/``) because the settings domain's
    section normalizers raise it too; a storage-package home would force
    a settings -> storage import cycle. ``core.storage.errors`` re-exports
    it as the storage domain's canonical error.
    """


class ProviderError(VBotError):
    """Provider / API errors.

    Base class for all provider-related exceptions.  Carries a ``retryable``
    flag that the retry utility checks to decide whether to re-attempt the
    call.

    Subclasses like ``ProviderAuthError`` hard-code ``retryable`` to a fixed
    value; callers should not override it.

    ``retry_after`` carries the server-requested minimum wait before the next
    attempt, in seconds, when the response included a ``Retry-After`` (or
    ``retry-after-ms``) header on a retryable status. ``None`` means the
    response gave no such hint. ``retry_async`` honors it as a floor over its
    own exponential backoff.

    ``status_code`` carries the HTTP status that produced the error when one
    exists (the shared HTTP-status classifier sets it; in-band stream errors
    have none). Consumers such as the model-fallback chain use it to recognize
    model-scoped failures (404) without parsing message text.

    ``public_error_kind`` is an optional stable code for Accessors to localize
    and present recovery actions. ``fallback_scope`` can identify a failure
    as scoped to a Model route, a Connection or the request itself when the
    status is ambiguous. Request failures preclude fallback to another route.
    """

    retryable: bool
    retry_after: float | None = None
    status_code: int | None = None
    # Normalized measurements from a failed buffered response. Streaming
    # failures report their consumption through Usage deltas instead.
    failure_usage: dict[str, Any] | None = None
    public_error_kind: str | None = None
    fallback_scope: Literal["route", "connection", "request"] | None = None
    _in_band_request_rejection: bool = False
    _in_band_rejected_parameter: str | None = None

    def __init__(self, message: str = "", retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class TaskError(VBotError):
    """Common base for expected task-model execution errors.

    The specialized task domains (speech, image, embeddings) mirror the
    same error family: configuration missing, target unsupported, or
    provider execution failed. Their domain bases (``SpeechError``,
    ``ImageError``, ``EmbeddingError``) derive from this class so
    callers can treat "a task-model execution failed" uniformly without
    importing every domain.
    """

    retryable = False

    @classmethod
    def from_provider(cls, error: VBotError, *, message: str | None = None) -> Self:
        """Translate a Provider failure and its retryability into this task domain."""
        failure = cls(str(error) if message is None else message)
        failure.retryable = bool(getattr(error, "retryable", False))
        return failure


class EmbeddingError(TaskError):
    """Base class for expected embedding errors.

    Embedding execution sits between :class:`ImageError`-style provider
    isolation and :class:`core.model_tasks.TaskModelError` binding
    resolution: the binding lookup may be unconfigured, the parsed
    target may be local-only, or the provider request may fail. The
    :class:`EmbeddingService` raises domain-specific subclasses so
    callers (the recall backend, settings RPC, future tooling) can map
    them to the right error category without re-parsing the message.
    """
