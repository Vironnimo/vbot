"""Mutate normalized Provider definitions and Connection overrides together."""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from typing import Any

from core.settings.normalizers import (
    custom_provider_revision,
    normalize_custom_provider_settings,
    normalize_providers_settings,
)
from core.storage.errors import SettingsConflictError, StorageError


def _check_custom_revision(
    stored: Mapping[str, Any] | None, provider_id: str, expected_revision: str | None
) -> None:
    if expected_revision is None:
        return
    revision = "absent" if stored is None else custom_provider_revision(stored)
    if revision != expected_revision:
        raise SettingsConflictError((f"providers.custom.{provider_id}",))


def save_custom_provider(
    settings: dict[str, Any],
    provider_id: str,
    provider: dict[str, Any],
    expected_revision: str | None,
) -> dict[str, Any]:
    current = normalize_providers_settings(settings.get("providers"))
    custom = current["custom"]
    _check_custom_revision(custom.get(provider_id), provider_id, expected_revision)
    custom[provider_id] = provider
    current["connections"].setdefault(f"{provider_id}:default", True)
    settings["providers"] = normalize_providers_settings(current)
    return dict(settings["providers"]["custom"][provider_id])


def update_custom_provider(
    settings: dict[str, Any],
    provider_id: str,
    update: Callable[[dict[str, Any]], Mapping[str, Any]],
) -> dict[str, Any]:
    current = normalize_providers_settings(settings.get("providers"))
    existing = current["custom"].get(provider_id)
    if existing is None:
        raise StorageError(f"Custom Provider '{provider_id}' does not exist")
    current["custom"][provider_id] = normalize_custom_provider_settings(
        provider_id, update(copy.deepcopy(dict(existing)))
    )
    settings["providers"] = normalize_providers_settings(current)
    return dict(settings["providers"]["custom"][provider_id])


def delete_custom_provider(
    settings: dict[str, Any], provider_id: str, expected_revision: str | None
) -> dict[str, Any] | None:
    current = normalize_providers_settings(settings.get("providers"))
    _check_custom_revision(current["custom"].get(provider_id), provider_id, expected_revision)
    removed = current["custom"].pop(provider_id, None)
    if removed is None:
        return None
    current["connections"].pop(f"{provider_id}:default", None)
    settings["providers"] = normalize_providers_settings(current)
    return dict(removed)


def set_connection_enabled(settings: dict[str, Any], connection_key: str, enabled: bool) -> None:
    current = normalize_providers_settings(settings.get("providers"))
    current["connections"][connection_key] = enabled
    settings["providers"] = normalize_providers_settings(current)
