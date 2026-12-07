"""Automation domain public API."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from core.automation._cron_projection import CronPreview, CronProjection
    from core.automation.auto_resume import AutoResumeCoordinator, AutoResumePlan
    from core.automation.automation import TriggerService
    from core.automation.cron import (
        CronOccurrence,
        CronService,
        validate_cron_jobs_data,
        validate_cron_jobs_file,
    )
    from core.automation.goals import GoalService
    from core.automation.learning import (
        LaterChange,
        LearningChange,
        LearningChanges,
        LearningError,
        LearningRunActiveError,
        LearningSummary,
        LearningUndoConflictError,
        LearningUndoError,
        LearningUndoFailedError,
        LearningUndoResult,
        RunLearningChanges,
    )
    from core.automation.librarian import (
        LibrarianBusyError,
        LibrarianError,
        LibrarianService,
        LibrarianUnavailableError,
        validate_librarian_state_file,
    )
    from core.automation.references import AutomationReference, AutomationReferences
    from core.automation.reflection import (
        REFLECTION_COUNTERS_META_KEY,
        REFLECTION_TOOL_RESTRICTION,
        ReflectionResult,
        ReflectionService,
    )


_EXPORT_MODULES = {
    "AutoResumeCoordinator": "core.automation.auto_resume",
    "AutoResumePlan": "core.automation.auto_resume",
    "AutomationReference": "core.automation.references",
    "AutomationReferences": "core.automation.references",
    "CronOccurrence": "core.automation.cron",
    "CronPreview": "core.automation._cron_projection",
    "CronProjection": "core.automation._cron_projection",
    "CronService": "core.automation.cron",
    "GoalService": "core.automation.goals",
    "LaterChange": "core.automation.learning",
    "LearningChange": "core.automation.learning",
    "LearningChanges": "core.automation.learning",
    "LearningError": "core.automation.learning",
    "LearningRunActiveError": "core.automation.learning",
    "LearningSummary": "core.automation.learning",
    "LearningUndoConflictError": "core.automation.learning",
    "LearningUndoError": "core.automation.learning",
    "LearningUndoFailedError": "core.automation.learning",
    "LearningUndoResult": "core.automation.learning",
    "LibrarianBusyError": "core.automation.librarian",
    "LibrarianError": "core.automation.librarian",
    "LibrarianService": "core.automation.librarian",
    "LibrarianUnavailableError": "core.automation.librarian",
    "REFLECTION_COUNTERS_META_KEY": "core.automation.reflection",
    "REFLECTION_TOOL_RESTRICTION": "core.automation.reflection",
    "ReflectionResult": "core.automation.reflection",
    "ReflectionService": "core.automation.reflection",
    "RunLearningChanges": "core.automation.learning",
    "TriggerService": "core.automation.automation",
    "validate_cron_jobs_data": "core.automation.cron",
    "validate_cron_jobs_file": "core.automation.cron",
    "validate_librarian_state_file": "core.automation.librarian",
}


def __getattr__(name: str) -> Any:
    module = _EXPORT_MODULES.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


__all__ = [
    "REFLECTION_COUNTERS_META_KEY",
    "REFLECTION_TOOL_RESTRICTION",
    "AutoResumeCoordinator",
    "AutoResumePlan",
    "AutomationReference",
    "AutomationReferences",
    "CronOccurrence",
    "CronPreview",
    "CronProjection",
    "LaterChange",
    "LearningChange",
    "LearningChanges",
    "LearningError",
    "LearningRunActiveError",
    "LearningSummary",
    "LearningUndoConflictError",
    "LearningUndoError",
    "LearningUndoFailedError",
    "LearningUndoResult",
    "RunLearningChanges",
    "CronService",
    "LibrarianBusyError",
    "LibrarianError",
    "LibrarianService",
    "LibrarianUnavailableError",
    "ReflectionResult",
    "ReflectionService",
    "TriggerService",
    "GoalService",
    "validate_cron_jobs_data",
    "validate_cron_jobs_file",
    "validate_librarian_state_file",
]
