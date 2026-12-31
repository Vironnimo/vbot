"""Runtime-owned native Claude sessions; canonical vBot history stays authoritative."""

from __future__ import annotations

import asyncio
import contextlib
import re
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from datetime import UTC, tzinfo
from typing import TYPE_CHECKING, Any

from core.providers._claude_agent_auth import (
    AUTH_CHECK_FAILED_MESSAGE,
    AUTH_STATUS_POOL,
    read_login_status,
)
from core.providers._claude_agent_cache import NativeCache
from core.providers._claude_agent_process import STARTUP_SECONDS, NativeSession, _working_root
from core.providers._claude_agent_resume import Entry
from core.providers._claude_agent_sdk import SDK_POOL, PendingTools, executable, load_sdk, options
from core.providers._claude_agent_transcript import (
    JsonObject,
    Restore,
    continuation_message,
    prompt_content,
    restore,
)
from core.providers._claude_agent_wire import StreamState, kind
from core.providers._native_agent_wire import Conversation
from core.providers._request_digest import json_digest
from core.providers.adapter import current_image_upload
from core.providers.errors import ProviderAuthError, ProviderError
from core.storage import TemporaryFileManager
from core.utils.logging import get_logger
from core.utils.retry import stream_packet_received
from core.utils.workers import SharedRefresh, finish_despite_cancel, settle_before_cancelling

if TYPE_CHECKING:
    from core.sessions import SessionAddress

IDLE_SECONDS = 300.0
# Keep a stopped conversation through Chat's recovery window, then return
# entirely to vBot history. Cold copies share a separate, bounded LRU.
CACHE_SECONDS = 1800.0
MAX_CACHED_SESSIONS = 16
CONTEXT_DISCOVERY_SECONDS = 60.0
MAX_SESSIONS = 16
CAPACITY_WAIT_SECONDS = 30.0
#: The usage probe's bound: start, one minimal Model response, and its result.
USAGE_PROBE_SECONDS = 60.0
#: Claude Code's moving alias for its smallest Model; it resolves to the current one.
USAGE_PROBE_MODEL = "haiku"

_LOGGER = get_logger("providers.claude_agent")


def _fingerprints(
    model: str,
    system: str,
    tools: list[JsonObject],
    controls: JsonObject,
    messages: list[JsonObject],
) -> tuple[dict[str, bytes], tuple[bytes, ...]]:
    # Keep the reason for a settings mismatch identifiable without retaining
    # the settings, messages or image payloads in idle Sessions.
    return {
        "model": json_digest(model),
        "system": json_digest(system),
        "tools": json_digest(tools),
        "controls": json_digest(controls),
    }, tuple(json_digest(continuation_message(m)) for m in messages)


class ClaudeAgentBusyError(ProviderError):
    """The native process budget is occupied by work that cannot be evicted."""

    def __init__(self) -> None:
        super().__init__(
            "All Claude Agent process slots are busy. Try again shortly.", retryable=True
        )


