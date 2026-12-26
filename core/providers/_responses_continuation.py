"""Compare exact Responses request and output digests for a socket-local continuation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.providers._request_digest import json_digest
from core.providers._responses_wire import ResponsesStreamState

if TYPE_CHECKING:
    from core.providers._responses_websocket import ResponsesStringDigests

# The latest output limit travels on every response.create, including continuations.
_PER_RESPONSE_FIELDS = frozenset({"input", "previous_response_id", "max_output_tokens"})


@dataclass(frozen=True, slots=True)
class ResponsesRequestDigest:
    """What a continuation compares of one Responses request.

    ``fields`` identifies the shared request settings and the standing
    developer message, when present. The output budget applies to one response.
    ``items`` holds one digest per input item, or is
    ``None`` when the input is not a list. Two values share a digest only when
    they are the same JSON value: any change at any depth changes it, strings,
    numbers, booleans and ``null`` keep their type, and only an object's key
    order does not count, as in a dict comparison.
    """

    fields: bytes
    items: tuple[bytes, ...] | None
    # A full frame can exceed a learned limit while its continuation fits.
    full_frame_too_big: bool = False
    # Local only: utility jobs can have the same headers, settings and prompt as Chat.
    utility: bool = False


def responses_request_digest(
    payload: Mapping[str, Any],
    string_digests: ResponsesStringDigests | None = None,
    *,
    message_limit: int | None = None,
    utility: bool = False,
) -> ResponsesRequestDigest:
    """Digest one request in its preparation hop, off the Event Loop.

    Every item is hashed once per request, however often the request is sent.
    Large immutable strings may reuse their content's digest.
    """
    items = payload.get("input")
    cached_digest = string_digests.digest if string_digests is not None else None
    fields = json_digest(
        {key: value for key, value in payload.items() if key not in _PER_RESPONSE_FIELDS},
        cached_digest,
    )
    too_big = message_limit is not None and (
        _minimum_json_bytes({"type": "response.create", **payload}) >= message_limit
    )
    if not isinstance(items, list):
        return ResponsesRequestDigest(fields, None, too_big, utility)
    item_digests = tuple(json_digest(item, cached_digest) for item in items)
    if item_digests and isinstance(items[0], Mapping) and items[0].get("role") == "developer":
        # Chat and auxiliary requests can have identical tools and options.
        # Keep their sockets separate when input carries the standing prompt.
        fields += item_digests[0]
    return ResponsesRequestDigest(fields, item_digests, too_big, utility)


def _minimum_json_bytes(value: Any) -> int:
    """Lower bound for compact UTF-8 frames, without copying inline images.

    Count a byte per character and the framing. Unicode and JSON escaping
    may cost more. The exact check after rendering still owns that boundary.
    """
    if isinstance(value, str):
        return str.__len__(value) + 2
    if type(value) is dict:
        return (
            2
            + max(0, len(value) - 1)
            + len(value)
            + sum(map(_minimum_json_bytes, value))
            + sum(map(_minimum_json_bytes, value.values()))
        )
    if type(value) is list or type(value) is tuple:
        return 2 + max(0, len(value) - 1) + sum(map(_minimum_json_bytes, value))
    if value is None or value is True:
        return 4
    if value is False:
        return 5
    if type(value) is int:
        return len(str(value))
    return 0


@dataclass(frozen=True)
class _ResponsesContinuation:
    """What the next request on a socket may chain to with ``previous_response_id``.

    ``items`` holds the digests of the previous input followed by the Provider's
    own final output. This lets the pool compare branches without retaining or
    re-reading the images, Assistant messages or Tool Calls.
    """

    fields: bytes
    items: tuple[bytes, ...]
    response_id: str
    utility: bool

    def matches(self, digest: ResponsesRequestDigest) -> bool:
        return (
            self.fields == digest.fields
            and digest.items is not None
            and digest.items[: len(self.items)] == self.items
        )


def _continued_request(
    payload: dict[str, Any],
    digest: ResponsesRequestDigest,
    continuation: _ResponsesContinuation | None,
) -> dict[str, Any]:
    """``payload`` after ``previous_response_id``, if it extends ``continuation`` unchanged.

    Its fields and leading input items must match the previous request's
    digests, and the items after them the previous response's output.
    """
    if continuation is None or not continuation.matches(digest):
        return payload
    return {
        **payload,
        "previous_response_id": continuation.response_id,
        "input": payload["input"][len(continuation.items) :],
    }


def _completed_continuation(
    digest: ResponsesRequestDigest,
    state: ResponsesStreamState,
    output_items: dict[int | None, dict[str, Any] | None],
) -> _ResponsesContinuation | None:
    """The continuation a completed exchange establishes, if its output is proven."""

    completed_response = state.completed_response
    if (
        digest.items is None
        or state.output_missing_text
        or not isinstance(completed_response, Mapping)
        or completed_response.get("status") != "completed"
    ):
        return None
    response_id = completed_response.get("id")
    response_items = completed_response.get("output")
    if not response_items:
        indices = sorted(index for index in output_items if index is not None)
        if (
            not output_items
            or any(item is None for item in output_items.values())
            or indices != list(range(len(output_items)))
        ):
            return None
        response_items = [output_items[index] for index in indices]
    if (
        not isinstance(response_id, str)
        or not response_id
        or not isinstance(response_items, list)
        or not all(isinstance(item, dict) for item in response_items)
    ):
        return None
    return _ResponsesContinuation(
        fields=digest.fields,
        items=digest.items + tuple(json_digest(item) for item in response_items),
        response_id=response_id,
        utility=digest.utility,
    )
