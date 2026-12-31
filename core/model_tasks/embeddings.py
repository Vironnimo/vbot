"""Provider-neutral embedding execution service.

``EmbeddingService`` is the public surface used by Recall and any other
domain that needs vectors. It resolves the configured ``text_embedding``
binding through :class:`core.model_tasks.TaskModelService`, merges stored
options over the backend schema defaults, shapes the texts for their purpose
with the Model family's profile, and routes provider targets to
:class:`ProviderEmbeddingClient` and ``local/...`` targets to the
:class:`~core.model_tasks.embeddings_local.LocalEmbeddingExecutor`.

Without a local executor (or for an unknown local Model) a local target
raises :class:`EmbeddingUnsupportedTargetError`; a local Model that is not
installed raises :class:`EmbeddingConfigurationError`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from core.model_tasks.constants import TASK_TEXT_EMBEDDING
from core.model_tasks.embedding_profiles import (
    EMBEDDING_PURPOSES,
    EmbeddingPurpose,
    embedding_profile,
)
from core.model_tasks.embeddings_local import (
    LocalEmbeddingError,
    LocalEmbeddingExecutor,
    LocalEmbeddingInputTooLongError,
    LocalEmbeddingSetup,
    LocalEmbeddingUnavailableError,
)
from core.model_tasks.embeddings_providers import (
    EmbeddingEncodingPreference,
    EmbeddingUsage,
    ProviderEmbeddingClient,
)
from core.model_tasks.model_tasks import TaskModelTargetRef, public_provider_target_id
from core.model_tasks.task_execution import TaskBindingResolver, TaskUsage
from core.providers.errors import (
    NetworkError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)
from core.providers.task_client import TaskClientRuntime, TaskRequestRoute
from core.secrets.agent_secrets import EMPTY_MASKER, SecretMasker
from core.usage import UsageRecorder
from core.utils.errors import ConfigError, VBotError
from core.utils.errors import EmbeddingError as _BaseEmbeddingError
from core.utils.logging import get_logger

JsonObject = dict[str, Any]
_LOGGER = get_logger("embeddings")
_EMBEDDING_SPACE_CONTRACT_VERSION = 1


class EmbeddingError(_BaseEmbeddingError):
    """Base class for expected embedding errors."""


class EmbeddingConfigurationError(EmbeddingError):
    """Raised when embedding execution is not configured."""


class EmbeddingUnsupportedTargetError(EmbeddingError):
    """Raised when a configured embedding target has no execution adapter."""


class EmbeddingExecutionError(EmbeddingError):
    """Raised when a provider embedding request fails."""

    request_route: TaskRequestRoute | None = None


class EmbeddingInputTooLongError(EmbeddingExecutionError):
    """One text exceeds the configured Model's input limit; nothing was embedded."""


@dataclass(frozen=True)
class EmbeddingSpaceIdentity:
    """Stable identity for one configured embedding execution space.

    ``local`` marks a Model that runs on this machine (``provider_id`` is then
    ``"local"`` and ``model_id`` the local Model id); it costs nothing.
    """

    provider_id: str
    model_id: str
    fingerprint: str
    local: bool = False


@dataclass(frozen=True)
class EmbeddingResult:
    """Normalized embedding response.

    Attributes:
        vectors: One vector per input, in input order.
        model_id: Configured model id requested by the binding.
        provider_id: Provider id from the resolved binding — the
            recall store pins ``(provider_id, model_id, dimension)``
            together so a binding switch triggers a rebuild.
        dimension: ``len(vectors[0])`` when at least one vector was
            returned. ``0`` when *vectors* is empty (the runtime never
            produces an empty batch, but we keep the field valid for
            defensiveness).
        space_fingerprint: Stable identity of the target, Connection/Account,
            effective options, and embedding wire contract used for the call.
        response_model_id: Actual model id reported by the provider response.
            Falls back to the configured model when the compatible provider
            omits response metadata.
        usage: Normalized token/cost telemetry for the successful provider
            request(s). Report counters preserve whether a value was supplied.
    """

    vectors: tuple[list[float], ...]
    model_id: str
    provider_id: str
    dimension: int
    space_fingerprint: str = ""
    response_model_id: str = ""
    usage: EmbeddingUsage = field(default_factory=EmbeddingUsage)
    request_route: TaskRequestRoute | None = None

    @property
    def actual_model_id(self) -> str:
        """Provider-reported model id, or the configured id when omitted."""

        return self.response_model_id or self.model_id


