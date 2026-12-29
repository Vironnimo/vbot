"""Signed delivery of live files, saved Assistant attachments and previews."""

from __future__ import annotations

import os
import re
import stat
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
from server import _extension_delivery
from server._extension_delivery import (
    EXTENSION_RUN_CAPABILITY_SECONDS as EXTENSION_RUN_CAPABILITY_SECONDS,
)
from server._file_capabilities import (
    _PORTAL_DOMAIN,
    EXTENSION_ASSET_URL_PREFIX,
    EXTENSION_RUN_URL_PREFIX,
    FILE_URL_PREFIX,
    PREVIEW_URL_PREFIX,
    WIDGET_URL_PREFIX,
    CapabilitySigner,
    may_contain_encoded_capability,
)
from server._file_capabilities import MAX_FILE_TOKEN_LENGTH as MAX_FILE_TOKEN_LENGTH
from server._file_projection import (
    CHAT_IMAGE_MEDIA_TYPES,
    _link_kind,
    _remote_type,
    project_links,
    project_media_files,
)
from server._website_previews import (
    PREVIEW_EXCLUDED,
    PREVIEW_TYPES,
    document_csp,
    preview_bridge,
    website_revision,
)

JsonObject = dict[str, Any]
_FILE_PREVIEW_WORKERS = OwnerWorkerPools[Path | None](name="file-preview", max_workers=2)
_SSH_FILE_WORKERS = OwnerWorkerPools[str](name="ssh-file", max_workers=2)

FILE_SNIFF_BYTES = 65_536
_HASHED_EXTENSION_ASSET = re.compile(r"assets/[^/]+-[A-Za-z0-9_-]{8}\.(?:js|css)")
_APP_ROOT = Path(__file__).resolve().parents[1]
PREVIEW_MAX_ENTRIES = 5000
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


def open_attachment_blob(path: Path, revision: tuple[int, int, int, int, int]) -> VerifiedFile:
    """Open the exact attachment revision used for a preview or download validator."""
    try:
        handle = open_canonical_file(path)
    except (OSError, ValueError) as exc:
        raise AttachmentError("Cannot open the attachment for delivery") from exc
    if file_revision(handle.status) != revision:
        handle.close()
        raise AttachmentError("Attachment changed before delivery")
    return handle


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


