"""Resolve the data key and project one decrypted view and its operator status."""

from __future__ import annotations

import hmac
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from core.secrets._crypto import (
    SealedEntryError,
    associated_data,
    key_check,
    key_matches,
    new_identifier,
    open_sealed,
)
from core.secrets._document import (
    AGENT_SECRETS,
    CREDENTIALS,
    OAUTH_TOKENS,
    PLAINTEXT_IMPORT_FIELD,
    SECTIONS,
    _decode_document,
)
from core.secrets._keys import (
    KEY_FILE_PROTECTION,
    KeyProtection,
    KeyUnavailableError,
    default_key_protections,
)
from core.secrets._transaction import SecretStoreError, _entry_for_log
from core.utils.log_conditions import LoggedConditions
from core.utils.logging import get_logger

_LOGGER = get_logger("secrets")

SecretStoreState = Literal["absent", "available", "unavailable"]


@dataclass(frozen=True)
class SecretStoreStatus:
    """What an operator needs to know about a store; never a value."""

    state: SecretStoreState
    reason: str | None = None
    store_id: str | None = None
    protection: str | None = None
    key_location: str | None = None
    credentials: int = 0
    oauth_tokens: int = 0
    agent_secrets: int = 0
    #: Entries that do not decrypt, as ``<section>/<name>``.
    damaged: tuple[str, ...] = ()
    #: Whether an import of plaintext credential files still waits to be finished.
    import_pending: bool = False
    #: Every place this process searches for the store's key, in order.
    key_locations: tuple[str, ...] = ()
    #: Where this process would create the key of a new store (``reset``).
    new_key_location: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "reason": self.reason,
            "store_id": self.store_id,
            "protection": self.protection,
            "key_location": self.key_location,
            "key_locations": list(self.key_locations),
            "new_key_location": self.new_key_location,
            "credentials": self.credentials,
            "oauth_tokens": self.oauth_tokens,
            "agent_secrets": self.agent_secrets,
            "damaged": list(self.damaged),
            "import_pending": self.import_pending,
        }


@dataclass
class _View:
    """One loaded version of the document with its decrypted entries."""

    state: SecretStoreState
    stamp: tuple[int, int, int] | None = None
    reason: str | None = None
    #: Validation details can name Provider Accounts. Only status may include them.
    operator_reason: str | None = field(default=None, repr=False)
    document: dict[str, Any] | None = None
    key: bytes | None = field(default=None, repr=False)
    encrypted_document: bytes | None = field(default=None, repr=False)
    values: dict[str, dict[str, str]] = field(default_factory=dict, repr=False)
    damaged: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: An I/O failure a later read may not repeat; such a view is never cached.
    transient: bool = False

    @property
    def store_id(self) -> str | None:
        return None if self.document is None else self.document.get("store_id")

    @property
    def key_record(self) -> dict[str, Any]:
        record = None if self.document is None else self.document.get("key")
        return record if isinstance(record, dict) else {}


