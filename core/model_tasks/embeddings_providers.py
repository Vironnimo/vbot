"""Provider HTTP client for the `text_embedding` task-model binding.

OpenAI-compatible embeddings POST ``<base>/embeddings`` with an array of
strings and return ``data[].embedding`` as numeric arrays or Base64 float32
vectors. The client preserves input order using the complete ``index`` mapping
when supplied. OpenAI Platform and OpenRouter request Base64 to reduce transfer.

Google's own Gemini API (Provider ``google``) has a native route instead:
``POST <base>/models/{model}:batchEmbedContents`` with one request per text,
answered by ``embeddings[].values`` in request order (see
:meth:`ProviderEmbeddingClient.embed`).

Mirrors :mod:`core.model_tasks.image_providers` and
:mod:`core.model_tasks.speech_providers`: all three share the request
plumbing (target resolution, auth headers, POST/classify/parse cycle,
retry policy) through
:class:`core.providers.task_client.ProviderTaskClient`; this module
owns only the embeddings payload shape and response parsing.
"""

from __future__ import annotations

import base64
import json
import math
import re
import struct
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from time import monotonic
from typing import Any, Literal, cast, override
from urllib.parse import quote

import httpx

from core.model_tasks.options import (
    TaskModelOptionValidationError,
    validate_text_embedding_options,
)
from core.providers.errors import (
    ProviderError,
    classify_in_band_provider_error,
    provider_rejection_message,
)
from core.providers.task_client import (
    ProviderTaskClient,
    StatusClassifier,
    TaskRequestRoute,
    merge_extra_options,
)
from core.usage import request_token_count

JsonObject = dict[str, Any]
EMBEDDINGS_ENDPOINT = "/embeddings"
DEFAULT_EMBEDDING_TIMEOUT = 60.0
type _EmbeddingEncoding = Literal["base64", "float"] | None
_BASE64_CONNECTIONS = frozenset({("openai", "api-key"), ("openrouter", "api-key")})

# Google's batchEmbedContents refuses more than 100 requests ("at most 100
# requests can be in one batch", HTTP 400, live 2026-11-17).
GOOGLE_EMBEDDING_BATCH_LIMIT = 100
# The profile's purpose values (OpenRouter's ``input_type``) as Google task types.
_GOOGLE_TASK_TYPES = {
    "search_query": "RETRIEVAL_QUERY",
    "search_document": "RETRIEVAL_DOCUMENT",
}


@dataclass(frozen=True)
class EmbeddingUsage:
    """Normalized usage reported by one or more embedding requests.

    Report counters distinguish a real zero from unavailable telemetry. This
    matters when Recall combines several provider calls after batching: summing
    the known values is useful, but it must stay visible when one provider
    response omitted token or cost data.
    """

    requests: int = 0
    token_reports: int = 0
    cost_reports: int = 0
    input_tokens: int = 0
    total_tokens: int = 0
    cost: float = 0.0
    input_token_reports: int = 0

    def combined(self, other: EmbeddingUsage) -> EmbeddingUsage:
        """Return the additive aggregate of two normalized usage records."""

        return EmbeddingUsage(
            requests=self.requests + other.requests,
            token_reports=self.token_reports + other.token_reports,
            cost_reports=self.cost_reports + other.cost_reports,
            input_tokens=self.input_tokens + other.input_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
            cost=math.fsum((self.cost, other.cost)),
            input_token_reports=self.input_token_reports + other.input_token_reports,
        )


@dataclass(frozen=True)
class ProviderEmbeddingResponse:
    """Validated embedding vectors plus provider response metadata."""

    vectors: tuple[list[float], ...]
    model_id: str | None
    usage: EmbeddingUsage


@dataclass
class EmbeddingEncodingPreference:
    """A fallback encoding accepted by the current authenticated Model route."""

    route: TaskRequestRoute | None = None
    expires: float = 0
    encoding: _EmbeddingEncoding = None


