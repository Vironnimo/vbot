"""Computer Use's native wire values, shared by the Extension and Desktop.

This module has no kernel dependency: the Desktop imports only the native
Computer Use target and these explicit value conversions.
"""

from __future__ import annotations

import base64
import io
from dataclasses import asdict
from typing import Any

from PIL import Image, features

from .target import AppInfo, DesktopSnapshot, Display, TargetError, WindowInfo

# Leave space for Base64 and the JSON envelope within the connection's 16 MiB limit.
MAX_SCREENSHOT_BYTES = 11 * 1024 * 1024
MAX_CAPTURE_PIXELS = 40_000_000
_MAX_WEBP_EDGE = 16_383


def app_data(app: AppInfo) -> dict[str, Any]:
    return {
        "name": app.name,
        "keys": sorted(app.keys),
        "running": app.running,
        "launchable": app.launchable,
    }


def app_value(data: dict[str, Any]) -> AppInfo:
    return AppInfo(
        str(data["name"]),
        frozenset(str(key) for key in data["keys"]),
        bool(data["running"]),
        bool(data["launchable"]),
    )


def display_data(display: Display) -> dict[str, Any]:
    return asdict(display)


def display_value(data: dict[str, Any]) -> Display:
    return Display(
        str(data["id"]),
        str(data["name"]),
        int(data["left"]),
        int(data["top"]),
        int(data["width"]),
        int(data["height"]),
        bool(data["primary"]),
        int(data["scale_percent"]),
    )


def window_data(window: WindowInfo | None) -> dict[str, Any] | None:
    if window is None:
        return None
    data = {**asdict(window), "app": app_data(window.app)}
    if window.native_keys:
        data["native_keys"] = sorted(window.native_keys)
    else:
        del data["native_keys"]
    return data


def window_value(data: dict[str, Any] | None) -> WindowInfo | None:
    if data is None:
        return None
    return WindowInfo(
        int(data["handle"]),
        str(data["title"]),
        app_value(data["app"]),
        int(data["left"]),
        int(data["top"]),
        int(data["right"]),
        int(data["bottom"]),
        bool(data["elevated"]),
        int(data.get("owner", 0)),
        bool(data.get("shell", False)),
        int(data.get("process_id", 0)),
        frozenset(data["native_keys"]) if data.get("native_keys") else None,
    )


def snapshot_data(snapshot: DesktopSnapshot) -> dict[str, Any]:
    return {
        "displays": [display_data(item) for item in snapshot.displays],
        "windows": [window_data(item) for item in snapshot.windows],
        "foreground": window_data(snapshot.foreground),
        "receivers": [window_data(item) for item in snapshot.receivers],
    }


def snapshot_value(data: dict[str, Any]) -> DesktopSnapshot:
    windows = tuple(window_value(item) for item in data["windows"])
    return DesktopSnapshot(
        tuple(display_value(item) for item in data["displays"]),
        tuple(item for item in windows if item is not None),
        window_value(data["foreground"]),
        tuple(window_value(item) for item in data["receivers"]),
    )


def preferred_image_format() -> str:
    return "webp" if features.check_module("webp") else "png"


def image_data(image: Image.Image, *, image_format: str | None = None) -> dict[str, Any]:
    if image.width * image.height > MAX_CAPTURE_PIXELS:
        raise TargetError("The display is too large to capture.", "computer_use_unavailable")
    buffer = io.BytesIO()
    if (
        image_format == "webp"
        and max(image.size) <= _MAX_WEBP_EDGE
        and preferred_image_format() == "webp"
    ):
        rgb = image if image.mode == "RGB" else image.convert("RGB")
        # With lossless=True, quality controls encoder effort.
        rgb.save(buffer, format="WEBP", lossless=True, method=1, quality=0)
        if buffer.tell() <= MAX_SCREENSHOT_BYTES:
            return {"webp": buffer.getvalue()}
        buffer = io.BytesIO()
    image.save(buffer, format="PNG", compress_level=4)
    if buffer.tell() > MAX_SCREENSHOT_BYTES:
        raise TargetError(
            "The desktop screenshot is too large to transfer. Reduce the display resolution "
            "before trying again.",
            "computer_use_unavailable",
        )
    content = buffer.getvalue()
    if image_format in ("png", "webp"):
        return {"png": content}
    return {"png": base64.b64encode(content).decode("ascii")}


def _capture_size(content: bytes, image_format: str) -> tuple[int, int]:
    # Pillow's WebP opener creates its decoder eagerly. Parse the simple lossless
    # container sent by the Desktop before the native codec sees any input.
    if image_format == "WEBP":
        if (
            len(content) < 26
            or content[:4] != b"RIFF"
            or int.from_bytes(content[4:8], "little") != len(content) - 8
            or content[8:16] != b"WEBPVP8L"
            or content[20] != 0x2F
        ):
            raise ValueError("Invalid lossless WebP header")
        chunk_size = int.from_bytes(content[16:20], "little")
        dimensions = int.from_bytes(content[21:25], "little")
        if chunk_size < 5 or 20 + chunk_size + (chunk_size & 1) != len(content) or dimensions >> 29:
            raise ValueError("Invalid lossless WebP chunk")
        return (dimensions & 0x3FFF) + 1, ((dimensions >> 14) & 0x3FFF) + 1
    if len(content) < 33 or not content.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
        raise ValueError("Invalid PNG header")
    return int.from_bytes(content[16:20], "big"), int.from_bytes(content[20:24], "big")


def image_value(
    data: dict[str, Any], *, expected_size: tuple[int, int] | None = None
) -> Image.Image:
    key = "webp" if "webp" in data else "png"
    encoded = data.get(key)
    try:
        if key == "webp" and ("png" in data or preferred_image_format() != "webp"):
            raise ValueError("Unexpected screenshot format")
        if isinstance(encoded, str) and len(encoded) <= (MAX_SCREENSHOT_BYTES + 2) // 3 * 4:
            content = base64.b64decode(encoded, validate=True)
        elif isinstance(encoded, bytes):
            content = encoded
        else:
            raise ValueError("Invalid encoded screenshot")
        if len(content) > MAX_SCREENSHOT_BYTES:
            raise ValueError("Screenshot exceeds transfer limit")
        image_format = key.upper()
        width, height = _capture_size(content, image_format)
        if (
            width < 1
            or height < 1
            or width * height > MAX_CAPTURE_PIXELS
            or (expected_size is not None and (width, height) != expected_size)
        ):
            raise ValueError("Invalid screenshot dimensions")
        with Image.open(io.BytesIO(content), formats=(image_format,)) as image:
            if image.size != (width, height):
                raise ValueError("Inconsistent screenshot dimensions")
            if image.mode == "RGB":
                image.load()
                return image
            return image.convert("RGB")
    except (ValueError, OSError, Image.DecompressionBombError) as error:
        raise TargetError("The computer returned an invalid screenshot.") from error
