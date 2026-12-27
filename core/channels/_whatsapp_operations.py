"""Per-Channel WhatsApp setup tasks and exclusion during pairing."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from core.channels.config import ChannelError
from core.utils.logging import get_logger

_LOGGER = get_logger("channels")


class WhatsAppSetup:
    """Keep each bridge installation exclusive with pairing and config changes."""

    def __init__(self, channel_root: Path) -> None:
        self._channel_root = channel_root
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self._states: dict[str, dict[str, Any]] = {}
        self._operations: dict[str, asyncio.Lock] = {}

    def lock(self, channel_id: str) -> asyncio.Lock:
        return self._operations.setdefault(channel_id, asyncio.Lock())

    def installing(self, channel_id: str) -> bool:
        task = self.tasks.get(channel_id)
        return task is not None and not task.done()

    def require_idle(self, channel_id: str) -> None:
        operation = self._operations.get(channel_id)
        if operation is not None and operation.locked():
            raise ChannelError("Wait for the WhatsApp connection operation to finish")
        if self.installing(channel_id):
            raise ChannelError("Wait for WhatsApp setup to finish before changing this Channel")

    def forget(self, channel_id: str) -> None:
        self._states.pop(channel_id, None)
        self.tasks.pop(channel_id, None)
        self._operations.pop(channel_id, None)

    def start(self, channel_id: str) -> None:
        from core.channels._whatsapp_setup import install_bridge

        self._states[channel_id] = {"setup": "installing", "error": None}

        async def install() -> None:
            try:
                await install_bridge(self._channel_root / channel_id)
                self._states[channel_id] = {"setup": "ready", "error": None}
                _LOGGER.info("WhatsApp support installed (channel=%s)", channel_id)
            except Exception as error:
                reason = str(error) if isinstance(error, ChannelError) else "WhatsApp setup failed"
                self._states[channel_id] = {"setup": "failed", "error": reason}
                _LOGGER.warning("WhatsApp support installation failed (channel=%s)", channel_id)

        self.tasks[channel_id] = asyncio.create_task(install(), name=f"channel:{channel_id}:setup")

    def status(self, channel_id: str) -> dict[str, Any]:
        # Cancellation can precede the first instruction of install(). Only the
        # current task can determine that outcome, including after a restart.
        task = self.tasks.get(channel_id)
        if task is not None and task.cancelled():
            return {"setup": "cancelled", "error": None}
        return self._states.get(channel_id, {})

    def activities(self) -> list[dict[str, Any]]:
        activities: list[dict[str, Any]] = []
        for channel_id in self._states:
            setup = self.status(channel_id)
            if setup.get("setup") == "installing":
                activities.append({"channel_id": channel_id, "state": "running"})
            elif setup.get("setup") == "ready":
                activities.append({"channel_id": channel_id, "state": "completed"})
            elif setup.get("setup") == "failed":
                activities.append(
                    {
                        "channel_id": channel_id,
                        "state": "failed",
                        "error": "setup_failed",
                        "message": setup.get("error") or "",
                    }
                )
        return activities
