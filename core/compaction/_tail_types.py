"""Shared types and framing used by Compaction tail selection."""

from collections.abc import Callable, Mapping, Sequence
from typing import Any

TAIL_SOFT_LIMIT_PERCENT = 150

TAIL_FLOOR_PERCENT = 70

RequestTokenEstimator = Callable[[Sequence[Mapping[str, Any]]], int]