_ENCODING_REJECTION = re.compile(
    r"""(?:unknown|unsupported|unrecognized|unexpected|extra|unrecognised)\s+"""
    r"""(?:request\s+)?(?:parameter|field|argument|key)\s*[:=]?\s*['"`]?encoding_format\b"""
    r"""|\bencoding_format\b['"`]?\s+(?:parameter\s+)?(?:is\s+)?"""
    r"""(?:not supported|unsupported|not allowed|not permitted)""",
    re.IGNORECASE,
)
_BASE64_REJECTION = re.compile(
    r"""\bencoding_format\b.{0,64}\b(?:must be|only supports?|supports? only|expected)\b"""
    r""".{0,32}\bfloat\b|\b(?:unsupported|invalid) (?:encoding(?: format)?|encoding_format)"""
    r"""[ :=]+['"`]?base64\b|\bbase64\b['"`]? (?:is )?(?:not supported|unsupported)\b""",
    re.IGNORECASE,
)
# Unlike "base64", a bare "float" refusal could concern another input field.
_FLOAT_REJECTION = re.compile(
    r"\bencoding_format\b.{0,64}\b(?:must be|only supports?|supports? only|expected|requires?)\b"
    r""".{0,32}\bbase64\b|\b(?:unsupported|invalid) (?:encoding(?: format)?|encoding_format)"""
    r"""[ :=]+['"`]?float\b""",
    re.IGNORECASE,
)
_BASE64_REQUIRED = re.compile(
    r"""\b(?:must be|only supports?|supports? only|expected|requires?)\s*[:=]?\s*['"`]?base64\b""",
    re.IGNORECASE,
)


def _rejects_encoding_format(error: ProviderError, *, encoding: _EmbeddingEncoding) -> bool:
    if error.status_code not in (400, 415, 422) and not error._in_band_request_rejection:
        return False
    if error._in_band_rejected_parameter is not None:
        return error._in_band_rejected_parameter == "encoding_format"
    message = str(error)
    # HTTP refusals include the structured error in the status detail.
    # A field can be rejected for being absent as well as for its value.
    try:
        body, _ = json.JSONDecoder().raw_decode(message[message.index("{") :])
    except ValueError, RecursionError:
        body = None
    item = body.get("error") if isinstance(body, dict) else None
    parameter = item.get("param") if isinstance(item, dict) else None
    if isinstance(parameter, str) and parameter:
        return parameter == "encoding_format"
    omitted = encoding is None
    if omitted:
        if re.search(
            r"""(?:missing|required) (?:parameter|field)[: ]+['"`]?encoding_format\b"""
            r"""|\bencoding_format\b['"`]? (?:is )?required""",
            message,
            re.IGNORECASE,
        ):
            return True
    elif (
        _ENCODING_REJECTION.search(message)
        or (encoding == "base64" and _BASE64_REJECTION.search(message))
        or (encoding == "float" and _FLOAT_REJECTION.search(message))
    ):
        return True
    # FastAPI/Pydantic reports the field path and reason in one validation entry.
    errors = body.get("detail") if isinstance(body, dict) else None
    permitted_types = ("missing",) if omitted else ("extra_forbidden", "literal_error", "enum")
    return isinstance(errors, list) and any(
        isinstance(entry, dict)
        and entry.get("type") in permitted_types
        and entry.get("loc") in (["body", "encoding_format"], ["encoding_format"])
        for entry in errors
    )


