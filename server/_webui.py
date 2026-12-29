"""WebUI build discovery, immutable assets and safe SPA fallback."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, override

from core.utils.version import is_packaged_app
from server._file_routes import RangedFileResponse
from server._http_dependencies import (
    FastAPIType,
    HTTPException,
    Request,
    Response,
    StaticFiles,
)
from server._response_encoding import (
    encoding_refused,
    negotiate_encoding,
)
from server.access._rules import is_server_path

if TYPE_CHECKING:
    from starlette.types import Scope


WEBUI_DOCUMENT_CACHE_HEADERS = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}


def mount_webui(app: FastAPIType, webui_dist_dir: Path) -> None:
    app.state.webui_build_id = None
    webui_index_file = webui_dist_dir / "index.html"
    if not webui_dist_dir.is_dir() or not webui_index_file.is_file():
        return

    # Packaged assets live in this process's immutable version directory.
    # A checkout can rebuild dist while serving, so its clients read build.json live.
    if webui_dist_dir == webui_dist_dir.resolve() and is_packaged_app(webui_dist_dir.parent.parent):
        try:
            build = json.loads((webui_dist_dir / "build.json").read_text(encoding="utf-8"))
            if isinstance(build, dict) and isinstance(build.get("build_id"), str):
                app.state.webui_build_id = build["build_id"]
        except OSError, ValueError:
            pass  # The independent client-side build check remains available.

    webui_assets_dir = webui_dist_dir / "assets"
    if webui_assets_dir.is_dir():
        app.mount("/assets", _WebUIAssetFiles(directory=webui_assets_dir), name="webui-assets")

    @app.get("/", include_in_schema=False)
    async def webui_index() -> RangedFileResponse:
        return RangedFileResponse(webui_index_file, headers=WEBUI_DOCUMENT_CACHE_HEADERS)

    @app.get("/{path:path}", include_in_schema=False)
    async def webui_fallback(path: str) -> RangedFileResponse:
        if is_server_path(f"/{path}"):
            raise HTTPException(status_code=404, detail="Not Found")
        requested_file = _safe_webui_file_path(webui_dist_dir, path)
        if requested_file is not None:
            return RangedFileResponse(requested_file)
        return RangedFileResponse(webui_index_file, headers=WEBUI_DOCUMENT_CACHE_HEADERS)


class _WebUIAssetFiles(StaticFiles):
    """The build's assets; a path that could name a place outside them is missing.

    ``StaticFiles`` resolves the requested path before it confines it, so it is checked first.
    """

    @override
    async def get_response(self, path: str, scope: Scope) -> Response:
        from starlette.exceptions import HTTPException as StaticFileError

        # Only content-addressed Vite assets can outlive a deployment.
        if not re.search(r"-[A-Za-z0-9_-]{8}\.[a-zA-Z0-9]+$", path):
            return await super().get_response(path, scope)
        media_type = {".js": "text/javascript", ".css": "text/css"}.get(Path(path).suffix)
        response = None
        encoding = negotiate_encoding(Request(scope), ("gzip",)) if media_type else None
        if media_type and encoding is not None and encoding.coding == "gzip":
            try:
                response = await super().get_response(path + ".gz", scope)
            except StaticFileError as error:
                if error.status_code != 404:
                    raise
            else:
                response.headers["Content-Type"] = media_type
                response.headers["Content-Encoding"] = "gzip"
        if response is None:
            response = await super().get_response(path, scope)
            if media_type and (encoding is None or not encoding.accepts_identity):
                return encoding_refused()
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        if path.replace(os.sep, "/").startswith("widgets/") and path.endswith(".woff2"):
            # Fonts load in CORS mode; an Agent widget's opaque origin sends Origin: null.
            # The typeface is a public build asset (`tools/show_widget.md`).
            response.headers["Access-Control-Allow-Origin"] = "*"
        if media_type:
            response.headers.add_vary_header("Accept-Encoding")
        return response

    @override
    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        from starlette.staticfiles import NotModifiedResponse

        response = RangedFileResponse(full_path, status_code=status_code, stat_result=stat_result)
        if self.is_not_modified(response.headers, Request(scope).headers):
            return NotModifiedResponse(response.headers)
        return response

    @override
    def lookup_path(self, path: str) -> tuple[str, os.stat_result | None]:
        # ``get_path`` passes the request path normalized with the platform's separators.
        if _webui_relative_parts(path.replace(os.sep, "/")) is None:
            return "", None
        return super().lookup_path(path)


def _webui_relative_parts(requested_path: str) -> tuple[str, ...] | None:
    """The segments of a path below the WebUI build, or None for a shape that could leave it.

    Decided from the text alone, before any filesystem call: on Windows a backslash, a colon,
    a leading or doubled slash or a dot segment can make it a UNC, device, drive or parent
    path, and already resolving a UNC path contacts its host and offers the server user's
    Windows credentials.
    """
    parts = requested_path.split("/")
    if any(character in requested_path for character in ("\\", ":", "\0")) or any(
        part in {"", ".", ".."} for part in parts
    ):
        return None
    return tuple(parts)


def _safe_webui_file_path(webui_dist_dir: Path, requested_path: str) -> Path | None:
    parts = _webui_relative_parts(requested_path)
    if parts is None:
        return None
    file_path = webui_dist_dir.joinpath(*parts)
    try:
        resolved_file_path = file_path.resolve()
        resolved_dist_dir = webui_dist_dir.resolve()
        resolved_file_path.relative_to(resolved_dist_dir)
    except ValueError:
        return None

    if resolved_file_path.is_file():
        return resolved_file_path
    return None
