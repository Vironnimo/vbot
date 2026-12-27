"""Bounded, Session-owned snapshots and context-sized views for web_fetch."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from bisect import bisect_right
from collections.abc import Collection
from itertools import chain
from operator import itemgetter
from typing import Any

from core.storage.temp_files import (
    TEMPORARY_FILE_RETENTION,
    TemporaryFileManager,
    artifact_owner,
)
from core.tools._web_fetch_find import (
    MAX_FIND_CHARS,
    MarkdownPage,
    find_spans,
    literal_spans,
    looks_like_pattern,
    pipe_alternatives,
)
from core.tools.tools import ToolContext, tool_failure, tool_success
from core.utils.edit_distance import edit_distance
from core.utils.surrogates import without_lone_surrogates
from core.utils.tokens import estimate_tokens

DEFAULT_MAX_CHARS = 12_000
MIN_CHARS = 200
MAX_CHARS = 30_000
MAX_CONTENT_TOKENS = 4_000
MAX_SAVED_CHARS = 2_000_000
_REF_BODY = r"tmp_[0-9a-hjkmnp-tv-z]{12}"
_REF = re.compile(rf"({_REF_BODY})(?:\.([mp])\.([0-9]{{1,7}}))?")
# The ref in a copied continuation or ref label.
REF_IN_TEXT = re.compile(rf"{_REF_BODY}(?:\.[mp]\.[0-9]{{1,7}})?")
_CATEGORY = "web_fetch"
_RETENTION_HOURS = int(TEMPORARY_FILE_RETENTION[_CATEGORY].total_seconds() // 3600)
_PARTIAL_WARNING = "Saved content is partial (2,000,000-character limit per view)."
# Snapshot limitations worth repeating when a later part is read.
_SERVICE_WARNING = "Service unavailable"
_LASTING_WARNINGS = ("partial", _SERVICE_WARNING)
# Characters a find passage shows before and after its match: a paragraph of
# prose, or about eight lines before and twenty-five after in plain text and code,
# where a match is mostly a name whose definition follows.
_PROSE_PASSAGE = (180, 350)
_CODE_PASSAGE = (300, 900)
# Passages this close together are shown as one, so no text appears twice.
_ADJACENT_CHARS = 120
_MAX_PASSAGES = 12
_PASSAGE_SEPARATOR = "\n\n…\n\n"
# Snapshot sources whose text is not a Markdown rendering: plain text and code
# fetched as is, and text extracted from documents.
_PLAIN_SOURCES = frozenset({"direct", "document"})


class SavedPageError(ValueError):
    """A ref cannot be read.

    ``state`` is what the store can tell: ``malformed``, ``unknown`` (no such saved
    page), ``foreign`` (another conversation's page), ``expired`` or ``unreadable``.
    The message is ``situation`` followed by ``next_step``, which a caller knowing
    more of the call can replace. ``reason`` says the state in one clause for a
    result that fetched the call's url instead; ``url`` is an expired page's address.
    """

    def __init__(
        self,
        code: str,
        state: str,
        situation: str,
        reason: str,
        *,
        next_step: str = "Fetch the page again with url.",
        url: str | None = None,
    ) -> None:
        self.code = code
        self.state = state
        self.situation = situation
        self.reason = reason
        self.url = url
        super().__init__(f"{situation} {next_step}")


def _decode_ref(ref: str) -> tuple[str, str, int]:
    match = _REF.fullmatch(ref)
    if not match or int(match[3] or 0) > MAX_SAVED_CHARS:
        raise SavedPageError(
            "invalid_ref",
            "malformed",
            f'"{ref}" is not a web_fetch ref. Refs come from earlier web_fetch results and '
            "look like tmp_7k2m9x4q1b3c or tmp_7k2m9x4q1b3c.m.12000.",
            "it is not a web_fetch ref",
            next_step="To fetch a page, pass its address as url.",
        )
    return match[1], "page" if match[2] == "p" else "main", int(match[3] or 0)


def _unknown(identifier: str) -> SavedPageError:
    return SavedPageError(
        "invalid_ref",
        "unknown",
        f"No saved page has ref {identifier}: the ref is mistyped, or the page was saved more "
        f"than {_RETENTION_HOURS} hours ago and has been removed.",
        "no saved page has that ref",
    )


def _unreadable(identifier: str) -> SavedPageError:
    return SavedPageError(
        "storage_error",
        "unreadable",
        f"Saved page {identifier} could not be read.",
        "the saved page could not be read",
    )


def _continuation(ref: str, scope: str, offset: int) -> str:
    return f"{ref}.{'p' if scope == 'page' else 'm'}.{offset}"


def _bounded(text: str, max_chars: int, max_tokens: float | None) -> str:
    """The longest prefix within *max_chars* whose estimate stays within *max_tokens*."""
    candidate = text[:max_chars]
    if max_tokens is None or estimate_tokens(candidate)[0] <= max_tokens:
        return candidate
    low, high = 0, len(candidate)
    while low < high:
        middle = (low + high + 1) // 2
        if estimate_tokens(candidate[:middle])[0] <= max_tokens:
            low = middle
        else:
            high = middle - 1
    return candidate[:low]


def save_page(
    context: ToolContext, manager: TemporaryFileManager, data: dict[str, Any]
) -> dict[str, Any]:
    """Store both views once; subsequent calls never fetch or bill a provider."""
    snapshot = dict(data)
    snapshot["page"] = snapshot.get("page", snapshot["content"])
    warnings = list(snapshot.get("warnings", []))
    for key in ("content", "page"):
        if len(snapshot[key]) > MAX_SAVED_CHARS:
            snapshot[key] = snapshot[key][:MAX_SAVED_CHARS]
            if _PARTIAL_WARNING not in warnings:
                warnings.append(_PARTIAL_WARNING)
    if warnings:
        snapshot["warnings"] = warnings
    snapshot["owner"] = page_owner(context)
    snapshot["fetched_at"] = time.time()
    lease = manager.create(_CATEGORY, ".json")
    try:
        snapshot["ref"] = lease.path.stem
        lease.path.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
    finally:
        lease.finish()
    return snapshot


def page_owner(context: ToolContext) -> str:
    """Bind snapshots and the last site to one address and Session generation."""
    address = artifact_owner(context.project_id, context.agent_id, context.session_id)
    # A call outside Chat can have no generation. Keep it separate both from
    # Chat and from old snapshots that identified only an address.
    identity = json.dumps((address, context.session_generation_id))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _snapshot(manager: TemporaryFileManager, identifier: str) -> dict[str, Any]:
    """Read one saved page as stored, or say why it cannot be read."""
    path = manager.root / _CATEGORY / f"{identifier}.json"
    try:
        if path.is_symlink() or path.stat().st_size > MAX_SAVED_CHARS * 16:
            raise ValueError("Invalid saved page.")
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        if without_lone_surrogates(snapshot) is not snapshot:
            raise ValueError("Invalid text in saved page.")
    except FileNotFoundError as error:
        raise _unknown(identifier) from error
    except (OSError, ValueError, RecursionError) as error:
        raise _unreadable(identifier) from error
    if not isinstance(snapshot, dict) or snapshot.get("ref") != identifier:
        raise _unreadable(identifier)
    fetched = snapshot.get("fetched_at")
    if isinstance(fetched, bool) or not isinstance(fetched, (int, float)):
        raise _unreadable(identifier)
    try:
        if not math.isfinite(fetched):
            raise _unreadable(identifier)
    except OverflowError as error:
        raise _unreadable(identifier) from error
    if not all(isinstance(snapshot.get(key), str) for key in ("content", "page", "url")):
        raise _unreadable(identifier)
    if max(len(snapshot["content"]), len(snapshot["page"])) > MAX_SAVED_CHARS:
        raise _unreadable(identifier)
    if not all(isinstance(snapshot.get(key, ""), str) for key in ("source", "requested_url")):
        raise _unreadable(identifier)
    warnings = snapshot.get("warnings", [])
    if not isinstance(warnings, list) or not all(isinstance(item, str) for item in warnings):
        raise _unreadable(identifier)
    return snapshot


def load_page(context: ToolContext, manager: TemporaryFileManager, ref: str) -> dict[str, Any]:
    """Resolve only this Agent's snapshots in this Session, including expiry."""
    identifier, _, _ = _decode_ref(ref)
    snapshot = _snapshot(manager, identifier)
    if snapshot.get("owner") != page_owner(context):
        raise SavedPageError(
            "invalid_ref",
            "foreign",
            f"Saved page {identifier} belongs to another conversation; a saved page can be "
            "read only in the conversation that fetched it.",
            "it belongs to another conversation",
            next_step="Fetch the page with url.",
        )
    if time.time() - snapshot["fetched_at"] > TEMPORARY_FILE_RETENTION[_CATEGORY].total_seconds():
        raise SavedPageError(
            "page_expired",
            "expired",
            f"Saved page {identifier} of {snapshot['url']} expired: saved pages last "
            f"{_RETENTION_HOURS} hours.",
            "it expired",
            next_step=f"Fetch it again with {_call({'url': snapshot['url']})}.",
            url=snapshot["url"],
        )
    return snapshot


# Edits that turn a mistyped ref into one of the conversation's refs: a copy slip
# such as two swapped characters. Refs are random, so another conversation's ref
# or an unrelated one of this conversation is never this close.
_REF_TYPOS = 2
_REF_SHAPE = re.compile(r"tmp_([0-9a-z]{10,14})(?:\.[mp]\.[0-9]{1,7})?")


def similar_refs(
    context: ToolContext, manager: TemporaryFileManager, ref: str
) -> list[tuple[str, str]]:
    """Return this conversation's readable saved pages whose ref differs from ``ref`` by a typo.

    Each entry is the ref and the page's address. Only files whose name is that
    close are read, so the lookup stays cheap however many pages are saved.
    """
    shape = _REF_SHAPE.fullmatch(ref.strip().lower())
    if shape is None:
        return []
    try:
        names = [path.stem for path in (manager.root / _CATEGORY).glob("tmp_*.json")]
    except OSError:
        return []
    found = []
    for name in sorted(names):
        if name[4:] == shape[1] or edit_distance(shape[1], name[4:], _REF_TYPOS) > _REF_TYPOS:
            continue
        try:
            snapshot = load_page(context, manager, name)
        except SavedPageError:
            continue
        found.append((name, snapshot["url"]))
    return found


def page_matches_url(snapshot: dict[str, Any], url: str) -> bool:
    """Return whether a url names the saved page: its final or requested address."""
    return url in {snapshot["url"], snapshot.get("requested_url")}


def _call(arguments: Any) -> str:
    return json.dumps(arguments, ensure_ascii=False)


def _continue_find(ref: str, term: str) -> str:
    # A JSON-looking term in a continuation still names this one literal search.
    return _call({"ref": ref, "find": [term] if term.lstrip().startswith("[") else term})


def _note(snapshot: dict[str, Any], *, first_read: bool, scope: str) -> str:
    """Fold the snapshot's limitations into one sentence group for this view."""
    notes = []
    for warning in snapshot.get("warnings", []):
        if not isinstance(warning, str):
            continue
        if warning.startswith("Main content shown"):
            if first_read and scope == "main":
                notes.append(
                    "Only the main content is shown; find also searches navigation, "
                    "sidebars and footers."
                )
        elif warning.startswith("Embedded or interactive"):
            if first_read:
                notes.append("Embedded or interactive content appears as labels or links.")
        elif (
            first_read
            or snapshot.get("source") == "document"
            or any(marker in warning for marker in _LASTING_WARNINGS)
        ):
            notes.append(warning)
    return " ".join(notes)


def _read_text(
    snapshot: dict[str, Any],
    text: str,
    scope: str,
    offset: int,
    max_chars: int,
    max_tokens: float | None,
) -> dict[str, Any]:
    ref = snapshot["ref"]
    content = _bounded(text[offset:], max_chars, max_tokens)
    end = offset + len(content)
    data: dict[str, Any] = {}
    if offset > 0 or end < len(text) or scope == "page":
        view = " of the whole page" if scope == "page" else ""
        data["shown"] = f"characters {offset + 1}-{end} of {len(text)}{view}"
    if end < len(text):
        data["more"] = (
            f"{len(text) - end} more characters. Continue with "
            f"{_call({'ref': _continuation(ref, scope, end)})}, or search the page with "
            f"{_call({'ref': ref, 'find': '...'})}."
        )
    data["content"] = content
    return data


def _passage_window(
    text: str, offset: int, start: int, end: int, size: tuple[int, int]
) -> tuple[int, int]:
    """Return the passage around text[start:end], cut at line ends where lines are short."""
    first = max(offset, start - size[0])
    last = min(len(text), end + size[1])
    if first > offset and text[first - 1] != "\n":
        line_start = text.find("\n", first, start)
        if line_start != -1:
            first = line_start + 1
    if last < len(text) and text[last - 1] != "\n":
        line_end = text.rfind("\n", end, last)
        if line_end != -1:
            last = line_end + 1
    return first, last


def _search_scope(snapshot: dict[str, Any], text: str, scope: str, offset: int) -> str:
    if _is_cut(snapshot, text):
        return (
            f"after character {offset} of the saved part"
            if offset
            else f"in {_SAVED_PART_NAMES[scope]}"
        )
    return f"after character {offset}" if offset else f"in {_VIEW_NAMES[scope]}"


def _covers(windows: list[tuple[int, int]], span: tuple[int, int]) -> bool:
    index = bisect_right(windows, span[0], key=itemgetter(0)) - 1
    return index >= 0 and windows[index][1] >= span[1]


def _include_window(
    text: str,
    windows: list[tuple[int, int]],
    window: tuple[int, int],
    remaining: int,
    max_tokens: float | None,
) -> int | None:
    """Merge a fitting passage and return its cost without rebuilding the full page."""
    first, last = window
    gap = len(_PASSAGE_SEPARATOR)
    left = bisect_right(windows, first, key=itemgetter(0))
    if left and first <= windows[left - 1][1] + gap:
        left -= 1
    right = bisect_right(windows, last + gap, key=itemgetter(0))
    replaced = windows[left:right]
    if replaced:
        first = min(first, replaced[0][0])
        last = max(last, replaced[-1][1])
    cost = last - first + (gap if windows else 0) - sum(b - a + gap for a, b in replaced)
    if cost > remaining:
        return None
    windows[left:right] = [(first, last)]
    if max_tokens is not None and estimate_tokens(_passages_text(text, windows))[0] > max_tokens:
        windows[left : left + 1] = replaced
        return None
    return cost


def _passages_text(text: str, windows: list[tuple[int, int]]) -> str:
    return _PASSAGE_SEPARATOR.join(text[first:last] for first, last in windows)


def _markdown_page(snapshot: dict[str, Any]) -> MarkdownPage | None:
    source = snapshot.get("source")
    if source in _PLAIN_SOURCES:
        return None
    return MarkdownPage(snapshot["url"], from_html=source in {"direct-html", "browser"})


def _find_guidance(queries: Collection[str]) -> str:
    if any(looks_like_pattern(query) for query in queries):
        return "find treats regular expressions as literal text. Try one word from the pattern."
    if any(len(query.split()) > 1 for query in queries):
        return "Try one distinctive word or number from a phrase."
    return "Try another word or spelling."


def _find_terms(
    snapshot: dict[str, Any],
    text: str,
    scope: str,
    offset: int,
    terms: list[str],
    max_chars: int,
    max_tokens: float | None,
) -> dict[str, Any]:
    markdown = _markdown_page(snapshot)
    streams = {
        term: literal_spans(text, term, markdown=markdown, offset=offset)
        for term in dict.fromkeys(terms)
    }
    # Allocate one occurrence per term each round. Shorter lists finish naturally
    # and leave their share to the others. Fully visible occurrences cost no space.
    windows: list[tuple[int, int]] = []
    shown = dict.fromkeys(streams, 0)
    pending: dict[str, tuple[int, int]] = {}
    active = streams.copy()
    share = max_chars // len(active)
    token_share = max_tokens / len(active) if max_tokens is not None else None
    remaining = max_chars
    before, after = _CODE_PASSAGE if snapshot.get("source") == "direct" else _PROSE_PASSAGE
    size = (min(before, share // 5), min(after, share // 2))
    while active:
        for term, matches in tuple(active.items()):
            span = next(matches, None)
            if span is None:
                del active[term]
                continue
            if not _covers(windows, span):
                first, last = _passage_window(text, offset, *span, size)
                end = first + len(_bounded(text[first:last], share, token_share))
                if end < span[1]:
                    first = span[0]
                    end = max(span[1], first + len(_bounded(text[first:last], share, token_share)))
                window = (first, end)
                cost = _include_window(text, windows, window, remaining, max_tokens)
                if cost is None and not shown[term]:
                    # Keep a rare term's first hit when its text fits without context.
                    cost = _include_window(text, windows, span, remaining, max_tokens)
                if cost is None:
                    pending[term] = span
                    del active[term]
                    continue
                remaining -= cost
            shown[term] += 1

    # A passage accepted for a later term can also reveal hits of a term that
    # already ran out of space. Count the actual excerpts and resume at the first gap.
    counts = []
    more = []
    for term, matches in streams.items():
        omitted = 0
        if term in pending:
            for span in chain((pending[term],), matches):
                if _covers(windows, span):
                    shown[term] += 1
                else:
                    if omitted == 0:
                        ref = _continuation(snapshot["ref"], scope, span[0])
                        more.append(_continue_find(ref, term))
                    omitted += 1
        total = shown[term] + omitted
        count = f"{shown[term]} of {total} shown" if total else "no match"
        counts.append(f"{_call(term)}: {count}")

    searched = _search_scope(snapshot, text, scope, offset)
    if not windows and not more:
        message = f"No match {searched} for any of {', '.join(map(_call, streams))}."
        if max_tokens is not None:
            message += f" Formatting is ignored. {_find_guidance(streams)}"
        return {"content": message}
    data = {"shown": f"Matches {searched}:\n" + "\n".join(counts)}
    if more:
        data["more"] = "Continue each search from its first unshown match:\n" + "\n".join(more)
    data["content"] = _passages_text(text, windows)
    return data


def _find_text(
    snapshot: dict[str, Any],
    text: str,
    scope: str,
    offset: int,
    find: str,
    max_chars: int,
    max_tokens: float,
) -> dict[str, Any]:
    ref = snapshot["ref"]
    before, after = _CODE_PASSAGE if snapshot.get("source") == "direct" else _PROSE_PASSAGE
    # A small max_chars from older history still shows the match and its read-on call.
    size = (min(before, max_chars // 5), min(after, max_chars // 2))
    spans: list[list[int]] = []
    shortened: str | None = None
    next_offset = None

    def read_on(last: int) -> str:
        return f"Read on with {_call({'ref': _continuation(ref, scope, last)})}"

    def render(passages: list[list[int]]) -> str:
        parts = []
        for first, last in passages:
            passage = text[first:last].rstrip("\n")
            if last < len(text):
                passage += f"\n{read_on(last)}"
            parts.append(passage)
        return "\n\n".join(parts)

    # Plain text and code, and document text, carry no Markdown syntax to read past.
    found = find_spans(text, find, markdown=_markdown_page(snapshot), offset=offset)
    for position, match_end in found.spans:
        first, last = _passage_window(text, offset, position, match_end, size)
        if spans and first <= spans[-1][1] + _ADJACENT_CHARS:
            if last <= spans[-1][1]:
                continue
            trial = [*spans[:-1], [spans[-1][0], last]]
        elif len(spans) >= _MAX_PASSAGES:
            next_offset = position
            break
        else:
            trial = [*spans, [first, last]]
        rendered = render(trial)
        if _bounded(rendered, max_chars, max_tokens) == rendered:
            spans = trial
            shortened = None
        elif spans:
            if match_end > spans[-1][1]:
                next_offset = position
                break
        else:
            # Spend the excerpt budget on the match before surrounding text or the read-on call.
            shortened = _bounded(text[first:last], max_chars, max_tokens)
            if first + len(shortened) < match_end and first < position:
                first = position
                shortened = _bounded(text[first:last], max_chars, max_tokens)
            spans = [[first, first + len(shortened)]]
    # A view cut at a size limit was searched only as far as it was saved; a 2,000,000-
    # character JSON file read "No ... match ... in the whole page" (2026-10-20).
    searched = _search_scope(snapshot, text, scope, offset)
    # "a|b" not found as written was searched as alternatives; the result names them.
    queries = found.alternatives or (find,)
    searched_for = (
        "any of " + ", ".join(map(_call, found.alternatives)) if found.alternatives else _call(find)
    )
    if not spans:
        sections = (
            ", including navigation and footers"
            if scope == "page" and snapshot["page"] != snapshot["content"]
            else ""
        )
        return {
            "content": (
                f"No word-for-word match for {searched_for} {searched} ({len(text)} "
                f"characters{sections}). Formatting is ignored. {_find_guidance(queries)}"
            )
        }
    count = f"{len(spans)} passage{'s' if len(spans) != 1 else ''}"
    # Matches only inside longer words are not the text searched for, as "used by"
    # in "caused by" is not.
    words = ", ".join(_call(word) for word in found.inside_words)
    words = f", only inside longer words such as {words}" if words else ""
    data: dict[str, Any] = {"shown": f"{count} matching {searched_for} {searched}{words}"}
    more = []
    if next_offset is not None:
        more.append(
            "More matches. Continue with "
            f"{_continue_find(_continuation(ref, scope, next_offset), find)}."
        )
    if shortened is not None and spans[-1][1] < len(text):
        more.append(read_on(spans[-1][1]))
    if more:
        data["more"] = "\n".join(more)
    data["content"] = render(spans) if shortened is None else shortened
    return data


_VIEW_NAMES = {"main": "the main content", "page": "the whole page"}
_SAVED_PART_NAMES = {
    "main": "the saved part of the main content",
    "page": "the saved part of the page",
}


def _is_cut(snapshot: dict[str, Any], text: str) -> bool:
    """Whether the search covers a limited extraction rather than the whole page."""
    warnings = snapshot.get("warnings", [])
    if _PARTIAL_WARNING in warnings and len(text) >= MAX_SAVED_CHARS:
        return True
    return any(
        snapshot.get("source") == "document" or "partial" in warning
        for warning in warnings
        if warning != _PARTIAL_WARNING and not warning.startswith(_SERVICE_WARNING)
    )


def _past_the_end(snapshot: dict[str, Any], scope: str, offset: int) -> str:
    """Say that a position lies past the end of a view, and which call reads on.

    Continuation refs name their view (``.m.`` main content, ``.p.`` whole page);
    a ref copied with the other letter points into the other view, which can
    hold that position: name that call (an Agent sent ``.m.`` for a find
    passage's ``.p.`` ref, 2026-10-13).
    """
    other = "main" if scope == "page" else "page"
    length = len(snapshot["page" if scope == "page" else "content"])
    situation = (
        f"Position {offset} is {'at' if offset == length else 'past'} the end of "
        f"{_VIEW_NAMES[scope]} of saved page {snapshot['ref']} ({length} characters)."
    )
    if offset < len(snapshot["page" if other == "page" else "content"]):
        ref = _continuation(snapshot["ref"], other, offset)
        return (
            f"{situation} In {_VIEW_NAMES[other]}, {ref} reads on from there: "
            f"{_call({'ref': ref})}."
        )
    return f"{situation} Read it from the start with {_call({'ref': snapshot['ref']})}."


def read_page(
    snapshot: dict[str, Any], arguments: dict[str, Any], estimate_factor: float | None = 1.0
) -> dict[str, Any]:
    """Return a contiguous part or literal search hits with copyable follow-up calls.

    The part holds about ``MAX_CONTENT_TOKENS`` tokens of the calling Model:
    *estimate_factor* corrects the shared estimator for it. Python has no
    calling Model budget (None), only the explicit request and snapshot bounds.
    """
    find = arguments.get("find")
    ref = arguments.get("ref", snapshot["ref"])
    identifier, view, cursor = _decode_ref(ref)
    scope = arguments.get("scope", "page" if find and ref == identifier else view)
    text = snapshot["page" if scope == "page" else "content"]
    offset = arguments.get("offset", cursor if scope == view else 0)
    if offset and offset >= len(text):
        return tool_failure(
            "invalid_arguments", _past_the_end(snapshot, scope, offset), retryable=False
        )
    if estimate_factor is None:
        max_chars = arguments.get("max_chars", MAX_SAVED_CHARS)
        max_tokens = None
    else:
        max_chars = arguments.get("max_chars", DEFAULT_MAX_CHARS)
        max_tokens = (
            MAX_CONTENT_TOKENS / estimate_factor if estimate_factor > 0 else MAX_CONTENT_TOKENS
        )
    data: dict[str, Any] = {
        key: snapshot[key]
        for key in ("url", "title", "author", "published")
        if isinstance(snapshot.get(key), str) and snapshot[key]
    }
    data["ref"] = snapshot["ref"]
    notes = []
    if text and (decoded := arguments.get("decoded_terms")):
        assert isinstance(find, str)
        matches = literal_spans(text, find, markdown=_markdown_page(snapshot), offset=offset)
        if len(find) > MAX_FIND_CHARS or next(matches, None) is None:
            find = decoded
            notes.append("Read find as a JSON list of search terms.")
    if isinstance(find, list) and len(find) == 1:
        find = find[0]
    if max_tokens is None and isinstance(find, str):
        # Stream single searches too. No passage count limit or read-on text
        # belongs in the passages a program receives.
        alternatives = pipe_alternatives(find)
        if (
            alternatives
            and next(
                literal_spans(text, find, markdown=_markdown_page(snapshot), offset=offset), None
            )
            is None
        ):
            find = list(alternatives)
        else:
            find = [find]
    if not text and snapshot.get("source") == "document":
        data["content"] = (
            "This document has no extractable text. Use a version with selectable text."
        )
    elif isinstance(find, list):
        data.update(_find_terms(snapshot, text, scope, offset, find, max_chars, max_tokens))
    elif find:
        assert max_tokens is not None
        data.update(_find_text(snapshot, text, scope, offset, find, max_chars, max_tokens))
    else:
        data.update(_read_text(snapshot, text, scope, offset, max_chars, max_tokens))
    note = _note(snapshot, first_read=offset == 0 and not find, scope=scope)
    if note:
        notes.append(note)
    if notes:
        data["note"] = " ".join(notes)
    return tool_success(data)