class ProviderEmbeddingClient(ProviderTaskClient):
    """Embedding HTTP client bound to one target.

    OpenAI-compatible ``/embeddings`` for every Provider except Google, whose
    native ``batchEmbedContents`` route the client speaks instead.
    """

    EXTRA_RETRYABLE_STATUS_CODES = frozenset({529})

    async def embed(
        self,
        inputs: list[str],
        *,
        options: JsonObject,
        input_type: str | None = None,
        encoding_preference: EmbeddingEncodingPreference | None = None,
    ) -> ProviderEmbeddingResponse:
        """Call the provider's OpenAI-compatible ``/embeddings`` endpoint.

        *inputs* is forwarded verbatim as the ``input`` array — the
        wire contract accepts a single string or an array, and we always
        pass an array so callers can batch. *options* is the merged
        task-model options dict; ``dimensions`` is forwarded when set as
        a positive integer, and the ``extra_options`` escape hatch may
        add provider-specific fields but cannot override authored wire
        fields. *input_type* is sent only when given; the Model family's
        profile decides it (:mod:`core.model_tasks.embedding_profiles`).
        """

        if self._provider.adapter == "google":
            return await self._embed_google(inputs, options, input_type)
        payload = _build_embeddings_payload(
            self._model_id,
            inputs,
            options,
            input_type=input_type,
        )
        route = self.request_route
        default_encoding: _EmbeddingEncoding = (
            "base64" if (self._provider.id, self._connection.id) in _BASE64_CONNECTIONS else "float"
        )
        initial_encoding = default_encoding
        if (
            encoding_preference is not None
            and encoding_preference.route == route
            and encoding_preference.expires > monotonic()
        ):
            initial_encoding = encoding_preference.encoding

        async def send() -> ProviderEmbeddingResponse:
            return await self.post_and_parse(
                EMBEDDINGS_ENDPOINT,
                timeout=DEFAULT_EMBEDDING_TIMEOUT,
                parse_json=partial(
                    _parse_embeddings_response,
                    expected_count=len(inputs),
                    expected_dimension=payload.get("dimensions"),
                ),
                json=payload,
            )

        # A remembered fallback can become stale when the upstream route
        # changes. Resume the normal order, skipping every tried format.
        choices: tuple[_EmbeddingEncoding, ...] = (
            initial_encoding,
            default_encoding,
            "float",
            None,
        )
        remaining = list(dict.fromkeys(choices))
        attempted: set[_EmbeddingEncoding] = set()
        while True:
            encoding = remaining.pop(0)
            attempted.add(encoding)
            if encoding is None:
                payload.pop("encoding_format", None)
            else:
                payload["encoding_format"] = encoding
            try:
                result = await send()
                break
            except ProviderError as error:
                if not _rejects_encoding_format(error, encoding=encoding):
                    raise
                # Even a float-default route can explicitly require Base64.
                if "base64" not in attempted and _BASE64_REQUIRED.search(
                    provider_rejection_message(str(error))
                ):
                    if "base64" in remaining:
                        remaining.remove("base64")
                    remaining.insert(0, "base64")
                if not remaining:
                    raise
        if encoding_preference is not None and encoding != initial_encoding:
            encoding_preference.route = None if encoding == default_encoding else route
            encoding_preference.encoding = encoding
            encoding_preference.expires = monotonic() + 24 * 60 * 60
        return result

    async def _embed_google(
        self,
        inputs: list[str],
        options: JsonObject,
        input_type: str | None,
    ) -> ProviderEmbeddingResponse:
        """Embed through Google's native ``batchEmbedContents``.

        Texts beyond Google's batch limit go out as consecutive requests, each
        with its own attempt Usage; their vectors keep input order.
        """

        endpoint = f"/models/{quote(self._model_id, safe='')}:batchEmbedContents"
        vectors: list[list[float]] = []
        usage = EmbeddingUsage()
        for start in range(0, len(inputs), GOOGLE_EMBEDDING_BATCH_LIMIT):
            chunk = inputs[start : start + GOOGLE_EMBEDDING_BATCH_LIMIT]
            payload = _build_google_payload(self._model_id, chunk, options, input_type=input_type)
            response = await self.post_and_parse(
                endpoint,
                timeout=DEFAULT_EMBEDDING_TIMEOUT,
                parse_json=partial(
                    _parse_google_response,
                    classify_status=self._classify_status,
                    expected_count=len(chunk),
                    expected_dimension=options.get("dimensions"),
                ),
                json=payload,
            )
            if vectors and len(response.vectors[0]) != len(vectors[0]):
                raise ProviderError(
                    "Embeddings response vectors have inconsistent dimensions",
                    retryable=False,
                )
            vectors.extend(response.vectors)
            usage = usage.combined(response.usage)
        return ProviderEmbeddingResponse(vectors=tuple(vectors), model_id=None, usage=usage)

    @override
    def _observe_json_response_usage(self, payload: Any) -> Mapping[str, Any] | None:
        if self._provider.adapter != "google":
            return super()._observe_json_response_usage(payload)
        metadata = payload.get("usageMetadata") if isinstance(payload, Mapping) else None
        tokens = metadata.get("promptTokenCount") if isinstance(metadata, Mapping) else None
        return {"input_tokens": tokens} if request_token_count(tokens) is not None else None


