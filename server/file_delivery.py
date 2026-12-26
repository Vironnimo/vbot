"""Signed delivery of live files, saved Assistant attachments and previews."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import mimetypes
import os
import re
import secrets
import stat
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from core.attachments import AttachmentError, AttachmentRecord, AttachmentStore, sniff_media_type
from core.utils.canonical_file import VerifiedFile, open_canonical_file
from core.utils.file_status import file_revision, is_link_status, stat_or_none
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools

JsonObject = dict[str, Any]
_FILE_PREVIEW_WORKERS = OwnerWorkerPools[Path | None](name="file-preview", max_workers=2)
_SSH_FILE_WORKERS = OwnerWorkerPools[str](name="ssh-file", max_workers=2)

FILE_URL_PREFIX = "/api/files/"
# How the WebUI presents the files of a Tool display.
_TOOL_MEDIA_KINDS = ("image", "video", "audio")
FILE_SNIFF_BYTES = 65_536
MAX_FILE_TOKEN_LENGTH = 16_384
PREVIEW_URL_PREFIX = "/api/preview-assets/"
EXTENSION_ASSET_URL_PREFIX = "/api/extension-assets/"
WIDGET_URL_PREFIX = "/api/widgets/"
EXTENSION_RUN_URL_PREFIX = "/api/extension-runs/"
EXTENSION_RUN_CAPABILITY_SECONDS = 120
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
_HASHED_EXTENSION_ASSET = re.compile(r"assets/[^/]+-[A-Za-z0-9_-]{8}\.(?:js|css)")
_APP_ROOT = Path(__file__).resolve().parents[1]
_FORMATTED_REFERENCE = re.compile(
    # Match complete destinations/attributes, so an absolute URL's path or
    # query can never be mistaken for a local URL and receive a fresh grant.
    r"(?P<attribute>\b(?:src|href)\s*=\s*)(?P<quote>[\"'])"
    r"(?P<attribute_value>.*?)(?P=quote)"
    r"|(?P<markdown>\]\()"
    r"|(?P<absolute>(?:[A-Za-z][A-Za-z0-9+.-]*:|//)[^\s<>\"']*)"
)
PREVIEW_MAX_ENTRIES = 5000
PREVIEW_TYPES = {
    ".html": "text/html",
    ".htm": "text/html",
    ".css": "text/css",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".json": "application/json",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".avif": "image/avif",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".ogg": "audio/ogg",
    ".txt": "text/plain",
}
PREVIEW_EXCLUDED = frozenset({"node_modules", "__pycache__", "venv"})
CHAT_IMAGE_MEDIA_TYPES = frozenset(
    {
        "image/avif",
        "image/bmp",
        "image/gif",
        "image/jpeg",
        "image/png",
        "image/webp",
    }
)
BROWSER_MEDIA_TYPES = CHAT_IMAGE_MEDIA_TYPES | {
    "application/pdf",
    "text/plain",
    "text/html",
    "image/svg+xml",
}
ACTIVE_DOCUMENT_TYPES = {"text/html", "image/svg+xml"}
# The public CDNs an Agent widget may load libraries, styles, fonts and data files
# from (`tools/show_widget.md` -> Widget document and bridge). Images may come
# from any HTTPS origin; everything else stays local or embedded.
_WIDGET_CDNS = (
    "https://cdnjs.cloudflare.com https://cdn.jsdelivr.net https://unpkg.com https://esm.sh"
)
_WIDGET_FONT_CSS = "https://fonts.googleapis.com"
_WIDGET_FONT_FILES = "https://fonts.gstatic.com"


def document_csp(assets: str = "", *, external_resources: bool = True) -> str:
    """One active-document policy for browser and embedded website views."""
    resources = f"https: {assets}".strip() if external_resources else ""
    local_sources = assets or "'none'"
    return "; ".join(
        [
            "sandbox allow-scripts allow-downloads",
            "default-src 'none'",
            f"script-src {resources} 'unsafe-inline'",
            f"style-src {resources} 'unsafe-inline'",
            f"img-src {resources} data: blob:",
            f"font-src {resources} data:",
            f"media-src {resources} data: blob:",
            f"connect-src {local_sources}",
            "worker-src 'none'",
            "frame-src 'none'",
            "object-src 'none'",
            f"base-uri {local_sources}",
            "form-action 'none'",
        ]
    )


@dataclass(frozen=True)
class DeliveredFile:
    """Validated current presentation facts for one original file."""

    path: Path
    media_type: str
    inline: bool

    @property
    def response_headers(self) -> dict[str, str]:
        headers = {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }
        if self.media_type in ACTIVE_DOCUMENT_TYPES:
            headers["Content-Security-Policy"] = document_csp()
        return headers


@dataclass(frozen=True)
class OpenedFile:
    """Presentation and bytes of one verified file, owned by the caller."""

    presentation: DeliveredFile
    handle: VerifiedFile
    precompressed: bool = False
    download_name: str | None = None

    def close(self) -> None:
        self.handle.close()


def may_contain_encoded_capability(encoded: bytes | str) -> bool:
    """Conservatively check serialized JSON before walking its values."""
    if isinstance(encoded, bytes):
        return b"\\u" in encoded or _SIGNATURE_IN_JSON.search(encoded) is not None
    return "\\u" in encoded or _SIGNATURE_IN_JSON_TEXT.search(encoded) is not None


class FileDelivery:
    """Mint and verify filesystem capability URLs without storing file bytes or IDs."""

    def __init__(
        self,
        *,
        secret: bytes | None = None,
        attachments: Callable[[], AttachmentStore] | None = None,
    ) -> None:
        self._attachments = attachments
        self._secret = secret if secret is not None else secrets.token_bytes(32)
        if not self._secret:
            raise ValueError("file delivery secret must not be empty")

    def bind_payload(
        self,
        value: Any,
        actor: str | None,
        *,
        expires_at: int | None = None,
        encoded: bytes | str | None = None,
    ) -> Any:
        """Bind internal references to one recipient without changing shared data.

        Internal references stay in History projections and replay buffers. Only
        the transport gives them authority, separately for each recipient.
        Existing access envelopes are never renewed or transferred here.
        An available JSON encoding of this value can rule out all signed tokens
        before visiting individual fields, including arbitrary metadata.
        """
        if actor is None or actor == "open":
            return value
        if encoded is not None and not may_contain_encoded_capability(encoded):
            return value

        def bind(token: str, domain: bytes | None = None) -> str:
            domains = (domain,) if domain is not None else _BARE_TOKEN_DOMAINS
            if not any(self._valid_signature(token, candidate) for candidate in domains):
                return token
            claims: JsonObject = {"capability": token, "actor": actor}
            if expires_at is not None:
                claims["expires_at"] = expires_at
            encoded = _urlsafe_encode(json.dumps(claims, separators=(",", ":")).encode())
            signature = _urlsafe_encode(
                hmac.digest(self._secret, b"access:" + encoded.encode("ascii"), hashlib.sha256)
            )
            return f"{encoded}.{signature}"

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
        """Verify an access envelope and its route domain without filesystem I/O.

        The access guard separately resolves ``actor`` against the live Device
        store and tracks the resulting principal for the connection lifetime.
        """
        match = _CAPABILITY_URL.match(path)
        if match is None:
            return None
        claims = self._access_envelope(match[2])
        if claims is None or not self._valid_signature(
            claims["capability"], _CAPABILITY_DOMAINS[match[1]]
        ):
            return None
        if match[1] == EXTENSION_RUN_URL_PREFIX:
            try:
                self.extension_run_claims(claims["capability"])
            except ValueError:
                return None
        return claims

    def _valid_signature(self, token: str, domain: bytes) -> bool:
        if not token or not 45 <= len(token) <= MAX_FILE_TOKEN_LENGTH or token[-44] != ".":
            return False
        try:
            encoded, signature = token.split(".")
            expected = _urlsafe_encode(
                hmac.digest(self._secret, domain + encoded.encode("ascii"), hashlib.sha256)
            )
            return hmac.compare_digest(expected, signature)
        except UnicodeError, ValueError, TypeError:
            return False

    def _access_envelope(self, token: str) -> JsonObject | None:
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

    def _inner_token(self, token: str) -> str:
        claims = self._access_envelope(token)
        return claims["capability"] if claims is not None else token

    def workers_for(self, source: str) -> BoundedWorkerPool:
        """Select capacity by the signed directory or the operator's requested directory.

        Looking up an owner performs no filesystem I/O. Every open still
        verifies the capability and the current filesystem object.
        """
        root = None
        try:
            if source.startswith(FILE_URL_PREFIX):
                token = source[len(FILE_URL_PREFIX) :]
                if remote := self.ssh_claims(token):
                    return _SSH_FILE_WORKERS.for_owner(remote[0]["host"])
                path = self._original_path(token)
                root = path.parent if path else None
            elif source.startswith(PREVIEW_URL_PREFIX):
                root = self._preview_root(
                    source[len(PREVIEW_URL_PREFIX) :], require_directory=False
                )
            elif source.startswith(EXTENSION_ASSET_URL_PREFIX):
                claims = self._signed_page_claims(source[len(EXTENSION_ASSET_URL_PREFIX) :])
                root = Path(claims["root"])
            else:
                path = Path(source)
                root = path.parent if path.is_absolute() else None
        except ValueError:
            # Requests without a verified owner share the refusal path.
            pass
        return _FILE_PREVIEW_WORKERS.for_owner(root)

    def open_preview(self, source: str) -> JsonObject:
        """Grant read-only access to a website rooted beside its entry HTML file."""
        if source.startswith(FILE_URL_PREFIX):
            token = source[len(FILE_URL_PREFIX) :]
            # A single-file grant must never confer access to the blob store's siblings.
            if self._original_path(token) is None:
                raise ValueError("File is no longer available")
            delivered = self.resolve_token(token)
            if delivered is None or delivered.media_type != "text/html":
                raise ValueError("File is no longer available")
            entry = delivered.path
        else:
            entry = Path(source)
            if not entry.is_absolute():
                raise ValueError("Use an absolute HTML file path on the server")
            try:
                entry = entry.resolve(strict=True)
            except (OSError, RuntimeError, ValueError) as exc:
                raise ValueError("HTML file is not available") from exc
            if not entry.is_file():
                raise ValueError("Select an HTML file")
        return self.preview_for_html(entry)

    def preview_for_html(self, entry: Path) -> JsonObject:
        """Build a preview link for the HTML entry already selected by the caller."""
        if entry.suffix.lower() not in {".html", ".htm"}:
            raise ValueError("Select an HTML file")
        root = entry.parent
        token = self._preview_token(root)
        # Validate the bounded tree before exposing an unusable preview.
        revision = self.preview_revision(token)
        return {
            "token": token,
            "url": f"{PREVIEW_URL_PREFIX}{token}/{quote(entry.name, safe='')}",
            "filename": entry.name,
            "source": str(entry),
            "root": str(root),
            "revision": revision,
        }

    def open_extension_page(
        self, *, extension: str, page: str, epoch: str, entry: Path
    ) -> JsonObject:
        """Mint a current-registration capability for one bundled Extension page.

        The caller has already obtained ``entry`` from the live Extension
        registry.  The token remains deliberately useless as authority by
        itself: the server route re-checks its owner and epoch against that
        registry before every file read.
        """
        try:
            resolved = entry.resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError("Extension page is unavailable") from exc
        if not resolved.is_file() or resolved.suffix.lower() not in {".html", ".htm"}:
            raise ValueError("Extension page is unavailable")
        payload = {
            "extension": extension,
            "page": page,
            "epoch": epoch,
            "root": str(resolved.parent),
            "entry": resolved.name,
        }
        encoded = _urlsafe_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        signature = _urlsafe_encode(
            hmac.digest(
                self._secret,
                b"extension-page:" + encoded.encode("ascii"),
                hashlib.sha256,
            )
        )
        token = f"{encoded}.{signature}"
        return {
            "token": token,
            "url": f"{EXTENSION_ASSET_URL_PREFIX}{token}/{quote(resolved.name, safe='')}",
        }

    def extension_page_asset(
        self, token: str, relative_path: str
    ) -> tuple[JsonObject, DeliveredFile]:
        """Inspect one asset without retaining its file handle."""
        payload = self.extension_page_claims(token)
        opened = self._open_extension_asset(payload, relative_path)
        try:
            return payload, opened.presentation
        finally:
            opened.close()

    @staticmethod
    def is_hashed_extension_asset(relative_path: str) -> bool:
        return _HASHED_EXTENSION_ASSET.fullmatch(relative_path) is not None

    def open_extension_asset(
        self, token: str, relative_path: str, prefer_gzip: bool = False
    ) -> OpenedFile:
        opened = self._open_extension_asset(self.extension_page_claims(token), relative_path)
        if not (prefer_gzip and self.is_hashed_extension_asset(relative_path)):
            return opened
        path = opened.handle.path
        try:
            compressed = open_canonical_file(path.with_name(path.name + ".gz"))
        except OSError, RuntimeError, ValueError:
            return opened
        except BaseException:
            opened.close()
            raise
        try:
            opened.close()
        except BaseException:
            compressed.close()
            raise
        return OpenedFile(opened.presentation, compressed, precompressed=True)

    def _open_extension_asset(self, claims: JsonObject, relative_path: str) -> OpenedFile:
        try:
            root = Path(claims["root"])
            try:
                return self._open_scoped_asset(root, relative_path)
            except FileNotFoundError:
                return self._open_shared_extension_font(root, claims["extension"], relative_path)
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            raise ValueError("Extension page is unavailable") from exc

    def _open_shared_extension_font(self, root: Path, owner: str, relative_path: str) -> OpenedFile:
        font = PurePosixPath(relative_path).name
        if (
            root.parent.parent != _APP_ROOT / "resources/extensions"
            or root.parent.name != owner
            or root.name != "web"
            or relative_path != f"assets/{font}"
            or not font.startswith("geist-")
            or not font.endswith(".woff2")
        ):
            raise ValueError("Shared Extension font is unavailable")
        # The package builder records only fonts this page built and whose bytes
        # match the WebUI copy. The URL and its authority remain within the page.
        alias = open_canonical_file(root / ".vbot-shared-fonts" / (font + ".ref"))
        try:
            if alias.status.st_size:
                raise ValueError("Shared Extension font is unavailable")
        finally:
            alias.close()
        return self._open_scoped_asset(_APP_ROOT / "webui/dist", relative_path)

    def extension_page_claims(self, token: str) -> JsonObject:
        """Return signed page claims for the server's current-owner check."""
        payload = self._signed_page_claims(token)
        root = Path(payload["root"])
        try:
            if root.resolve(strict=True) != root or not root.is_dir():
                raise ValueError("Extension page is unavailable")
        except (OSError, RuntimeError) as exc:
            raise ValueError("Extension page is unavailable") from exc
        return payload

    def _signed_page_claims(self, token: str) -> JsonObject:
        token = self._inner_token(token)
        try:
            if len(token) > MAX_FILE_TOKEN_LENGTH:
                raise ValueError("Invalid extension page")
            encoded, signature = token.split(".")
            expected = _urlsafe_encode(
                hmac.digest(
                    self._secret,
                    b"extension-page:" + encoded.encode("ascii"),
                    hashlib.sha256,
                )
            )
            if not hmac.compare_digest(expected, signature):
                raise ValueError("Invalid extension page")
            payload = json.loads(_urlsafe_decode(encoded).decode("utf-8"))
            if not (
                isinstance(payload, dict)
                and all(
                    isinstance(payload.get(key), str) and payload[key]
                    for key in ("extension", "page", "epoch", "root", "entry")
                )
            ):
                raise ValueError("Invalid extension page")
            root = Path(payload["root"])
            if not root.is_absolute():
                raise ValueError("Extension page is unavailable")
            return payload
        except (
            OSError,
            RuntimeError,
            UnicodeError,
            ValueError,
            TypeError,
            json.JSONDecodeError,
        ) as exc:
            raise ValueError("Extension page is unavailable") from exc

    def open_extension_run(
        self,
        *,
        extension: str,
        page: str,
        epoch: str,
        group_id: str,
        run_id: str,
        after_sequence: int = 0,
        timeline: bool = False,
        child_limit: int = 0,
    ) -> JsonObject:
        """Mint a short-lived parent-origin SSE capability for one owned Run.

        A timeline stream with ``child_limit`` delivers each Run's latest steps
        only, like the Chat's windowed timeline stream.

        The caller resolves the owner-bound host before minting. The route still
        re-checks this registration and ownership on every use, so this token is
        only a narrow transport capability, never authority by itself.
        """
        values = (extension, page, epoch, group_id, run_id)
        if not all(isinstance(value, str) and value for value in values) or (
            not isinstance(after_sequence, int)
            or isinstance(after_sequence, bool)
            or after_sequence < 0
        ):
            raise ValueError("Extension Run is unavailable")
        payload = {
            "extension": extension,
            "page": page,
            "epoch": epoch,
            "group_id": group_id,
            "run_id": run_id,
            "after_sequence": after_sequence,
            "expires_at": int(time.time()) + EXTENSION_RUN_CAPABILITY_SECONDS,
        }
        encoded = _urlsafe_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        signature = _urlsafe_encode(
            hmac.digest(
                self._secret,
                b"extension-run:" + encoded.encode("ascii"),
                hashlib.sha256,
            )
        )
        token = f"{encoded}.{signature}"
        if timeline:
            window = f"?child_limit={child_limit}" if child_limit else ""
            return {
                "url": f"{EXTENSION_RUN_URL_PREFIX}{token}/timeline{window}",
                "timeline_version": 1,
            }
        return {"url": f"{EXTENSION_RUN_URL_PREFIX}{token}/events"}

    def extension_run_claims(self, token: str) -> JsonObject:
        """Return a valid, unexpired Extension Run capability's claims."""
        token = self._inner_token(token)
        try:
            if len(token) > MAX_FILE_TOKEN_LENGTH:
                raise ValueError("Invalid extension Run")
            encoded, signature = token.split(".")
            expected = _urlsafe_encode(
                hmac.digest(
                    self._secret,
                    b"extension-run:" + encoded.encode("ascii"),
                    hashlib.sha256,
                )
            )
            if not hmac.compare_digest(expected, signature):
                raise ValueError("Invalid extension Run")
            payload = json.loads(_urlsafe_decode(encoded).decode("utf-8"))
            text_keys = ("extension", "page", "epoch", "group_id", "run_id")
            expires_at = payload.get("expires_at") if isinstance(payload, dict) else None
            after_sequence = payload.get("after_sequence") if isinstance(payload, dict) else None
            if not (
                isinstance(payload, dict)
                and all(isinstance(payload.get(key), str) and payload[key] for key in text_keys)
                and isinstance(expires_at, int)
                and not isinstance(expires_at, bool)
                and isinstance(after_sequence, int)
                and not isinstance(after_sequence, bool)
                and after_sequence >= 0
                and expires_at >= int(time.time())
            ):
                raise ValueError("Invalid extension Run")
            return payload
        except (UnicodeError, ValueError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError("Extension Run is unavailable") from exc

    @staticmethod
    def _open_scoped_asset(
        root: Path, relative_path: str, *, directory_index: bool = False
    ) -> OpenedFile:
        if "\\" in relative_path or "\0" in relative_path:
            raise ValueError("Invalid asset path")
        relative = PurePosixPath(relative_path)
        if relative.is_absolute() or any(
            part.startswith(".") or ":" in part or part.casefold() in PREVIEW_EXCLUDED
            for part in relative.parts
        ):
            raise ValueError("Invalid asset path")
        path = root.joinpath(*relative.parts)
        if directory_index:
            status = stat_or_none(path, follow_symlinks=False)
            if status is not None and stat.S_ISDIR(status.st_mode) and not is_link_status(status):
                path /= "index.html"
        media_type = PREVIEW_TYPES.get(path.suffix.lower())
        if media_type is None:
            raise ValueError("Unsupported asset type")
        handle = open_canonical_file(path)
        return OpenedFile(DeliveredFile(handle.path, media_type, True), handle)

    @staticmethod
    def extension_page_headers(base_url: str, token: str) -> dict[str, str]:
        assets = f"{base_url.rstrip('/')}{EXTENSION_ASSET_URL_PREFIX}{token}/"
        return {
            "Content-Security-Policy": "; ".join(
                [
                    "sandbox allow-scripts",
                    "default-src 'none'",
                    f"script-src {assets}",
                    f"style-src {assets} 'unsafe-inline'",
                    f"img-src {assets} data: blob:",
                    f"font-src {assets} data:",
                    f"media-src {assets} data: blob:",
                    "connect-src 'none'",
                    "worker-src 'none'",
                    "frame-src 'none'",
                    "object-src 'none'",
                    f"base-uri {assets}",
                    "form-action 'none'",
                    "frame-ancestors 'self'",
                ]
            ),
            "Access-Control-Allow-Origin": "null",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }

    def widget_url(self, widget_id: str) -> str:
        """Return the capability URL of the Agent widget stored as payload *widget_id*."""
        payload = _urlsafe_encode(widget_id.encode("utf-8"))
        signature = _urlsafe_encode(
            hmac.digest(self._secret, b"widget:" + payload.encode("ascii"), hashlib.sha256)
        )
        return f"{WIDGET_URL_PREFIX}{payload}.{signature}"

    def widget_id(self, token: str) -> str | None:
        """Return the payload id a widget capability names, or ``None`` when invalid."""
        token = self._inner_token(token)
        if not self._valid_signature(token, b"widget:"):
            return None
        try:
            widget_id = _urlsafe_decode(token.split(".")[0]).decode("utf-8")
        except UnicodeError, ValueError, TypeError:
            return None
        return widget_id or None

    def portal_token(self, portal_id: str) -> str:
        """Return the capability that opens Portal *portal_id*; bound per recipient like others."""
        payload = _urlsafe_encode(portal_id.encode("utf-8"))
        signature = _urlsafe_encode(
            hmac.digest(self._secret, _PORTAL_DOMAIN + payload.encode("ascii"), hashlib.sha256)
        )
        return f"{payload}.{signature}"

    def portal_claims(self, token: str) -> tuple[str, str | None] | None:
        """Return the Portal id a capability opens and its bound actor, or ``None``.

        The actor is ``None`` for an unbound capability, which only the Access
        Modes without sign-in hand out.
        """
        envelope = self._access_envelope(token)
        inner = envelope["capability"] if envelope is not None else token
        if not self._valid_signature(inner, _PORTAL_DOMAIN):
            return None
        try:
            portal_id = _urlsafe_decode(inner.split(".")[0]).decode("utf-8")
        except UnicodeError, ValueError, TypeError:
            return None
        if not portal_id:
            return None
        return portal_id, envelope["actor"] if envelope is not None else None

    @staticmethod
    def widget_headers(*, widget_assets: str | None = None) -> dict[str, str]:
        """Headers of a widget document: scripts run, but nothing reaches the server."""
        policy = document_csp().replace(
            "sandbox allow-scripts allow-downloads", "sandbox allow-scripts", 1
        )
        if widget_assets is not None:
            local = f"{widget_assets} ".lstrip()
            policy = "; ".join(
                [
                    "sandbox allow-scripts",
                    "default-src 'none'",
                    f"script-src 'unsafe-inline' {local}{_WIDGET_CDNS}",
                    f"style-src 'unsafe-inline' {_WIDGET_CDNS} {_WIDGET_FONT_CSS}",
                    "img-src https: data: blob:",
                    f"font-src data: {local}{_WIDGET_CDNS} {_WIDGET_FONT_FILES}",
                    f"connect-src {_WIDGET_CDNS}",
                    "base-uri 'none'",
                    "form-action 'none'",
                ]
            )
        return {
            "Content-Security-Policy": f"{policy}; frame-ancestors 'self'",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }

    def _preview_token(self, root: Path) -> str:
        # Domain-separated from single-file capabilities: neither token can be
        # replayed against the other's endpoint to widen its authority.
        payload = _urlsafe_encode(str(root).encode("utf-8"))
        signature = _urlsafe_encode(
            hmac.digest(self._secret, b"preview:" + payload.encode("ascii"), hashlib.sha256)
        )
        return f"{payload}.{signature}"

    def _preview_root(self, token: str, *, require_directory: bool = True) -> Path:
        token = self._inner_token(token)
        try:
            if len(token) > MAX_FILE_TOKEN_LENGTH:
                raise ValueError("Invalid preview")
            payload, _signature = token.split(".")
            root = Path(_urlsafe_decode(payload).decode("utf-8"))
            if not hmac.compare_digest(self._preview_token(root), token):
                raise ValueError("Invalid preview")
            if not root.is_absolute() or (
                require_directory and (root.resolve(strict=True) != root or not root.is_dir())
            ):
                raise ValueError("Preview folder is no longer available")
            return root
        except (OSError, RuntimeError, UnicodeError, ValueError, TypeError) as exc:
            raise ValueError("Preview folder is no longer available") from exc

    def preview_file(self, token: str, relative_path: str) -> DeliveredFile:
        """Inspect one preview asset without retaining its file handle."""
        opened = self.open_preview_file(token, relative_path)
        try:
            return opened.presentation
        finally:
            opened.close()

    def open_preview_file(self, token: str, relative_path: str) -> OpenedFile:
        root = self._preview_root(token, require_directory=False)
        try:
            return self._open_scoped_asset(root, relative_path, directory_index=True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError("Preview file is no longer available") from exc

    def preview_revision(self, token: str) -> str:
        root = self._preview_root(token)
        entries: list[tuple[str, tuple[int, int, int, int, int]]] = []
        count = 0
        try:
            directories = [(root, "")]
            while directories:
                base, prefix = directories.pop()
                # A queued directory or one of its parents may have become a link.
                if base != root and base.resolve() != base:
                    continue
                children = []
                files = []
                try:
                    listing = os.scandir(base)
                except OSError:
                    # Path.walk skipped subtrees that were unreadable or disappeared.
                    continue
                with listing:
                    for entry in listing:
                        count += 1
                        if count > PREVIEW_MAX_ENTRIES:
                            raise ValueError(
                                "Preview folder is too large; use a dedicated website folder"
                            )
                        name = entry.name
                        if name.startswith("."):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if name.casefold() not in PREVIEW_EXCLUDED and not is_link_status(
                                entry.stat(follow_symlinks=False)
                            ):
                                children.append(name)
                        elif os.path.splitext(name)[1].lower() in PREVIEW_TYPES:
                            # Win32 directory listings omit device/inode. The real
                            # identity distinguishes same-size/mtime replacements.
                            status = (
                                os.stat(entry.path, follow_symlinks=False)
                                if sys.platform == "win32"
                                else entry.stat(follow_symlinks=False)
                            )
                            if not is_link_status(status):
                                files.append((prefix + name, file_revision(status)))
                if base.resolve() != base:
                    if base == root:
                        raise ValueError("Preview folder changed during scan")
                    continue
                entries.extend(sorted(files))
                directories.extend(
                    (base / name, prefix + name + "/") for name in sorted(children, reverse=True)
                )
        except OSError as exc:
            raise ValueError("Preview folder could not be read") from exc
        return hashlib.sha256(json.dumps(entries, separators=(",", ":")).encode()).hexdigest()

    @staticmethod
    def preview_headers(base_url: str, token: str) -> dict[str, str]:
        assets = f"{base_url.rstrip('/')}{PREVIEW_URL_PREFIX}{token}/"
        return {
            "Content-Security-Policy": document_csp(assets) + "; frame-ancestors 'self'",
            "Access-Control-Allow-Origin": "null",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }

    def preview_unavailable(self, base_url: str, token: str) -> tuple[bytes, dict[str, str]]:
        """Keep standalone recovery alive, granting connections only to a signed scope."""
        revision_url = None
        headers = {
            "Content-Security-Policy": document_csp() + "; frame-ancestors 'self'",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }
        try:
            # A valid capability can recover even while its directory is missing.
            # Every subsequent asset request still validates the current tree.
            self._preview_root(token, require_directory=False)
        except ValueError:
            pass
        else:
            revision_url = f"{PREVIEW_URL_PREFIX}{token}/.revision"
            headers = self.preview_headers(base_url, token)
        content = (
            b'<!doctype html><meta charset="utf-8"><title>404</title>'
            b'<main role="status">404</main>' + self._preview_bridge(revision_url, unavailable=True)
        )
        return content, headers

    def preview_html(self, handle: VerifiedFile, token: str) -> bytes:
        content = handle.read(0, 4 * 1024 * 1024 + 1)
        if len(content) > 4 * 1024 * 1024:
            raise ValueError("HTML preview exceeds 4 MiB")
        # An editor may have replaced the opened file during delivery. Never
        # label its older bytes with a newer revision. A missing baseline
        # reloads once the folder can be read again.
        revision = None
        try:
            observed = self.preview_revision(token)
            current = stat_or_none(handle.path, follow_symlinks=False)
            # Windows stat and fstat can give different meanings to ctime.
            # Check the path's identity, then compare revisions on the same handle.
            if (
                current is not None
                and os.path.samestat(current, handle.status)
                and file_revision(os.fstat(handle.stream.fileno())) == file_revision(handle.status)
            ):
                revision = observed
        except OSError, ValueError:
            # Keep serving the verified bytes while the revision is unavailable.
            revision = None
        return content + self._preview_bridge(
            f"{PREVIEW_URL_PREFIX}{token}/.revision", revision=revision
        )

    @staticmethod
    def _preview_bridge(
        revision_url: str | None, *, revision: str | None = None, unavailable: bool = False
    ) -> bytes:
        # Both successful and unavailable documents announce their location.
        # Embedded views leave polling to the host's visibility and Live toggle.
        return (
            b"\n<script>\n(() => {\nconst revisionUrl = "
            + json.dumps(revision_url).encode()
            + b";\nconst revision = "
            + json.dumps(revision).encode()
            + b";\nconst unavailable = "
            + json.dumps(unavailable).encode()
            + b""";
  const notify = () => parent.postMessage({
    type: unavailable ? 'vbot-preview-unavailable' : 'vbot-preview-ready',
    url: location.href
  }, '*');
  notify();
  addEventListener('hashchange', notify);
  addEventListener('popstate', notify);
  if (parent === window && revisionUrl) {
    const check = async () => {
      try {
        if (document.visibilityState !== 'hidden') {
          // Error documents probe their own page instead of adopting the
          // missing-file revision as a baseline and then waiting forever.
          const response = await fetch(unavailable ? location.href : revisionUrl, {
            method: unavailable ? 'HEAD' : 'GET',
            cache: 'no-store', credentials: 'omit'
          });
          if (response.ok) {
            if (unavailable) { location.reload(); return; }
            const next = (await response.json()).revision;
            if (typeof next === 'string' && revision !== next) { location.reload(); return; }
          }
        }
      } catch { /* Retry after transient connectivity failures. */ }
      setTimeout(check, 1500);
    };
    void check();
  }
})();
</script>"""
        )

    def project_message(self, message: JsonObject) -> JsonObject:
        """Replace recognized Assistant file markers with fresh public Markdown URLs."""
        projected = dict(message)
        # Tool displays recorded before ``media_files`` hold ``image_files``.
        image_files = projected.pop("image_files", None)
        media_files = projected.pop("media_files", None)
        if isinstance(image_files, list) or isinstance(media_files, list):
            projected["media"] = [
                *self._project_media_files(image_files, legacy_kind="image"),
                *self._project_media_files(media_files),
            ]
        widget = projected.pop("widget_reference", None)
        if (
            isinstance(widget, dict)
            and isinstance(widget.get("id"), str)
            and isinstance(widget.get("title"), str)
        ):
            projected["widget"] = {
                "id": widget["id"],
                "title": widget["title"],
                "url": self.widget_url(widget["id"]),
            }
        content = projected.get("content")
        references = projected.pop("output_files", None)
        if (
            projected.get("role") != "assistant"
            or not isinstance(content, str)
            or not isinstance(references, list)
        ):
            return projected

        lines = content.splitlines(keepends=True)
        copy_lines = lines.copy()
        links: list[JsonObject] = []
        replacements_by_line: dict[int, list[tuple[int, int, str]]] = {}
        copies_by_line: dict[int, list[tuple[int, int, str]]] = {}
        for reference in references:
            if not isinstance(reference, dict):
                continue
            line_index = reference.get("line_index")
            path_value = reference.get("path")
            start_index = reference.get("start_index")
            end_index = reference.get("end_index")
            if (
                isinstance(line_index, bool)
                or not isinstance(line_index, int)
                or line_index < 0
                or line_index >= len(lines)
                or not isinstance(path_value, str)
                or isinstance(start_index, bool)
                or not isinstance(start_index, int)
                or isinstance(end_index, bool)
                or not isinstance(end_index, int)
                or not 0 <= start_index < end_index <= len(lines[line_index].rstrip("\r\n"))
            ):
                continue
            link = self._output_link(reference, path_value)
            if link is None:
                # A saved copy keeps its original location private even if its
                # blob is gone. Failed markers have only the attempted spelling
                # or an authorized original. Neither grants a new file here.
                name = (
                    PurePosixPath(path_value.replace("\\", "/")).name
                    if "attachment_id" in reference
                    else path_value
                )
                reason = (
                    "file too large"
                    if reference.get("error") == "too_large"
                    else "file unavailable"
                )
                plain = f"{name} ({reason})"
                markdown = _escape_markdown_label(plain)
            else:
                links.append(link)
                plain = link.get("label") or link["filename"]
                if "line" in link and not link.get("label"):
                    plain += f"#L{link['line']}"
                markdown = _file_markdown(link, plain)
            replacements_by_line.setdefault(line_index, []).append(
                (start_index, end_index, markdown)
            )
            copies_by_line.setdefault(line_index, []).append((start_index, end_index, plain))
        for line_index, replacements in replacements_by_line.items():
            lines[line_index] = _apply_line_replacements(lines[line_index], replacements)
            copy_lines[line_index] = _apply_line_replacements(
                copy_lines[line_index], copies_by_line[line_index]
            )
        projected["content"] = "".join(lines)
        if links:
            projected["file_links"] = links
        if copies_by_line:
            projected["copy_content"] = "".join(copy_lines)
        return projected

    def _output_link(self, reference: JsonObject, path: str) -> JsonObject | None:
        """Only live local links inspect an original while projecting History."""
        if "error" in reference:
            return None
        link: JsonObject
        if "attachment_id" in reference:
            record = self._attachment(reference["attachment_id"])
            if record is None:
                return None
            filename = record.filename
            media_type = _document_type(filename, record.media_type)
            token = self._sign_file({"attachment_id": record.id, "filename": filename})
            link = {"url": FILE_URL_PREFIX + token, "attachment": True}
        elif "ssh_directory" in reference:
            directory = reference["ssh_directory"]
            filename = PurePosixPath(path).name
            # Presentation hint only. The SSH route checks the opened bytes on access.
            media_type = _remote_type(filename, line=reference.get("line"))
            link = {
                "url": self.ssh_url(directory, path),
                "attachment": False,
                "path": path,
                "remote": True,
            }
        else:
            opened = self._open_original_file(Path(path))
            if opened is None:
                return None
            try:
                presentation = opened.presentation
                filename = presentation.path.name
                media_type = presentation.media_type
                token = self._mint_token(presentation.path, opened.handle.status)
                link = {
                    "url": FILE_URL_PREFIX + token,
                    "attachment": False,
                    "path": str(presentation.path),
                }
            finally:
                opened.close()
        link.update(filename=filename, kind=_link_kind(media_type))
        if label := reference.get("label"):
            link["label"] = label
        if link["kind"] == "text" and (line := reference.get("line")):
            link["line"] = line
            link["url"] += f"#L{line}"
        return link

    def _project_media_files(
        self, references: Any, *, legacy_kind: str | None = None
    ) -> list[JsonObject]:
        """Expose a Tool's display images, videos and audio as revision-aware URLs.

        Nothing is read or copied. Missing originals still get URLs: the
        ordinary 404 lets the UI show its unavailable placeholder, including
        after a server restart. References recorded without a ``kind`` take
        it from their ``media_type`` or else ``legacy_kind``.
        """
        if not isinstance(references, list):
            return []
        media: list[JsonObject] = []
        for reference in references:
            if not isinstance(reference, dict):
                continue
            path_value = reference.get("path")
            kind = reference.get("kind", legacy_kind)
            media_type = reference.get("media_type")
            if kind is None and isinstance(media_type, str):
                kind = media_type.partition("/")[0]
            if not isinstance(path_value, str) or "\0" in path_value:
                continue
            if kind not in _TOOL_MEDIA_KINDS:
                continue
            path = Path(path_value)
            if not path.is_absolute():
                continue
            filename = reference.get("filename")
            try:
                handle = open_canonical_file(path)
            except OSError, RuntimeError, ValueError:
                status = None
            else:
                status = handle.status
                handle.close()
            item: JsonObject = {
                "url": f"{FILE_URL_PREFIX}{self._mint_token(path, status)}",
                "filename": filename if isinstance(filename, str) and filename else path.name,
                "kind": kind,
            }
            if reference.get("role") == "source":
                item["role"] = "source"
            media.append(item)
        return media

    def resolve_token(self, token: str) -> DeliveredFile | None:
        """Verify one capability and inspect the file without retaining its handle."""
        opened = self.open_original(token)
        if opened is None:
            return None
        try:
            return opened.presentation
        finally:
            opened.close()

    def open_original(self, token: str) -> OpenedFile | None:
        """Verify one capability and prepare its current opened file for transfer."""
        claims = self._file_claims(token)
        if "attachment_id" in claims:
            record = self._attachment(claims["attachment_id"])
            if record is None or record.filename != claims.get("filename"):
                return None
            return self._open_original_file(Path(record.file_path), attachment=record)
        path = self._local_path(claims)
        return self._open_original_file(path) if path is not None else None

    def _attachment(self, attachment_id: str) -> AttachmentRecord | None:
        try:
            return (
                self._attachments().get(attachment_id, canonical_path=True)
                if self._attachments
                else None
            )
        except AttachmentError, OSError, ValueError:
            return None

    def ssh_url(self, directory: JsonObject, path: str) -> str:
        token = self._sign_file({"ssh_directory": directory, "remote_path": path})
        return FILE_URL_PREFIX + token

    def ssh_claims(self, token: str) -> tuple[JsonObject, str] | None:
        claims = self._file_claims(token)
        directory, path = claims.get("ssh_directory"), claims.get("remote_path")
        if (
            isinstance(directory, dict)
            and isinstance(directory.get("host"), str)
            and isinstance(path, str)
        ):
            return directory, path
        return None

    def _original_path(self, token: str) -> Path | None:
        return self._local_path(self._file_claims(token))

    @staticmethod
    def _local_path(claims: JsonObject) -> Path | None:
        if not isinstance(claims.get("path"), str):
            return None
        path = Path(claims["path"])
        return path if path.is_absolute() else None

    def _file_claims(self, token: str) -> JsonObject:
        token = self._inner_token(token)
        if not self._valid_signature(token, b""):
            return {}
        payload = token.split(".")[0]
        try:
            claims = json.loads(_urlsafe_decode(payload).decode("utf-8"))
            return claims if isinstance(claims, dict) else {}
        except OSError, RuntimeError, UnicodeDecodeError, ValueError:
            return {}

    def _mint_token(self, path: Path, status: os.stat_result | None) -> str:
        # Browsers may reuse an already-decoded image at the same URL even with
        # revalidation headers. Give each observed file revision a distinct URL.
        # The revision changes cache identity only: old links still serve the
        # current original, and missing files retain an address for UI recovery.
        revision = file_revision(status) if status is not None else None
        return self._sign_file({"path": str(path), "revision": revision})

    def _sign_file(self, claims: JsonObject) -> str:
        payload = _urlsafe_encode(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
        signature = _urlsafe_encode(
            hmac.digest(self._secret, payload.encode("ascii"), hashlib.sha256)
        )
        return f"{payload}.{signature}"

    @staticmethod
    def _open_original_file(
        path: Path, *, attachment: AttachmentRecord | None = None
    ) -> OpenedFile | None:
        try:
            handle = open_canonical_file(path)
            try:
                if attachment is not None and handle.status.st_size != attachment.size_bytes:
                    raise ValueError("Attachment changed before delivery")
                filename = attachment.filename if attachment is not None else None
                return OpenedFile(
                    _original_presentation(handle, filename=filename),
                    handle,
                    download_name=filename,
                )
            except BaseException:
                handle.close()
                raise
        except OSError, RuntimeError, ValueError:
            return None


def _original_presentation(handle: VerifiedFile, *, filename: str | None = None) -> DeliveredFile:
    probe = handle.read(0, FILE_SNIFF_BYTES)
    resolved = handle.path
    # A bounded probe may split the final UTF-8 character of a large report.
    if len(probe) == FILE_SNIFF_BYTES:
        try:
            probe.decode("utf-8")
        except UnicodeDecodeError as exc:
            if exc.reason == "unexpected end of data":
                probe = probe[: exc.start]
    name = filename or resolved.name
    media_type = sniff_media_type(probe, name)
    # Refine only verified text here; never let a suffix override binary magic.
    media_type = _document_type(name, media_type)
    return DeliveredFile(
        path=resolved,
        media_type=media_type,
        inline=(media_type in BROWSER_MEDIA_TYPES or media_type.startswith(("audio/", "video/"))),
    )


def _remote_type(filename: str, *, line: int | None) -> str:
    # OS MIME databases disagree on common source extensions (e.g. .ts).
    # An explicit line location always requests a bounded, inert text preview.
    if line or PurePosixPath(filename).suffix.lower() in {
        ".c",
        ".cpp",
        ".cs",
        ".css",
        ".go",
        ".h",
        ".hpp",
        ".ini",
        ".java",
        ".js",
        ".json",
        ".jsx",
        ".kt",
        ".log",
        ".lua",
        ".md",
        ".php",
        ".ps1",
        ".py",
        ".rb",
        ".rs",
        ".sh",
        ".sql",
        ".svelte",
        ".swift",
        ".toml",
        ".ts",
        ".tsx",
        ".vue",
        ".yaml",
        ".yml",
    }:
        return "text/plain"
    return mimetypes.guess_file_type(filename)[0] or "application/octet-stream"


def _document_type(filename: str, media_type: str) -> str:
    if media_type == "text/plain":
        return {
            ".html": "text/html",
            ".htm": "text/html",
            ".svg": "image/svg+xml",
        }.get(PurePosixPath(filename).suffix.lower(), media_type)
    return media_type


def _link_kind(media_type: str) -> str:
    if media_type in CHAT_IMAGE_MEDIA_TYPES:
        return "image"
    if media_type.startswith(("audio/", "video/")):
        return media_type.partition("/")[0]
    if media_type == "application/pdf":
        return "pdf"
    if media_type == "text/html":
        return "html"
    if media_type.startswith("text/") or media_type in {
        "application/json",
        "application/xml",
        "application/javascript",
        "image/svg+xml",
    }:
        return "text"
    return "file"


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


def _file_markdown(link: JsonObject, plain: str) -> str:
    label = _escape_markdown_label(plain)
    if link["kind"] == "image":
        return f"![{label}]({link['url']})"
    title = ""
    if path := link.get("path"):
        escaped = html.escape(path.replace("\\", "\\\\"), quote=True)
        escaped = escaped.replace("(", "&#40;").replace(")", "&#41;")
        escaped = escaped.replace("\r", "&#13;").replace("\n", "&#10;")
        title = f' "{escaped}"'
    return f"[{label}]({link['url']}{title})"


def _escape_markdown_label(value: str) -> str:
    # Keep URI-like labels from absorbing the next destination during binding.
    return re.sub(r"([\\\[\]_*~\x60<>&|])", r"\\\1", value).replace(":", "&#58;")


def _line_ending(value: str) -> str:
    if value.endswith("\r\n"):
        return "\r\n"
    if value.endswith(("\r", "\n")):
        return value[-1]
    return ""


def _apply_line_replacements(
    line: str,
    replacements: list[tuple[int, int, str]],
) -> str:
    ending = _line_ending(line)
    body = line[: -len(ending)] if ending else line
    for start_index, end_index, markdown in sorted(
        replacements,
        key=lambda replacement: replacement[0],
        reverse=True,
    ):
        if start_index < 0 or end_index <= start_index or end_index > len(body):
            continue
        body = body[:start_index] + markdown + body[end_index:]
    return body + ending
