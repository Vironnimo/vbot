"""Channel platform registrations shared by built-ins and Extensions."""

from __future__ import annotations

import asyncio
import copy
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.channels._choices import ALLOWED_CHANNEL_PLATFORMS
from core.channels.adapter import ChannelAdapter
from core.channels.config import (
    ChannelConfig,
    ChannelConfigError,
    ChannelError,
    ChannelPlatformUnavailableError,
)
from core.extensions._callback_tasks import extension_task_context
from core.extensions._callbacks import invoke_isolated_handler
from core.utils.json_schema import check_schema, validator_for_schema

if TYPE_CHECKING:
    from core.attachments import AttachmentStore
    from core.channels.engine import ChannelConversationEngine

_EXTENSION_IO_TIMEOUT_SECONDS = 60.0


async def call_transport[T](
    config: ChannelConfig | None,
    callback: Callable[..., Awaitable[T]],
    /,
    *args: Any,
    possibly_delivered: bool = False,
    **kwargs: Any,
) -> T:
    """Bound a contributed transport call, preserving caller cancellation and delivery certainty."""
    if config is None or config.platform in ALLOWED_CHANNEL_PLATFORMS:
        return await callback(*args, **kwargs)
    started = False

    async def invoke() -> T:
        nonlocal started
        started = True
        return await callback(*args, **kwargs)

    try:
        result: T = await invoke_isolated_handler(
            invoke,
            extension_name=f"Channel {config.id}",
            description="transport",
            timeout_seconds=_EXTENSION_IO_TIMEOUT_SECONDS,
        )
        return result
    except ChannelError:
        raise
    except Exception as error:
        if not started:
            # Older timed-out work still owns the Channel. This attempt made
            # no platform call, so the durable reply may safely try later.
            raise ChannelError(
                f"Channel {config.id} is finishing an earlier operation", retryable=True
            ) from error
        if not possibly_delivered:
            raise
        # A platform can confirm that nothing was sent only via ChannelError.
        raise ChannelError(
            "the Channel did not confirm delivery",
            possibly_delivered=True,
        ) from error


@dataclass(frozen=True)
class ChannelAdapterContext:
    """The conversation services available to one platform adapter factory."""

    engine: ChannelConversationEngine
    credential_resolver: Callable[[str], str]
    attachment_store: AttachmentStore | None
    state_dir: Path


type ChannelAdapterFactory = Callable[[ChannelConfig, ChannelAdapterContext], ChannelAdapter]


@dataclass(frozen=True)
class _Platform:
    owner: object
    platform_id: str
    label: str
    factory: ChannelAdapterFactory
    settings_schema: dict[str, Any]
    is_current: Callable[[], bool]


class ChannelPlatforms:
    """One ChannelService's catalog, validation and factory selection."""

    def __init__(self) -> None:
        self._platforms: dict[str, _Platform] = {}

    def register(
        self,
        owner: object,
        platform_id: str,
        label: str,
        factory: ChannelAdapterFactory,
        *,
        settings_schema: Mapping[str, Any] | None = None,
        is_current: Callable[[], bool] = lambda: True,
    ) -> None:
        if (
            not isinstance(platform_id, str)
            or re.fullmatch(r"[a-z][a-z0-9_-]*", platform_id) is None
        ):
            raise ChannelConfigError("Platform id must use lowercase letters, digits, _ or -")
        if platform_id in self._platforms:
            raise ChannelConfigError(f"Channel platform already registered: {platform_id}")
        if not isinstance(label, str) or not label.strip() or not callable(factory):
            raise ChannelConfigError("Channel platform needs a label and adapter factory")
        schema = copy.deepcopy(dict(settings_schema or {"type": "object"}))
        check_schema(schema)
        if schema.get("type") != "object":
            raise ChannelConfigError("Channel platform settings schema must describe an object")
        self._platforms[platform_id] = _Platform(
            owner, platform_id, label.strip(), factory, schema, is_current
        )

    def catalog(self) -> list[dict[str, Any]]:
        return [
            {
                "id": item.platform_id,
                "label": item.label,
                "settings_schema": copy.deepcopy(item.settings_schema),
            }
            for item in self._platforms.values()
            if item.is_current()
        ]

    def pending(self, config: ChannelConfig) -> bool:
        item = self._platforms.get(config.platform)
        return item is not None and not item.is_current()

    def owner_platforms(self, owner: object) -> set[str]:
        return {key for key, item in self._platforms.items() if item.owner == owner}

    def release(self, owner: object) -> set[str]:
        removed = self.owner_platforms(owner)
        self._platforms = {key: item for key, item in self._platforms.items() if key not in removed}
        return removed

    def validate(self, config: ChannelConfig, *, available: bool = True) -> None:
        item = self._platforms.get(config.platform)
        if item is None or not item.is_current():
            if not available:
                return
            choices = ", ".join(item["id"] for item in self.catalog())
            raise ChannelPlatformUnavailableError(
                f"Channel platform '{config.platform}' is unavailable. Available: {choices}"
            )
        errors = sorted(
            validator_for_schema(item.settings_schema).iter_errors(config.settings),
            key=lambda error: str(list(error.path)),
        )
        if errors:
            error = errors[0]
            path = ".".join(str(part) for part in error.path)
            # Validation errors can contain secret values; expose the path and
            # failed rule, never the rejected instance.
            if error.validator == "required" and isinstance(error.instance, dict):
                missing = [
                    f"{path}.{name}" if path else name
                    for name in error.validator_value
                    if name not in error.instance
                ]
                raise ChannelConfigError(f"Missing required Channel settings: {', '.join(missing)}")
            raise ChannelConfigError(
                f"Channel settings{'.' + path if path else ''}: {error.validator} validation failed"
            )

    def create(self, config: ChannelConfig, context: ChannelAdapterContext) -> ChannelAdapter:
        self.validate(config)
        item = self._platforms[config.platform]
        transport_config = copy.copy(config)
        try:
            with extension_task_context(
                None if config.platform in ALLOWED_CHANNEL_PLATFORMS else config.platform
            ):
                adapter = item.factory(config, context)
        except (SystemExit, asyncio.CancelledError) as error:
            # A synchronous constructor has no legitimate caller cancellation.
            raise ChannelConfigError(
                f"Channel platform factory aborted: {config.platform}"
            ) from error
        if not isinstance(adapter, ChannelAdapter):
            raise ChannelConfigError("Channel platform factory must return a ChannelAdapter")
        adapter._transport_config = transport_config
        return adapter