def _build_embeddings_payload(
    model_id: str,
    inputs: list[str],
    options: JsonObject,
    *,
    input_type: str | None = None,
) -> JsonObject:
    """Build the OpenAI-compatible ``/embeddings`` request payload.

    ``input`` is always an array — a single-element array is the
    OpenAI-compatible way to request one embedding. The client selects
    ``encoding_format`` for this route. ``dimensions`` is forwarded only when it carries
    a real value (Matryoshka models use it to truncate the embedding
    length; an absent/``None`` schema default is dropped so non-Matryoshka
    models never see the field).
    """

    payload: JsonObject = {
        "model": model_id,
        "input": list(inputs),
        "encoding_format": "float",
    }
    try:
        validate_text_embedding_options(options)
    except TaskModelOptionValidationError as error:
        raise ProviderError(str(error), retryable=False) from error
    dimensions = options.get("dimensions")
    if isinstance(dimensions, int) and not isinstance(dimensions, bool):
        payload["dimensions"] = dimensions
    merge_extra_options(payload, options)
    if input_type is not None:
        payload["input_type"] = input_type
    return payload


def _build_google_payload(
    model_id: str,
    inputs: list[str],
    options: JsonObject,
    *,
    input_type: str | None = None,
) -> JsonObject:
    """Build Google's ``batchEmbedContents`` body: one request per text.

    The profile's purpose arrives as *input_type* and becomes Google's
    ``taskType``; ``dimensions`` becomes ``outputDimensionality``. Both are
    top-level request fields, which every Gemini embedding Model honors in a
    batch (``gemini-embedding-001`` ignored them inside ``embedContentConfig``,
    live 2026-11-17). ``autoTruncate: false`` makes an over-long text fail
    instead of being embedded truncated; ``gemini-embedding-2`` honors it,
    ``gemini-embedding-001`` truncates past its limit regardless.
    ``extra_options`` add fields to each request without overriding these.
    """

    try:
        validate_text_embedding_options(options, provider_id="google")
    except TaskModelOptionValidationError as error:
        raise ProviderError(str(error), retryable=False) from error
    task_type: str | None = None
    if input_type is not None:
        task_type = _GOOGLE_TASK_TYPES.get(input_type)
        if task_type is None:
            raise ProviderError(
                f"Google embeddings have no task type for input_type {input_type}",
                retryable=False,
            )
    dimensions = options.get("dimensions")
    requests: list[JsonObject] = []
    for text in inputs:
        request: JsonObject = {
            "model": f"models/{model_id}",
            "content": {"parts": [{"text": text}]},
            "embedContentConfig": {"autoTruncate": False},
        }
        if task_type is not None:
            request["taskType"] = task_type
        if isinstance(dimensions, int) and not isinstance(dimensions, bool):
            request["outputDimensionality"] = dimensions
        merge_extra_options(request, options)
        requests.append(request)
    return {"requests": requests}


def _embedding_rows(
    payload: JsonObject, key: str, *, classify_status: StatusClassifier | None = None
) -> list[Any]:
    """A top-level rejection applies to the whole batch, even alongside vectors."""

    rows = payload.get(key)
    body_error = payload.get("error")
    if isinstance(body_error, dict) and body_error:
        # Do not include echoed inputs or upstream metadata in failure logs.
        detail = f"Embeddings request failed: {_describe_payload(payload)}"
        code = body_error.get("code")
        if classify_status is not None and isinstance(code, int) and 400 <= code <= 599:
            # Preserve Google's quota and retry semantics for native RPC errors.
            try:
                classify_status(
                    code,
                    idempotent=True,
                    extra_retryable=set(ProviderEmbeddingClient.EXTRA_RETRYABLE_STATUS_CODES),
                    detail=json.dumps(body_error),
                    response_headers=httpx.Headers(),
                )
            except ProviderError as native_error:
                native_error.args = (detail,)
                raise
        error = classify_in_band_provider_error(
            body_error,
            detail=detail,
            lenient_unknown=isinstance(code, int)
            and code in ProviderEmbeddingClient.EXTRA_RETRYABLE_STATUS_CODES,
        )
        if isinstance(code, int) and 400 <= code <= 599:
            error.status_code = code
        raise error
    if not isinstance(rows, list) or not rows:
        raise ProviderError(
            f"Embeddings response contains no data: {_describe_payload(payload)}",
            retryable=not body_error,
        )
    return rows


