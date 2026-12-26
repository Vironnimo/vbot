"""Runtime-owned native Claude sessions; canonical vBot history stays authoritative."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import sys
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.providers._claude_agent_auth import (
    AUTH_CHECK_FAILED_MESSAGE,
    AUTH_STATUS_POOL,
    read_cli_version,
    read_login_status,
)
from core.providers._claude_agent_cache import NativeCache, prepare_working_directory
from core.providers._claude_agent_checkpoint import checkpoint
from core.providers._claude_agent_sdk import (
    SDK_POOL,
    PendingTools,
    abort_client,
    executable,
    load_sdk,
    login_info,
    options,
)
from core.providers._claude_agent_wire import (
    JsonObject,
    Restore,
    ResultCost,
    StreamState,
    continuation_message,
    kind,
    prompt_content,
    record,
    restore,
    write_transcript,
)
from core.providers._native_agent_wire import Conversation
from core.providers._request_digest import json_digest
from core.providers.errors import ClaudeAgentLoginRequiredError, ProviderAuthError, ProviderError
from core.storage import TemporaryFileLease, TemporaryFileManager
from core.utils.logging import get_logger
from core.utils.owner_only import restrict_to_owner
from core.utils.retry import stream_packet_received
from core.utils.workers import SharedRefresh, finish_despite_cancel, settle_before_cancelling

if TYPE_CHECKING:
    from core.sessions import SessionAddress

IDLE_SECONDS = 300.0
# Keep a stopped conversation through Chat's recovery window, then return
# entirely to vBot history. Cold copies share a separate, bounded LRU.
CACHE_SECONDS = 1800.0
MAX_CACHED_SESSIONS = 16
STARTUP_SECONDS = 30.0
CONTEXT_DISCOVERY_SECONDS = 60.0
SHUTDOWN_SECONDS = 10.0
MAX_SESSIONS = 16
CAPACITY_WAIT_SECONDS = 30.0
#: The usage probe's bound: start, one minimal Model response, and its result.
USAGE_PROBE_SECONDS = 60.0
#: Claude Code's moving alias for its smallest Model; it resolves to the current one.
USAGE_PROBE_MODEL = "haiku"

_LOGGER = get_logger("providers.claude_agent")


class ClaudeAgentBusyError(ProviderError):
    """The native process budget is occupied by work that cannot be evicted."""

    def __init__(self) -> None:
        super().__init__(
            "All Claude Agent process slots are busy. Try again shortly.", retryable=True
        )


class NativeSession:
    """One SDK client, connected and disconnected inside its single owner task."""

    def __init__(
        self,
        client_options: Any,
        pending: PendingTools,
        sdk: Any,
        *,
        temporary_files: TemporaryFileManager | None = None,
        observe_usage: Callable[[JsonObject], None] | None = None,
        restore: Restore | None = None,
    ) -> None:
        self._options = client_options
        self._temporary_files = temporary_files
        self._prompt_file: TemporaryFileLease | None = None
        self._restore = restore if restore is not None and restore.transcript else None
        self.prompt_uuid: str | None = None
        self._transcript: TemporaryFileLease | None = None
        if self._restore is not None and temporary_files is None:
            raise ProviderError(
                "Claude Agent cannot restore a conversation without its private files.",
                retryable=False,
            )
        self._observe_usage = observe_usage
        self._process_error = getattr(sdk, "ProcessError", ())
        self._result_error = getattr(sdk, "ResultError", ())
        self._visible_output = False
        self._native_failure = False
        self.client = sdk.ClaudeSDKClient(options=client_options)
        self.pending = pending
        self.events: asyncio.Queue[JsonObject | Exception] = asyncio.Queue()
        self.ready: asyncio.Future[JsonObject] = asyncio.get_running_loop().create_future()
        self.turn_done = asyncio.Event()
        self.turn_done.set()
        self.closed = False
        self.info: JsonObject = {}
        self.version = ""
        self._stop_task: asyncio.Task[None] | None = None
        self._cancel_requested = False
        self._end_notified = False
        self.task = asyncio.create_task(self._run(), name="claude-agent-session")
        self.task.add_done_callback(self._owner_finished)

    def _owner_finished(self, _task: asyncio.Task[None]) -> None:
        # A Task cancelled before its first instruction never enters _run's finally.
        self.closed = True
        if not self.ready.done():
            self.ready.set_exception(ProviderError("Claude Code did not start.", retryable=False))
        if not self.ready.cancelled():
            self.ready.exception()
        if not self._end_notified:
            self.pending.clear()
            self.turn_done.set()
            self.events.put_nowait(
                ProviderError("Claude Code's local process has stopped.", retryable=False)
            )
            self._end_notified = True

    def _process_failure(self, error: Exception) -> ProviderError:
        # Both query and receive can fail with private SDK diagnostics.
        # A native rejection owns recovery even if the process then dies.
        restore_rejected = (
            self._restore is not None
            and not self.ready.done()
            and isinstance(error, self._result_error)
        )
        return ProviderError(
            "Claude Code did not load the restored conversation."
            if restore_rejected
            else "Claude Code's local process stopped unexpectedly.",
            retryable=(
                isinstance(error, self._process_error)
                and not restore_rejected
                and not self._visible_output
                and not self._native_failure
            ),
        )

    async def _run(self) -> None:
        failure: Exception | None = None
        try:
            if self._temporary_files is not None:
                await SDK_POOL.run(self._prepare_files)
            await self.client.connect()
            initialized = await self.client.get_server_info()
            # Claude Code reads the transcript before it answers initialization.
            await SDK_POOL.run(self._forget_transcript)
            info = initialized if isinstance(initialized, dict) else {}
            self.version = str(info.get("claude_code_version") or "")
            if not self.version and (path := self._options.cli_path):
                self.version = await AUTH_STATUS_POOL.run(read_cli_version, str(path))
            self.info = login_info({**info, "claude_code_version": self.version})
            self.ready.set_result(self.info)
            async for value in self.client.receive_messages():
                message = record(value)
                if (kind(message) == "assistant" and message.get("error")) or (
                    kind(message) == "system" and message.get("subtype") == "api_retry"
                ):
                    self._native_failure = True
                if kind(message) == "assistant" and not message.get("error"):
                    self._visible_output |= bool(message.get("message", message).get("content"))
                if kind(message) == "stream_event":
                    event = message.get("event", {})
                    delta = event.get("delta", {})
                    self._visible_output |= bool(delta.get("text") or delta.get("thinking"))
                    if event.get("type") == "content_block_start":
                        block = event.get("content_block", {})
                        self._visible_output |= bool(block.get("text") or block.get("thinking"))
                if (
                    kind(message) == "rate_limit_event"
                    and self.info.get("subscription") is True
                    and self._observe_usage is not None
                ):
                    self._observe_usage(message.get("rate_limit_info", {}))
                if kind(message) == "result":
                    self.turn_done.set()
                await self.events.put(message)
        except asyncio.CancelledError:
            pass
        except Exception as error:
            failure = self._process_failure(error)
        finally:
            self.closed = True
            if not self.ready.done():
                self.ready.set_exception(
                    failure or ProviderError("Claude Code did not start.", retryable=False)
                )
            try:
                await self.client.disconnect()
            except Exception:
                failure = failure or ProviderError(
                    "Claude Code's local process could not close cleanly.", retryable=False
                )
            try:
                await SDK_POOL.run(self._cleanup_files)
            except OSError:
                failure = failure or ProviderError(
                    "Claude Code's private request files could not be removed.", retryable=False
                )
            self.pending.clear()
            self.turn_done.set()
            await self.events.put(
                failure
                or ProviderError("Claude Code's local process has stopped.", retryable=False)
            )
            self._end_notified = True

    def _prepare_files(self) -> None:
        assert self._temporary_files is not None
        if self._options.cwd:
            # The cache already owns this private directory. Never recreate
            # or chmod it through a replacement path.
            directory = Path(self._options.cwd)
            if directory.resolve(strict=True) != directory:
                raise OSError("Claude Code's working directory changed")
        else:
            directory = _working_root(self._temporary_files)
            prepare_working_directory(directory)
            self._options.cwd = str(directory)
        prompt = self._options.system_prompt
        if isinstance(prompt, str):
            lease = self._temporary_files.create("providers", ".txt")
            self._prompt_file = lease
            restrict_to_owner(lease.path)
            lease.path.write_text(prompt, encoding="utf-8", newline="\n")
            self._options.system_prompt = {
                "type": "file",
                "path": str(lease.path.resolve(strict=True)),
            }

        if self._restore is not None:
            self._write_transcript(directory)

    def _write_transcript(self, directory: Path) -> None:
        assert self._restore is not None and self._temporary_files is not None
        lease = self._temporary_files.create("providers", ".jsonl")
        self._transcript = lease
        restrict_to_owner(lease.path)
        # Resume through the final entry, inclusive. Claude Code fails startup
        # if it cannot load that UUID. A separate get_context_usage() check
        # would upload the same history and images to /messages/count_tokens.
        with lease.path.open("w", encoding="utf-8", newline="\n") as stream:
            self._options.resume_session_at = write_transcript(
                stream,
                self._restore.transcript,
                session_id=str(uuid.uuid4()),
                cwd=str(directory),
                model=str(self._options.model or ""),
            )
        # A transcript path keeps Claude Code on its native credential store.
        # On Windows the SDK's --resume guard blocks some valid absolute paths.
        # The generated name is safe relative to the controlled working directory.
        transcript = lease.path.resolve(strict=True)
        self._options.resume = (
            Path(os.path.relpath(transcript, directory)).as_posix()
            if sys.platform == "win32"
            else str(transcript)
        )

    def _forget_transcript(self) -> None:
        if self._transcript is not None:
            self._transcript.finish()
            self._transcript.path.unlink(missing_ok=True)
            self._transcript = None

    def _cleanup_files(self) -> None:
        try:
            self._forget_transcript()
        finally:
            lease, self._prompt_file = self._prompt_file, None
            if lease is not None:
                lease.finish()
                lease.path.unlink(missing_ok=True)

    async def start(self) -> JsonObject:
        try:
            async with asyncio.timeout(STARTUP_SECONDS):
                info = await asyncio.shield(self.ready)
        except TimeoutError as error:
            await self.stop()
            raise ProviderError(
                "Claude Code did not initialize within 30 seconds.", retryable=False
            ) from error
        if not info["connected"]:
            await self.stop()
            if info.get("status") == "logged_out":
                raise ClaudeAgentLoginRequiredError()
            raise ProviderAuthError(
                info.get("message", "Run `claude auth login` on the vBot server.")
            )
        # The process owns the loaded turns. Do not retain an extra in-memory
        # transcript (including every inline image) for the process lifetime.
        self._restore = None
        return info

    async def send(self, blocks: list[JsonObject], *, priority: bool = False) -> None:
        if self.closed:
            raise ProviderError("Claude Code's local process is closed.", retryable=False)
        if not priority:
            self.begin_step()
        if self._options.session_id and not blocks:
            # After Tool Results, [] makes the next Assistant point to a
            # nonexistent parent on disk. Claude persists an empty text block
            # and omits it from the Model request in this position.
            blocks = [{"type": "text", "text": ""}]
        if priority and self._options.session_id:
            self.prompt_uuid = str(uuid.uuid4())
        self.turn_done.clear()

        async def messages() -> AsyncIterator[JsonObject]:
            message: JsonObject = {
                "type": "user",
                "message": {"role": "user", "content": blocks},
                "parent_tool_use_id": None,
            }
            if priority:
                message["priority"] = "next"
            if self.prompt_uuid:
                message["uuid"] = self.prompt_uuid
            yield message

        try:
            await self.client.query(messages())
        except Exception as error:
            failure = self._process_failure(error)
        else:
            return
        raise failure

    def begin_step(self) -> None:
        self.prompt_uuid = None
        self._visible_output = False
        self._native_failure = False

    async def stop(self) -> None:
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self._stop(), name="claude-agent-stop")
        await settle_before_cancelling(self._stop_task)

    async def _stop(self) -> None:
        if not self.task.done():
            if (
                self.ready.done()
                and not self.ready.cancelled()
                and not self.closed
                and not self.turn_done.is_set()
            ):
                try:
                    async with asyncio.timeout(SHUTDOWN_SECONDS):
                        await self.client.interrupt()
                        await self.turn_done.wait()
                except Exception, asyncio.CancelledError:
                    # Closing the transport is the fallback when the native process cannot drain.
                    pass
            self._cancel_owner_once()
        with contextlib.suppress(asyncio.CancelledError):
            await self.task
        if self.ready.done() and not self.ready.cancelled():
            self.ready.exception()

    def abort(self) -> None:
        try:
            abort_client(self.client)
        finally:
            self._cancel_owner_once()

    def _cancel_owner_once(self) -> None:
        # Once finally owns disconnect, cancellation would interrupt SDK cleanup itself.
        if not self.closed and not self._cancel_requested and not self.task.done():
            self._cancel_requested = True
            if not self.task.get_loop().is_closed():
                self.task.cancel()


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
    signature: bytes = b""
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


def _working_root(files: TemporaryFileManager) -> Path:
    # Storage rejects links below the configured data directory. That directory
    # itself can be relative or a junction. Claude Code keys projects by real cwd.
    return files.provider_root().resolve(strict=True) / "claude"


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
                signature = b""
                if conversation is not None:
                    # Idle Sessions retain only fixed-size digests. Comparing a
                    # prefix on the Event Loop never reads the image payloads.
                    signature, current = await SDK_POOL.run(
                        lambda: (
                            json_digest([model, system, tools, controls]),
                            tuple(
                                json_digest(continuation_message(m)) for m in conversation_messages
                            ),
                        )
                    )
                self._require_active(conversation, entry)
                if (entry.session or entry.resume) and (
                    entry.signature != signature or entry.history != current[: len(entry.history)]
                ):
                    await self._stop_entry(entry)
                if entry.session and entry.session.closed:
                    await self._suspend(entry)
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
                        await self._stop_entry(entry)
                if entry.session is None:
                    result_ids = ()
                    prompt, fresh_native_turn = await self._start(
                        entry, conversation, conversation_messages, model, system, tools, controls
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
                                await entry.remember(current, state)
                                entry.assistant_uuid = assistant_uuid
                            self._require_active(conversation, entry)
                            complete = True
                            self._confirm_auth(auth_epoch, native)
                        for delta in deltas:
                            yield delta
                        return
                    if kind(native_message) == "result":
                        # Consumers can close at finish: publish settled state before yielding it.
                        if conversation is not None:
                            await entry.remember(current, state)
                            entry.assistant_uuid = assistant_uuid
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
                        self._suspend(entry, interrupted=True, result_ids=result_ids)
                    )
                elif not complete or conversation is None:
                    await finish_despite_cancel(self._stop_entry(entry))

    async def _start(
        self,
        entry: Entry,
        conversation: Conversation | None,
        messages: list[JsonObject],
        model: str,
        system: str,
        tools: list[JsonObject],
        controls: JsonObject,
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
                await self._stop_entry(entry)
        if conversation is not None and entry.cache is None and self._cache_files is not None:
            await settle_before_cancelling(self._open_cache(entry, self._cache_files))
        while True:
            config = options(
                sdk, path, model=model, system=system, pending=pending, controls=controls
            )
            if entry.cache:
                config.cwd = str(entry.cache.cwd)
                config.extra_args.pop("no-session-persistence")
                entry.native_id = config.session_id = str(uuid.uuid4())
                # Fork through a known UUID, never append after a synthetic
                # interruption or keep writing into the temporary import file.
                config.fork_session = bool(plan.transcript or entry.resume)
                if entry.resume:
                    config.resume = entry.resume.session_id
                    config.resume_session_at = entry.resume.through
            self._require_active(conversation, entry)
            await self._make_space(request=(conversation, entry))
            self._require_active(conversation, entry)
            native = self._factory(config, pending, sdk, restore=None if entry.resume else plan)
            entry.session = native
            self._temporary.add(native)
            try:
                await native.start()
            except ProviderAuthError:
                raise
            except ProviderError:
                if not entry.cache:
                    raise
                # Startup has not sent any Model input. A rejected native
                # transcript is safe to replace once, before the first query.
                await self._stop_entry(entry)
                pending = PendingTools(tools)
                prompt = None
                continue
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
            await settle_before_cancelling(self._retire(conversation, entry))
        else:
            self._arm_idle(conversation, entry)

    async def _retire(self, conversation: Conversation, entry: Entry) -> None:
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
                await self._suspend(entry)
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
                    await self._retire(conversation, entry)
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
                                self._retire(candidate, self._entries[candidate])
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
        self, entry: Entry, *, interrupted: bool = False, result_ids: tuple[str, ...] = ()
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
                        return
        finally:
            if entry.resume is None:
                await self._stop_entry(entry)

    async def _stop_entry(self, entry: Entry) -> None:
        if entry.idle:
            entry.idle.cancel()
            entry.idle = None
        native, entry.session = entry.session, None
        entry.history = ()
        entry.pending_ids = ()
        entry.result_cost = None
        entry.resume = None
        entry.native_id = ""
        entry.assistant_uuid = None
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
