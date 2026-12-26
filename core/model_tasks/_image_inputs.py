"""Bounded source image loading for generation, analysis, music and video."""

from __future__ import annotations

import stat
from collections.abc import Sequence
from pathlib import Path

from core.attachments import canonical_extension_for_media_type, sniff_media_type
from core.model_tasks._image_errors import (
    ImageInputError,
    ImageNotFoundError,
    ImageReadError,
    ImageTooLargeError,
    ImageUnsupportedMediaTypeError,
)
from core.model_tasks.artifacts import os_error_reason
from core.model_tasks.image_types import ImageInput

_UPLOAD_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


def _check_input_size(size: int, max_size_bytes: int) -> None:
    if size > max_size_bytes:
        raise ImageTooLargeError(
            f"The file exceeds the {max_size_bytes:,} byte per-image limit. "
            "Crop the relevant area or pass a smaller copy."
        )


def _load_image_inputs(
    source_paths: Sequence[str | Path],
    *,
    max_size_bytes: int,
    max_total_bytes: int | None = None,
    allow_conversion: bool = False,
) -> tuple[ImageInput, ...]:
    """Read bounded local image files without imposing a path allowlist."""

    inputs: list[ImageInput] = []
    total_bytes = 0
    for index, source_path in enumerate(source_paths):
        path = Path(source_path).expanduser()
        try:
            path = path.resolve()
            status = path.stat()
            if not stat.S_ISREG(status.st_mode):
                raise ImageReadError("This path is not an image file. Pass a readable image file.")
            _check_input_size(status.st_size, max_size_bytes)
            reported_total_bytes = total_bytes + status.st_size
            _ensure_analysis_total_size(reported_total_bytes, max_total_bytes)
            with path.open("rb") as source_file:
                data = source_file.read(max_size_bytes + 1)
            _check_input_size(len(data), max_size_bytes)
            total_bytes += len(data)
            _ensure_analysis_total_size(total_bytes, max_total_bytes)

            media_type = sniff_media_type(data, path.name)
            # Only analysis converts formats; generation retains its upload contract.
            directly_supported = media_type in _UPLOAD_TYPES
            if not media_type.startswith("image/") or not (directly_supported or allow_conversion):
                advice = (
                    "Render the required pages to PNG or JPEG and pass those paths."
                    if media_type == "application/pdf"
                    else "Pass an image file, or export the original as PNG or JPEG."
                )
                raise ImageUnsupportedMediaTypeError(
                    f"The file contains {media_type} content, which cannot be used as an image "
                    f"for this request. {advice}"
                )
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise ImageNotFoundError(
                "The file was not found. Check its path or obtain a fresh copy.",
                image_index=index,
                source_path=path,
            ) from exc
        except OSError as exc:
            raise ImageReadError(
                f"The file could not be read: {os_error_reason(exc)}. Pass a readable copy, "
                "or ask the user to restore access.",
                image_index=index,
                source_path=path,
            ) from exc
        except ImageInputError as exc:
            raise type(exc)(exc.detail, image_index=index, source_path=path) from exc
        filename = path.name
        if not path.suffix and directly_supported:
            # Give extensionless attachment blobs a provider-readable filename.
            filename += canonical_extension_for_media_type(media_type)
        inputs.append(
            ImageInput(
                filename=filename,
                media_type=media_type,
                data=data,
            )
        )
    return tuple(inputs)


def _ensure_analysis_total_size(total_bytes: int, max_total_bytes: int | None) -> None:
    """Reject an analysis payload whose cumulative source bytes exceed its whole-MiB limit."""

    if max_total_bytes is None or total_bytes <= max_total_bytes:
        return
    mebibytes = max_total_bytes // (1024 * 1024)
    raise ImageTooLargeError(
        f"Image analysis input totals {total_bytes} bytes, exceeding the {mebibytes} MiB "
        f"({max_total_bytes} bytes) limit. Pass fewer or smaller images and try again."
    )