@dataclass
class _EmbeddingAvailability:
    """Transport outage of the active remote binding, shared by indexing and searches."""

    space: str
    route: TaskRequestRoute
    encoding: EmbeddingEncodingPreference = field(default_factory=EmbeddingEncodingPreference)
    failures: int = 0
    revision: int = 0
    retry_at: float = 0
    probing: bool = False
    status: int | None = None

    def begin(self) -> None:
        if not self.failures:
            return
        remaining = self.retry_at - monotonic()
        if remaining > 0 or self.probing:
            cause = ProviderError("Embedding provider temporarily unavailable", retryable=True)
            cause.status_code = self.status
            cause.retry_after = max(0, remaining)
            raise EmbeddingExecutionError(str(cause)) from cause
        self.probing = True

    def failed(self, error: VBotError) -> None:
        status = getattr(error, "status_code", None)
        if not isinstance(
            error, (NetworkError, ProviderRateLimitError, ProviderTimeoutError)
        ) and not (
            isinstance(error, ProviderError)
            and error.retryable
            and (
                (status is not None and (status == 429 or 500 <= status <= 599))
                or (status is None and error.retry_after is not None and error.retry_after > 0)
            )
        ):
            return
        # Concurrent requests admitted before the first refusal share one outage.
        self.revision += 1
        now = monotonic()
        if now >= self.retry_at:
            self.failures += 1
        backoff = min(30 * 2 ** min(self.failures - 1, 6), 1800)
        delay = max(backoff, getattr(error, "retry_after", None) or 0)
        self.retry_at = max(self.retry_at, now + delay)
        self.status = 429 if isinstance(error, ProviderRateLimitError) else status


