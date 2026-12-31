"""Statistics report sections computed from the aggregate tier and small fact queries.

Each section module builds one JSON section of ``statistics.report`` from a
:class:`ReportContext`: the reconciled index connection, the hour-aligned
window with its calendar zone, and the listed Sessions.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable

from core.statistics._sections import (
    activity,
    diagnostics,
    extensions,
    overview,
    runs,
    skills,
    tools,
    usage,
)
from core.statistics._sections.common import JsonObject, LiveSession, ReportContext
from core.statistics._sections.usage import UsageDetail
from core.statistics._sections.window import ReportWindow, StatisticsWindowBoundsError, zone_for

_BUILDERS: dict[str, Callable[[ReportContext], JsonObject]] = {
    "overview": overview.build,
    "activity": activity.build,
    "usage": usage.build,
    "runs": runs.build,
    "tools": tools.build,
    "skills": skills.build,
    "extensions": extensions.build,
    "diagnostics": diagnostics.build,
}

SECTION_NAMES = tuple(_BUILDERS)


def build_sections(
    context: ReportContext,
    names: Iterable[str],
    *,
    usage_detail: UsageDetail = "full",
    sparse_usage_series: bool = False,
) -> JsonObject:
    """Build the named sections, in ``SECTION_NAMES`` order."""
    wanted = set(names)
    connection = context.connection
    bounds_error: StatisticsWindowBoundsError | None = None

    def wall_hour(instant: int) -> int:
        nonlocal bounds_error
        try:
            return context.calendar.wall_hour(instant)
        except StatisticsWindowBoundsError as error:
            # SQLite otherwise hides an unrepresentable local date behind
            # a generic callback failure, suggesting a damaged projection.
            bounds_error = error
            raise

    connection.create_function("stats_wall_hour", 1, wall_hour, deterministic=True)
    try:
        return {
            name: usage.build(context, detail=usage_detail, sparse_series=sparse_usage_series)
            if name == "usage"
            else build(context)
            for name, build in _BUILDERS.items()
            if name in wanted
        }
    except sqlite3.OperationalError as error:
        if bounds_error is not None:
            raise bounds_error from error
        raise
    finally:
        connection.create_function("stats_wall_hour", 1, None)


__all__ = [
    "SECTION_NAMES",
    "LiveSession",
    "ReportContext",
    "ReportWindow",
    "UsageDetail",
    "build_sections",
    "zone_for",
]
