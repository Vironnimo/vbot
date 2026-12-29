"""Bounded search excerpts, conversation context and Session descriptors."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace

from core.recall import (
    RecallSearchHit,
    RecallSearchPage,
)
from core.recall.canonical import (
    compact_text,
)
from core.secrets.agent_secrets import EMPTY_MASKER, SecretMasker
from core.sessions import (
    ChatSessionManager,
    SessionAddress,
    recall_visibilities,
)
from core.sessions.errors import SessionNotFoundError, SessionPageTooLargeError
from core.tools._programmatic_results import MAX_RESPONSE_BYTES
from core.tools._session_search_arguments import SESSION_SEARCH_DEFAULT_LIMIT
from core.tools.tools import (
    JsonObject,
    run_tool_worker,
    tool_success,
)

SESSION_SEARCH_RESULT_MAX_BYTES = 50 * 1024


SESSION_SEARCH_EXCERPT_MAX_CHARS = 1800


SESSION_DESCRIPTOR_TITLE_MAX_CHARS = 200


class _SessionSearchError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class _RequestEcho:
    """What the result repeats back about how the search was run."""

    period: str | None
    limit: int
    notes: tuple[str, ...]
    # A period or session_id narrowed the Sessions searched.
    filtered: bool = False
    session_id: str | None = None
    # No agent_id was given and another Agent's Sessions could have been searched.
    other_agents_searchable: bool = False
    # Those other Agents as "id (name), ...", for an empty result.
    other_agents: str | None = None
    # The Skill that searches further, when this Run can load it.
    docs_skill: str | None = None


@dataclass(frozen=True)
class _SearchSessionContext:
    descriptor: JsonObject
    generation_id: str | None
    conversations: dict[tuple[str, int | None], list[JsonObject]]
    is_subagent: bool
    excerpts: dict[RecallSearchHit, Callable[[int, int], str] | None]


def _no_match_guidance(request: _RequestEcho, *, searched: int) -> list[str]:
    """What an empty result tells the Agent to try next, and when to stop."""
    retry = "fewer or different query terms, or remove unneeded period/session_id filters."
    guidance: list[str] = []
    if request.session_id is not None:
        guidance.append(
            f'No matching text in Session "{request.session_id}". '
            "Try different terms in this Session or adjust period."
        )
    elif request.other_agents_searchable:
        agents = f" Agents: {request.other_agents}." if request.other_agents else ""
        if searched == 0 and not request.filtered:
            guidance.append(
                "Your own Agent has no earlier Sessions to search. To search another Agent's "
                f"Sessions, such as one the user names, set agent_id to its id or name.{agents}"
            )
        else:
            guidance.append(
                "No matching conversation text was returned from your own Agent's Sessions. "
                "If the user means another Agent, such as one they name, set agent_id to its "
                f"id or name.{agents} Otherwise try {retry}"
            )
    else:
        guidance.append(f"No matching conversation text was returned in this scope. Try {retry}")
    further = (
        f"search further with the {request.docs_skill} Skill, which also searches Tool "
        "Results, or tell the user nothing was found."
        if request.docs_skill
        else "tell the user nothing was found."
    )
    guidance.append(
        f"Tool Results are not searched. If your searches still find nothing, {further}"
    )
    return guidance


async def _render_search_page(
    page: RecallSearchPage,
    targets: list[JsonObject],
    session_contexts: dict[str, _SearchSessionContext],
    *,
    agent_id: str,
    project_id: str | None = None,
    period: str | None = None,
    limit: int = SESSION_SEARCH_DEFAULT_LIMIT,
    notes: Sequence[str] = (),
    filtered: bool = False,
    session_id: str | None = None,
    programmatic: bool = True,
    call_note: str | None = None,
    other_agents_searchable: bool = False,
    other_agents: str | None = None,
    lookup_docs_skill: Callable[[], Awaitable[str | None]] | None = None,
) -> JsonObject:
    request = _RequestEcho(
        period=period,
        limit=limit,
        notes=tuple(notes),
        filtered=filtered,
        session_id=session_id,
        other_agents_searchable=other_agents_searchable,
        other_agents=other_agents,
    )
    hits = list(page.hits)
    if len(targets) != len(hits):
        raise _SessionSearchError(
            "session_search_error",
            "Search returned inconsistent results. Repeat the search; if it "
            "fails again, report the failure.",
        )

    def make_page(count: int, excerpt_chars: int | None) -> tuple[JsonObject, bool]:
        selected = hits[:count]
        items = [
            _hit_item(
                hit,
                index + 1,
                excerpt_chars=excerpt_chars,
                project=session_contexts[hit.session_id].excerpts[hit],
                target=targets[index],
                context=session_contexts[hit.session_id].conversations.get(
                    (hit.message_id, hit.message_index), []
                ),
            )
            for index, hit in enumerate(selected)
        ]
        incomplete = any(
            item["excerpt"].get("leading_truncated")
            or item["excerpt"].get("trailing_truncated")
            or item["excerpt"].get("source_boundaries_unknown")
            for item in items
        ) or any(part["truncated"] for part in _additional_context(items).values())
        mixed = any(item.get("content_kind") == "conversation_excerpt" for item in items)
        data = _search_data(
            page,
            items,
            _session_descriptors_for_hits(selected, session_contexts),
            has_more=count < len(hits) or page.has_more,
            project_id=project_id,
            agent_id=agent_id,
            request=request,
            incomplete=incomplete,
            mixed=mixed,
        )
        return data, not items or incomplete or mixed

    count = min(len(hits), limit)
    if programmatic:
        # A Passage can be part of a Message. Return the entire selected unit
        # while keeping its source boundaries and the backend's ranking.
        candidate, needs_read_path = await run_tool_worker(make_page, count, None)
        if (
            needs_read_path
            and lookup_docs_skill is not None
            and (skill := await lookup_docs_skill())
        ):
            request = replace(request, docs_skill=skill)
            candidate, _ = await run_tool_worker(make_page, count, None)
        return candidate

    def size(candidate: JsonObject) -> int:
        return _serialized_result_bytes(_search_result_text(candidate))

    budget = SESSION_SEARCH_RESULT_MAX_BYTES
    if call_note:
        # The projection has a nonempty data object. Measure the exact extra
        # JSON field, including its separator and any escaping, once.
        budget -= len((',"note":' + json.dumps(call_note, ensure_ascii=False)).encode("utf-8"))
    maximum = min(
        max((len(hit.text) for hit in hits[:count]), default=0), SESSION_SEARCH_EXCERPT_MAX_CHARS
    )
    candidate, needs_read_path = make_page(count, maximum)
    measured = size(candidate)
    # Clipping to the byte budget can introduce the first incomplete excerpt.
    if (
        lookup_docs_skill is not None
        and (needs_read_path or measured > budget)
        and (skill := await lookup_docs_skill())
    ):
        request = replace(request, docs_skill=skill)
        if needs_read_path:
            candidate, _ = make_page(count, maximum)
            measured = size(candidate)
    if measured <= budget:
        return candidate

    def fit_oversized_page() -> JsonObject:
        for kept in range(count, 0, -1):
            selected = hits[:kept]
            width = min(max(len(hit.text) for hit in selected), maximum)
            full, full_size = candidate, measured
            if kept < count:
                full, _ = make_page(kept, width)
                full_size = size(full)
                if full_size <= budget:
                    return full
            if _minimum_page_bytes(full) > budget:
                continue
            unmasked = all(
                session_contexts[hit.session_id].excerpts[hit] is None for hit in selected
            )
            oversized_by = full_size - budget
            while width > 1:
                # A shorter unmasked window loses at most one source character
                # (six escaped JSON bytes), an offset digit and a boolean byte
                # per hit per step. Context, clipping labels and read hints can
                # appear as it shrinks. Only skip widths that cannot shed the
                # excess even at this rate. Mask replacements have no such bound.
                step = 1
                if unmasked:
                    bytes_per_step = 8 * kept
                    step = (oversized_by + bytes_per_step - 1) // bytes_per_step
                width -= step
                if width < 1:
                    break
                smaller, _ = make_page(kept, width)
                oversized_by = size(smaller) - budget
                if oversized_by <= 0:
                    return smaller
        raise _SessionSearchError(
            "session_search_error",
            "Search results exceed the output limit. "
            "Narrow the query or restrict it to one Session.",
        )

    return await run_tool_worker(fit_oversized_page)


def _minimum_page_bytes(data: JsonObject) -> int:
    """Skip a hit count when its fixed fields and required context alone exceed the cap."""
    fixed = {
        key: data[key]
        for key in ("agent_id", "project_id", "period", "degradation_reason")
        if data.get(key)
    }
    # Each neighboring Message appears in an excerpt or as a separate block.
    # Distinct Message identities cannot share the same excerpt.
    neighbors = {
        (item["session_id"], part["message_index"], part["message_id"]): part["text"]
        for item in data["items"]
        for part in item["context"]
    }
    return _serialized_result_bytes(fixed) + sum(
        len(json.dumps(text, ensure_ascii=False).encode("utf-8")) - 2 for text in neighbors.values()
    )


def _search_data(
    page: RecallSearchPage,
    items: list[JsonObject],
    session_descriptors: list[JsonObject],
    *,
    has_more: bool,
    project_id: str | None,
    agent_id: str,
    request: _RequestEcho,
    incomplete: bool,
    mixed: bool,
) -> JsonObject:
    data: JsonObject = {"agent_id": agent_id, "project_id": project_id}
    if request.period is not None:
        data["period"] = request.period
    data |= {
        "items": items,
        "sessions": session_descriptors,
        "has_more": has_more,
        "searched_sessions": page.total_candidate_sessions,
    }
    guidance: list[str] = list(request.notes)
    if not items:
        guidance.extend(_no_match_guidance(request, searched=page.total_candidate_sessions))
    if any(item["context"] for item in items):
        guidance.append(
            "Context shows the enclosing User question and last Assistant answer in that turn. "
            "Later turns can revise them."
        )
        if request.period is not None:
            guidance.append("Context can fall outside the search period.")
    if any(item.get("match_kind") == "semantic_candidate" for item in items):
        guidance.append("Use semantic candidates only when their text supports the answer.")
    if has_more:
        wider = (
            f" Omit limit for up to {SESSION_SEARCH_DEFAULT_LIMIT} matches, or refine"
            if request.limit < SESSION_SEARCH_DEFAULT_LIMIT
            else " Refine"
        )
        guidance.append(
            f"Additional search candidates are not shown.{wider} query, period or session_id; "
            "there is no next-page parameter."
        )
    if mixed:
        guidance.append(
            "Conversation excerpts can span speakers. Verify attribution before quoting."
        )
    if incomplete:
        guidance.append("Only the marked portion of a Message is shown. Its ending can be missing.")
    if incomplete or mixed:
        if request.docs_skill:
            guidance.append(
                'For the full wording, call skill with name "'
                + request.docs_skill
                + '" and file_path "references/session-search.md".'
            )
        else:
            guidance.append("If the excerpt lacks the evidence, say what you could verify.")
    data["guidance"] = " ".join(guidance)
    if page.degraded:
        data["degraded"] = True
        data["degradation_reason"] = (
            page.degradation_reason or "Reduced search coverage can miss matches."
        )
    return data


def _search_result_text(data: JsonObject) -> JsonObject:
    """Project the structured page for a Model. Programs retain the Message records."""
    items = data["items"]
    result = {
        key: data[key]
        for key in ("agent_id", "project_id", "period", "degradation_reason", "guidance")
        if data.get(key)
    }
    if not items:
        result["searched_sessions"] = data["searched_sessions"]
        return result

    titles = {session["session_id"]: session.get("title") for session in data["sessions"]}
    blocks: list[str] = []
    previous_session = None
    for item in items:
        session_id = item["session_id"]
        if session_id != previous_session:
            heading = f"Session {session_id}"
            if title := titles.get(session_id):
                heading += f" · {title}"
            if item.get("include_subagents"):
                heading += " · Sub-Agent"
            blocks.append(heading)
            previous_session = session_id

        excerpt = item["excerpt"]
        label = _message_label(item)
        if item.get("match_kind") == "semantic_candidate":
            label += " · semantic candidate"
        if excerpt.get("source_boundaries_unknown"):
            label += " · unknown source boundaries"
        elif excerpt.get("leading_truncated") or excerpt.get("trailing_truncated"):
            label += f" · chars [{excerpt['start_char']},{excerpt['end_char']})"
        refs = [f"[{part['message_index']}]" for part in item["context"]]
        if refs:
            label += " · context " + ", ".join(refs)
        text = excerpt["text"]
        if excerpt.get("leading_truncated"):
            text = "…" + text
        if excerpt.get("trailing_truncated"):
            text += "…"
        blocks.append(label + "\n" + text)

    previous_session = None
    for (session_id, _, _), part in _additional_context(items).items():
        if session_id != previous_session:
            blocks.append(f"Context in Session {session_id}")
            previous_session = session_id
        blocks.append(
            _message_label(part) + "\n" + part["text"] + ("…" if part["truncated"] else "")
        )
    result["content"] = "\n\n".join(blocks)
    return result


def _additional_context(items: list[JsonObject]) -> dict[tuple[str, int, str], JsonObject]:
    """Return each context Message once unless its visible text is already in a hit."""
    prefixes: dict[tuple[str, int, str], list[str]] = {}
    for item in items:
        excerpt = item["excerpt"]
        # Canonical context starts at character zero. A middle Passage sharing
        # the Message's identity cannot stand in for the start of that Message.
        if item.get("message_index") is not None and excerpt.get("start_char") == 0:
            key = (item["session_id"], item["message_index"], item["message_id"])
            prefixes.setdefault(key, []).append(excerpt["text"])

    neighbors: dict[tuple[str, int, str], JsonObject] = {}
    for item in items:
        for part in item["context"]:
            key = (item["session_id"], part["message_index"], part["message_id"])
            if key not in neighbors and not any(
                text.startswith(part["text"]) for text in prefixes.get(key, ())
            ):
                neighbors[key] = part
    return neighbors


def _message_label(item: JsonObject) -> str:
    """The sequence is also the reference for this Message in the transcript."""
    role = {
        "conversation_excerpt": "Conversation",
        "compaction_summary": "Compaction summary",
        "assistant_interim": "Assistant (interim)",
    }.get(str(item.get("content_kind")), str(item.get("role", "Message")).capitalize())
    index = item.get("message_index")
    reference = str(index) if index is not None else f"Message id {item['message_id']}"
    if item.get("content_kind") == "conversation_excerpt":
        reference += f" through Message id {item['end_message_id']}"
    return f"[{reference}] {role} · {item['timestamp']}"


def _hit_item(
    hit: RecallSearchHit,
    rank: int,
    *,
    excerpt_chars: int | None,
    target: JsonObject,
    context: list[JsonObject],
    project: Callable[[int, int], str] | None,
) -> JsonObject:
    start, end = (
        (0, len(hit.text)) if excerpt_chars is None else _excerpt_bounds(hit, excerpt_chars)
    )
    if project is None:
        shown = hit.text[start:end]
    elif excerpt_chars is None:
        shown = project(start, end)
    else:
        shown, end = _bounded_window(project, start, end, excerpt_chars)
    single_message = hit.end_message_id in (None, hit.message_id)
    known_boundaries = hit.result_type == "message" or (
        single_message and hit.source_length is not None
    )
    source_length = hit.source_length if hit.source_length is not None else len(hit.text)
    source_start, source_end = hit.source_start + start, hit.source_start + end
    excerpt: JsonObject = {"text": shown}
    if known_boundaries:
        excerpt |= {
            "start_char": source_start,
            "end_char": source_end,
            "leading_truncated": source_start > 0,
            "trailing_truncated": source_end < source_length,
        }
    else:
        excerpt["source_boundaries_unknown"] = True
        if start > 0:
            excerpt["leading_truncated"] = True
        if end < len(hit.text):
            excerpt["trailing_truncated"] = True
    item: JsonObject = {
        "rank": rank,
        "agent_id": target["agent_id"],
        "session_id": hit.session_id,
        "message_id": hit.message_id,
        "role": hit.role,
        "timestamp": hit.timestamp,
        "context": context,
        "context_is_partial": True,
        "excerpt": excerpt,
    }
    if "literal" in hit.sources:
        item["match_kind"] = "keyword_match"
    elif "semantic" in hit.sources:
        item["match_kind"] = "semantic_candidate"
    if hit.message_index is not None:
        item["message_index"] = hit.message_index
    if hit.result_type == "passage":
        item["end_message_id"] = hit.end_message_id
        if hit.end_message_id is not None and hit.end_message_id != hit.message_id:
            item.pop("role")
            item["content_kind"] = "conversation_excerpt"
        item["end_timestamp"] = hit.end_timestamp
    if "include_subagents" in target:
        item["include_subagents"] = True
    if hit.role == "compaction_checkpoint":
        item["content_kind"] = "compaction_summary"
    elif single_message and hit.role == "assistant" and target.get("interim"):
        item["content_kind"] = "assistant_interim"
    return item


def _search_context_for_hits(
    hits: list[RecallSearchHit],
    *,
    agent_id: str,
    project_id: str | None,
    sessions: ChatSessionManager | None,
    include_subagents: bool,
    excluded_session_ids: tuple[str, ...],
    allowed_session_ids: frozenset[str] | None = None,
    masker: SecretMasker = EMPTY_MASKER,
    programmatic: bool = False,
) -> tuple[list[RecallSearchHit], list[JsonObject], dict[str, _SearchSessionContext]]:
    """Describe the Sessions of *hits* and keep the hits this search may return.

    Descriptors are read only for the Sessions with hits. Their Recall
    visibility rechecks every hit, so a backend that ignores the request's
    visibility or exclusions, or a Session that changed or vanished since
    ranking, cannot leak into the result. ``allowed_session_ids``, when given,
    is the only Sessions a confined search may return.
    """
    addresses = {
        hit.session_id: SessionAddress(
            project_id=project_id, agent_id=agent_id, session_id=hit.session_id
        )
        for hit in hits
    }
    sources = {} if sessions is None else sessions.descriptor_sources(list(addresses.values()))
    admitted = recall_visibilities(include_subagents=include_subagents)
    loaded: dict[str, _SearchSessionContext] = {}
    for session_id, address in addresses.items():
        source = sources.get(address)
        if (
            source is None
            or source.recall_visibility not in admitted
            or session_id in excluded_session_ids
            or (allowed_session_ids is not None and session_id not in allowed_session_ids)
        ):
            continue
        title = source.metadata.get("title") or source.metadata.get("auto_title")
        descriptor: JsonObject = {"agent_id": agent_id, "session_id": session_id}
        if isinstance(title, str) and title.strip():
            title = masker.mask(title)
            if programmatic:
                descriptor["title"] = title
            else:
                title = compact_text(title)
                descriptor["title"], _ = _bounded_window(
                    masker.slice_projector(title),
                    0,
                    min(len(title), SESSION_DESCRIPTOR_TITLE_MAX_CHARS),
                    SESSION_DESCRIPTOR_TITLE_MAX_CHARS,
                )
        loaded[session_id] = _SearchSessionContext(
            descriptor=descriptor,
            generation_id=source.generation_id,
            conversations={},
            is_subagent=source.recall_visibility == "subagent",
            excerpts={},
        )
    kept: list[RecallSearchHit] = []
    sources_by_anchor: dict[
        tuple[str, str, int | None], tuple[str, Callable[[int, int], str] | None]
    ] = {}
    interim: set[tuple[str, str, int | None]] = set()
    bytes_by_session: dict[str, int] = {}
    for hit in hits:
        context = loaded.get(hit.session_id)
        if context is None or (
            hit.generation_id is not None and hit.generation_id != context.generation_id
        ):
            continue
        remaining = MAX_RESPONSE_BYTES - sum(bytes_by_session.values())
        anchor = (hit.message_id, hit.message_index)
        if sessions is not None and anchor not in context.conversations:
            try:
                neighbors = sessions.recall_context(
                    addresses[hit.session_id],
                    hit.message_id,
                    expected_generation_id=context.generation_id,
                    message_index=hit.message_index,
                    include_source=True if masker else "status",
                    full_text_bytes=remaining if programmatic else None,
                )
            except SessionNotFoundError:
                # Earlier hits for this Session are stale too.
                del loaded[hit.session_id]
                bytes_by_session.pop(hit.session_id, None)
                continue
            context.conversations[anchor] = []
            for item in neighbors:
                if item.get("anchor"):
                    if item.get("interim"):
                        interim.add((hit.session_id, *anchor))
                    if "text" in item:
                        text = item["text"]
                        sources_by_anchor[(hit.session_id, *anchor)] = (
                            text,
                            masker.protected_slice_projector(text),
                        )
                    continue
                text = item["text"]
                if programmatic:
                    item = {**item, "text": masker.mask(text)}
                elif masker:
                    shown, end = _bounded_window(
                        masker.slice_projector(text), 0, min(len(text), 800), 800
                    )
                    item = {**item, "text": shown, "truncated": end < len(text)}
                context.conversations[anchor].append(item)
        if programmatic and len(hit.text) > remaining:
            raise SessionPageTooLargeError
        entry = sources_by_anchor.get((hit.session_id, *anchor))
        if (
            entry
            and hit.end_message_id in (None, hit.message_id)
            and entry[0].startswith(hit.text, hit.source_start)
        ):
            context.excerpts[hit] = (
                _offset_projector(entry[1], hit.source_start) if entry[1] else None
            )
        elif (
            masker
            and hit.source_length is not None
            and (hit.source_start or hit.source_length != len(hit.text))
        ):
            # An edited or missing canonical source cannot establish what was
            # cut at either end of the indexed window.
            continue
        else:
            context.excerpts[hit] = masker.protected_slice_projector(hit.text)
        if programmatic:
            # Stop accumulating neighboring messages before serialization.
            # The bridge checks the final masked, JSON-encoded envelope.
            size = len(hit.text.encode("utf-8")) + sum(
                len(part["text"].encode("utf-8")) for part in context.conversations[anchor]
            )
            if size > remaining:
                raise SessionPageTooLargeError
            bytes_by_session[hit.session_id] = bytes_by_session.get(hit.session_id, 0) + size
        kept.append(hit)
    kept = [hit for hit in kept if hit.session_id in loaded]
    targets: list[JsonObject] = []
    for hit in kept:
        target: JsonObject = {"agent_id": agent_id}
        if (hit.session_id, hit.message_id, hit.message_index) in interim:
            target["interim"] = True
        if include_subagents and loaded[hit.session_id].is_subagent:
            target["include_subagents"] = True
        targets.append(target)
    return kept, targets, loaded


def _offset_projector(project: Callable[[int, int], str], offset: int) -> Callable[[int, int], str]:
    return lambda start, end: project(offset + start, offset + end)


def _bounded_window(
    project: Callable[[int, int], str], start: int, end: int, limit: int
) -> tuple[str, int]:
    """Fit whole replacements while retaining the original character coordinates."""
    while len(shown := project(start, end)) > limit:
        end = max(start, end - (len(shown) - limit))
    return shown, end


def _session_descriptors_for_hits(
    hits: list[RecallSearchHit],
    contexts: dict[str, _SearchSessionContext],
) -> list[JsonObject]:
    seen: set[str] = set()
    descriptors: list[JsonObject] = []
    for hit in hits:
        if hit.session_id in seen:
            continue
        seen.add(hit.session_id)
        context = contexts.get(hit.session_id)
        if context is not None:
            descriptors.append(context.descriptor)
    return descriptors


def _excerpt_bounds(hit: RecallSearchHit, excerpt_chars: int) -> tuple[int, int]:
    if excerpt_chars <= 0 or not hit.text:
        return 0, 0
    if len(hit.text) <= excerpt_chars:
        return 0, len(hit.text)
    anchor = hit.match_start if hit.match_start is not None else len(hit.text) // 2
    start = max(anchor - excerpt_chars // 3, 0)
    end = min(start + excerpt_chars, len(hit.text))
    start = max(end - excerpt_chars, 0)
    return start, end


def _serialized_result_bytes(data: JsonObject) -> int:
    return len(
        json.dumps(tool_success(data), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