class EmbeddingService:
    """Execute text embeddings through the configured task-model binding."""

    def __init__(
        self,
        model_tasks: Any,
        runtime: TaskClientRuntime,
        *,
        usage_recorder: UsageRecorder | None = None,
        local_executor: LocalEmbeddingExecutor | None = None,
        secret_masker: Callable[[], SecretMasker] = lambda: EMPTY_MASKER,
    ) -> None:
        self._runtime = runtime
        self._usage_recorder = usage_recorder
        self._local = local_executor
        self._secret_masker = secret_masker
        self._availability: _EmbeddingAvailability | None = None
        self._request_id = 0
        self._availability_request_id = 0
        self._resolver = TaskBindingResolver(
            model_tasks, configuration_error=EmbeddingConfigurationError
        )

    def _remember_availability(
        self, request_id: int, availability: _EmbeddingAvailability | None
    ) -> None:
        # Binding and client preparation can finish out of order. A late setup
        # for an old route must not evict a newer route's outage or encoding.
        if request_id > self._availability_request_id:
            self._availability_request_id = request_id
            self._availability = availability

    async def embed(
        self,
        texts: list[str],
        *,
        purpose: EmbeddingPurpose | None = None,
    ) -> EmbeddingResult:
        """Embed a batch of texts using the configured binding.

        *purpose* selects the Model family's query or document handling
        (``input_type`` field or text prefix, see
        :mod:`core.model_tasks.embedding_profiles`). An omitted purpose uses
        the family default where its API requires one. Prefixes exist only on the wire,
        never in the caller's text.

        Raises:
            EmbeddingConfigurationError: No ``text_embedding`` binding
                is configured, the target is malformed, the input
                list is empty, or the local Model is not installed.
            EmbeddingUnsupportedTargetError: The configured local target
                has no local engine.
            EmbeddingInputTooLongError: A text exceeds the local Model's
                input limit; no text was embedded.
            EmbeddingExecutionError: The request failed for any other
                reason (network, auth, schema, local engine failure).
        """

        if not isinstance(texts, list) or not texts:
            raise EmbeddingConfigurationError("Embedding input must be a non-empty list of strings")
        for index, text in enumerate(texts):
            if not isinstance(text, str):
                raise EmbeddingConfigurationError(
                    f"Embedding input at index {index} is not a string"
                )
        if purpose is not None and purpose not in EMBEDDING_PURPOSES:
            raise EmbeddingConfigurationError(f"Unsupported embedding purpose: {purpose}")

        self._request_id += 1
        request_id = self._request_id
        _binding, options, target_ref = await self._resolver.resolve_async(TASK_TEXT_EMBEDDING)
        masker = self._secret_masker()
        texts = [masker.mask(text) for text in texts]

        if target_ref.kind == "local":
            self._remember_availability(request_id, None)
            return await self._embed_local(texts, purpose, options, target_ref)

        identity = self._space_identity(target_ref, options)
        request = embedding_profile(target_ref.model_id).request(texts, purpose)
        availability: _EmbeddingAvailability | None = None
        route: TaskRequestRoute | None = None
        probing = False
        revision = 0
        try:
            try:
                provider_client = await ProviderEmbeddingClient.from_runtime_async(
                    self._runtime,
                    target_ref,
                    usage_observer=TaskUsage(self._usage_recorder, TASK_TEXT_EMBEDDING, target_ref),
                )
            except (ConfigError, KeyError) as exc:
                # Settings can change after binding validation and before the
                # factory resolves the Provider, Connection and credentials.
                raise EmbeddingConfigurationError(str(exc)) from exc
            route = provider_client.request_route
            availability = self._availability
            if availability is None or (availability.space, availability.route) != (
                identity.fingerprint,
                route,
            ):
                availability = _EmbeddingAvailability(identity.fingerprint, route)
            self._remember_availability(request_id, availability)
            availability.begin()
            probing = availability.probing
            revision = availability.revision
            response = await provider_client.embed(
                request.inputs,
                options=options,
                input_type=request.input_type,
                encoding_preference=availability.encoding,
            )
        except EmbeddingError:
            raise
        except VBotError as exc:
            if availability is not None:
                availability.failed(exc)
            # ProviderError / NetworkError / ProviderAuthError / …
            # are expected provider failures and surface as execution failures.
            _LOGGER.warning(
                "Embedding request failed for provider=%s model=%s: %s",
                target_ref.provider_id,
                target_ref.model_id,
                exc,
            )
            failure = EmbeddingExecutionError(str(exc))
            failure.request_route = route
            raise failure from exc
        except Exception as exc:
            _LOGGER.error(
                "Embedding request raised unexpected error for provider=%s model=%s",
                target_ref.provider_id,
                target_ref.model_id,
                exc_info=True,
            )
            raise EmbeddingExecutionError(str(exc)) from exc
        finally:
            if probing and availability is not None:
                availability.probing = False
        if not response.vectors:
            raise EmbeddingExecutionError(
                f"Embedding provider returned no vectors for model {target_ref.model_id}"
            )

        # An earlier accepted request can finish after a newer throttling response.
        if probing and availability is not None and revision == availability.revision:
            availability.failures = 0
            availability.retry_at = 0
        dimension = len(response.vectors[0])
        return EmbeddingResult(
            vectors=response.vectors,
            model_id=target_ref.model_id,
            provider_id=target_ref.provider_id,
            dimension=dimension,
            space_fingerprint=identity.fingerprint,
            response_model_id=response.model_id or target_ref.model_id,
            usage=response.usage,
            request_route=route,
        )

    def resolve_space(self) -> EmbeddingSpaceIdentity:
        """Return the full configured embedding-space identity without executing it.

        The fingerprint covers the normalized target (including connection and
        account), the effective options after schema defaults, the Model
        family's purpose handling with its profile contract version, and this
        wire contract version. Recall uses it to reject vectors produced by any
        materially different execution configuration, even when provider and
        model ids stay unchanged.
        """

        _binding, options, target_ref = self._resolver.resolve(TASK_TEXT_EMBEDDING)
        if target_ref.kind == "local":
            return self._local_space_identity(target_ref)
        return self._space_identity(target_ref, options)

    def document_batch_route(self) -> TaskRequestRoute | None:
        """Resolve the current target without an HTTP request before reusing a batch hint."""
        with suppress(KeyError, VBotError):
            _binding, _options, target = self._resolver.resolve(TASK_TEXT_EMBEDDING)
            if target.kind != "local":
                return ProviderEmbeddingClient.from_runtime(self._runtime, target).request_route
        return None

    def document_batch_size(self) -> int | None:
        """Texts per document request the configured target handles well.

        A local engine computes on this machine and yields to queries between
        texts, so callers keep its batches small; ``None`` means no preference.
        """

        with suppress(EmbeddingError):
            _binding, _options, target_ref = self._resolver.resolve(TASK_TEXT_EMBEDDING)
            if target_ref.kind == "local" and self._local is not None:
                with suppress(LocalEmbeddingError):
                    return self._local.document_batch_size(target_ref.local_id)
        return None

    async def _embed_local(
        self,
        texts: list[str],
        purpose: EmbeddingPurpose | None,
        options: JsonObject,
        target_ref: Any,
    ) -> EmbeddingResult:
        local = self._local_engine(target_ref)
        identity = self._local_space_identity(target_ref)
        # The prefix is part of the embedded text and of the space identity;
        # the engine embeds exactly what it receives.
        request = embedding_profile(target_ref.local_id).request(texts, purpose)
        try:
            await local.check_available(target_ref.local_id)
            usage = TaskUsage(self._usage_recorder, TASK_TEXT_EMBEDDING, target_ref)
            async with usage.attempt() as call_id:
                output = await local.embed(
                    target_ref.local_id, request.inputs, query=purpose == "query", options=options
                )
                tokens = sum(output.tokens)
                reported = EmbeddingUsage(
                    requests=1,
                    token_reports=1,
                    cost_reports=1,
                    input_tokens=tokens,
                    total_tokens=tokens,
                    cost=0.0,
                    input_token_reports=1,
                )
                await usage.update(
                    call_id, {"input_tokens": tokens, "output_tokens": 0, "reported_cost_usd": 0.0}
                )
        except LocalEmbeddingUnavailableError as exc:
            raise EmbeddingConfigurationError(str(exc)) from exc
        except LocalEmbeddingInputTooLongError as exc:
            raise EmbeddingInputTooLongError(str(exc)) from exc
        except LocalEmbeddingError as exc:
            raise EmbeddingExecutionError(str(exc)) from exc
        return EmbeddingResult(
            vectors=output.vectors,
            model_id=target_ref.local_id,
            provider_id="local",
            dimension=len(output.vectors[0]),
            space_fingerprint=identity.fingerprint,
            response_model_id=target_ref.local_id,
            usage=reported,
        )

    def _local_engine(self, target_ref: Any) -> LocalEmbeddingExecutor:
        local = self._local
        if local is None:
            raise EmbeddingUnsupportedTargetError(
                f"No local embedding engine is available for {target_ref.target}"
            )
        try:
            local.model(target_ref.local_id)
        except LocalEmbeddingError as exc:
            raise EmbeddingUnsupportedTargetError(str(exc)) from exc
        return local

    def _local_space_identity(self, target_ref: Any) -> EmbeddingSpaceIdentity:
        """Pinned repository, revision, graph and prompt contract; never runtime options."""
        model = self._local_engine(target_ref).model(target_ref.local_id)
        encoded = json.dumps(
            {
                "contract_version": _EMBEDDING_SPACE_CONTRACT_VERSION,
                "target": target_ref.target,
                "engine": model.identity(),
                "profile": embedding_profile(target_ref.local_id).space_identity(),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return EmbeddingSpaceIdentity(
            provider_id="local",
            model_id=target_ref.local_id,
            fingerprint=hashlib.sha256(encoded).hexdigest(),
            local=True,
        )

    # -- Local engine management (installation, memory) ---------------------------

    def local_setup_for(self, target: str) -> LocalEmbeddingSetup:
        """The installation of one local embedding target; ``ValueError`` when unknown."""
        if self._local is None:
            raise ValueError("Unknown local embedding target")
        return self._local.setup_for(target)

    def local_memory_status(self) -> dict[str, Any]:
        return self._local.memory_status() if self._local is not None else {"models": []}

    def local_activities(self) -> list[dict[str, Any]]:
        return self._local.activities() if self._local is not None else []

    async def unload_local(self, target: str) -> dict[str, Any]:
        if self._local is None:
            raise ValueError("Unknown local embedding target")
        return await self._local.release_memory(target)

    def add_local_ready_listener(self, listener: Callable[[str], None]) -> None:
        """Call *listener* with the target id whenever a local Model finishes installing."""
        if self._local is not None:
            self._local.add_ready_listener(listener)

    def close(self) -> None:
        if self._local is not None:
            self._local.close()

    async def aclose(self) -> None:
        if self._local is not None:
            await self._local.aclose()

    @staticmethod
    def _space_identity(
        target_ref: TaskModelTargetRef, options: JsonObject
    ) -> EmbeddingSpaceIdentity:
        # Keep the common persisted spelling stable while making equivalent
        # Connection spellings share one space. An explicit Account remains
        # distinct from deferred Account selection, including "default".
        target = public_provider_target_id(
            target_ref.provider_id, target_ref.model_id, target_ref.local_connection_id
        )
        if target_ref.account_id:
            target = f"{target}:{target_ref.account_id}"
        try:
            encoded = json.dumps(
                {
                    "contract_version": _EMBEDDING_SPACE_CONTRACT_VERSION,
                    "target": target,
                    "options": options,
                    "profile": embedding_profile(target_ref.model_id).space_identity(),
                },
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, ValueError) as error:
            raise EmbeddingConfigurationError(
                f"Embedding options cannot form a stable execution identity: {error}"
            ) from error
        return EmbeddingSpaceIdentity(
            provider_id=target_ref.provider_id,
            model_id=target_ref.model_id,
            fingerprint=hashlib.sha256(encoded).hexdigest(),
        )
