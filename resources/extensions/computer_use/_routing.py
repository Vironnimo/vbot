"""Select a computer and keep each native desktop's Computer Use state separate."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.computers import ComputerError
from core.tools import tool_failure
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.computers import ComputerInfo
    from core.computers.computers import ExtensionComputers
    from core.extensions.operations import ExtensionHost
    from core.tools import ToolContext

    from ._remote_target import RemoteDesktopTarget
    from .extension import ComputerUseService


@dataclass
class _Remote:
    instance_id: str
    service: ComputerUseService
    target: RemoteDesktopTarget
    stopped_runs: dict[str, str]


class ComputerRouting:
    def __init__(self, local: ComputerUseService, host: ExtensionHost) -> None:
        self.local = local
        self.host = host
        self.computers: ExtensionComputers | None = getattr(host, "computers", None)
        self._remotes: dict[str, _Remote] = {}
        self._closing: set[asyncio.Task[None]] = set()
        self._locks: dict[str, asyncio.Lock] = {}
        self._closed = False
        self._unsubscribe = self.computers.subscribe(self._event) if self.computers else None

    def ready(self) -> bool:
        return self.computers is not None and any(
            item.id != "server" and item.online and "computer_use" in item.capabilities
            for item in self.computers.list()
        )

    async def screenshot_owner(
        self, context: ToolContext, computer_id: str, *, lookup_only: bool
    ) -> ComputerUseService | None:
        """A Quick Chat capture belongs to the exact Computer that made it."""
        if self.computers is None or self._closed:
            return None
        try:
            computer = self.computers.resolve(context, computer_id, "computer_use")
            if computer.id != computer_id:  # Never accept a display name as a routing id.
                return None
            if computer.id == "server":
                return self.local
            if lookup_only:
                remote = self._remotes.get(computer.id)
                if remote is None or remote.instance_id != computer.instance_id:
                    return None
                return remote.service
            # The native receipt check already tests readiness in the same round trip.
            return await self._service(computer, probe=False)
        except ComputerError:
            return None

    async def call(
        self, tool: str, context: ToolContext, arguments: dict[str, Any]
    ) -> dict[str, Any] | None:
        """None means the local service handles this exact server target."""
        try:
            requested = arguments.get("computer_id")
            if self.computers is None:
                default = context.execution.get("computer_id", "server")
                if (requested if requested is not None else default) != "server":
                    raise ComputerError(
                        "computer_not_found",
                        "This server has no connected computer registry. Nothing was done.",
                    )
                return None
            computer = self.computers.resolve(context, requested, "computer_use")
            if computer.id == "server":
                return None
            service = await self._service(computer)
            handlers = {
                "computer": service.computer,
                "computer_batch": service.computer_batch,
                "computer_apps": service.computer_apps,
            }
            result = await handlers[tool](context, arguments)
            if result.get("ok"):
                result["data"]["content"] = (
                    f"Computer: {computer.name}.\n" + result["data"]["content"]
                )
            elif isinstance(result.get("error"), dict):
                result["error"]["message"] = (
                    f"Computer: {computer.name}. " + result["error"]["message"]
                )
            return result
        except ComputerError as error:
            return tool_failure(error.code, error.message)

    async def _service(self, computer: ComputerInfo, *, probe: bool = True) -> ComputerUseService:
        from ._remote_target import RemoteDesktopTarget, RemoteHotkey
        from .extension import ComputerUseService

        assert self.computers is not None
        async with self._locks.setdefault(computer.id, asyncio.Lock()):
            if self._closed:
                raise ComputerError(
                    "computer_offline",
                    "Computer Use has stopped. Nothing was done. "
                    "Retry after Extensions have reloaded.",
                )
            existing = self._remotes.get(computer.id)
            if (
                existing is not None
                and existing.instance_id == computer.instance_id
                and not existing.service._closed
            ):
                return existing.service
            # Only Run stops belong to the Computer across native instances. Share
            # the same mapping so run_end during replacement clears it there too.
            stopped_runs = existing.stopped_runs if existing is not None else {}
            if existing is not None:
                existing.target.close()
                await settle_before_cancelling(self._retire(existing))
            target = RemoteDesktopTarget(self.computers, computer)
            service = ComputerUseService(
                self.local.api,
                target_factory=lambda: target,
                hotkey_factory=lambda callback: RemoteHotkey(target, callback),
                computer_name=computer.name,
                on_call_start=target.begin,
                on_interrupt=target.interrupt,
                stopped_runs=stopped_runs,
            )
            remote = _Remote(computer.instance_id, service, target, stopped_runs)

            def changed() -> None:
                with service._control_lock:
                    service._control_changed()

            target.on_control_changed = changed
            target.on_stopped = service.native_stopped
            try:
                await service.start(self.host, probe=probe)
                # Registration can be removed while native readiness waits.
                current = self.computers.get(computer.id)
                if (
                    self._closed
                    or not current.online
                    or current.instance_id != computer.instance_id
                ):
                    raise ComputerError(
                        "computer_offline", "The desktop connection changed. Take a new screenshot."
                    )
            except BaseException:
                target.close()
                await settle_before_cancelling(self._retire(remote))
                raise
            self._remotes[computer.id] = remote
            return service

    def _event(self, computer_id: str, event: str, data: dict[str, Any]) -> None:
        remote = self._remotes.get(computer_id)
        if remote is None:
            return
        service = remote.service
        if event == "removed":
            del self._remotes[computer_id]
            # Fence old queued controls before a later registration can appear.
            remote.target.close()
            task = asyncio.create_task(self._retire(remote), name=f"computer-close:{computer_id}")
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)
        elif event == "disconnected":
            remote.target.set_hotkey_available(False)
            service.stop(source="connection_lost")
            service.sessions.clear()
            service.access.cancel_all()
        elif event == "connected":
            if data.get("instance_id") != remote.instance_id:
                service.stop(source="connection_lost")
                service.sessions.clear()
                service.access.cancel_all()
            else:
                # Recheck the native desktop on the next call after reconnecting.
                remote.target.reconnected()
                service._unready = None
        elif event == "stopped" and data.get("capability") == "computer_use":
            service.native_stopped(str(data.get("control_id", "")))

    async def _retire(self, remote: _Remote) -> None:
        try:
            await remote.service.close()
        except Exception:
            self.local.api.logger.exception("Computer Use remote desktop cleanup failed")
        finally:
            await remote.target.drain()

    def pending_inputs(self) -> list[dict[str, Any]]:
        return [
            request
            for remote in tuple(self._remotes.values())
            for request in remote.service.access.list()
        ]

    async def respond(self, arguments: dict[str, Any]) -> dict[str, Any] | None:
        identifier = arguments.get("request_id")
        for remote in self._remotes.values():
            if any(item["id"] == identifier for item in remote.service.access.list()):
                return await remote.service.respond(arguments)
        return None

    async def control(self, arguments: dict[str, Any]) -> dict[str, Any]:
        control_id = arguments.get("control_id")
        if arguments.get("action") == "stop" and control_id is not None:
            self.local._local_control(arguments)
            for remote in self._remotes.values():
                remote.service._local_control(arguments)
        local = self.local._local_control({})
        controls = [{**local, "computer_id": "server", "computer_name": "Server"}]
        for computer_id, remote in self._remotes.items():
            controls.append(
                {
                    **remote.service._local_control({}),
                    "computer_id": computer_id,
                    "computer_name": remote.target.name,
                }
            )
        # Retain the summary for clients while each desktop has its own stop target.
        primary = next((item for item in controls[1:] if item["active"]), local)
        return {**primary, "controls": controls}

    def run_end(self, run_id: str) -> list[asyncio.Future[None]]:
        return [
            release
            for remote in tuple(self._remotes.values())
            if (release := remote.service._end_run(run_id)) is not None
        ]

    async def close(self) -> None:
        self._closed = True
        if self._unsubscribe is not None:
            self._unsubscribe()
        # Settle creations before retiring their services.
        for lock in tuple(self._locks.values()):
            async with lock:
                pass
        for remote in tuple(self._remotes.values()):
            await self._retire(remote)
        self._remotes.clear()
        if self._closing:
            await asyncio.gather(*tuple(self._closing))
