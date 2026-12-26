"""Image task failures shared by input validation, generation and understanding."""

from __future__ import annotations

from pathlib import Path

from core.providers.errors import ProviderContentRefusedError, ProviderOutcomeUnknownError
from core.utils.errors import TaskError
from core.utils.paths import model_path


class ImageError(TaskError):
    """Base class for expected image task errors."""

    code = "image_error"
    retryable = False
    attempts_made: int | None = None


class ImageConfigurationError(ImageError):
    """Raised when the requested image task is not configured."""


class ImageUnsupportedTargetError(ImageError):
    """Raised when a configured image target cannot execute the requested task."""


class ImageUnderstandingUnavailableError(ImageConfigurationError):
    """Raised when the configured image-understanding path cannot execute."""

    code = "image_understanding_unavailable"


class ImageExecutionError(ImageError):
    """Raised when a provider image task request fails."""

    code = "provider_error"

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        attempts_made: int | None = None,
    ) -> None:
        self.retryable = retryable
        self.attempts_made = attempts_made
        super().__init__(message)


class ImageOutcomeUnknownError(ImageExecutionError):
    """Raised when image generation may have completed at the provider."""

    code = ProviderOutcomeUnknownError.code

    def __init__(
        self, message: str, *, operation_key: str, carrier_issue: str | None = None
    ) -> None:
        self.operation_key = operation_key
        self.carrier_issue = carrier_issue
        super().__init__(message)


class ImageAnalysisEmptyError(ImageExecutionError):
    """The analysis completed without text and without a reported refusal."""

    code = "empty_analysis"

    def __init__(self, *, output_truncated: bool = False) -> None:
        self.output_truncated = output_truncated
        super().__init__(
            "Image-understanding model returned no text analysis", retryable=not output_truncated
        )


class ImageAnalysisRefusedError(ImageExecutionError):
    """The Provider explicitly declined an image analysis."""

    code = "analysis_refused"

    def __init__(self, reason: str | None = None) -> None:
        self.reason = reason
        super().__init__(reason or "Image analysis was refused without a reason")


class ImageAnalysisFilteredError(ImageAnalysisRefusedError):
    """The content filter stopped the analysis before any text was returned."""

    code = "analysis_filtered"

    def __init__(self) -> None:
        super().__init__("The provider's content filter stopped the analysis before any text")


class ImageRefusedError(ImageExecutionError):
    """Raised when the provider declined to create the requested image."""

    code = ProviderContentRefusedError.code

    def __init__(self, reason: str | None) -> None:
        self.reason = reason
        super().__init__(
            f"Image generation was refused: {reason}"
            if reason
            else "Image generation was refused without a reason"
        )


class ImageOptionError(ImageError):
    """Raised when a per-call option is not one the configured Model offers."""

    code = "invalid_arguments"


class ImageInputError(ImageError):
    """Raised when a local source image cannot be loaded."""

    code = "image_read_error"

    def __init__(
        self, message: str, *, image_index: int | None = None, source_path: Path | None = None
    ) -> None:
        self.detail = message
        self.image_index = image_index
        self.source_path = source_path
        subject = f"Image {image_index + 1}" if image_index is not None else "Source image"
        if source_path is not None:
            subject += f" ({model_path(source_path)})"
        super().__init__(
            f"{subject}: {message}"
            if image_index is not None or source_path is not None
            else message
        )


class ImageNotFoundError(ImageInputError):
    """Raised when a requested local image does not exist."""

    code = "image_not_found"


class ImageReadError(ImageInputError):
    """Raised when a local image path cannot be read as a file."""


class ImageTooLargeError(ImageInputError):
    """Raised when image count or bytes exceed an analysis limit."""

    code = "image_too_large"


class ImageUnsupportedMediaTypeError(ImageInputError):
    """Raised when an input is not an image or its image type cannot be carried."""

    code = "unsupported_image_type"
