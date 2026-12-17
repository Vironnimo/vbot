"""Soft compaction: cleanup rules that run whenever a new prompt epoch starts.

A new prompt epoch breaks the Provider prompt cache anyway. Soft compaction
uses such moments to clean up the effective context without a summary or a
Model call: when the cache went cold (a pause longer than the route's prompt
cache retention, or another route than the previous request's). A Compaction
never applies the rules: it can start mid-Run, while the Agent still works with
what it just viewed. Canonical history never changes; the edits hold for the
new epoch, so every request of the epoch shows the same notices.

Rules see the request messages as the Model would receive them and return
edits. ``RetireImages`` is the one edit kind so far; it reuses the image
budget's per-epoch retirement. Further kinds (shortening an old Tool Result,
adding a System Reminder) join ``ContextEdit`` with their own application.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby, takewhile
from typing import Protocol

from core.chat._request_images import RequestImageBudget, _ImageKey
from core.chat.messages import ChatMessage, JsonObject, usage_token_is_estimated
from core.usage import CacheProbe, last_request_usage, request_token_count

# Without a stated or learned retention, assume a cache lives a day.
DEFAULT_CACHE_RETENTION_SECONDS = 24 * 60 * 60
# Pauses shorter than this keep every Provider's cache; they are not probed.
_MIN_PROBE_PAUSE_SECONDS = 300


@dataclass(frozen=True)
class SoftCompactionFacts:
    """A likely cold cache or a change of Model route."""

    reason: str
    pause_seconds: float | None = None


@dataclass(frozen=True)
class RetireImages:
    """Replace these delivered images with the seen-image notice for the epoch."""

    keys: tuple[_ImageKey, ...]


ContextEdit = RetireImages


class SoftCompactionRule(Protocol):
    """One cleanup rule: the edits it wants for the request about to start."""

    @property
    def name(self) -> str: ...

    def edits(
        self,
        messages: list[JsonObject],
        budget: RequestImageBudget,
        facts: SoftCompactionFacts,
    ) -> list[ContextEdit]: ...


@dataclass(frozen=True)
class RecentImagesRule:
    """Spend the encoded byte budget on recent Tool images across Run boundaries."""

    name: str = "recent_images"
    tool_bytes: int = 2 * 1024 * 1024
    screenshots: int = 3

    def edits(
        self,
        messages: list[JsonObject],
        budget: RequestImageBudget,
        facts: SoftCompactionFacts,
    ) -> list[ContextEdit]:
        recent = reversed(budget.delivered_images(messages))
        screens: set[tuple[str | None, str]] = set()
        retired: list[_ImageKey] = []
        remaining = self.tool_bytes
        for _, batch in groupby(recent, key=lambda item: item.latest.batch):
            ordinary = []
            for item in batch:
                image = item.latest
                if image.key is None or item.includes_user_image:
                    continue
                if image.screenshot:
                    state = (image.origin, image.key[3])
                    if state in screens or len(screens) >= self.screenshots:
                        retired.extend(item.keys)
                    else:
                        screens.add(state)
                else:
                    ordinary.append(item)
            # Keep a batch together if it can fit on its own. For a single
            # oversized batch, take the newest individual images that fit.
            size = sum(item.latest.size for item in ordinary)
            skip_batch = remaining < size <= self.tool_bytes
            for item in ordinary:
                if skip_batch or item.latest.size > remaining:
                    retired.extend(item.keys)
                else:
                    remaining -= item.latest.size
        return [RetireImages(tuple(retired))] if retired else []


RULES: tuple[SoftCompactionRule, ...] = (RecentImagesRule(),)


def plan_edits(
    messages: list[JsonObject],
    budget: RequestImageBudget,
    facts: SoftCompactionFacts,
    rules: Sequence[SoftCompactionRule] | None = None,
) -> list[ContextEdit]:
    """Every rule's edits for *messages*, in rule order (default: ``RULES``)."""
    return [
        edit
        for rule in (RULES if rules is None else rules)
        for edit in rule.edits(messages, budget, facts)
    ]


def changes_context(edits: Sequence[ContextEdit], budget: RequestImageBudget) -> bool:
    """Whether *edits* change what the current epoch shows."""
    return any(not budget.is_retired(key) for edit in edits for key in edit.keys)


def apply_edits(edits: Sequence[ContextEdit], budget: RequestImageBudget) -> bool:
    """Apply *edits* to a new epoch's *budget*; whether anything changed."""
    changed = False
    for edit in edits:
        changed = budget.retire(list(edit.keys)) or changed
    return changed


def cache_retention_seconds(fixed: int | None, learned: int | None) -> int:
    """How long a route's prompt cache lives: stated, else learned, else a day."""
    if fixed is not None:
        return fixed
    if learned is not None:
        return learned
    return DEFAULT_CACHE_RETENTION_SECONDS


@dataclass(frozen=True)
class CacheState:
    """The cache situation at a Run's first request.

    ``facts`` is set when the cache is cold; ``probe`` when the request would
    reuse the previous request's prefix after a pause worth learning from. A
    soft compaction that changes the context drops the probe.
    """

    facts: SoftCompactionFacts | None
    probe: CacheProbe | None


def cache_state(
    session_messages: Sequence[ChatMessage],
    *,
    provider_id: str,
    public_model: str,
    model_reference: str,
    retention_seconds: Callable[[], int],
    temporary_route: bool = False,
    now: Callable[[], float] = time.time,
) -> CacheState:
    """Find this route's latest request, even after a short fallback elsewhere."""

    def same_route(message: ChatMessage) -> bool:
        # The resolved Connection and Account can match across public aliases.
        if message.reasoning_scope:
            return message.reasoning_scope == model_reference
        return message.model in (public_model, model_reference)

    epoch = takewhile(lambda m: m.role != "compaction_checkpoint", reversed(session_messages))
    requests = (m for m in epoch if m.role == "assistant" and m.model and m.usage is not None)
    previous = next(requests, None)
    switched = previous is not None and not same_route(previous)
    if switched:
        if temporary_route:
            return CacheState(None, None)
        previous = next((message for message in requests if same_route(message)), None)
    no_match = CacheState(SoftCompactionFacts("route_changed") if switched else None, None)
    if previous is None:
        return no_match
    try:
        ended = datetime.fromisoformat(previous.timestamp).timestamp()
    except ValueError:
        return no_match
    pause = max(0.0, now() - ended)
    retention = retention_seconds()
    if switched:
        # Keep a returning route's warm prefix, but never learn retention from
        # two requests separated by a different route.
        return CacheState(None, None) if pause <= retention else no_match
    usage = last_request_usage(previous.usage)
    prefix = request_token_count(usage.get("input_tokens"))
    # A cold cache whose rules change nothing keeps the prefix: still a probe.
    probe = (
        CacheProbe(provider_id, pause, prefix)
        if prefix is not None
        and not usage_token_is_estimated(usage, "input_tokens")
        and pause >= _MIN_PROBE_PAUSE_SECONDS
        else None
    )
    if pause > retention:
        # A second scheduled Run can outlive its own cache while the Session's
        # usual Model is still warm. Only clean up a temporary route's own history.
        if temporary_route and any(not same_route(message) for message in requests):
            return CacheState(None, probe)
        return CacheState(SoftCompactionFacts("cache_cold", pause), probe)
    return CacheState(None, probe)