class ClaudeAgentSessions:
    """Bound native processes across short-lived adapters, isolated by Session generation."""

    def __init__(
        self,
        *,
        native_factory: Callable[..., NativeSession] = NativeSession,
        temporary_files: TemporaryFileManager | None = None,
        executable_path: Callable[[], str | None] | None = None,
        usage_observer: Callable[[], Callable[[JsonObject], None]] | None = None,
        on_auth_error: Callable[[bool], None] | None = None,
        on_auth_success: Callable[[bool], None] | None = None,
    ) -> None:
        self._entries: dict[Conversation, Entry] = {}
        self._temporary: set[NativeSession] = set()
        self._cache_files = temporary_files if native_factory is NativeSession else None
        self._closing: set[asyncio.Task[None]] = set()
        if native_factory is NativeSession:

            def create(
                client_options: Any,
                pending: PendingTools,
                sdk: Any,
                *,
                restore: Restore | None = None,
            ) -> NativeSession:
                if temporary_files is None:
                    raise ProviderError(
                        "Claude Agent requires a Runtime or an explicit temporary-file manager.",
                        retryable=False,
                    )
                return NativeSession(
                    client_options,
                    pending,
                    sdk,
                    temporary_files=temporary_files,
                    observe_usage=usage_observer() if usage_observer else None,
                    restore=restore,
                )

            self._factory = create
        else:
            self._factory = native_factory
        self._executable_path = executable_path
        self._login_checks: dict[str, SharedRefresh[JsonObject]] = {}
        self._on_auth_error = on_auth_error
        self._on_auth_success = on_auth_success
        self._admission = asyncio.Lock()
        self._capacity_changed = asyncio.Event()
        self._epoch = 0
        self._auth_error_epoch = 0
        self._closed = False

    def _executable(self) -> str:
        if self._executable_path is None:
            return executable()
        return executable(self._executable_path())

    async def probe_login(self) -> JsonObject:
        try:
            path = await SDK_POOL.run(self._executable)
        except ProviderAuthError as error:
            return {"status": "missing", "message": str(error)}
        except OSError:
            return {"status": "check_failed", "message": AUTH_CHECK_FAILED_MESSAGE}
        return await self._refresh_login_status(path)

    async def _refresh_login_status(self, path: str) -> JsonObject:
        check = self._login_checks.get(path)
        if check is None:
            check = self._login_checks[path] = SharedRefresh(
                lambda: AUTH_STATUS_POOL.run(read_login_status, path), name="claude-auth-status"
            )
        return await check.run()

    async def probe(self, *, check_context: bool = True) -> JsonObject:
        epoch = self._epoch
        try:
            if self._closed:
                raise ProviderError("Claude Agent is closed.", retryable=False)
            sdk = await SDK_POOL.run(load_sdk)
            path = await SDK_POOL.run(self._executable)
            if epoch != self._epoch:
                raise ProviderError("Claude Agent was closed during discovery.", retryable=False)
            pending = PendingTools([])
            await self._make_space()
            if epoch != self._epoch:
                raise ProviderError("Claude Agent was closed during discovery.", retryable=False)
            native = self._factory(options(sdk, path), pending, sdk)
            self._temporary.add(native)
            try:
                async with asyncio.timeout(STARTUP_SECONDS):
                    info = await asyncio.shield(native.ready)
                match = re.match(r"^(\d+)\.(\d+)\.(\d+)", native.version)
                if (
                    check_context
                    and info.get("connected") is True
                    and "models" in info
                    and match
                    and tuple(map(int, match.groups())) >= (2, 1, 257)
                ):
                    try:
                        async with asyncio.timeout(CONTEXT_DISCOVERY_SECONDS):
                            for model in info["models"]:
                                try:
                                    async with asyncio.timeout(5):
                                        await native.client.set_model(model["value"])
                                        usage = await native.client.get_context_usage()
                                        window = usage.get("rawMaxTokens")
                                        if (
                                            isinstance(window, int)
                                            and not isinstance(window, bool)
                                            and window > 0
                                        ):
                                            model["contextWindow"] = window
                                except Exception:
                                    # Missing optional capacity keeps the login and catalog.
                                    info["context_discovery_incomplete"] = True
                                    continue
                    except TimeoutError:
                        info["context_discovery_incomplete"] = True
                return info
            finally:
                await finish_despite_cancel(self._stop_native(native))
        except ClaudeAgentBusyError:
            return {
                "connected": False,
                "status": "busy",
                "message": "Try again after an active Run finishes.",
                "models": [],
                "subscription": False,
            }
        except ProviderAuthError as error:
            return {
                "connected": False,
                "status": "missing",
                "message": str(error),
                "models": [],
                "subscription": False,
            }
        except Exception:
            return {
                "connected": False,
                "status": "unavailable",
                "message": (
                    "Claude Code could not be checked. Run `claude auth login` on the vBot server."
                ),
                "models": [],
                "subscription": False,
            }

    async def probe_usage(self) -> None:
        """Send one minimal request so Claude Code reports its subscription windows.

        Claude Code reports them only beside a Model response, once per process;
        the native observation callback records them. Usage is optional, so a
        failure, a busy process budget or a non-subscription login only ends
        the probe.
        """
        epoch = self._epoch
        try:
            if self._closed:
                return
            sdk = await SDK_POOL.run(load_sdk)
            path = await SDK_POOL.run(self._executable)
            if epoch != self._epoch:
                return
            await self._make_space()
            if epoch != self._epoch:
                return
            client_options = options(
                sdk,
                path,
                model=USAGE_PROBE_MODEL,
                system="Reply with OK.",
                controls={"max_tokens": 16, "thinking": {"type": "disabled"}},
            )
            native = self._factory(client_options, PendingTools([]), sdk)
            self._temporary.add(native)
            try:
                async with asyncio.timeout(USAGE_PROBE_SECONDS):
                    info = await native.start()
                    if info.get("subscription") is not True:
                        return
                    await native.send([{"type": "text", "text": "OK"}])
                    await native.turn_done.wait()
            finally:
                await finish_despite_cancel(self._stop_native(native))
        except Exception as error:
            _LOGGER.info("Claude usage probe failed (error=%s)", type(error).__name__)

    def _require_active(self, conversation: Conversation | None, entry: Entry) -> None:
        # A Session close removes its entry before waiting on its lock. Check
        # ownership after worker hops, especially before authorizing Tools.
        if self._closed or (
            conversation is not None and self._entries.get(conversation) is not entry
        ):
            raise ProviderError("Claude Agent Session was closed.", retryable=False)

    @contextlib.asynccontextmanager
    async def _admit(self, conversation: Conversation | None) -> AsyncIterator[Entry]:
        if self._closed:
            raise ProviderError("Claude Agent is closed.", retryable=False)
        entry = self._entries.get(conversation) if conversation is not None else None
        if entry is None:
            entry = Entry()
            if conversation is not None:
                self._entries[conversation] = entry
        elif conversation is not None:
            # Dict insertion order is the native process's least-recent-use order.
            self._entries.pop(conversation)
            self._entries[conversation] = entry
        if entry.idle:
            entry.idle.cancel()
            entry.idle = None
        entry.requests += 1
        try:
            async with entry.lock:
                self._require_active(conversation, entry)
                yield entry
        finally:
            entry.requests -= 1
            self._capacity_changed.set()
            if conversation is not None:
                self._settle_idle(conversation, entry)

    def _settle_idle(self, conversation: Conversation, entry: Entry) -> None:
        # A cancelled waiter can leave while retirement owns the lock, between
        # closing the process and publishing its checkpoint. Let the last owner
        # decide whether the conversation needs a timer or can be forgotten.
        if entry.requests or entry.lock.locked() or self._entries.get(conversation) is not entry:
            return
        if entry.session is None and entry.resume is None:
            self._entries.pop(conversation)
        elif entry.session is None or not entry.pending_ids:
            self._arm_idle(conversation, entry)

    async def stream(
        self,
        *,
        conversation: Conversation | None,
        messages: list[JsonObject],
        system: str,
        model: str,
        tools: list[JsonObject],
        controls: JsonObject,
        display_timezone: tzinfo = UTC,
        compaction_source: Conversation | None = None,
    ) -> AsyncGenerator[JsonObject]:
        async with self._admit(conversation) as entry:
            complete = False
            fresh_native_turn = False
            prior_result_cost = None
            result_ids: tuple[str, ...] = ()
            interrupted = False
            current: tuple[bytes, ...] = ()
            auth_epoch = self._auth_error_epoch
            try:
                conversation_messages = messages_without_system(messages)
                signature: dict[str, bytes] = {}
                if conversation is not None or compaction_source is not None:
                    signature, current = await SDK_POOL.run(
                        _fingerprints, model, system, tools, controls, conversation_messages
                    )
                self._require_active(conversation, entry)
                if entry.session or entry.resume:
                    changed = [
                        f"{key}_changed"
                        for key, digest in signature.items()
                        if entry.signature.get(key) != digest
                    ]
                    if changed:
                        await self._stop_entry(entry, reason=",".join(changed))
                    elif entry.history != current[: len(entry.history)]:
                        await self._stop_entry(entry, reason="history_changed")
                if entry.session and entry.session.closed:
                    await self._suspend(entry, reason="process_closed")
                if entry.session is not None:
                    missing = conversation_messages[len(entry.history) :]
                    if not missing:
                        raise ProviderError(
                            "Claude Agent received no new conversation input.", retryable=False
                        )
                    # Input the live process cannot take as its next turn restores instead.
                    previous = entry.result_cost if not entry.pending_ids else None
                    entry.result_cost = None
                    auth_epoch = self._auth_error_epoch
                    result_ids = entry.pending_ids
                    if await self._continue_live(entry, missing, conversation):
                        prior_result_cost = previous
                    else:
                        await self._stop_entry(entry, reason="incompatible_input")
                if entry.session is None:
                    result_ids = ()
                    if compaction_source is not None:
                        entry.signature, entry.history = signature, current
                    prompt, fresh_native_turn = await self._start(
                        entry,
                        conversation,
                        conversation_messages,
                        model,
                        system,
                        tools,
                        controls,
                        compaction_source=compaction_source,
                    )
                    assert entry.session is not None
                    entry.signature = signature
                    self._require_active(conversation, entry)
                    auth_epoch = self._auth_error_epoch
                    await entry.session.send(prompt)
                    del prompt
                native = entry.session
                assistant_uuid = None
                interrupted = True
                state = StreamState(
                    native.pending.names,
                    subscription=native.info.get("subscription") is True,
                    fresh_native_turn=fresh_native_turn,
                    prior_result_cost=prior_result_cost,
                    display_timezone=display_timezone,
                )
                while True:
                    native_message = await native.events.get()
                    stream_packet_received()
                    if isinstance(native_message, Exception):
                        raise native_message
                    if kind(native_message) == "assistant":
                        assistant_uuid = native_message.get("uuid")
                    elif (
                        kind(native_message) == "stream_event"
                        and native_message.get("event", {}).get("type") == "message_start"
                    ):
                        assistant_uuid = None
                    if (
                        kind(native_message) == "system"
                        and native_message.get("subtype") == "init"
                        and tools
                    ):
                        data = native_message.get("data", native_message)
                        servers = data.get("mcp_servers", [])
                        if not any(
                            server.get("name") == "vbot" and server.get("status") == "connected"
                            for server in servers
                        ):
                            raise ProviderError(
                                "Claude Code could not connect to vBot's Tool bridge.",
                                retryable=False,
                            )
                    if kind(native_message) == "result" and (
                        usage := state.result_usage(native_message)
                    ):
                        yield usage
                    deltas = state.consume(native_message)
                    if (
                        kind(native_message) == "stream_event"
                        and deltas
                        and deltas[-1]["type"] == "finish"
                    ):
                        interrupted = False
                        # AssistantMessages are content blocks, not API-message boundaries.
                        # Settle every sibling Call and final Usage before yielding finish.
                        if deltas[-1]["reason"] == "tool_calls":
                            for call in state.calls:
                                native.pending.expect(str(call["id"]), call["name"])
                            entry.pending_ids = tuple(str(call["id"]) for call in state.calls)
                            if conversation is not None:
                                await entry.remember(current, state, assistant_uuid, result_ids)
                            self._require_active(conversation, entry)
                            complete = True
                            self._confirm_auth(auth_epoch, native)
                        for delta in deltas:
                            yield delta
                        return
                    if kind(native_message) == "result":
                        # Consumers can close at finish: publish settled state before yielding it.
                        if conversation is not None:
                            await entry.remember(current, state, assistant_uuid, result_ids)
                            entry.pending_ids = ()
                        self._require_active(conversation, entry)
                        entry.result_cost = state.result_cost
                        complete = True
                        self._confirm_auth(auth_epoch, native)
                    for delta in deltas:
                        yield delta
                    if kind(native_message) == "result":
                        return
            except ProviderAuthError:
                interrupted = False
                failed = entry.session
                verified = failed is not None and failed.info.get("connected") is True
                if verified:
                    self._auth_error_epoch += 1
                if self._on_auth_error is not None:
                    self._on_auth_error(verified)
                raise
            except ProviderError as error:
                interrupted = interrupted and error.retryable
                raise
            finally:
                if (
                    interrupted
                    and not complete
                    and entry.cache is not None
                    and conversation is not None
                    and self._entries.get(conversation) is entry
                ):
                    if result_ids:
                        # Only a live MCP handoff has already consumed Results
                        # and steering in a provider-specific representation.
                        # A normal user prompt replays once after the previous
                        # confirmed Assistant, preserving its exact text.
                        entry.history = current
                        entry.pending_ids = ()
                    await finish_despite_cancel(
                        self._suspend(
                            entry, reason="interrupted", interrupted=True, result_ids=result_ids
                        )
                    )
                elif not complete or conversation is None:
                    await finish_despite_cancel(self._stop_entry(entry))

    @contextlib.asynccontextmanager
    async def _summary_fork(
        self, key: Conversation | None, entry: Entry, messages: list[JsonObject], config: Any
    ) -> AsyncIterator[list[JsonObject] | None]:
        """Borrow Chat's transcript for startup only. The summary has its own process."""
        source = self._entries.get(key) if key is not None else None
        if (
            key is not None
            and source is not None
            and source.cache is not None
            and source.session is not None
            and not source.session.closed
            and not source.requests
            and not source.lock.locked()
            and source.signature == entry.signature
        ):
            async with source.lock:
                point = await SDK_POOL.run(source.summary_prefix, messages, entry.history)
                # Never wait for process capacity under the source lock. Admission
                # may itself need to retire this Chat to free a slot.
                self._require_active(key, source)
                if (
                    point is not None
                    and not self._admission.locked()
                    and len(self._temporary) < MAX_SESSIONS
                ):
                    config.cwd = str(source.cache.cwd)
                    config.fork_session = True
                    config.resume = source.native_id
                    config.resume_session_at, prompt = point
                    yield prompt
                    self._require_active(key, source)
                    return
        yield None

    async def _start(
        self,
        entry: Entry,
        conversation: Conversation | None,
        messages: list[JsonObject],
        model: str,
        system: str,
        tools: list[JsonObject],
        controls: JsonObject,
        *,
        compaction_source: Conversation | None,
    ) -> tuple[list[JsonObject], bool]:
        pending = PendingTools(tools)
        # Validate the canonical history even on a cache hit. Tool Results and
        # new media must pass the same conversion before either kind of resume.
        thinking = controls.get("thinking")
        plan = await SDK_POOL.run(
            lambda: restore(
                messages,
                tool_name=pending.native_name,
                reasoning=not (isinstance(thinking, dict) and thinking.get("type") == "disabled"),
            )
        )
        sdk = await SDK_POOL.run(load_sdk)
        path = await SDK_POOL.run(self._executable)
        self._require_active(conversation, entry)
        prompt = None
        if entry.resume and entry.cache:
            prompt = await SDK_POOL.run(
                entry.resume.prompt,
                entry.cache,
                messages[len(entry.history) :],
                entry.pending_ids,
                plan,
            )
            if prompt is None:
                await self._stop_entry(entry, reason="resume_unavailable")
        if conversation is not None and entry.cache is None and self._cache_files is not None:
            await settle_before_cancelling(self._open_cache(entry, self._cache_files))
        # Replacing old images on a live thread would itself force a full upload.
        # Only check a new process, including fallback after a rejected resume.
        upload = current_image_upload() if conversation is not None else None
        source = compaction_source
        while True:
            # Only an exact retry can consume an interrupted MCP handoff.
            if upload is not None and not (entry.resume and entry.resume.interrupted):
                await SDK_POOL.run(plan.check_image_upload, upload)
                upload = None
            config = options(
                sdk, path, model=model, system=system, pending=pending, controls=controls
            )
            if entry.cache:
                entry.turns.clear()
                config.cwd = str(entry.cache.cwd)
                config.extra_args.pop("no-session-persistence")
                entry.native_id = config.session_id = str(uuid.uuid4())
                # Fork through a known UUID, never append after a synthetic
                # interruption or keep writing into the temporary import file.
                config.fork_session = bool(plan.transcript or entry.resume)
                if entry.resume:
                    config.resume = entry.resume.session_id
                    config.resume_session_at = entry.resume.through
            async with self._summary_fork(source, entry, messages, config) as fork:
                # A fork has an immediately available slot. Reserve it before
                # yielding to another task, even if admission has queued waiters.
                if not fork:
                    await self._make_space(request=(conversation, entry))
                self._require_active(conversation, entry)
                native = self._factory(
                    config, pending, sdk, restore=None if entry.resume or fork else plan
                )
                entry.session = native
                self._temporary.add(native)
                try:
                    await native.start()
                except ProviderAuthError:
                    raise
                except ProviderError:
                    if not entry.cache and not fork:
                        raise
                    # Only startup rejection is safe to retry, before the first query.
                    await self._stop_entry(
                        entry,
                        reason="resume_rejected" if entry.resume or fork else "cache_start_failed",
                    )
                    source = None
                    pending = PendingTools(tools)
                    prompt = None
                    continue
            address = conversation or compaction_source
            if address is not None:
                mode = "reconstruction" if plan.transcript else "cold"
                if prompt is not None:
                    mode = "resume"
                if fork:
                    mode = "summary_fork"
                    prompt = fork
                    entry.start_reason = "matching_prefix"
                elif source is not None:
                    entry.start_reason = "no_verified_prefix"
                _LOGGER.info(
                    "Claude Agent process started (project=%s agent=%s session=%s model=%s "
                    "mode=%s reason=%s images=%d image_base64_bytes=%d kind=%s)",
                    address.project_id or "-",
                    address.agent_id,
                    address.session_id,
                    model,
                    mode,
                    entry.start_reason,
                    len(plan.image_sizes),
                    sum(plan.image_sizes),
                    "compaction" if compaction_source else "chat",
                )
            if prompt is not None:
                return prompt, False
            return plan.prompt, not plan.transcript

    @staticmethod
    async def _open_cache(entry: Entry, files: TemporaryFileManager) -> None:
        def create() -> NativeCache | None:
            try:
                root = _working_root(files)
            except OSError:
                return None
            return NativeCache.create(root)

        entry.cache = await SDK_POOL.run(create)

    def _confirm_auth(self, auth_epoch: int, native: NativeSession) -> None:
        # A concurrent Step can finish after a newer rejection while using its old login.
        if self._auth_error_epoch == auth_epoch and self._on_auth_success is not None:
            self._on_auth_success(native.info.get("subscription") is True)

    async def _continue_live(
        self, entry: Entry, missing: list[JsonObject], conversation: Conversation | None
    ) -> bool:
        """Hand new canonical input to the live process; False when only a restore fits."""
        native = entry.session
        assert native is not None
        if not entry.pending_ids:
            if any(message.get("role") != "user" for message in missing):
                return False
            content = await SDK_POOL.run(prompt_content, missing)
            if not content:
                raise ProviderError(
                    "Claude Agent received no new conversation input.", retryable=False
                )
            self._require_active(conversation, entry)
            await native.send(content)
            return True
        results: dict[str, JsonObject] = {}
        end = 0
        for message in missing:
            if message.get("role") != "tool":
                break
            call_id = str(message.get("tool_call_id"))
            if call_id in results:
                return False
            results[call_id] = message
            end += 1
        remaining = missing[end:]
        if set(results) != set(entry.pending_ids) or any(
            message.get("role") != "user" for message in remaining
        ):
            # Never release a partial or mismatched batch into the native loop.
            return False
        steer = await SDK_POOL.run(prompt_content, remaining) if remaining else []
        release_results = await native.pending.prepare_results(
            [results[call_id] for call_id in entry.pending_ids]
        )
        self._require_active(conversation, entry)
        native.begin_step()
        if steer:
            await native.send(steer, priority=True)
        self._require_active(conversation, entry)
        release_results()
        entry.pending_ids = ()
        return True

    async def release(self, conversation: Conversation) -> None:
        entry = self._entries.get(conversation)
        if entry is None or entry.requests or entry.session is None:
            return
        if entry.pending_ids:
            await settle_before_cancelling(self._retire(conversation, entry, reason="parked"))
        else:
            self._arm_idle(conversation, entry)

    async def _retire(self, conversation: Conversation, entry: Entry, *, reason: str) -> None:
        """Free a native process slot without throwing away a reusable transcript."""
        # Admission can already be held for process eviction. A new request
        # owning this Entry may itself be waiting for admission.
        if entry.requests:
            return
        try:
            async with entry.lock:
                if (
                    entry.requests
                    or self._entries.get(conversation) is not entry
                    or not entry.session
                ):
                    return
                await self._suspend(entry, reason=reason)
        finally:
            self._settle_idle(conversation, entry)

    def _arm_idle(self, conversation: Conversation, entry: Entry) -> None:
        if entry.idle:
            entry.idle.cancel()

        def expire() -> None:
            async def remove_idle() -> None:
                if (
                    entry.idle is not timer
                    or entry.requests
                    or self._entries.get(conversation) is not entry
                ):
                    return
                if entry.session:
                    await self._retire(conversation, entry, reason="idle_timeout")
                else:
                    await self._remove(conversation)

            task = asyncio.create_task(remove_idle(), name="claude-agent-idle")
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)

        delay = IDLE_SECONDS if entry.session else CACHE_SECONDS
        timer = entry.idle = asyncio.get_running_loop().call_later(delay, expire)
        if entry.session is None:
            cold = [
                key
                for key, item in self._entries.items()
                if item.session is None
                and item.resume
                and not item.requests
                and not item.lock.locked()
                and item is not entry
            ]
            for key in cold[: max(0, len(cold) + 1 - MAX_CACHED_SESSIONS)]:
                expired = self._entries.pop(key)
                cleanup = asyncio.create_task(self._stop_entry(expired), name="claude-cache-expire")
                self._closing.add(cleanup)
                cleanup.add_done_callback(self._closing.discard)

    async def _make_space(
        self, *, request: tuple[Conversation | None, Entry] | None = None
    ) -> None:
        # Only inference can wait for capacity or displace parked Tools.
        if request is None and self._admission.locked():
            raise ClaudeAgentBusyError()
        try:
            async with asyncio.timeout(CAPACITY_WAIT_SECONDS):
                while True:
                    async with self._admission:
                        if request is not None:
                            self._require_active(*request)
                        elif self._closed:
                            raise ProviderError("Claude Agent is closed.", retryable=False)
                        if len(self._temporary) < MAX_SESSIONS:
                            return
                        candidate = next(
                            (
                                key
                                for key, entry in self._entries.items()
                                if entry.session is not None
                                and not entry.requests
                                and (request is not None or not entry.pending_ids)
                            ),
                            None,
                        )
                        if candidate is not None:
                            await settle_before_cancelling(
                                self._retire(candidate, self._entries[candidate], reason="evicted")
                            )
                            if len(self._temporary) < MAX_SESSIONS:
                                return
                            continue
                        if request is None:
                            raise ClaudeAgentBusyError()
                        self._capacity_changed.clear()
                    # Every waiting Session must be able to notice its own
                    # close, even if another request is ahead of it.
                    await self._capacity_changed.wait()
        except TimeoutError as error:
            raise ClaudeAgentBusyError() from error

    async def _suspend(
        self,
        entry: Entry,
        *,
        reason: str,
        interrupted: bool = False,
        result_ids: tuple[str, ...] = (),
    ) -> None:
        if entry.idle:
            entry.idle.cancel()
            entry.idle = None
        native, entry.session = entry.session, None
        entry.result_cost = None
        try:
            if native:
                await self._stop_native(native)
                if entry.cache is not None:
                    entry.resume = await SDK_POOL.run(
                        entry.save_resume,
                        interrupted=interrupted,
                        prompt_uuid=native.prompt_uuid,
                        result_ids=result_ids,
                    )
                    if entry.resume is not None:
                        entry.start_reason = reason
                        return
        finally:
            if entry.resume is None:
                await self._stop_entry(entry, reason=reason)

    async def _stop_entry(self, entry: Entry, *, reason: str = "no_session") -> None:
        if entry.idle:
            entry.idle.cancel()
            entry.idle = None
        native, entry.session = entry.session, None
        entry.start_reason = reason
        entry.history = ()
        entry.pending_ids = ()
        entry.result_cost = None
        entry.resume = None
        entry.native_id = ""
        entry.assistant_uuid = None
        entry.turns.clear()
        cache, entry.cache = entry.cache, None
        try:
            if native:
                await self._stop_native(native)
        finally:
            if cache:
                await settle_before_cancelling(SDK_POOL.run(cache.close))

    async def _stop_native(self, native: NativeSession) -> None:
        try:
            await native.stop()
        finally:
            self._temporary.discard(native)
            self._capacity_changed.set()

    async def _remove(self, conversation: Conversation) -> None:
        entry = self._entries.pop(conversation, None)
        if entry:
            self._capacity_changed.set()
            if entry.requests and entry.session:
                entry.session.abort()
            async with entry.lock:
                await self._stop_entry(entry)

    async def close_sessions(self, sessions: set[SessionAddress]) -> None:
        from core.sessions import SessionAddress

        for key in list(self._entries):
            if SessionAddress(key.project_id, key.agent_id, key.session_id) in sessions:
                await settle_before_cancelling(self._remove(key))

    async def aclose(self) -> None:
        self._closed = True
        self._epoch += 1
        self._capacity_changed.set()

        async def close_all() -> None:
            failures: list[BaseException] = []
            results = await asyncio.gather(
                *(self._remove(key) for key in list(self._entries)), return_exceptions=True
            )
            failures.extend(result for result in results if isinstance(result, BaseException))

            remaining = [self._stop_native(native) for native in list(self._temporary)]
            results = await asyncio.gather(*remaining, *list(self._closing), return_exceptions=True)
            failures.extend(result for result in results if isinstance(result, BaseException))
            if len(failures) == 1:
                raise failures[0]
            if failures:
                raise BaseExceptionGroup("Claude Agent processes could not all close.", failures)

        await settle_before_cancelling(close_all())

    def abort(self) -> None:
        self._closed = True
        self._epoch += 1
        self._capacity_changed.set()
        for entry in self._entries.values():
            if entry.idle:
                entry.idle.cancel()
        for native in self._temporary:
            native.abort()
        for entry in self._entries.values():
            if entry.cache is not None:
                entry.cache.close()
        self._entries.clear()


def messages_without_system(messages: list[JsonObject]) -> list[JsonObject]:
    return [message for message in messages if message.get("role") != "system"]
