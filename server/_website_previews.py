"""Website preview policy, bounded revision scans and browser recovery."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

from core.utils.file_status import file_revision, is_link_status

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


def website_revision(root: Path, max_entries: int) -> str:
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
                    if count > max_entries:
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


def preview_bridge(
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
