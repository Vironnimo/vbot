"""Disposable login evidence for the newest automatic Provider usage sample."""

from __future__ import annotations

import hashlib
import json
from contextlib import suppress
from pathlib import Path
from typing import Any

from core.providers.usage_history import UsageHistorySample, usage_history_sample
from core.secrets import SecretStore
from core.storage.layout import DataDirectoryLayout
from core.utils.atomic import atomic_write_text
from core.utils.errors import StorageError

_PURPOSE = "provider-usage-logins-v1"


def _identity(sample: UsageHistorySample) -> str:
    # Bind the sealed evidence to the exact normalized sample, including its
    # timestamp. An interrupted write, restore or import cannot pair unrelated data.
    content = json.dumps(sample.to_dict(), sort_keys=True).encode()
    return hashlib.sha256(content).hexdigest()


class UsageLoginProof:
    """Keep one encrypted mapping outside History. All operations run on a worker."""

    def __init__(self, data_root: str | Path, secrets: SecretStore) -> None:
        self._path = DataDirectoryLayout(Path(data_root)).artifacts / "provider-usage-logins"
        self._secrets = secrets

    def replace(
        self, sampled_at: str, providers: list[dict[str, Any]], logins: dict[str, str]
    ) -> None:
        if not logins:
            self.clear()
            return
        try:
            sealed = self._secrets.seal_data(
                json.dumps(logins).encode(),
                purpose=_PURPOSE,
                identity=_identity(usage_history_sample(sampled_at, providers)),
                create_store=False,
            )
            self._path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self._path, sealed, owner_only=True)
        except OSError, StorageError, ValueError:
            self.clear()

    def read(self, sample: UsageHistorySample) -> dict[str, str]:
        try:
            payload = self._secrets.open_data(
                self._path.read_text(encoding="ascii"), purpose=_PURPOSE, identity=_identity(sample)
            )
            entries = json.loads(payload)
        except OSError, StorageError, ValueError:
            return {}
        return entries if isinstance(entries, dict) else {}

    def clear(self) -> None:
        with suppress(OSError):
            self._path.unlink(missing_ok=True)
