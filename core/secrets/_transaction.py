"""Private edits to one copy of the Secret Store and entry-level errors."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable, Mapping
from typing import Any

from core.secrets._crypto import (
    associated_data,
    fingerprint,
    seal,
)
from core.secrets._document import (
    CREDENTIALS,
    ENTRY_NAME_PATTERN,
    OAUTH_TOKENS,
    PLAINTEXT_IMPORT_FIELD,
    SECTIONS,
    Section,
)
from core.utils.errors import StorageError


class SecretStoreError(StorageError):
    """A Secret Store operation failed; nothing was changed."""


class SecretStoreUnavailableError(SecretStoreError):
    """The store cannot be read or opened; it is never written in this state."""


class SecretEntryUnavailableError(SecretStoreError):
    """One stored entry does not decrypt (damaged or altered)."""


def _entry_revision(sealed: Any) -> str:
    """Identify a sealed entry across retries, even when it cannot be opened."""
    return hashlib.sha256(json.dumps(sealed, sort_keys=True).encode()).hexdigest()


class SecretTransaction:
    """A change of one store, applied by :meth:`SecretStore.update` as one write."""

    def __init__(
        self,
        document: dict[str, Any],
        key: bytes | None,
        values: dict[str, dict[str, str]],
        create: Callable[[dict[str, Any]], bytes] | None = None,
    ) -> None:
        self._document = document
        self._key = key
        self._values = values
        self._create = create
        self.changed = False
        #: Whether this transaction created the store (and its key).
        self.created = False

    def ensure_created(self) -> None:
        """Create the store now if it is absent; a store is created only on a change."""
        self._require_key()

    def names(self, section: Section) -> tuple[str, ...]:
        """Every stored name of ``section``, damaged entries included."""
        return tuple(sorted(self._entries(section)))

    def entry_revision(self, section: Section, name: str) -> str:
        """The revision of this entry under the write lock."""
        return _entry_revision(self._entries(section)[name])

    def get(self, section: Section, name: str) -> str | None:
        """The value of one entry; :class:`SecretEntryUnavailableError` when damaged."""
        if name not in self._entries(section):
            return None
        value = self._values.get(section, {}).get(name)
        if value is None:
            raise _damaged_entry(section, name)
        return value

    def set(self, section: Section, name: str, value: str) -> bool:
        """Store ``value`` under ``name``; whether the stored value changed."""
        _check_name(name)
        if not isinstance(value, str):
            raise TypeError("a secret value must be a string")
        entries = self._entries(section)
        if name in entries and self._values.get(section, {}).get(name) == value:
            return False
        try:
            encoded = value.encode("utf-8")
        except UnicodeEncodeError:
            raise SecretStoreError("a Secret value must be valid UTF-8") from None
        key = self._require_key()
        entries[name] = seal(key, encoded, self._aad(section, name))
        self._values.setdefault(section, {})[name] = value
        self.changed = True
        return True

    def remove(self, section: Section, name: str) -> bool:
        """Remove one entry, damaged or not; whether it existed."""
        entries = self._entries(section)
        if name not in entries:
            return False
        del entries[name]
        self._values.get(section, {}).pop(name, None)
        self.changed = True
        return True

    @property
    def import_record(self) -> dict[str, Any] | None:
        record = self._document.get(PLAINTEXT_IMPORT_FIELD)
        return copy.deepcopy(record) if isinstance(record, dict) else None

    def set_import_record(self, record: Mapping[str, Any] | None) -> None:
        current = self._document.get(PLAINTEXT_IMPORT_FIELD)
        if record is None:
            if current is not None:
                del self._document[PLAINTEXT_IMPORT_FIELD]
                self.changed = True
            return
        if current != record:
            self._require_key()
            self._document[PLAINTEXT_IMPORT_FIELD] = copy.deepcopy(dict(record))
            self.changed = True

    def fingerprint(self, content: bytes) -> str:
        """A keyed digest of plaintext content; creates the store when absent."""
        return fingerprint(self._require_key(), content)

    @property
    def document(self) -> dict[str, Any]:
        return self._document

    def _require_key(self) -> bytes:
        if self._key is None:
            if self._create is None:
                raise SecretStoreError("the Secret Store has no key")
            self._key = self._create(self._document)
            self.created = True
            self.changed = True
        return self._key

    def _entries(self, section: Section) -> dict[str, Any]:
        if section not in SECTIONS:
            raise ValueError(f"unknown Secret Store section: {section}")
        entries = self._document.setdefault(section, {})
        assert isinstance(entries, dict)
        return entries

    def _aad(self, section: str, name: str) -> bytes:
        key_record = self._document["key"]
        return associated_data(self._document["store_id"], key_record["id"], section, name)


def _damaged_entry(section: Section, name: str) -> SecretEntryUnavailableError:
    return SecretEntryUnavailableError(
        f"the stored entry {_entry_for_log(section, name)} does not decrypt"
    )


def _entry_for_log(section: Section, name: str) -> str:
    return f"{section}/{entry_name_for_log(section, name)}"


def entry_name_for_log(section: Section, name: str) -> str:
    """Keep the exact entry in status, omit Provider Account ids from errors and logs."""
    if section in (CREDENTIALS, OAUTH_TOKENS):
        base, separator, _ = name.partition("__" if section == CREDENTIALS else "--")
        if separator:
            name = f"{base}{separator}[redacted]"
    return name


def _check_name(name: str) -> None:
    if not isinstance(name, str) or ENTRY_NAME_PATTERN.fullmatch(name) is None:
        raise SecretStoreError("invalid Secret Store entry name")
