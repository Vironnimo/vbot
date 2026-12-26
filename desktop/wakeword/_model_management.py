"""Desktop wake phrase selection, metadata and progress of an in-flight download."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from desktop import settings as desktop_settings
from desktop.wakeword.config import (
    MAX_ACTIVE_PHRASES,
    apply_voice_changes,
    forget_model,
    parse_voice_config,
)
from desktop.wakeword.engine import (
    WakewordModelCatalog,
    WakewordModelDescriptor,
    WakewordModelError,
)

logger = logging.getLogger("vbot.desktop.wakeword.controller")


@dataclass
class ModelDownload:
    model_id: str
    total: int
    pushed_at: float
    completed: int = 0
    cancelled: threading.Event = field(default_factory=threading.Event)

    def advance(self, completed: int, now: float) -> bool:
        """Throttle progress notifications but always publish completion."""
        self.completed = completed
        if now - self.pushed_at >= 0.2 or completed == self.total:
            self.pushed_at = now
            return True
        return False

    def status(self) -> dict[str, Any]:
        return {"model_id": self.model_id, "completed": self.completed, "total": self.total}


class VoiceModels:
    """Serialize catalog access and publish labels under the runtime lock."""

    def __init__(
        self,
        settings_path: Path | None,
        catalog: WakewordModelCatalog | None,
        runtime_lock: threading.Lock,
    ) -> None:
        self._settings_path = settings_path
        self._lock = runtime_lock
        self.catalog = catalog if catalog is not None else WakewordModelCatalog(settings_path)
        self.catalog_lock = threading.Lock()
        self.labels: dict[str, str] = {}
        self._labels_loaded = False

    def list_models(self) -> list[WakewordModelDescriptor]:
        with self.catalog_lock:
            models = self.catalog.list_models()
            self._store_labels({model.id: model.label for model in models})
            return models

    def resolve(self, model_id: object) -> WakewordModelDescriptor:
        if not isinstance(model_id, str):
            raise WakewordModelError("Wakeword model id must be text")
        with self.catalog_lock:
            return self.catalog.resolve(model_id)

    def select(
        self,
        descriptor: WakewordModelDescriptor,
        server_url: str,
    ) -> tuple[dict[str, Any], bool]:
        """Select an installed model using the latest saved selection and activation limit."""
        activated = False
        known_models = self.refresh_labels()

        def select(raw: dict[str, Any]) -> dict[str, Any]:
            nonlocal activated
            config = parse_voice_config(raw)
            active = list(config.active_model_ids)
            if descriptor.id not in config.selected_model_ids and len(active) < MAX_ACTIVE_PHRASES:
                active.append(descriptor.id)
            activated = descriptor.id in active
            return apply_voice_changes(
                raw,
                {
                    "active_model_ids": active,
                    "selected_model_ids": list(
                        dict.fromkeys([*config.selected_model_ids, descriptor.id])
                    ),
                },
                server_url=server_url,
                known_model_ids=known_models.__contains__,
            )

        section = desktop_settings.update_section(
            desktop_settings.WAKEWORD_KEY, select, self._settings_path
        )
        logger.info("Wakeword selected (model=%s activated=%s)", descriptor.id, activated)
        return section, activated

    def delete(self, model_id: str) -> dict[str, Any]:
        """Remove an inactive import and its saved settings across every profile."""
        with self.catalog_lock:
            self.catalog.delete_model(model_id)
        section = desktop_settings.update_section(
            desktop_settings.WAKEWORD_KEY,
            lambda raw: forget_model(raw, model_id),
            self._settings_path,
        )
        logger.info("Wakeword model deleted (model=%s)", model_id)
        self.ensure_labels(force=True)
        return section

    def refresh_labels(self) -> dict[str, str]:
        with self.catalog_lock:
            labels = self.catalog.model_labels()
            self._store_labels(labels)
            return labels

    def ensure_labels(self, *, force: bool = False) -> None:
        with self._lock:
            if self._labels_loaded and not force:
                return
        try:
            self.refresh_labels()
        except Exception:
            logger.warning("Wakeword model labels could not be read", exc_info=True)

    def _store_labels(self, labels: dict[str, str]) -> None:
        with self._lock:
            self.labels = labels
            self._labels_loaded = True
