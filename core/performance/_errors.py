"""Failures exposed to callers of the performance service."""

from core.utils.errors import VBotError


class PerformanceError(VBotError):
    """Base error of the performance measurement domain."""


class AllocationsActiveError(PerformanceError):
    """An allocation capture is already running."""


class AllocationsInactiveError(PerformanceError):
    """There is no current capture or pending automatic result."""


class AllocationsUnavailableError(PerformanceError):
    """Allocation sampling is unavailable on this server."""


class RecordingActiveError(PerformanceError):
    """Raised when a recording is started while another one is active."""


class RecordingInactiveError(PerformanceError):
    """Raised when a recording is stopped while none is active."""
