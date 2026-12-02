"""Bounded snippets for the displayed Chat timeline."""

from __future__ import annotations

import json
from bisect import bisect_right
from hashlib import sha256
from itertools import accumulate
from typing import Any

from core.sessions.search_content import compact_text
from core.utils.timestamps import parse_canonical_timestamp
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import RPC_ERROR_INVALID_REQUEST, RpcError
from server.rpc.validation import (
    _optional_bool,
    _optional_positive_integer,
    _reject_unsupported,
    _required_session_address,
    _required_string,
    rpc_request_fields,
)

_RESULT_LIMIT = 200
_SNIPPET_LENGTH = 168


def _snippet(text: str, terms: tuple[str, ...]) -> tuple[str, list[tuple[int, int]]]:
    """Return half-open Unicode code point ranges in a short single-line excerpt."""
    text = compact_text(text)
    folded = text.casefold()
    first = min(offset for term in terms if (offset := folded.find(term)) >= 0)
    # Locate the match in the source before clipping it. Even a term
    # longer than the excerpt must retain its visible highlight.
    first_source = first
    if len(folded) != len(text):
        folded_offset = 0
        for index, char in enumerate(text):
            folded_offset += len(char.casefold())
            if folded_offset > first:
                first_source = index
                break
    start = max(0, first_source - 32)
    end = min(len(text), start + _SNIPPET_LENGTH)
    prefix = int(start > 0)
    excerpt = ("…" if prefix else "") + text[start:end] + ("…" if end < len(text) else "")
    boundaries = list(accumulate((len(c.casefold()) for c in text[start:end]), initial=0))
    window = len(text[:start].casefold()) if len(text) != len(folded) else start
    stop = window + boundaries[-1]
    marked: set[int] = set()
    for term in terms:
        offset = folded.find(term, max(0, window - len(term) + 1), stop + len(term) - 1)
        while 0 <= offset < stop:
            left = max(0, offset - window)
            right = min(stop, offset + len(term)) - window
            marked.update(
                range(
                    prefix + bisect_right(boundaries, left) - 1,
                    prefix + bisect_right(boundaries, right - 1),
                )
            )
            offset = folded.find(term, offset + 1, stop + len(term) - 1)
    ranges: list[tuple[int, int]] = []
    for index in sorted(marked):
        if ranges and ranges[-1][1] == index:
            ranges[-1] = (ranges[-1][0], index + 1)
        else:
            ranges.append((index, index + 1))
    return excerpt, ranges


async def chat_search(state: Any, params: dict[str, Any]) -> dict[str, Any]:
    _reject_unsupported(params, rpc_request_fields("chat.search"), "chat.search")
    address = _required_session_address(params)
    query = _required_string(params, "query")
    include_inherited = _optional_bool(params, "include_inherited", default=True)
    limit = _optional_positive_integer(params, "limit", max_value=_RESULT_LIMIT)
    cursor = params.get("cursor")
    paged = limit is not None or cursor is not None
    before = None
    if cursor is not None:
        if (
            not isinstance(cursor, dict)
            or not isinstance(cursor.get("scope"), str)
            or not isinstance(cursor.get("time"), str)
            or type(cursor.get("key")) is not int
            or not 0 < cursor["key"] <= 2**63 - 1
            or type(cursor.get("end")) is not int
            or not 0 <= cursor["end"] <= 2**63 - 1
        ):
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST, "Use the cursor returned for this Session and query."
            )
        before = (cursor["time"], cursor["key"])
        try:
            parse_canonical_timestamp(before[0])
        except ValueError:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST, "Use the cursor returned for this Session and query."
            ) from None
    if len(query) > 256:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "query must contain at most 256 characters")
    sessions = state.runtime.chat_sessions

    def read() -> dict[str, Any]:
        if not paged:
            sessions.get(address)
        result = sessions.search_messages(
            query,
            project_id=address.project_id,
            agent_id=address.agent_id,
            session_id=address.session_id,
            timeline_only=True,
            include_inherited=include_inherited,
            roles=("user", "assistant"),
            order="newest",
            limit=(limit or _RESULT_LIMIT) if paged else _RESULT_LIMIT + 1,
            page_timeline=paged,
            before_candidate=before,
            end_sequence=cursor["end"] if cursor is not None else None,
        )
        terms = tuple(dict.fromkeys(query.casefold().split()))
        hits = []
        for hit in result.hits[:_RESULT_LIMIT]:
            snippet, ranges = _snippet(hit.text, terms)
            hits.append(
                {
                    "message_id": hit.message_id,
                    "sequence": hit.message_index,
                    "run_id": hit.run_id,
                    "role": hit.role,
                    "timestamp": hit.timestamp,
                    "snippet": snippet,
                    "ranges": ranges,
                }
            )
        response = {"hits": hits, "complete": result.complete and len(result.hits) <= _RESULT_LIMIT}
        if paged:
            assert result.timeline_view is not None
            scope = sha256(
                json.dumps(
                    [
                        sessions.history_id,
                        address.project_id,
                        address.agent_id,
                        address.session_id,
                        query,
                        include_inherited,
                        result.timeline_view,
                    ]
                ).encode()
            ).hexdigest()[:24]
            if cursor is not None and cursor["scope"] != scope:
                raise RpcError(
                    RPC_ERROR_INVALID_REQUEST,
                    "The Session history or search changed. Repeat the search without --cursor.",
                )
            following = result.next_candidate
            response["next_cursor"] = (
                {
                    "scope": scope,
                    "time": following[0],
                    "key": following[1],
                    "end": result.timeline_view.end_sequence,
                }
                if following
                else None
            )
        return response

    try:
        response: dict[str, Any] = await sessions.run_async(read)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return response
