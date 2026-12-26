"""Own a single Claude Agent SDK process and its private request files."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from core.providers._claude_agent_auth import AUTH_STATUS_POOL, read_cli_version
from core.providers._claude_agent_cache import prepare_working_directory
from core.providers._claude_agent_sdk import SDK_POOL, PendingTools, abort_client, login_info
from core.providers._claude_agent_transcript import JsonObject, Restore, write_transcript
from core.providers._claude_agent_wire import kind, record
from core.providers.errors import ClaudeAgentLoginRequiredError, ProviderAuthError, ProviderError
from core.storage import TemporaryFileLease, TemporaryFileManager
from core.utils.owner_only import restrict_to_owner
from core.utils.workers import settle_before_cancelling

STARTUP_SECONDS = 30.0
SHUTDOWN_SECONDS = 10.0


def _working_root(files: TemporaryFileManager) -> Path:
    # Storage rejects links below the configured data directory. That directory
    # itself can be relative or a junction. Claude Code keys projects by real cwd.
    return files.provider_root().resolve(strict=True) / "claude"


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