class FileDelivery:
    """Mint and verify filesystem capability URLs without storing file bytes or IDs."""

    def __init__(
        self,
        *,
        secret: bytes | None = None,
        attachments: Callable[[], AttachmentStore] | None = None,
    ) -> None:
        self._attachments = attachments
        self._signer = CapabilitySigner(secret)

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
        return self._signer.bind(value, actor, expires_at)

    def access_claims(self, path: str) -> JsonObject | None:
        """Verify an access envelope and its route domain without filesystem I/O.

        The access guard separately resolves ``actor`` against the live Device
        store and tracks the resulting principal for the connection lifetime.
        """
        claims = self._signer.access_claims(path)
        if claims is None:
            return None
        if path.startswith(EXTENSION_RUN_URL_PREFIX):
            try:
                self.extension_run_claims(claims["capability"])
            except ValueError:
                return None
        return claims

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
                claims = _extension_delivery.signed_page_claims(
                    self._signer, source[len(EXTENSION_ASSET_URL_PREFIX) :]
                )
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
        token = self._signer.preview_token(root)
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
        payload = _extension_delivery.page_payload(extension, page, epoch, entry)
        token = self._signer.sign_json(b"extension-page:", payload)
        return {
            "token": token,
            "url": f"{EXTENSION_ASSET_URL_PREFIX}{token}/{quote(payload['entry'], safe='')}",
        }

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
                shared = _extension_delivery.shared_font_root(
                    _APP_ROOT, root, claims["extension"], relative_path
                )
                return self._open_scoped_asset(shared, relative_path)
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            raise ValueError("Extension page is unavailable") from exc

    def extension_page_claims(self, token: str) -> JsonObject:
        """Return signed page claims for the server's current-owner check."""
        payload = _extension_delivery.signed_page_claims(self._signer, token)
        root = Path(payload["root"])
        try:
            if root.resolve(strict=True) != root or not root.is_dir():
                raise ValueError("Extension page is unavailable")
        except (OSError, RuntimeError) as exc:
            raise ValueError("Extension page is unavailable") from exc
        return payload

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
        payload = _extension_delivery.run_payload(
            extension, page, epoch, group_id, run_id, after_sequence
        )
        token = self._signer.sign_json(b"extension-run:", payload)
        if timeline:
            window = f"?child_limit={child_limit}" if child_limit else ""
            return {
                "url": f"{EXTENSION_RUN_URL_PREFIX}{token}/timeline{window}",
                "timeline_version": 1,
            }
        return {"url": f"{EXTENSION_RUN_URL_PREFIX}{token}/events"}

    def extension_run_claims(self, token: str) -> JsonObject:
        """Return a valid, unexpired Extension Run capability's claims."""
        try:
            payload = self._signer.read_json(token, b"extension-run:")
            _extension_delivery.validate_run(payload, now=int(time.time()))
            return payload
        except (ValueError, TypeError) as exc:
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
        return WIDGET_URL_PREFIX + self._signer.sign(b"widget:", widget_id.encode("utf-8"))

    def widget_id(self, token: str) -> str | None:
        """Return the payload id a widget capability names, or ``None`` when invalid."""
        try:
            widget_id = self._signer.read_text(self._signer.inner_token(token), b"widget:")
        except UnicodeError, ValueError, TypeError:
            return None
        return widget_id or None

    def portal_token(self, portal_id: str) -> str:
        """Return the capability that opens Portal *portal_id*; bound per recipient like others."""
        return self._signer.sign(_PORTAL_DOMAIN, portal_id.encode("utf-8"))

    def portal_claims(self, token: str) -> tuple[str, str | None] | None:
        """Return the Portal id a capability opens and its bound actor, or ``None``.

        The actor is ``None`` for an unbound capability, which only the Access
        Modes without sign-in hand out.
        """
        envelope = self._signer.access_envelope(token)
        inner = envelope["capability"] if envelope is not None else token

        try:
            portal_id = self._signer.read_text(inner, _PORTAL_DOMAIN)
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

    def _preview_root(self, token: str, *, require_directory: bool = True) -> Path:
        try:
            root = self._signer.preview_root(token)
            if not root.is_absolute() or (
                require_directory and (root.resolve(strict=True) != root or not root.is_dir())
            ):
                raise ValueError("Preview folder is no longer available")
            return root
        except (OSError, RuntimeError, UnicodeError, ValueError, TypeError) as exc:
            raise ValueError("Preview folder is no longer available") from exc

    def open_preview_file(self, token: str, relative_path: str) -> OpenedFile:
        root = self._preview_root(token, require_directory=False)
        try:
            return self._open_scoped_asset(root, relative_path, directory_index=True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError("Preview file is no longer available") from exc

    def preview_revision(self, token: str) -> str:
        root = self._preview_root(token)
        return website_revision(root, PREVIEW_MAX_ENTRIES)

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
            b'<main role="status">404</main>' + preview_bridge(revision_url, unavailable=True)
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
        return content + preview_bridge(f"{PREVIEW_URL_PREFIX}{token}/.revision", revision=revision)

    def project_message(self, message: JsonObject) -> JsonObject:
        """Replace recognized Assistant file markers with fresh public Markdown URLs."""
        projected = dict(message)
        # Tool displays recorded before ``media_files`` hold ``image_files``.
        image_files = projected.pop("image_files", None)
        media_files = projected.pop("media_files", None)
        if isinstance(image_files, list) or isinstance(media_files, list):
            projected["media"] = [
                *project_media_files(image_files, self._mint_token, legacy_kind="image"),
                *project_media_files(media_files, self._mint_token),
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
        return project_links(projected, self._output_link)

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
            token = self._signer.sign_json(b"", {"attachment_id": record.id, "filename": filename})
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
        elif link["kind"] == "text" and (heading := reference.get("heading")):
            link["heading"] = heading
            link["url"] += "#" + quote(heading, safe="")
        return link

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
        token = self._signer.sign_json(b"", {"ssh_directory": directory, "remote_path": path})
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

        try:
            return self._signer.read_json(token, b"")
        except OSError, RuntimeError, UnicodeDecodeError, ValueError:
            return {}

    def _mint_token(self, path: Path, status: os.stat_result | None) -> str:
        # Browsers may reuse an already-decoded image at the same URL even with
        # revalidation headers. Give each observed file revision a distinct URL.
        # The revision changes cache identity only: old links still serve the
        # current original, and missing files retain an address for UI recovery.
        revision = file_revision(status) if status is not None else None
        return self._signer.sign_json(b"", {"path": str(path), "revision": revision})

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


def _document_type(filename: str, media_type: str) -> str:
    if media_type == "text/plain":
        return {
            ".html": "text/html",
            ".htm": "text/html",
            ".svg": "image/svg+xml",
        }.get(PurePosixPath(filename).suffix.lower(), media_type)
    return media_type
