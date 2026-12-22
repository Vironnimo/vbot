"""Shared image result dataclasses without service dependencies."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

JsonObject = dict[str, Any]


@dataclass(frozen=True)
class ImageInput:
    """One local image loaded for a provider image-to-image request."""

    filename: str
    media_type: str
    data: bytes


@dataclass(frozen=True)
class GeneratedImage:
    """One decoded image with its own Provider metadata and zero-based entry index."""

    data: bytes
    media_type: str
    index: int = 0
    revised_prompt: str | None = None


@dataclass(frozen=True)
class ImageGenerationFailure:
    """An unusable returned image, indexed before any entries were discarded."""

    index: int
    reason: str


@dataclass(frozen=True)
class ImageGenerationResult:
    """Normalized image generation result, including unusable returned entries."""

    images: tuple[GeneratedImage, ...]
    model: str
    usage: JsonObject | None = None
    raw: JsonObject | None = None
    failures: tuple[ImageGenerationFailure, ...] = ()
    carrier_issue: str | None = None

    def to_dict(self) -> JsonObject:
        payload: JsonObject = {
            "model": self.model,
            "image_count": len(self.images),
        }
        if self.carrier_issue:
            payload["carrier_issue"] = self.carrier_issue
        if self.usage is not None:
            payload["usage"] = dict(self.usage)
        return payload


@dataclass(frozen=True)
class ImageUnderstandingResult:
    """Normalized text analysis of one or more local images."""

    content: str
    model: str
    image_count: int
    usage: JsonObject | None = None

    def to_dict(self) -> JsonObject:
        payload: JsonObject = {
            "analysis": self.content,
            "model": self.model,
            "image_count": self.image_count,
        }
        if self.usage is not None:
            payload["usage"] = dict(self.usage)
        return payload


@dataclass(frozen=True)
class ImageUnderstandingRunContext:
    """Run identity needed to correlate an isolated understanding request."""

    run_id: str
    agent_id: str
    session_id: str
    iteration_number: int
    project_id: str | None = None
    owner_name: str | None = None
    group_id: str | None = None


@dataclass(frozen=True)
class ImageArtifact:
    """Generated image persisted in a caller-owned working directory."""

    id: str
    filename: str
    media_type: str
    size_bytes: int
    file_path: Path
    index: int = 0
    revised_prompt: str | None = None
    # Pixel dimensions read from the written file; ``None`` for vector images.
    width: int | None = None
    height: int | None = None


@dataclass(frozen=True)
class ImageArtifactBatch:
    """Saved files and unusable Provider entries from one generation request."""

    artifacts: tuple[ImageArtifact, ...]
    failures: tuple[ImageGenerationFailure, ...] = ()
    carrier_issue: str | None = None
