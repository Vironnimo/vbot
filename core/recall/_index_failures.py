"""Classify indexing failures and bound the wait before retry."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Literal

from core.model_tasks import (
    EmbeddingConfigurationError,
    EmbeddingInputTooLongError,
    EmbeddingUnsupportedTargetError,
)
from core.providers.errors import ProviderAuthError, ProviderContextOverflowError

BACKOFF_INITIAL_S = 30.0
BACKOFF_MAX_S = 1800.0


_FailureKind = Literal["transient", "permanent", "configuration"]

# Stable failure codes with their short English explanation.
_MESSAGES = {
    "provider_unavailable": "The embedding provider is unreachable or failing temporarily.",
    "provider_rate_limited": "The embedding provider is limiting the request rate.",
    "provider_auth": "The embedding provider rejected the credentials.",
    "embedding_unusable": "The configured embedding model cannot be used.",
    "embedding_model_unavailable": "The embedding provider does not offer the configured model.",
    "embedding_failed": "The embedding provider returned an unusable response.",
    "provider_rejected": "The embedding provider rejected the texts.",
    "context_overflow": "The embedding model rejected texts longer than its input limit.",
    "index_unavailable": "The Passage index could not be read or written.",
    "space_unstable": "The embedding space kept changing during indexing.",
    "local_model_missing": "The local embedding model is not installed or not ready.",
    "local_engine_failed": "The local embedding engine failed.",
}


@dataclass(frozen=True)
class IndexFailure:
    """The last indexing failure: a stable code and a short English message."""

    code: str
    message: str

    @classmethod
    def of(cls, code: str) -> IndexFailure:
        return cls(code, _MESSAGES[code])


@dataclass(frozen=True)
class _Classified:
    kind: _FailureKind
    failure: IndexFailure
    retry_after: float | None = None

    def retry_delay(self, failures: int) -> float:
        # Bound the exponent too: a long outage must not overflow before min runs.
        doublings = min(failures - 1, math.ceil(math.log2(BACKOFF_MAX_S / BACKOFF_INITIAL_S)))
        backoff: float = min(BACKOFF_INITIAL_S * 2**doublings, BACKOFF_MAX_S)
        if self.retry_after is not None and self.retry_after > backoff:
            # A provider hint may lengthen the wait, but never past the backoff ceiling:
            # an unbounded hint ("Retry-After: inf") would stop the indexer for good.
            backoff = min(self.retry_after, BACKOFF_MAX_S)
        return backoff


class _HaltError(Exception):
    """Stop the pass; the classified failure decides the backoff and state."""

    def __init__(self, classified: _Classified) -> None:
        super().__init__(classified.failure.code)
        self.classified = classified


class _RestartError(Exception):
    """The binding, index generation or Session selection changed during the pass."""


def _classify(error: BaseException, *, local: bool = False) -> _Classified:
    """Sort an embedding failure into transient, permanent or configuration.

    A *local* embedding Model fails as not installed, as a text over its input
    limit, or as its engine failing; it has no provider to retry.
    """
    if local and isinstance(error, EmbeddingConfigurationError):
        return _Classified("configuration", IndexFailure.of("local_model_missing"))
    if isinstance(error, EmbeddingConfigurationError | EmbeddingUnsupportedTargetError):
        return _Classified("configuration", IndexFailure.of("embedding_unusable"))
    if local:
        if isinstance(error, EmbeddingInputTooLongError):
            return _Classified("permanent", IndexFailure.of("context_overflow"))
        return _Classified("configuration", IndexFailure.of("local_engine_failed"))
    cause = error.__cause__ if error.__cause__ is not None else error
    status = getattr(cause, "status_code", None)
    if isinstance(cause, ProviderAuthError) or status in (401, 403):
        return _Classified("configuration", IndexFailure.of("provider_auth"))
    if getattr(cause, "retryable", False):
        retry_after = getattr(cause, "retry_after", None)
        code = "provider_rate_limited" if status == 429 else "provider_unavailable"
        return _Classified(
            "transient",
            IndexFailure.of(code),
            retry_after=float(retry_after) if isinstance(retry_after, int | float) else None,
        )
    if (
        isinstance(error, EmbeddingInputTooLongError)
        or isinstance(cause, ProviderContextOverflowError)
        or (status in {None, 400, 422} and _is_context_overflow(error))
    ):
        return _Classified("permanent", IndexFailure.of("context_overflow"))
    if status in (400, 413, 422):
        return _Classified("permanent", IndexFailure.of("provider_rejected"))
    if status == 404:
        return _Classified("configuration", IndexFailure.of("embedding_model_unavailable"))
    return _Classified("configuration", IndexFailure.of("embedding_failed"))


def _is_context_overflow(error: BaseException) -> bool:
    """Recognize the older OpenRouter input-limit diagnostic without a structured error code."""
    return bool(
        re.search(
            r"this model's maximum context length is [0-9]+ tokens\.\s*\(parameter=input_tokens\)",
            str(error),
            re.IGNORECASE,
        )
    )
