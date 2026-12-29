"""Exact computer selection and bounded request routing to live native apps."""

from __future__ import annotations

import asyncio
import builtins
import json
import sys
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.config_validation import JsonConfigValidationError
from core.utils.ids import is_safe_id, new_id
from core.utils.logging import get_logger
from core.utils.native_capabilities import MAX_FRAME_BYTES
from core.utils.workers import BoundedWorkerPool

from ._store import (
    COMPUTERS_PATH,
    ComputerClaimError,
    ComputerStore,
    validate_capabilities,
    validate_description,
)
from .policy import normalize_execution

if TYPE_CHECKING:
    from core.agents import AgentStore
    from core.tools.tools import ToolContext

_LOGGER = get_logger("computers")
_STORE_WORKER = BoundedWorkerPool(name="computers", max_workers=1)


class ComputerError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ComputerInfo:
    id: str
    name: str
    platform: str
    online: bool
    capabilities: tuple[str, ...]
    instance_id: str = ""

    def describe(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "platform": self.platform,
            "online": self.online,
            "capabilities": list(self.capabilities),
            "instance_id": self.instance_id,
        }


@dataclass(eq=False)
class ComputerConnection:
    info: ComputerInfo
    outgoing: asyncio.Queue[tuple[str, str] | None] = field(
        default_factory=lambda: asyncio.Queue(maxsize=128)
    )
    pending: dict[str, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    phone_calls: dict[str, tuple[str, str]] = field(default_factory=dict)
    ended: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def closed(self) -> bool:
        return self.ended.is_set()

    def discard_finished_requests(self) -> None:
        """Free queued frames even when the socket is blocked on an earlier write."""
        if self.closed:
            return
        # Rotate the bounded queue once, without yielding to the socket writer.
        for _ in range(self.outgoing.qsize()):
            queued = self.outgoing.get_nowait()
            assert queued is not None  # Only a closed link queues the sentinel.
            future = self.pending.get(queued[0])
            if future is not None and not future.done():
                self.outgoing.put_nowait(queued)
            self.outgoing.task_done()

    def withdraw_phone_calls(self, *, agent_id: str | None = None) -> None:
        """Stop queued calls and withhold pending replies when either grant is withdrawn."""
        if not self.phone_calls:
            return
        for request_id, (caller, capability) in tuple(self.phone_calls.items()):
            if caller == agent_id or capability not in self.info.capabilities:
                # A reply can have settled the Future while its final grant check
                # is still pending. Re-sharing cannot restore this request's entry.
                del self.phone_calls[request_id]
                future = self.pending[request_id]
                if not future.done():
                    future.set_exception(_phone_access_revoked())
        self.discard_finished_requests()


def _phone_access_revoked() -> ComputerError:
    return ComputerError(
        "phone_access_revoked",
        "Phone access was withdrawn. The operation might have run. "
        "Check its effects before repeating it.",
    )


def _computer_timeout() -> ComputerError:
    return ComputerError(
        "computer_timeout",
        "The computer did not answer in time; the request's effects are unknown. "
        "Inspect its state before repeating it.",
    )


def _no_desktop() -> ComputerError:
    return ComputerError("computer_offline", "No Desktop computer is connected. Nothing was sent.")


def _call_frame_fits(frame: str, request: dict[str, Any]) -> bool:
    """Keep the original limit on the spaced, ASCII-escaped form of a call."""
    length = len(frame)
    if length > MAX_FRAME_BYTES:
        return False
    # One non-BMP character can become two six-character escapes. Everything
    # else, including separators with an added space, expands less.
    if length <= MAX_FRAME_BYTES // 12:
        return True
    # DEL is ASCII but still escapes in the admission form.
    if frame.isascii() and "\x7f" not in frame:
        if length <= MAX_FRAME_BYTES // 2:
            return True
        # Count separators even inside strings for a cheap upper bound.
        upper_bound = length + frame.count(",") + frame.count(":")
        if upper_bound <= MAX_FRAME_BYTES:
            return True
    return len(json.dumps(request, ensure_ascii=True)) <= MAX_FRAME_BYTES


class ComputerRegistry:
    """Own identities and links; capability implementations own execution and recovery.

    Mutations run on the serving Event Loop. Snapshots and policy resolution are
    synchronous, including from native capability workers. No native PID, screen
    reference or application state is interpreted by this owner.
    """

    def __init__(self, data_dir: Path | None = None, *, agents: AgentStore | None = None) -> None:
        self.server_instance = new_id("srv")
        self._agents = agents
        self._store: ComputerStore | None
        try:
            self._store = ComputerStore(data_dir / COMPUTERS_PATH if data_dir else None)
        except OSError, ValueError, JsonConfigValidationError:
            self._store = None
            _LOGGER.warning("Computer registrations unavailable; existing file was preserved")
        local_capabilities = (
            ("terminal", "computer_use") if sys.platform == "win32" else ("terminal",)
        )
        self._infos = {
            "server": ComputerInfo("server", "Server", sys.platform, True, local_capabilities)
        }
        if self._store is not None:
            for entry in self._store.entries.values():
                self._infos[entry["id"]] = ComputerInfo(
                    entry["id"],
                    entry["name"],
                    entry["platform"],
                    False,
                    tuple(entry["capabilities"]),
                )
        self._connections: dict[str, ComputerConnection] = {}
        self._listeners: list[Callable[[str, str, dict[str, Any]], None]] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._registration_lock = asyncio.Lock()
        self._closed = False

    def list(self) -> list[ComputerInfo]:
        return sorted(
            self._infos.values(),
            key=lambda item: (item.id != "server", item.name.casefold(), item.id),
        )

    def get(self, computer_id: str) -> ComputerInfo:
        info = self._infos.get(computer_id)
        if info is None:
            raise ComputerError(
                "computer_not_found",
                f"No request was sent. Computer {computer_id!r} is not registered. "
                "Ask the user to connect the intended computer.",
            )
        return info

    def resolve(
        self, context: ToolContext, requested_id: str | None, capability: str
    ) -> ComputerInfo:
        policy = normalize_execution(context.execution)
        target = policy["computer_id"] if requested_id is None else requested_id
        if not isinstance(target, str) or not target:
            raise ComputerError("computer_not_found", "No computer was selected; nothing was sent.")
        if requested_id is not None and target not in self._infos:
            folded = target.casefold()
            matches = [
                item.id for item in tuple(self._infos.values()) if item.name.casefold() == folded
            ]
            if len(matches) == 1:
                target = matches[0]
        info = self._infos.get(target)
        if info is None:
            enabled = [
                item.id
                for item in self.list()
                if item.platform != "android" and item.id in policy["allowed_computer_ids"]
            ]
            choices = (
                f"Enabled computer IDs: {', '.join(enabled)}. Use the intended computer's ID."
                if enabled
                else "Ask the user to connect and enable the intended computer."
            )
            raise ComputerError(
                "computer_not_found",
                f"No request was sent. Computer {target!r} is not registered. {choices}",
            )
        self._require_computer(info)
        if info.id not in policy["allowed_computer_ids"]:
            selected = self._infos.get(policy["computer_id"])
            alternative = (
                f" To use the selected computer {selected.id!r}, omit computer_id."
                if requested_id
                and selected is not None
                and selected.id in policy["allowed_computer_ids"]
                and selected.online
                and capability in selected.capabilities
                else ""
            )
            raise ComputerError(
                "computer_not_allowed",
                f"No request was sent. Computer {info.name!r} is not enabled for this Session. "
                f"Ask the user to enable it in the Session's computer settings.{alternative}",
            )
        self._available(info, capability)
        return info

    @staticmethod
    def _require_computer(info: ComputerInfo) -> None:
        if info.platform == "android":
            raise ComputerError(
                "computer_not_allowed",
                "No request was sent. Only phone Tools can use an Android phone.",
            )

    @staticmethod
    def _available(info: ComputerInfo, capability: str) -> None:
        if not info.online:
            raise ComputerError(
                "computer_offline",
                f"No request was sent. Computer {info.name!r} is offline. "
                "Ask the user to reconnect its Desktop app to this server, then try again.",
            )
        if capability not in info.capabilities:
            raise ComputerError(
                "computer_capability_unavailable",
                f"No request was sent. Computer {info.name!r} does not share {capability}. "
                "Ask the user to enable that function in its Desktop app.",
            )

    def _phone_owners(self, computer_id: str) -> tuple[ComputerStore, AgentStore]:
        if self.get(computer_id).platform != "android":
            raise ComputerError("phone_required", "Choose an Android phone.")
        if self._closed or self._store is None or self._agents is None:
            raise ComputerError(
                "computer_store_unavailable", "Phone access settings are unavailable."
            )
        return self._store, self._agents

    async def phone_agents(self, computer_id: str) -> builtins.list[dict[str, Any]]:
        """Return operator choices with a durable identity for each editable grant."""
        async with self._registration_lock:
            store, agents = self._phone_owners(computer_id)
            grants = store.entries[computer_id]["android_agents"]

            def choices() -> builtins.list[dict[str, Any]]:
                rows = []
                for agent in agents.list():
                    if agent.incarnation is None:
                        agent = agents.identify(agent.id)
                    stamp = agent.incarnation
                    if stamp is not None and agent.builtin is None:
                        rows.append(
                            {
                                "id": agent.id,
                                "name": agent.name,
                                "created_at": stamp,
                                "allowed": grants.get(agent.id) == stamp,
                            }
                        )
                return rows

            return await _STORE_WORKER.run(choices)

    async def set_phone_agent(
        self, computer_id: str, agent_id: str, created_at: str, allowed: bool
    ) -> None:
        """Apply an operator's decision to exactly the Agent they saw in Settings."""
        async with self._registration_lock:
            store, agents = self._phone_owners(computer_id)
            saved = False

            def change() -> None:
                nonlocal saved
                with agents.incarnation_guard(agent_id, created_at):
                    if self._agent_stamp(agent_id) != created_at:
                        raise ComputerError("agent_not_found", "Choose an existing Agent.")
                    store.set_phone_agent(computer_id, agent_id, created_at, allowed)
                    saved = True

            try:
                await _STORE_WORKER.run(change)
            except OSError as error:
                raise ComputerError(
                    "computer_registration_failed", "Phone access settings could not be saved."
                ) from error
            finally:
                # Even a cancelled HTTP request can have completed its durable write.
                if saved:
                    connection = self._connections.get(computer_id)
                    if connection and not allowed:
                        connection.withdraw_phone_calls(agent_id=agent_id)
                    self._emit(computer_id, "phone_agents_changed", {})

    def _agent_stamp(self, agent_id: str) -> str | None:
        agent = self._agents.find(agent_id) if self._agents else None
        return agent.incarnation if agent is not None and agent.builtin is None else None

    def _phones(
        self, agent_id: str | None = None, stamp: str | None = None
    ) -> builtins.list[ComputerInfo]:
        if self._store is None:
            return []
        phones = []
        for computer_id, entry in self._store.entries.items():
            grants = entry.get("android_agents")
            if not grants or (
                agent_id is not None and (not stamp or grants.get(agent_id) != stamp)
            ):
                continue
            info = self._infos.get(computer_id)
            if info is not None and info.platform == "android":
                phones.append(info)
        return phones

    def phone_ready(self, capability: str) -> bool:
        """Global readiness checks only the in-memory registration and live offer."""
        return any(info.online and capability in info.capabilities for info in self._phones())

    def has_phone_grant(
        self, agent_id: str, project_id: str | None, capability: str | None = None
    ) -> bool:
        """Worker-side Tool selection. Project Agents cannot borrow an identity's grant."""
        if (
            project_id is not None
            or not self._store
            or not any(
                agent_id in entry.get("android_agents", {})
                for entry in self._store.entries.values()
            )
        ):
            return False
        return any(
            capability is None or (info.online and capability in info.capabilities)
            for info in self._phones(agent_id, self._agent_stamp(agent_id))
        )

    async def call_phone(
        self,
        context: ToolContext,
        requested_id: str | None,
        capability: str,
        operation: str,
        params: dict[str, Any],
        *,
        timeout: float = 30,
    ) -> dict[str, Any]:
        """Only the calling identity's grant and the phone's live offer authorize this call."""
        agent_id = context.agent_id
        stamp = (
            await _STORE_WORKER.run(self._agent_stamp, agent_id)
            if context.project_id is None
            else None
        )
        await context.revalidate_permissions()
        if not stamp or not (granted := self._phones(agent_id, stamp)):
            raise ComputerError(
                "phone_not_allowed",
                "No request was sent. Ask the user to grant this Agent access "
                "to the intended phone in Settings.",
            )
        if requested_id is None:
            matches = granted
        elif requested_id in self._infos:
            matches = [item for item in granted if item.id == requested_id]
        else:
            matches = [item for item in granted if item.name.casefold() == requested_id.casefold()]
        if len(matches) != 1:
            names = ", ".join(f"{item.name!r} ({item.id})" for item in granted)
            raise ComputerError(
                "phone_required" if matches else "phone_not_allowed",
                "No request was sent. Set phone to the intended phone's ID. "
                f"Granted phones: {names}.",
            )
        info = matches[0]
        if not info.online:
            raise ComputerError(
                "computer_offline",
                f"No request was sent. Ask the user to reconnect the Android app on {info.name!r}.",
            )
        if capability not in info.capabilities:
            raise ComputerError(
                "computer_capability_unavailable",
                f"No request was sent. Ask the user to enable {capability.rsplit(':', 1)[-1]} "
                f"on {info.name!r}.",
            )
        return await self._call(
            info.id, capability, operation, params, timeout=timeout, phone_grant=(agent_id, stamp)
        )

    def subscribe(self, callback: Callable[[str, str, dict[str, Any]], None]) -> Callable[[], None]:
        self._listeners.append(callback)

        def unsubscribe() -> None:
            if callback in self._listeners:
                self._listeners.remove(callback)

        return unsubscribe

    def _emit(self, computer_id: str, event: str, data: dict[str, Any]) -> None:
        for callback in tuple(self._listeners):
            try:
                callback(computer_id, event, dict(data))
            except Exception, asyncio.CancelledError:
                _LOGGER.exception("Computer event listener failed (computer=%s)", computer_id)

    async def connect(self, hello: Mapping[str, Any], *, actor: str) -> ComputerConnection:
        self._loop = asyncio.get_running_loop()
        if self._closed:
            raise ComputerError("computers_closed", "The server is shutting down.")
        if hello.get("type") != "hello" or hello.get("protocol") != 1:
            raise ComputerError("computer_protocol", "Unsupported computer connection protocol.")
        description: dict[str, Any] = {
            "id": hello.get("computer_id"),
            "name": hello.get("name"),
            "platform": hello.get("platform"),
            "capabilities": hello.get("capabilities"),
        }
        try:
            validate_description(description)
            instance_id = hello.get("instance_id")
            if not isinstance(instance_id, str) or not is_safe_id(instance_id):
                raise ValueError("Invalid computer instance")
        except (TypeError, ValueError) as error:
            raise ComputerError("computer_protocol", "Invalid computer registration.") from error
        async with self._registration_lock:
            if self._closed:
                raise ComputerError("computers_closed", "The server is shutting down.")
            if self._store is None:
                raise ComputerError(
                    "computer_store_unavailable", "Computer registrations are unavailable."
                )
            store = self._store
            key = hello.get("key")
            if not isinstance(key, str):
                raise ComputerError(
                    "computer_registration_failed", "Computer registration could not be saved."
                )
            computer_id: str | None = None

            def claim() -> None:
                nonlocal computer_id
                computer_id = store.claim(description, key, actor)

            cancelled: asyncio.CancelledError | None = None
            try:
                await _STORE_WORKER.run(claim)
            except asyncio.CancelledError as error:
                if computer_id is None:
                    raise
                cancelled = error
            except ComputerClaimError as error:
                raise ComputerError(error.code, error.message) from error
            except (OSError, ValueError) as error:
                raise ComputerError(
                    "computer_registration_failed", "Computer registration could not be saved."
                ) from error
            assert computer_id is not None
            previous = self._infos.get(computer_id)
            old = self._connections.get(computer_id)
            if old is not None and cancelled is None:
                self.disconnect(old)
            info = ComputerInfo(
                computer_id,
                description["name"],
                description["platform"],
                cancelled is None and not self._closed,
                tuple(dict.fromkeys(description["capabilities"])),
                instance_id,
            )
            self._infos[computer_id] = info
            if cancelled is not None:
                # This is the only notification of the saved claim. Listeners
                # must already see it when the replaced link disconnects.
                if old is None:
                    self._emit(computer_id, "disconnected", {"instance_id": instance_id})
                else:
                    self.disconnect(old)
                raise cancelled
            if self._closed:
                raise ComputerError("computers_closed", "The server is shutting down.")
            connection = ComputerConnection(info)
            self._connections[computer_id] = connection
            self._emit(
                computer_id,
                "connected",
                {
                    "instance_id": instance_id,
                    "previous_instance_id": previous.instance_id if previous else "",
                },
            )
            _LOGGER.info("Computer connected (computer=%s)", computer_id)
            return connection

    async def forget(self, computer_id: str) -> None:
        """Remove an offline registration. Any saved references stop resolving."""
        async with self._registration_lock:
            if self._closed:
                raise ComputerError("computers_closed", "The server is shutting down.")
            info = self.get(computer_id)
            if info.id == "server":
                raise ComputerError(
                    "computer_not_removable", "The server's own computer cannot be removed."
                )
            if info.online:
                if info.platform == "android":
                    raise ComputerError(
                        "computer_online",
                        f"Disconnect the Android app on {info.name!r} before removing this phone.",
                    )
                raise ComputerError(
                    "computer_online",
                    f"Computer {info.name!r} is connected. Turn off its sharing or quit its "
                    "Desktop app, then remove it.",
                )
            if self._store is None:
                raise ComputerError(
                    "computer_store_unavailable", "Computer registrations are unavailable."
                )
            store = self._store
            saved = False

            def forget() -> None:
                nonlocal saved
                store.forget(computer_id)
                saved = True

            cancelled: asyncio.CancelledError | None = None
            try:
                await _STORE_WORKER.run(forget)
            except asyncio.CancelledError as error:
                if not saved:
                    raise
                cancelled = error
            except (OSError, ValueError) as error:
                raise ComputerError(
                    "computer_registration_failed", "Computer registration could not be saved."
                ) from error
            del self._infos[computer_id]
            self._emit(computer_id, "removed", {})
            _LOGGER.info("Computer removed (computer=%s)", computer_id)
            if cancelled is not None:
                raise cancelled

    def disconnect(self, connection: ComputerConnection) -> None:
        if connection.closed:
            return
        connection.ended.set()
        for future in tuple(connection.pending.values()):
            if not future.done():
                future.set_exception(
                    ComputerError(
                        "computer_connection_lost",
                        "The computer connection ended after the request was sent; "
                        "its effects are unknown. "
                        "Reconnect and inspect the current state before repeating it.",
                    )
                )
        while not connection.outgoing.empty():
            connection.outgoing.get_nowait()
        connection.outgoing.put_nowait(None)
        computer_id = connection.info.id
        if self._connections.get(computer_id) is connection:
            del self._connections[computer_id]
            # A cancelled replacement may already have published newer metadata.
            self._infos[computer_id] = replace(self._infos[computer_id], online=False)
            self._emit(computer_id, "disconnected", {"instance_id": connection.info.instance_id})
            _LOGGER.info("Computer disconnected (computer=%s)", computer_id)

    def receive(self, connection: ComputerConnection, message: Any) -> None:
        if connection.closed or not isinstance(message, dict):
            return
        if message.get("type") == "capabilities":
            capabilities = message.get("capabilities")
            validate_capabilities(connection.info.platform, capabilities)
            assert isinstance(capabilities, list)
            if self._connections.get(connection.info.id) is not connection:
                return
            # This is the current link's live offer, not a new identity claim.
            # Keep pending requests and the incarnation; the next normal hello
            # refreshes the persisted last-known capability metadata.
            connection.info = replace(connection.info, capabilities=tuple(capabilities))
            connection.withdraw_phone_calls()
            self._infos[connection.info.id] = connection.info
            self._emit(
                connection.info.id,
                "capabilities_changed",
                {"instance_id": connection.info.instance_id},
            )
        elif message.get("type") == "result":
            request_id = message.get("id")
            future = connection.pending.get(request_id) if isinstance(request_id, str) else None
            if future is None or future.done():
                return
            if message.get("ok") is True and isinstance(message.get("result"), dict):
                future.set_result(message["result"])
            else:
                error = message.get("error")
                code = error.get("code") if isinstance(error, dict) else None
                wording = error.get("message") if isinstance(error, dict) else None
                future.set_exception(
                    ComputerError(
                        code if isinstance(code, str) else "computer_execution_error",
                        wording
                        if isinstance(wording, str)
                        else "Computer operation failed; inspect its state before retrying.",
                    )
                )
        elif message.get("type") == "event" and connection.info.platform != "android":
            event, capability, data = (
                message.get("event"),
                message.get("capability"),
                message.get("data"),
            )
            if (
                isinstance(event, str)
                and event
                not in {
                    "connected",
                    "disconnected",
                    "removed",
                    "capabilities_changed",
                    "phone_agents_changed",
                }
                and capability in connection.info.capabilities
                and isinstance(data, dict)
            ):
                self._emit(
                    connection.info.id,
                    event,
                    {**data, "capability": capability, "instance_id": connection.info.instance_id},
                )

    async def call(
        self,
        computer_id: str,
        capability: str,
        operation: str,
        params: dict[str, Any],
        *,
        timeout: float = 30,
        instance_id: str | None = None,
    ) -> dict[str, Any]:
        info = self.get(computer_id)
        self._require_computer(info)
        self._available(info, capability)
        if instance_id is not None and info.instance_id != instance_id:
            raise ComputerError(
                "computer_instance_changed",
                "The Desktop app restarted. Nothing was sent to the replacement instance.",
            )
        return await self._call(computer_id, capability, operation, params, timeout=timeout)

    async def _call(
        self,
        computer_id: str,
        capability: str,
        operation: str,
        params: dict[str, Any],
        *,
        timeout: float,
        phone_grant: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        connection = self._connections.get(computer_id)
        if connection is None or connection.closed:
            raise ComputerError(
                "computer_offline", "The computer is not connected. Nothing was sent."
            )
        if len(connection.pending) >= 128:
            raise ComputerError(
                "computer_busy",
                "The computer has too many pending operations. Nothing was sent; "
                "try again after they finish.",
            )
        request_id = new_id("req")
        request = {
            "type": "call",
            "id": request_id,
            "capability": capability,
            "operation": operation,
            "params": params,
        }
        frame = json.dumps(request, separators=(",", ":"), ensure_ascii=False)
        if not _call_frame_fits(frame, request):
            raise ComputerError(
                "computer_request_too_large",
                "The computer request is too large. Nothing was sent; split it into smaller calls.",
            )
        if not frame.isascii():
            # JSON escapes preserve lone UTF-16 units that cannot travel in
            # WebSocket text. Keep all other characters in their compact form.
            frame = frame.encode("utf-8", "backslashreplace").decode("utf-8")
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        connection.pending[request_id] = future
        if phone_grant is not None:
            connection.phone_calls[request_id] = (phone_grant[0], capability)
        try:
            connection.outgoing.put_nowait((request_id, frame))
            async with asyncio.timeout(timeout):
                result = await future
        except asyncio.QueueFull as error:
            raise ComputerError(
                "computer_busy",
                "The computer is busy. Nothing was sent; try again after pending work finishes.",
            ) from error
        except TimeoutError as error:
            raise _computer_timeout() from error
        else:
            if phone_grant is not None:
                agent_id, stamp = phone_grant
                if (
                    await _STORE_WORKER.run(self._agent_stamp, agent_id) != stamp
                    or connection.closed
                    or request_id not in connection.phone_calls
                    or not any(
                        item.id == computer_id and capability in item.capabilities
                        for item in self._phones(agent_id, stamp)
                    )
                ):
                    raise _phone_access_revoked()
            return result
        finally:
            connection.phone_calls.pop(request_id, None)
            connection.pending.pop(request_id, None)
            if not future.done():
                future.cancel()
            if future.cancelled():
                connection.discard_finished_requests()

    def call_sync(
        self,
        computer_id: str,
        capability: str,
        operation: str,
        params: dict[str, Any],
        *,
        timeout: float = 30,
        instance_id: str | None = None,
    ) -> dict[str, Any]:
        return self._on_loop(
            lambda: self.call(
                computer_id, capability, operation, params, timeout=timeout, instance_id=instance_id
            ),
            timeout,
        )

    def _on_loop(
        self, request: Callable[[], Coroutine[Any, Any, dict[str, Any]]], timeout: float
    ) -> dict[str, Any]:
        loop = self._loop
        if loop is None or not loop.is_running():
            raise _no_desktop()
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is loop:
            raise RuntimeError("call_sync cannot block the computer connection's Event Loop")
        work = request()
        try:
            future = asyncio.run_coroutine_threadsafe(work, loop)
        except RuntimeError as error:
            work.close()
            if loop.is_closed():
                raise _no_desktop() from error
            raise
        try:
            return future.result(timeout + 5)
        except BaseException as error:
            future.cancel()
            # A stalled Event Loop can miss the request's own deadline.
            if isinstance(error, TimeoutError):
                raise _computer_timeout() from error
            raise

    def close(self) -> None:
        self._closed = True
        for connection in tuple(self._connections.values()):
            self.disconnect(connection)
        self._listeners.clear()

    async def aclose(self) -> None:
        self.close()
        # Let any admitted durable mutation finish before releasing the Runtime.
        async with self._registration_lock:
            pass


class ExtensionComputers:
    """The routing surface of one current Extension registration."""

    def __init__(self, registry: ComputerRegistry, require_current: Callable[[], None]) -> None:
        self._registry = registry
        self._require_current = require_current
        self._retired = False
        self._subscriptions: set[Callable[[], None]] = set()

    def _check(self) -> None:
        if self._retired:
            raise ValueError("Extension registration is no longer current")
        self._require_current()

    def list(self) -> list[ComputerInfo]:
        self._check()
        return self._registry.list()

    def get(self, computer_id: str) -> ComputerInfo:
        self._check()
        return self._registry.get(computer_id)

    def resolve(
        self, context: ToolContext, requested_id: str | None, capability: str
    ) -> ComputerInfo:
        self._check()
        return self._registry.resolve(context, requested_id, capability)

    def subscribe(self, callback: Callable[[str, str, dict[str, Any]], None]) -> Callable[[], None]:
        self._check()

        def deliver(computer_id: str, event: str, data: dict[str, Any]) -> None:
            try:
                self._check()
            except ValueError:
                unsubscribe()
                return
            callback(computer_id, event, data)

        remove = self._registry.subscribe(deliver)
        self._subscriptions.add(remove)

        def unsubscribe() -> None:
            self._subscriptions.discard(remove)
            remove()

        return unsubscribe

    def _retire(self) -> None:
        self._retired = True
        for remove in self._subscriptions:
            remove()
        self._subscriptions.clear()

    async def call(
        self,
        computer_id: str,
        capability: str,
        operation: str,
        params: dict[str, Any],
        *,
        timeout: float = 30,
        instance_id: str | None = None,
    ) -> dict[str, Any]:
        self._check()
        return await self._registry.call(
            computer_id, capability, operation, params, timeout=timeout, instance_id=instance_id
        )

    def call_sync(
        self,
        computer_id: str,
        capability: str,
        operation: str,
        params: dict[str, Any],
        *,
        timeout: float = 30,
        instance_id: str | None = None,
    ) -> dict[str, Any]:
        self._check()
        return self._registry._on_loop(
            lambda: self.call(
                computer_id, capability, operation, params, timeout=timeout, instance_id=instance_id
            ),
            timeout,
        )