class StoreViews:
    """Hold opened keys and the last read for one Secret Store."""

    def __init__(self, path: Path, protections: Sequence[KeyProtection] | None) -> None:
        self.path = path
        self._protections = tuple(
            protections if protections is not None else default_key_protections()
        )
        if not self._protections:
            raise ValueError("a Secret Store needs at least one key protection")
        self.cached: _View | None = None
        self._keys: dict[tuple[str, str, str, str], bytes] = {}
        self._conditions = LoggedConditions()

    def status(self, view: _View) -> SecretStoreStatus:
        record = None if view.document is None else view.document.get(PLAINTEXT_IMPORT_FIELD)
        protection = view.key_record.get("protection")
        store_id = view.store_id
        location = None
        locations: tuple[str, ...] = ()
        with suppress(KeyUnavailableError):
            if isinstance(protection, str) and isinstance(store_id, str):
                found = self._protection(protection)
                if found is not None:
                    location = found.location(store_id)
                    locations = found.locations(store_id)
        new_location = None
        with suppress(KeyUnavailableError):
            new_location = self._protections[0].new_key_location()
        return SecretStoreStatus(
            state=view.state,
            reason=view.operator_reason or view.reason,
            store_id=store_id if isinstance(store_id, str) else None,
            protection=protection if isinstance(protection, str) else None,
            key_location=location,
            credentials=len(_section(view.document, CREDENTIALS)),
            oauth_tokens=len(_section(view.document, OAUTH_TOKENS)),
            agent_secrets=len(_section(view.document, AGENT_SECRETS)),
            damaged=tuple(
                f"{section}/{name}"
                for section in SECTIONS
                for name in view.damaged.get(section, ())
            ),
            import_pending=bool(
                isinstance(record, dict)
                and (record.get("sources") or record.get("retiring_sources"))
            ),
            key_locations=locations,
            new_key_location=new_location,
        )

    def open_document(
        self,
        raw: bytes,
        stamp: tuple[int, int, int] | None,
        encryption_backend: Callable[[], object],
    ) -> _View:
        # External key stores must still observe unreadable or replaced files on
        # every access. Reuse only the work derived from identical file contents.
        cached = self.cached
        if cached is not None and cached.document is not None and cached.encrypted_document == raw:
            document = cached.document
        else:
            data, problems = _decode_document(raw)
            if problems:
                return _View(
                    "unavailable",
                    stamp=stamp,
                    reason="secrets.json failed to load; check `vbot doctor config`",
                    operator_reason=f"secrets.json failed to load: {problems}",
                    document=data if isinstance(data, dict) else None,
                )
            document = data
        key_record = document["key"]
        protection = self._protection(key_record["protection"])
        if protection is None:
            return _View(
                "unavailable",
                stamp=stamp,
                reason=(
                    f"the key protection {key_record['protection']!r} is not available on "
                    "this system"
                ),
                document=document,
            )
        try:
            encryption_backend()
        except ImportError, OSError:
            return _View(
                "unavailable",
                stamp=stamp,
                reason="the cryptography library cannot be loaded",
                document=document,
            )
        try:
            key = self._open_key(protection, document["store_id"], key_record)
        except KeyUnavailableError as exc:
            if exc.transient:
                return _View("unavailable", reason=str(exc), document=document, transient=True)
            return _View("unavailable", stamp=stamp, reason=str(exc), document=document)
        if (
            cached is not None
            and cached.document is document
            and cached.key is not None
            and hmac.compare_digest(cached.key, key)
        ):
            return cached
        if not key_matches(key, document["store_id"], key_record["id"], key_record["check"]):
            self._keys.clear()
            return _View(
                "unavailable",
                stamp=stamp,
                reason="the key does not open this store (a different key was found)",
                document=document,
            )
        values: dict[str, dict[str, str]] = {}
        damaged: dict[str, tuple[str, ...]] = {}
        for section in SECTIONS:
            opened: dict[str, str] = {}
            broken: list[str] = []
            for name, sealed in _section(document, section).items():
                aad = associated_data(document["store_id"], key_record["id"], section, name)
                try:
                    opened[name] = open_sealed(key, sealed, aad).decode("utf-8")
                except SealedEntryError, UnicodeDecodeError:
                    broken.append(name)
            values[section] = opened
            damaged[section] = tuple(sorted(broken))
        return _View(
            "available",
            stamp=stamp,
            document=document,
            key=key,
            encrypted_document=raw if protection.name == KEY_FILE_PROTECTION else None,
            values=values,
            damaged=damaged,
        )

    def _open_key(
        self, protection: KeyProtection, store_id: str, record: Mapping[str, Any]
    ) -> bytes:
        # The document does not identify the current contents of an external
        # key file. Re-read it so removal, replacement and restoration take
        # effect before either a read or a write uses the old in-memory key.
        if protection.name == KEY_FILE_PROTECTION:
            return protection.load(store_id, str(record["id"]), record)
        cache_key = (protection.name, store_id, str(record["id"]), str(record.get("wrapped", "")))
        key = self._keys.get(cache_key)
        if key is None:
            key = protection.load(store_id, str(record["id"]), record)
            self._keys[cache_key] = key
        return key

    def _protection(self, name: object) -> KeyProtection | None:
        return next((item for item in self._protections if item.name == name), None)

    def create_key(self, document: dict[str, Any]) -> bytes:
        store_id = new_identifier()
        protection = self._protections[0]
        try:
            created = protection.create(store_id)
        except KeyUnavailableError as exc:
            raise SecretStoreError(f"the Secret Store key could not be created: {exc}") from exc
        document["store_id"] = store_id
        document["key"] = {
            "id": created.key_id,
            "protection": protection.name,
            "check": key_check(created.key, store_id, created.key_id),
            **dict(created.record),
        }
        if protection.name != KEY_FILE_PROTECTION:
            cache_key = (
                protection.name,
                store_id,
                created.key_id,
                created.record.get("wrapped", ""),
            )
            self._keys[cache_key] = created.key
        return created.key

    def publish(self, view: _View) -> None:
        self.cached = view
        if view.state == "unavailable":
            if view.transient:
                if self._conditions.started("state", view.reason):
                    _LOGGER.warning(
                        "Secret Store cannot be read right now; every access tries again "
                        "(store=%s reason=%s)",
                        self.path,
                        view.reason,
                    )
                return
            if self._conditions.started("state", view.reason):
                _LOGGER.warning(
                    "Secret Store unavailable; the credentials it holds cannot be used until "
                    "its key is available again and the server restarts, or `vbot data-store "
                    "secrets reset --yes` starts a new store (store=%s reason=%s)",
                    self.path,
                    view.reason,
                )
            return
        if self._conditions.ended("state"):
            _LOGGER.info("Secret Store available again (store=%s)", self.path)
        damaged = tuple(
            (section, name) for section in SECTIONS for name in view.damaged.get(section, ())
        )
        if damaged:
            if self._conditions.started("damaged", damaged):
                _LOGGER.warning(
                    "Secret Store entries do not decrypt and are treated as missing until "
                    "replaced (store=%s entries=%s)",
                    self.path,
                    ",".join(_entry_for_log(section, name) for section, name in damaged),
                )
        elif self._conditions.ended("damaged"):
            _LOGGER.info("Secret Store entries decrypt again (store=%s)", self.path)


def _section(document: Mapping[str, Any] | None, section: str) -> dict[str, Any]:
    if document is None:
        return {}
    entries = document.get(section)
    return entries if isinstance(entries, dict) else {}


def _unavailable_message(view: _View) -> str:
    if view.state == "absent":
        return "the Secret Store does not exist yet"
    if view.transient:
        return f"the Secret Store cannot be read right now ({view.reason}); try again"
    return (
        f"the Secret Store is unavailable ({view.reason}); restore its key or start a new "
        "store with `vbot data-store secrets reset --yes`"
    )
