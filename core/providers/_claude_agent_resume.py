"""Keep a Claude conversation's canonical history digests and verified native resume point."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field

from core.providers._claude_agent_cache import NativeCache
from core.providers._claude_agent_checkpoint import checkpoint
from core.providers._claude_agent_process import NativeSession
from core.providers._claude_agent_sdk import SDK_POOL
from core.providers._claude_agent_transcript import JsonObject, Restore
from core.providers._claude_agent_wire import ResultCost, StreamState
from core.providers._request_digest import json_digest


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
            current = path.stat()
            if (
                not os.path.samestat(self.stamp, current)
                or current.st_size != self.stamp.st_size
                or current.st_mtime_ns != self.stamp.st_mtime_ns
            ):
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
    idle: asyncio.TimerHandle | None = None
    requests: int = 0

    async def remember(self, current: tuple[bytes, ...], state: StreamState) -> None:
        def digest() -> bytes:
            if self.resume and self.cache:
                self.cache.retain(self.native_id)
            return json_digest(state.assistant())

        assistant = await SDK_POOL.run(digest)
        self.history = (*current, assistant)
        self.resume = None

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
