"""Shared video generation result dataclasses without service dependencies."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

JsonObject = dict[str, Any]


@dataclass(frozen=True)
class VideoGenerationResult:
    """Normalized generated video content returned by a provider."""

    data: bytes
    media_type: str
    model: str
    job_id: str
    usage: JsonObject | None = None
    raw: JsonObject | None = None
    index: int = 0


def video_selection_note(index: int) -> str:
    """Explain a later selection using one-based video positions."""
    skipped = "Video 1 was" if index == 1 else f"Videos 1-{index} were"
    return f"Saved video {index + 1}. {skipped} unreadable."
