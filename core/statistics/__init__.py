"""Incrementally indexed statistics aggregation over persisted Sessions."""

from __future__ import annotations

from core.statistics._period import StatisticsPeriodError
from core.statistics._sections.window import StatisticsWindowBoundsError
from core.statistics._sources import (
    AgentDirectory,
    ProjectDirectory,
    SessionSource,
)
from core.statistics.index import StatisticsIndex, StatisticsUnavailableError
from core.statistics.model_routes import ModelRouteUse
from core.statistics.report import RunActivity, RunActivityReport
from core.statistics.skills import SkillInventorySource, SkillUse, counts_as_skill_use
from core.statistics.statistics import REPORT_SECTIONS, StatisticsService

__all__ = [
    "REPORT_SECTIONS",
    "AgentDirectory",
    "ModelRouteUse",
    "ProjectDirectory",
    "RunActivity",
    "RunActivityReport",
    "SessionSource",
    "SkillInventorySource",
    "SkillUse",
    "StatisticsIndex",
    "StatisticsPeriodError",
    "StatisticsService",
    "StatisticsUnavailableError",
    "StatisticsWindowBoundsError",
    "counts_as_skill_use",
]
