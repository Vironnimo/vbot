"""Validate and replace a credential under all its stored spellings in one transaction."""

from __future__ import annotations

import os
from collections.abc import Callable

from core.secrets import (
    CREDENTIAL_NAME_PATTERN,
    CREDENTIALS,
    SecretStore,
    SecretTransaction,
    credential_name_key,
)
from core.storage.errors import StorageError


def change_credential(
    store: SecretStore,
    ensure_directories: Callable[[], None],
    key: str,
    value: str,
    *,
    expected: str | None = None,
) -> bool:
    if not CREDENTIAL_NAME_PATTERN.fullmatch(key):
        raise StorageError(f"Invalid environment key: {key}")
    if "\n" in value or "\r" in value:
        raise StorageError("Credential value must be a single line")
    if value:
        ensure_directories()

    def change(transaction: SecretTransaction) -> bool:
        names = _spellings(transaction, key)
        if expected == "":
            if names or key in os.environ:
                return False
        elif expected is not None and (
            not names or any(transaction.get(CREDENTIALS, name) != expected for name in names)
        ):
            return False
        for name in names:
            if not value or name != key:
                transaction.remove(CREDENTIALS, name)
        if value:
            transaction.set(CREDENTIALS, key, value)
        return expected is not None or transaction.changed

    return store.update(change)


def _spellings(transaction: SecretTransaction, key: str) -> tuple[str, ...]:
    """Every stored credential name that is ``key`` on this system, damaged ones included."""

    wanted = credential_name_key(key)
    return tuple(
        name for name in transaction.names(CREDENTIALS) if credential_name_key(name) == wanted
    )
