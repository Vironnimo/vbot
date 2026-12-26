"""Configured server bind resolution and browser-origin metadata."""

from __future__ import annotations

from typing import Any

from core.utils.config import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    Config,
    coerce_server_port,
    resolve_server_bind,
)
from core.utils.config import ServerBind as ServerBindState

DEFAULT_SERVER_PORT_SOURCE = "default"


def _resolve_server_bind(
    *, config: Config | None, server_bind: ServerBindState | None
) -> ServerBindState:
    if server_bind is not None:
        return {
            "listen_host": _coerce_bind_host(server_bind.get("listen_host")),
            "listen_port": coerce_server_port(
                server_bind.get("listen_port"),
                source="server_bind.listen_port",
            ),
            "port_source": _coerce_bind_port_source(server_bind.get("port_source")),
        }

    if config is None:
        return _default_server_bind()

    return resolve_server_bind(config, host=DEFAULT_HOST)


def _default_server_bind() -> ServerBindState:
    return {
        "listen_host": DEFAULT_HOST,
        "listen_port": DEFAULT_PORT,
        "port_source": DEFAULT_SERVER_PORT_SOURCE,
    }


def _runtime_config(runtime: Any) -> Config | None:
    """Read the runtime's public config when present — bind resolution runs pre-start."""
    config = getattr(runtime, "config", None)
    if isinstance(config, Config):
        return config
    return None


def _coerce_bind_host(value: Any) -> str:
    if not isinstance(value, str) or not value:
        return DEFAULT_HOST
    return value


def _coerce_bind_port_source(value: Any) -> str:
    if not isinstance(value, str) or not value:
        return DEFAULT_SERVER_PORT_SOURCE
    return value
