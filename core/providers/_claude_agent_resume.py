"""Keep a Claude conversation's canonical history digests and verified native resume point."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field

from core.providers._claude_agent_cache import NativeCache
from core.providers._claude_agent_checkpoint import checkpoint, input_checkpoint
from core.providers._claude_agent_process import NativeSession
from core.providers._claude_agent_sdk import SDK_POOL
from core.providers._claude_agent_transcript import JsonObject, Restore, prompt_content
from core.providers._claude_agent_wire import ResultCost, StreamState
from core.providers._request_digest import json_digest


def _unchanged(before: os.stat_result, after: os.stat_result) -> bool:
    return (
        os.path.samestat(before, after)
        and before.st_size == after.st_size
        and before.st_mtime_ns == after.st_mtime_ns
    )


@dataclass(frozen=True)
class _Resume:
    """A point in a stopped process, valid only for the Entry's exact history."""

    session_id: str
    through: str
    interrupted: bool
    stamp: os.stat_result

    def prompt(
        self, cache: NativeCache, missing: list[JsonObject], pending: tuple[str, ...], plan: Restore
    ) -> list[JsonObject] | None:
        path = cache.transcript(self.session_id)
        if path is None:
            return None
        try:
            if not _unchanged(self.stamp, path.stat()):
                return None
        except OSError:
            return None
        if self.interrupted:
            # The original input (including any Steer) is already in Claude's
            # transcript. Only an exact retry can consume it without new input.
            return [] if not missing else None
        if not pending:
            if all(m.get("role") == "user" for m in missing) and plan.prompt:
                return plan.prompt
            return None
        results = missing[: len(pending)]
        if (
            len(results) != len(pending)
            or any(m.get("role") != "tool" for m in results)
            or {str(m.get("tool_call_id")) for m in results} != set(pending)
            or any(m.get("role") != "user" for m in missing[len(pending) :])
            or not plan.transcript
        ):
            return None
        # The canonical restore normally puts Results inside its transcript.
        # A native fork ends at the last ToolUse and still needs those Results.
        blocks = plan.transcript[-1]["content"]
        if [b.get("tool_use_id") for b in blocks] != [m.get("tool_call_id") for m in results]:
            return None
        return [*blocks, *plan.prompt]


@dataclass(frozen=True)
class _Turn:
    assistant_uuid: str
    result_ids: tuple[str, ...]
    prompt_uuid: str | None


@dataclass
class Entry:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    session: NativeSession | None = None
    signature: dict[str, bytes] = field(default_factory=dict)
    start_reason: str = "no_session"
    history: tuple[bytes, ...] = ()
    pending_ids: tuple[str, ...] = ()
    result_cost: ResultCost | None = None
    cache: NativeCache | None = None
    resume: _Resume | None = None
    native_id: str = ""
    assistant_uuid: str | None = None
    # Canonical Assistant index -> confirmed SDK boundary in this process.
    turns: dict[int, _Turn] = field(default_factory=dict)
    idle: asyncio.TimerHandle | None = None
    requests: int = 0

    async def remember(
        self,
        current: tuple[bytes, ...],
        state: StreamState,
        assistant_uuid: str | None,
        result_ids: tuple[str, ...],
    ) -> None:
        def digest() -> bytes:
            if self.resume and self.cache:
                self.cache.retain(self.native_id)
            return json_digest(state.assistant())

        assistant = await SDK_POOL.run(digest)
        self.history = (*current, assistant)
        self.resume = None
        self.assistant_uuid = assistant_uuid
        if assistant_uuid and self.cache and self.session:
            self.turns[len(current)] = _Turn(assistant_uuid, result_ids, self.session.prompt_uuid)

    def summary_prefix(
        self, messages: list[JsonObject], current: tuple[bytes, ...]
    ) -> tuple[str, list[JsonObject]] | None:
        """Fork only an exact canonical prefix ending at a confirmed step boundary."""
        if self.cache is None or not self.turns:
            return None
        end = 0
        for old, new in zip(self.history, current, strict=False):
            if old != new:
                break
            end += 1
        if not end or end == len(current) or any(m.get("role") != "user" for m in messages[end:]):
            return None
        path = self.cache.transcript(self.native_id)
        if path is None:
            return None
        try:
            stamp = path.stat()
            if turn := self.turns.get(end):
                through = input_checkpoint(
                    path,
                    session_id=self.native_id,
                    assistant_uuid=turn.assistant_uuid,
                    result_ids=turn.result_ids,
                    prompt_uuid=turn.prompt_uuid,
                )
            elif (turn := self.turns.get(end - 1)) and not messages[end - 1].get("tool_calls"):
                through = checkpoint(
                    path, session_id=self.native_id, assistant_uuid=turn.assistant_uuid
                )
            else:
                return None
            if not through or self.cache.transcript(self.native_id) != path:
                return None
            if not _unchanged(stamp, path.stat()):
                return None
        except OSError:
            return None
        prompt = prompt_content(messages[end:])
        return (through, prompt) if prompt else None

    def save_resume(
        self, *, interrupted: bool, prompt_uuid: str | None, result_ids: tuple[str, ...]
    ) -> _Resume | None:
        """Read only after the native writer has disconnected and flushed its records."""
        cache = self.cache
        if cache is None:
            return None
        if interrupted and self.resume:
            # A failed fork cannot advance the previous confirmed boundary.
            # Reuse the original transcript even after multiple retries.
            cache.retain(self.resume.session_id)
            return self.resume
        if not self.assistant_uuid:
            return None
        path = cache.transcript(self.native_id)
        if path is None:
            return None
        try:
            through = checkpoint(
                path,
                session_id=self.native_id,
                assistant_uuid=self.assistant_uuid,
                prompt_uuid=prompt_uuid if result_ids else None,
                result_ids=result_ids,
            )
            if through:
                cache.retain(self.native_id)
                return _Resume(self.native_id, through, bool(result_ids), path.stat())
        except OSError:
            pass
        return None
