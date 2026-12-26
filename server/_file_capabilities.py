"""Domain-separated file signatures, recipient envelopes and safe link binding."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from pathlib import Path
from typing import Any

JsonObject = dict[str, Any]

FILE_URL_PREFIX = "/api/files/"
MAX_FILE_TOKEN_LENGTH = 16_384
PREVIEW_URL_PREFIX = "/api/preview-assets/"
EXTENSION_ASSET_URL_PREFIX = "/api/extension-assets/"
WIDGET_URL_PREFIX = "/api/widgets/"
EXTENSION_RUN_URL_PREFIX = "/api/extension-runs/"
_CAPABILITY_DOMAINS = {
    FILE_URL_PREFIX: b"",
    PREVIEW_URL_PREFIX: b"preview:",
    EXTENSION_ASSET_URL_PREFIX: b"extension-page:",
    EXTENSION_RUN_URL_PREFIX: b"extension-run:",
    WIDGET_URL_PREFIX: b"widget:",
}
#: Portal capabilities are no URL of this server: the Portal's own listener checks them.
_PORTAL_DOMAIN = b"portal:"
_BARE_TOKEN_DOMAINS = (*_CAPABILITY_DOMAINS.values(), _PORTAL_DOMAIN)
_CAPABILITY_URL = re.compile(
    "(" + "|".join(re.escape(prefix) for prefix in _CAPABILITY_DOMAINS) + ")"
    r"([A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)"
)
_SIGNED_TOKEN = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]{43}")
# A literal base64url HMAC, or a Unicode escape that could encode part of it.
_SIGNATURE_IN_JSON = re.compile(rb"\.[A-Za-z0-9_-]{43}")
_SIGNATURE_IN_JSON_TEXT = re.compile(r"\.[A-Za-z0-9_-]{43}")
_FORMATTED_REFERENCE = re.compile(
    # Match complete destinations/attributes, so an absolute URL's path or
    # query can never be mistaken for a local URL and receive a fresh grant.
    r"(?P<attribute>\b(?:src|href)\s*=\s*)(?P<quote>[\"'])"
    r"(?P<attribute_value>.*?)(?P=quote)"
    r"|(?P<markdown>\]\()"
    r"|(?P<absolute>(?:[A-Za-z][A-Za-z0-9+.-]*:|//)[^\s<>\"']*)"
)


def may_contain_encoded_capability(encoded: bytes | str) -> bool:
    """Conservatively check serialized JSON before walking its values."""
    if isinstance(encoded, bytes):
        return b"\\u" in encoded or _SIGNATURE_IN_JSON.search(encoded) is not None
    return "\\u" in encoded or _SIGNATURE_IN_JSON_TEXT.search(encoded) is not None


class CapabilitySigner:
    """One process-local signing key shared by every FileDelivery capability domain."""

    def __init__(self, secret: bytes | None) -> None:
        self._secret = secret if secret is not None else secrets.token_bytes(32)
        if not self._secret:
            raise ValueError("file delivery secret must not be empty")

    def _signature(self, encoded: str, domain: bytes) -> str:
        return _urlsafe_encode(
            hmac.digest(self._secret, domain + encoded.encode("ascii"), hashlib.sha256)
        )

    def sign(self, domain: bytes, data: bytes) -> str:
        payload = _urlsafe_encode(data)
        return f"{payload}.{self._signature(payload, domain)}"

    def sign_json(self, domain: bytes, claims: JsonObject) -> str:
        return self.sign(domain, json.dumps(claims, separators=(",", ":")).encode("utf-8"))

    def read_text(self, token: str, domain: bytes) -> str:
        if not self._valid_signature(token, domain):
            raise ValueError("Invalid capability")
        return _urlsafe_decode(token.split(".")[0]).decode("utf-8")

    def preview_token(self, root: Path) -> str:
        # Domain-separated from single-file capabilities: neither token can be
        # replayed against the other's endpoint to widen its authority.
        return self.sign(b"preview:", str(root).encode("utf-8"))

    def preview_root(self, token: str) -> Path:
        """A preview must sign the exact serialized spelling of its root."""
        token = self.inner_token(token)
        if len(token) > MAX_FILE_TOKEN_LENGTH:
            raise ValueError("Invalid preview")
        payload, _signature = token.split(".")
        root = Path(_urlsafe_decode(payload).decode("utf-8"))
        if not hmac.compare_digest(self.preview_token(root), token):
            raise ValueError("Invalid preview")
        return root

    def read_json(self, token: str, domain: bytes) -> JsonObject:
        raw = self.read_text(self.inner_token(token), domain)
        claims = json.loads(raw)
        if not isinstance(claims, dict):
            raise ValueError("Invalid capability")
        return claims

    def bind(self, value: Any, actor: str, expires_at: int | None) -> Any:
        def bind(token: str, domain: bytes | None = None) -> str:
            domains = (domain,) if domain is not None else _BARE_TOKEN_DOMAINS
            if not any(self._valid_signature(token, candidate) for candidate in domains):
                return token
            claims: JsonObject = {"capability": token, "actor": actor}
            if expires_at is not None:
                claims["expires_at"] = expires_at
            return self.sign_json(b"access:", claims)

        def project(item: Any) -> Any:
            if isinstance(item, dict):
                mapping = item
                for key, child in item.items():
                    projected = project(child)
                    if projected is not child:
                        if mapping is item:
                            mapping = item.copy()
                        mapping[key] = projected
                return mapping
            if isinstance(item, list):
                sequence = item
                for index, child in enumerate(item):
                    projected = project(child)
                    if projected is not child:
                        if sequence is item:
                            sequence = item.copy()
                        sequence[index] = projected
                return sequence
            if isinstance(item, str):
                # Bare token fields and recognized local URLs only. The HMAC
                # check excludes unrelated text, links and user-supplied paths.
                if (
                    45 <= len(item) <= MAX_FILE_TOKEN_LENGTH
                    and item[-44] == "."
                    and _SIGNED_TOKEN.fullmatch(item)
                ):
                    return bind(item)
                if "/api/" not in item:
                    return item
                reference = _CAPABILITY_URL.search(item)
                if reference is None:
                    return item
                if reference.start() == 0:
                    return bind_url(item)
                return bind_formatted(item)
            return item

        def bind_url(url: str) -> str:
            match = _CAPABILITY_URL.match(url)
            if match is None:
                return url
            token = match[2]
            bound = bind(token, _CAPABILITY_DOMAINS[match[1]])
            return url if bound == token else match[1] + bound + url[match.end() :]

        def bind_formatted(content: str) -> str:
            parts: list[str] = []
            cursor = 0
            while (match := _FORMATTED_REFERENCE.search(content, cursor)) is not None:
                parts.append(content[cursor : match.start()])
                cursor = match.end()
                if match["attribute"] is not None:
                    parts.append(
                        match["attribute"]
                        + match["quote"]
                        + bind_url(match["attribute_value"])
                        + match["quote"]
                    )
                elif match["markdown"] is not None:
                    end = _markdown_destination_end(content, cursor)
                    value = content[cursor:end]
                    trimmed = value.lstrip()
                    prefix = value[: len(value) - len(trimmed)]
                    if trimmed.startswith("<"):
                        prefix, trimmed = prefix + "<", trimmed[1:]
                    parts.append(match[0] + prefix + bind_url(trimmed))
                    cursor = end
                else:
                    parts.append(match[0])
            parts.append(content[cursor:])
            return "".join(parts)

        return project(value)

    def access_claims(self, path: str) -> JsonObject | None:
        """Verify the recipient envelope and its route domain without filesystem I/O."""
        match = _CAPABILITY_URL.match(path)
        if match is None:
            return None
        claims = self.access_envelope(match[2])
        if claims is None or not self._valid_signature(
            claims["capability"], _CAPABILITY_DOMAINS[match[1]]
        ):
            return None
        return claims

    def _valid_signature(self, token: str, domain: bytes) -> bool:
        if not token or not 45 <= len(token) <= MAX_FILE_TOKEN_LENGTH or token[-44] != ".":
            return False
        try:
            encoded, signature = token.split(".")
            expected = self._signature(encoded, domain)
            return hmac.compare_digest(expected, signature)
        except UnicodeError, ValueError, TypeError:
            return False

    def access_envelope(self, token: str) -> JsonObject | None:
        if not self._valid_signature(token, b"access:"):
            return None
        try:
            claims = json.loads(_urlsafe_decode(token.split(".")[0]).decode("utf-8"))
            if (
                not isinstance(claims, dict)
                or not isinstance(claims.get("actor"), str)
                or not claims["actor"]
                or not isinstance(claims.get("capability"), str)
                or (
                    "expires_at" in claims
                    and (
                        not isinstance(claims["expires_at"], int)
                        or isinstance(claims["expires_at"], bool)
                        or claims["expires_at"] <= int(time.time())
                    )
                )
            ):
                return None
            claims.setdefault("expires_at", None)
            return claims
        except UnicodeError, ValueError, TypeError:
            return None

    def inner_token(self, token: str) -> str:
        claims = self.access_envelope(token)
        return claims["capability"] if claims is not None else token


def _markdown_destination_end(content: str, start: int) -> int:
    """Consume a complete destination, including nested or escaped parentheses.

    Treat an unfinished link as opaque through the end of the text. References
    inside an external destination must never receive a recipient's authority.
    """
    cursor = start
    depth = 1
    while cursor < len(content) and content[cursor].isspace():
        cursor += 1
    if cursor < len(content) and content[cursor] == "<":
        closing = content.find(">", cursor + 1)
        if closing < 0:
            return len(content)
        cursor = closing + 1
    while cursor < len(content):
        character = content[cursor]
        if character == "\\":
            cursor += 2
            continue
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                return cursor
        cursor += 1
    return len(content)


def _urlsafe_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _urlsafe_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.b64decode(value + padding, altchars=b"-_", validate=True)
