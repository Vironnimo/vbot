"""Exclusive publication of generated images into a caller-owned directory."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from core.attachments import canonical_extension_for_media_type
from core.attachments.images import raster_dimensions
from core.model_tasks.artifacts import (
    BeforeOutputWrite,
    OutputWriteError,
    guarded_artifact_path,
    os_error_reason,
)
from core.model_tasks.image_types import GeneratedImage, ImageArtifact, ImageGenerationResult
from core.utils.ids import write_exclusive_bytes


def write_image_batch(
    result: ImageGenerationResult,
    directory: Path,
    write_file: Callable[[Path, str, str, bytes], Path],
) -> tuple[ImageArtifact, ...]:
    """Publish the ordered batch as one admitted operation, retaining partial saves."""
    artifacts: list[ImageArtifact] = []
    for image in result.images:
        suffix = "." + _extension_for_media_type(image.media_type)
        try:
            path = write_file(directory, "img", suffix, image.data)
        except FileExistsError:
            raise
        except OSError as exc:
            saved = tuple(item.file_path for item in artifacts)
            raise OutputWriteError(directory, os_error_reason(exc), saved=saved) from exc
        artifacts.append(_artifact(image, directory / path.name))
    return tuple(artifacts)


async def write_guarded_image_batch(
    result: ImageGenerationResult, directory: Path, before_output_write: BeforeOutputWrite
) -> tuple[ImageArtifact, ...]:
    """Authorize and settle each image separately, including each name after collisions."""
    artifacts: list[ImageArtifact] = []
    for image in result.images:

        def write(path: Path, *, item: GeneratedImage = image) -> ImageArtifact:
            write_exclusive_bytes(path, item.data)
            return _artifact(item, path)

        artifact = await guarded_artifact_path(
            directory,
            "img",
            _extension_for_media_type(image.media_type),
            before_output_write,
            write,
            saved=tuple(item.file_path for item in artifacts),
        )
        artifacts.append(artifact)
    return tuple(artifacts)


def _artifact(image: GeneratedImage, file_path: Path) -> ImageArtifact:
    width, height = raster_dimensions(image.data) or (None, None)
    return ImageArtifact(
        id=file_path.stem,
        filename=file_path.name,
        media_type=image.media_type,
        size_bytes=len(image.data),
        file_path=file_path,
        index=image.index,
        revised_prompt=image.revised_prompt,
        width=width,
        height=height,
    )


def _extension_for_media_type(media_type: str) -> str:
    """Keep the image generation suffix set and its PNG fallback."""
    mime = media_type.split(";", 1)[0].lower().strip()
    if mime == "image/jpg":
        return "jpg"
    if mime == "image/svg+xml":
        return "svg"
    if mime in {"image/png", "image/jpeg", "image/webp", "image/gif", "image/bmp"}:
        return canonical_extension_for_media_type(mime).removeprefix(".")
    return "png"
