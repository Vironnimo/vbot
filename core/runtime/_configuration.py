"""Runtime resource/version defaults and tolerant bootstrap setting inputs."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from core.runtime.interfaces import ConfigProtocol, LoggerProtocol
from core.settings.normalizers import normalize_extensions_settings
from core.storage.storage import StorageManager
from core.utils.config import VBOT_ROOT
from core.utils.errors import ConfigError, StorageError

_VBOT_ROOT = VBOT_ROOT


_DEFAULT_RESOURCES_DIR = _VBOT_ROOT / "resources"


_SKILLS_DIRNAME = "skills"


def _positive_size_setting(
    logger: LoggerProtocol | None, settings: dict[str, object], *, key: str, default: int
) -> int:
    raw_limit = settings.get(key, default)
    if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit > 0:
        return raw_limit
    if logger is not None:
        logger.warning(
            "settings.%s must be a positive integer; using default %s",
            key,
            default,
        )
    return default


def _extension_load_options(
    settings: Mapping[str, object],
) -> tuple[set[str], dict[str, dict[str, Any]]]:
    """Project validated Settings for initial load, reload and live changes."""
    section = normalize_extensions_settings(settings.get("extensions"))
    return set(section["disabled"]), section["config"]


def _global_agent_defaults(storage: StorageManager | None) -> dict[str, Any]:
    """Return the instance-wide ``defaults.agent`` map, or ``{}`` when unset.

    Read live from persisted ``defaults.agent`` so the resolver's chains
    (agent → project default → **global**) for model, temperature, and
    thinking effort always see the current values without a restart. Mirrors
    how ``AgentStore`` reads agent defaults; one read per resolve feeds all
    three chains.
    """
    if storage is None:
        return {}
    agent_defaults = storage.load_defaults().get("agent", {})
    return agent_defaults if isinstance(agent_defaults, dict) else {}


def _provider_connection_enabled_overrides(
    storage: StorageManager | None, logger: LoggerProtocol | None
) -> Mapping[str, bool]:
    """Return live per-Connection enabled overrides used during credential checks."""
    if storage is None:
        return {}
    try:
        connections = storage.load_providers_settings()["connections"]
    except StorageError as error:
        if logger is not None:
            logger.warning(
                "Failed to load Provider Connection overrides: %s",
                error,
            )
        return {}
    return cast("Mapping[str, bool]", connections)


def _resolve_resources_path(config: ConfigProtocol) -> Path:
    resources_path_raw = config.get("RESOURCES_PATH")
    if resources_path_raw is not None:
        return Path(resources_path_raw)
    return _DEFAULT_RESOURCES_DIR


def _resolve_data_dir(config: ConfigProtocol) -> Path:
    # The same order as StorageManager: a Config's own directory, which
    # already honors VBOT_DATA_DIR, wins over environment values, so logs
    # land next to the data of a Runtime built on an explicit directory.
    if hasattr(config, "data_dir"):
        return Path(cast(Any, config).data_dir).expanduser()
    data_dir_raw = config.get("DATA_DIR") or config.get("VBOT_DATA_DIR")
    if data_dir_raw:
        return Path(cast(str, data_dir_raw)).expanduser()
    raise ConfigError("Runtime requires a data directory to initialize logging")
