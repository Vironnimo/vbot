"""Chat and Compaction request context, scoped budgets and image upload checks."""

from __future__ import annotations

import asyncio
import ipaddress
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

from core.providers._tool_calls import (
    TOOL_RESULT_CONTENT_BLOCKS_FIELD,
    JsonObject,
)
from core.providers.http import (
    ImageUploadCheck,
)
from core.providers.providers import RequestInput

if TYPE_CHECKING:
    from core.providers.adapter import ProviderAdapter
    from core.sessions import SessionAddress


class RequestContextText(str):
    """Content of a user-role request message that Chat renders as context, not a user turn.

    Chat marks the System Reminders and quoted Channel observations it renders
    from Session notes with this type, so an Adapter can tell them from the
    user's own messages (GitHub Copilot's ``x-initiator``). Every string
    operation returns a plain ``str``, so content rewritten after rendering
    loses the mark and counts as a user turn again.
    """

    __slots__ = ()


def is_request_context_message(message: Mapping[str, Any]) -> bool:
    """Return whether ``message`` is Chat-rendered context rather than a user turn."""

    return message.get("role") == "user" and isinstance(message.get("content"), RequestContextText)


@dataclass
class _BodyRecovery:
    model: str
    limit: int | None
    task: asyncio.Task[Any] | None
    upload: ImageUploadCheck | None


_BODY_RECOVERY: ContextVar[_BodyRecovery | None] = ContextVar(
    "provider_body_recovery", default=None
)


@contextmanager
def request_body_recovery(
    model_id: str, limit: int | None, *, upload: ImageUploadCheck | None = None
) -> Iterator[None]:
    scoped = _BodyRecovery(model_id, limit, asyncio.current_task() if upload else None, upload)
    with _BODY_RECOVERY.set(scoped):
        try:
            yield
        finally:
            # Socket timers and background Tools can outlive the dispatch.
            # Their inherited context must not keep the Run or its images alive.
            scoped.upload = None
            scoped.task = None


def recoverable_body_limit(model_id: str) -> int | None:
    scoped = _BODY_RECOVERY.get()
    return scoped.limit if scoped and scoped.model == model_id else None


def current_image_upload() -> ImageUploadCheck | None:
    scoped = _BODY_RECOVERY.get()
    if scoped and scoped.upload and scoped.task is asyncio.current_task():
        return scoped.upload
    return None


_REQUEST_INPUT_BUDGET: ContextVar[tuple[str, RequestInput] | None] = ContextVar(
    "provider_request_input_budget", default=None
)


@contextmanager
def request_input_budget(model_id: str, request_input: RequestInput) -> Iterator[None]:
    """Scope Chat's complete Context projection to one send, including inner wire routing.

    The projection keeps its measured and estimated parts apart, so the
    Adapter's output clamp applies the estimation margin to the estimated part
    only. This local budget never enters request kwargs or a Provider payload.
    """
    with _REQUEST_INPUT_BUDGET.set((model_id, request_input)):
        yield


def resolve_request_input_budget(
    model_id: str, local_estimate: int | Callable[[], int]
) -> RequestInput:
    """Use the scoped projection, else a local estimate evaluated only when needed."""
    budget = _REQUEST_INPUT_BUDGET.get()
    if budget is not None and budget[0] == model_id:
        return budget[1]
    return RequestInput.estimate(local_estimate() if callable(local_estimate) else local_estimate)


def message_has_image_input(message: Mapping[str, Any]) -> bool:
    """Whether the request includes an image block in User input or Tool results."""
    return next(message_image_sizes(message), None) is not None


def message_image_sizes(message: Mapping[str, Any]) -> Iterator[int]:
    """Base64 length of each Chat image, zero for blocks without inline data."""
    role = message.get("role")
    if role == "user":
        blocks = message.get("content")
    elif role == "tool":
        blocks = message.get(TOOL_RESULT_CONTENT_BLOCKS_FIELD)
    else:
        return
    if not isinstance(blocks, list):
        return
    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        kind = block.get("type")
        if kind in ("image", "image_url", "input_image") or (
            kind == "media" and str(block.get("media_type", "")).startswith("image/")
        ):
            data = block.get("base64")
            yield len(data) if isinstance(data, str) else 0


def estimate_wire_request_input_tokens(
    adapter: Any,
    messages: Sequence[Mapping[str, Any]],
    *,
    model_id: str,
    tools: Sequence[Mapping[str, Any]] | None = None,
) -> int:
    """Estimate one wire request, retaining the generic fallback for test doubles.

    Production Adapters inherit :meth:`ProviderAdapter.estimate_request_input_tokens`.
    The fallback keeps lightweight duck-typed Adapters used by integration
    seams on the established Chat Completions estimate until they implement the
    richer Adapter contract.
    """

    from core.utils.tokens import estimate_request_input_tokens, split_reported_reasoning

    # Replayed reasoning with a reported count costs that count on every wire.
    messages, reported = split_reported_reasoning(messages)
    estimator = getattr(adapter, "estimate_request_input_tokens", None)
    if callable(estimator):
        estimated = estimator(messages, model_id=model_id, tools=tools)
        if isinstance(estimated, int) and not isinstance(estimated, bool) and estimated >= 0:
            return estimated + reported

    estimated, _ = estimate_request_input_tokens(messages, tools, model_id=model_id)
    return estimated + reported


def is_local_provider_base_url(base_url: str | None) -> bool:
    """Whether a provider base URL points at a loopback or private-network host.

    Local inference servers (Ollama, llama.cpp, vLLM) answer from such hosts.
    Matches ``localhost`` and ``*.localhost`` / ``*.local`` names plus loopback,
    RFC1918 private, and link-local IP literals.
    """
    if not base_url:
        return False
    host = urlparse(base_url).hostname
    if not host:
        return False
    host = host.lower()
    if host == "localhost" or host.endswith((".localhost", ".local")):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private or address.is_link_local


def session_request_context(
    adapter: ProviderAdapter,
    address: SessionAddress,
    *,
    working_project_id: str | None,
    lineage_id: str,
    generation_id: str | None,
    kind: Literal["chat", "compaction"],
) -> JsonObject:
    """Build Chat or Compaction request options on the selected Adapter's cache route."""
    return adapter.request_context_kwargs(
        agent_id=address.agent_id,
        session_id=address.session_id,
        project_id=address.project_id,
        prompt_cache_affinity_id=adapter.request_cache_affinity(
            lineage_id, address, working_project_id=working_project_id
        ),
        session_generation_id=generation_id,
        request_kind=kind,
    )
