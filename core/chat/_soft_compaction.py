"""Soft compaction: cleanup rules that run whenever a new prompt epoch starts.

A new prompt epoch breaks the Provider prompt cache anyway. Soft compaction
uses such moments to clean up the effective context without a summary or a
Model call: when the cache went cold (a pause longer than the route's prompt
cache retention, or another route than the previous request's), and at every
Compaction. Canonical history never changes; the edits hold for the new epoch,
so every request of the epoch shows the same notices.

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
from typing import Protocol

from core.chat._request_images import RequestImageBudget, _ImageKey
from core.chat.messages import ChatMessage, JsonObject
from core.usage import CacheProbe, last_request_usage, request_token_count

# Without a stated or learned retention, assume a cache lives a day.
DEFAULT_CACHE_RETENTION_SECONDS = 24 * 60 * 60
# Pauses shorter than this keep every Provider's cache; they are not probed.
_MIN_PROBE_PAUSE_SECONDS = 300


@dataclass(frozen=True)
class SoftCompactionFacts:
    """Why a prompt epoch starts: ``cache_cold``, ``route_changed`` or ``compaction``."""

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
    """Keep the newest delivered images within the latest Tool Results; retire the rest.

    Images the Model has not received yet are never touched.
    """

    name: str = "recent_images"
    keep_images: int = 2
    tool_result_window: int = 20

    def edits(
        self,
        messages: list[JsonObject],
        budget: RequestImageBudget,
        facts: SoftCompactionFacts,
    ) -> list[ContextEdit]:
        delivered = budget.delivered_images(messages)
        if not delivered:
            return []
        tool_results = [
            index for index, message in enumerate(messages) if message.get("role") == "tool"
        ]
        window_start = (
            tool_results[-self.tool_result_window]
            if len(tool_results) >= self.tool_result_window
            else 0
        )
        recent = [key for key, index in delivered if index >= window_start]
        kept = set(recent[-self.keep_images :]) if self.keep_images > 0 else set()
        retired = tuple(key for key, _index in delivered if key not in kept)
        return [RetireImages(retired)] if retired else []


RULES: tuple[SoftCompactionRule, ...] = (RecentImagesRule(),)


def plan_edits(
    messages: list[JsonObject],
    budget: RequestImageBudget,
    facts: SoftCompactionFacts,
    rules: Sequence[SoftCompactionRule] = RULES,
) -> list[ContextEdit]:
    """Every rule's edits for *messages*, in rule order."""
    return [edit for rule in rules for edit in rule.edits(messages, budget, facts)]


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
    retention_seconds: Callable[[], int],
    now: Callable[[], float] = time.time,
) -> CacheState:
    """Compare the Session's previous Model request with the one about to start."""
    previous: ChatMessage | None = None
    for message in reversed(session_messages):
        if message.role == "compaction_checkpoint":
            # The checkpoint started the current epoch; nothing before it is cached.
            break
        if message.role == "assistant" and message.model and message.usage is not None:
            previous = message
            break
    if previous is None:
        return CacheState(None, None)
    if previous.model != public_model:
        return CacheState(SoftCompactionFacts("route_changed"), None)
    try:
        ended = datetime.fromisoformat(previous.timestamp).timestamp()
    except ValueError:
        return CacheState(None, None)
    pause = max(0.0, now() - ended)
    prefix = request_token_count(last_request_usage(previous.usage).get("input_tokens"))
    # A cold cache whose rules change nothing keeps the prefix: still a probe.
    probe = (
        CacheProbe(provider_id, pause, prefix)
        if prefix is not None and pause >= _MIN_PROBE_PAUSE_SECONDS
        else None
    )
    if pause > retention_seconds():
        return CacheState(SoftCompactionFacts("cache_cold", pause), probe)
    return CacheState(None, probe)
