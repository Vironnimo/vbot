"""Runtime bootstrap and dependency-injection protocol exports."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from core.runtime._agent_rename import AgentRenameOutcome
    from core.runtime._settings import SettingsChangeEffects
    from core.runtime.interfaces import (
        ConfigProtocol,
        LoggerProtocol,
        RuntimeServices,
    )
    from core.runtime.runtime import Runtime


_EXPORT_MODULES = {
    "AgentRenameOutcome": "core.runtime._agent_rename",
    "ConfigProtocol": "core.runtime.interfaces",
    "LoggerProtocol": "core.runtime.interfaces",
    "Runtime": "core.runtime.runtime",
    "RuntimeServices": "core.runtime.interfaces",
    "SettingsChangeEffects": "core.runtime._settings",
}


def __getattr__(name: str) -> Any:
    module = _EXPORT_MODULES.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


__all__ = [
    "AgentRenameOutcome",
    "ConfigProtocol",
    "LoggerProtocol",
    "Runtime",
    "RuntimeServices",
    "SettingsChangeEffects",
]