def _parse_google_response(
    payload: Any,
    *,
    expected_count: int,
    expected_dimension: int | None,
    classify_status: StatusClassifier,
) -> ProviderEmbeddingResponse:
    """Validate ``{"embeddings": [{"values": [...]}], "usageMetadata": ...}``.

    Embeddings follow request order. ``usageMetadata.promptTokenCount`` is the
    input token count (``gemini-embedding-2`` reports it, ``-001`` does not);
    the response names no Model and no cost. The vectors pass the same checks
    as the OpenAI-compatible shape.
    """

    if not isinstance(payload, dict):
        raise ProviderError(
            f"Embeddings response must be a JSON object: {_describe_payload(payload)}",
            retryable=False,
        )
    embeddings = _embedding_rows(payload, "embeddings", classify_status=classify_status)
    normalized: JsonObject = {
        "data": [
            {"embedding": entry.get("values")} if isinstance(entry, dict) else entry
            for entry in embeddings
        ]
    }
    metadata = payload.get("usageMetadata")
    if isinstance(metadata, dict):
        normalized["usage"] = {"input_tokens": metadata.get("promptTokenCount")}
    return _parse_embeddings_response(
        normalized,
        expected_count=expected_count,
        expected_dimension=expected_dimension,
        base64_allowed=False,
    )


def _parse_embeddings_response(
    payload: Any,
    *,
    expected_count: int,
    expected_dimension: int | None,
    base64_allowed: bool = True,
) -> ProviderEmbeddingResponse:
    """Normalize ``data[].embedding`` into vectors in input order.

    The OpenAI/OpenRouter response shape is
    ``{"data": [{"index": <int>, "embedding": <vector>}, ...]}``
    where ``data`` follows the request order. We sort by ``index`` so
    out-of-order responses still return vectors in input order — the
    upstream behavior is documented as input-ordered, but the verified
    shape ships with explicit ``index`` fields and we do not want a
    silent reorder to land in the recall store.
    """

    if not isinstance(payload, dict):
        raise ProviderError(
            f"Embeddings response must be a JSON object: {_describe_payload(payload)}",
            retryable=False,
        )
    data = _embedding_rows(payload, "data")

    if expected_count <= 0:
        raise ProviderError("Expected embedding count must be positive", retryable=False)
    if len(data) != expected_count:
        raise ProviderError(
            f"Embeddings response returned {len(data)} vectors for {expected_count} inputs",
            retryable=True,
        )

    indexed: list[tuple[int | None, list[float]]] = []
    dimension = expected_dimension
    for entry in data:
        if not isinstance(entry, dict):
            raise ProviderError(
                "Embeddings response data entry is not an object",
                retryable=False,
            )
        index = entry.get("index")
        embedding = entry.get("embedding")
        if isinstance(embedding, list) and embedding:
            normalized_vector = _coerce_vector(embedding)
        elif base64_allowed and isinstance(embedding, str):
            normalized_vector = _decode_base64_vector(embedding)
        else:
            raise ProviderError(
                "Embeddings response data entry is missing an embedding",
                retryable=True,
            )
        if "index" in entry and (not isinstance(index, int) or isinstance(index, bool)):
            raise ProviderError(
                "Embeddings response data index must be an integer",
                retryable=False,
            )
        if dimension is None:
            dimension = len(normalized_vector)
        elif len(normalized_vector) != dimension:
            raise ProviderError(
                f"Expected {dimension} embedding dimensions, received {len(normalized_vector)}",
                retryable=False,
            )
        indexed.append((index, normalized_vector))

    has_indices = [index is not None for index, _vector in indexed]
    if any(has_indices) and not all(has_indices):
        raise ProviderError(
            "Embeddings response mixes indexed and unindexed data entries",
            retryable=False,
        )
    if all(has_indices):
        indices = [index for index, _vector in indexed]
        if len(set(indices)) != len(indices) or set(indices) != set(range(expected_count)):
            raise ProviderError(
                "Embeddings response indices must map each input exactly once",
                retryable=False,
            )
        indexed.sort(key=lambda pair: cast(int, pair[0]))
    vectors = tuple(vector for _, vector in indexed)
    return ProviderEmbeddingResponse(
        vectors=vectors,
        model_id=_parse_response_model_id(payload),
        usage=parse_embedding_usage(payload.get("usage")),
    )


