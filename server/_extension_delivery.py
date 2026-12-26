"""Build and validate page and Run capabilities for the exact Extension registration."""

from __future__ import annotations

import time
from pathlib import Path, PurePosixPath
from typing import Any

from core.utils.canonical_file import open_canonical_file
from server._file_capabilities import CapabilitySigner

JsonObject = dict[str, Any]

EXTENSION_RUN_CAPABILITY_SECONDS = 120


def page_payload(extension: str, page: str, epoch: str, entry: Path) -> JsonObject:
    try:
        resolved = entry.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("Extension page is unavailable") from exc
    if not resolved.is_file() or resolved.suffix.lower() not in {".html", ".htm"}:
        raise ValueError("Extension page is unavailable")
    return {
        "extension": extension,
        "page": page,
        "epoch": epoch,
        "root": str(resolved.parent),
        "entry": resolved.name,
    }


def signed_page_claims(signer: CapabilitySigner, token: str) -> JsonObject:
    try:
        payload = signer.read_json(token, b"extension-page:")
        if not all(
            isinstance(payload.get(key), str) and payload[key]
            for key in ("extension", "page", "epoch", "root", "entry")
        ):
            raise ValueError("Invalid extension page")
        root = Path(payload["root"])
        if not root.is_absolute():
            raise ValueError("Extension page is unavailable")
        return payload
    except (OSError, RuntimeError, UnicodeError, ValueError, TypeError) as exc:
        raise ValueError("Extension page is unavailable") from exc


def shared_font_root(app_root: Path, root: Path, owner: str, relative_path: str) -> Path:
    font = PurePosixPath(relative_path).name
    if (
        root.parent.parent != app_root / "resources/extensions"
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
    return app_root / "webui/dist"


def run_payload(
    extension: str,
    page: str,
    epoch: str,
    group_id: str,
    run_id: str,
    after_sequence: int,
) -> JsonObject:
    values = (extension, page, epoch, group_id, run_id)
    if not all(isinstance(value, str) and value for value in values) or (
        not isinstance(after_sequence, int)
        or isinstance(after_sequence, bool)
        or after_sequence < 0
    ):
        raise ValueError("Extension Run is unavailable")
    return {
        "extension": extension,
        "page": page,
        "epoch": epoch,
        "group_id": group_id,
        "run_id": run_id,
        "after_sequence": after_sequence,
        "expires_at": int(time.time()) + EXTENSION_RUN_CAPABILITY_SECONDS,
    }


def validate_run(payload: JsonObject, now: int) -> None:
    text_keys = ("extension", "page", "epoch", "group_id", "run_id")
    expires_at = payload.get("expires_at")
    after_sequence = payload.get("after_sequence")
    if not (
        all(isinstance(payload.get(key), str) and payload[key] for key in text_keys)
        and isinstance(expires_at, int)
        and not isinstance(expires_at, bool)
        and isinstance(after_sequence, int)
        and not isinstance(after_sequence, bool)
        and after_sequence >= 0
        and expires_at >= now
    ):
        raise ValueError("Invalid extension Run")