def _parse_response_model_id(payload: JsonObject) -> str | None:
    """Return the actual model id, rejecting an unusable advertised value."""

    if "model" not in payload:
        return None
    model_id = payload.get("model")
    if not isinstance(model_id, str) or not model_id.strip():
        raise ProviderError(
            "Embeddings response model must be a non-empty string",
            retryable=False,
        )
    return model_id


def parse_embedding_usage(raw: Any) -> EmbeddingUsage:
    """Normalize optional token and cost telemetry without failing vectors.

    Usage is operational metadata rather than vector content. A compatible
    provider that omits or malforms it therefore produces an explicitly
    unreported request instead of making an otherwise valid embedding fail.
    """

    if not isinstance(raw, Mapping):
        return EmbeddingUsage(requests=1)
    input_tokens = request_token_count(raw.get("prompt_tokens"))
    if input_tokens is None:
        input_tokens = request_token_count(raw.get("input_tokens"))
    total_tokens = request_token_count(raw.get("total_tokens"))
    if total_tokens is None:
        total_tokens = input_tokens
    elif input_tokens is not None and input_tokens > total_tokens:
        # Neither counter is trustworthy. A later batch cannot repair this pair.
        input_tokens = total_tokens = None
    cost = _non_negative_number(raw.get("cost"))
    has_tokens = input_tokens is not None or total_tokens is not None
    return EmbeddingUsage(
        requests=1,
        token_reports=int(has_tokens),
        cost_reports=int(cost is not None),
        input_tokens=input_tokens or 0,
        total_tokens=total_tokens or 0,
        cost=cost or 0.0,
        input_token_reports=int(input_tokens is not None),
    )


def _non_negative_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        normalized = float(value)
    except TypeError, ValueError, OverflowError:
        return None
    if not math.isfinite(normalized) or normalized < 0:
        return None
    return normalized


def _describe_payload(payload: Any) -> str:
    """Keep error diagnostics without dumping echoed inputs or upstream metadata."""

    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            parts: list[str] = []
            message = error.get("message")
            if isinstance(message, str) and message:
                parts.append(message)
            code = error.get("code")
            if isinstance(code, str | int) and not isinstance(code, bool):
                parts.append(f"code={code}")
            return "; ".join(parts) or "unspecified provider error"
        elif isinstance(error, str) and error:
            return error
    return f"unexpected response type {type(payload).__name__}"


def _coerce_vector(raw: list[Any]) -> list[float]:
    """Coerce a JSON-decoded embedding list into a strict ``list[float]``.

    Decimals, ints, and floats all pass through :class:`float`; non-
    numeric entries raise as ``ProviderError(retryable=False)`` because
    the wire shape is broken and retrying cannot help.
    """

    vector: list[float] = []
    for value in raw:
        if isinstance(value, bool):
            # Booleans are technically ints in Python; reject them so a
            # weird catalog cannot land a ``True``/``False`` in a vector.
            raise ProviderError(
                "Embeddings response embedding contains a non-numeric value",
                retryable=False,
            )
        if isinstance(value, (int, float)):
            try:
                normalized = float(value)
            except OverflowError:
                normalized = math.inf
            if not math.isfinite(normalized):
                raise ProviderError(
                    "Embeddings response embedding contains a non-finite value",
                    retryable=False,
                )
            vector.append(normalized)
            continue
        raise ProviderError(
            "Embeddings response embedding contains a non-numeric value",
            retryable=False,
        )
    return vector


def _decode_base64_vector(raw: str) -> list[float]:
    try:
        packed = base64.b64decode(raw, validate=True)
    except ValueError as exc:
        raise ProviderError("Embeddings response contains invalid Base64", retryable=False) from exc
    dimension, remainder = divmod(len(packed), 4)
    if not dimension or remainder:
        raise ProviderError(
            "Embeddings response Base64 data must contain whole float32 values",
            retryable=False,
        )
    vector = list(struct.unpack(f"<{dimension}f", packed))
    if not all(map(math.isfinite, vector)):
        raise ProviderError(
            "Embeddings response embedding contains a non-finite value",
            retryable=False,
        )
    return vector
