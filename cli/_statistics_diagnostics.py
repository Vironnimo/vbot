"""Render compaction, failure, Tool and Skill statistics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from cli._statistics_format import (
    _MISSING,
    Section,
    _dict_rows,
    _duration,
    _int,
    _join,
    _mapping,
    _number,
    _percent,
    _rows,
    _text,
    _window_lines,
)


def _format_compactions(section: Section, window: object) -> str:
    lines = ["compactions:", *_window_lines(window)]
    lines.append(f"total compactions: {_int(section.get('total_compactions'))}")
    lines.append(f"sessions with compactions: {_int(section.get('sessions_with_compactions'))}")
    lines.append(
        "compactions per compacted session: "
        f"average={_number(section.get('average_per_compacted_session'))} "
        f"p50={_number(section.get('p50_per_compacted_session'))} "
        f"p95={_number(section.get('p95_per_compacted_session'))} "
        f"max={_int(section.get('max_per_session'))}"
    )

    reclaim = section.get("reclaim")
    if isinstance(reclaim, dict):
        lines.append(
            "estimated reclaimed tokens: "
            f"observations={_int(reclaim.get('observations'))} "
            f"total={_int(reclaim.get('total_tokens'))} "
            f"average={_number(reclaim.get('average_tokens'))} "
            f"p50={_number(reclaim.get('p50_tokens'))} "
            f"p95={_number(reclaim.get('p95_tokens'))}"
        )

    lines.append("")
    lines.append("by strategy:")
    lines.extend(
        _rows(
            section.get("by_strategy"),
            lambda row: f"  {_text(row.get('strategy'))}: {_int(row.get('compactions'))}",
            "  no compactions recorded",
        )
    )

    lines.append("")
    lines.append("most compacted sessions:")
    lines.extend(
        _rows(
            section.get("top_sessions"),
            _compaction_session,
            "  no compacted sessions",
        )
    )
    return "\n".join(lines)


def _compaction_session(row: Section) -> str:
    count = _int(row.get("compactions"))
    observations = row.get("reclaim_observations")
    coverage = _int(observations) if observations is not None else _MISSING
    reclaimed = _int(row.get("estimated_reclaimed_tokens"))
    return (
        f"  {_text(row.get('agent_id'))} {_text(row.get('session_id'))}: "
        f"compactions={count} "
        f"estimated_reclaimed_tokens={_MISSING if coverage == 0 else reclaimed} "
        f"reclaim_observations={coverage}/{count} "
        f"last_compaction={_text(row.get('last_compaction'), missing=_MISSING)}"
    )


def _format_errors(section: Section, window: object) -> str:
    lines = ["errors:", *_window_lines(window)]
    lines.append(f"total errors: {_int(section.get('total'))}")
    lines.append(
        f"failed model requests: {_int(section.get('failed_attempts'))} "
        "(by failure class: vbot statistics failures)"
    )
    lines.append(
        "attribution: persisted Run errors; provider/model use the last preceding "
        "Assistant Model step (proxy); failed model requests are failed attempts in "
        "the usage ledger, retried ones included; Tool rejections are separate "
        "(vbot statistics tools)"
    )
    for key, title in (
        ("by_kind", "by kind"),
        ("by_provider", "by provider"),
        ("by_model", "by model"),
        ("by_agent", "by agent"),
    ):
        lines.append("")
        lines.append(f"{title}:")
        lines.extend(_count_lines(section.get(key)))

    lines.append("")
    zone = _mapping(window).get("timezone")
    lines.append(f"by local hour ({_text(zone)}):")
    lines.extend(
        _rows(
            [row for row in _dict_rows(section.get("by_hour")) if _int(row.get("count"))],
            lambda row: f"  {_int(row.get('hour')):02d}: {_int(row.get('count'))}",
            "  no errors recorded",
            limit=24,
        )
    )
    return "\n".join(lines)


def _format_failures(section: Section, window: object) -> str:
    lines = ["failures:", *_window_lines(window)]
    lines.append(f"failed model requests: {_int(section.get('total'))}")
    lines.append(
        "attribution: failed, cancelled and interrupted attempts in the usage ledger, "
        "retried ones included; a failed attempt counts under its failure class "
        "(unknown: recorded without one); time to failure runs from dispatch to the "
        "outcome (timed: attempts with a measured duration)"
    )
    lines.append("")
    lines.append("by class:")
    lines.extend(
        _rows(
            section.get("by_class"),
            lambda row: (
                f"  {_text(row.get('key'))}: {_int(row.get('count'))} "
                f"avg_time_to_failure={_duration(row.get('avg_duration_ms'))} "
                f"(timed={_int(row.get('duration_calls'))}) "
                f"http={_key_counts(row.get('http_statuses'))} "
                f"providers={_key_counts(row.get('providers'))} "
                f"models={_key_counts(row.get('models'))}"
            ),
            "  no failed model requests",
        )
    )
    lines.append("")
    lines.append("worst hours (UTC):")
    lines.extend(
        _rows(
            section.get("hours"),
            lambda row: (
                f"  {_text(row.get('hour_start'))}: failed={_int(row.get('failed'))} "
                f"of calls={_int(row.get('calls'))} "
                f"classes={_key_counts(row.get('classes'))} "
                f"models={_key_counts(row.get('models'))} "
                f"agents={_key_counts(row.get('agents'))}"
            ),
            "  no failed model requests",
        )
    )
    return "\n".join(lines)


def _key_counts(entries: object) -> str:
    """``key:count`` pairs of a ranked ``{key, count}`` list; ``-`` when empty."""

    parts = [f"{_text(row.get('key'))}:{_int(row.get('count'))}" for row in _dict_rows(entries)]
    return ",".join(parts) if parts else _MISSING


def _count_lines(entries: object) -> list[str]:
    return _rows(
        entries,
        lambda row: f"  {_text(row.get('key'))}: {_int(row.get('count'))}",
        "  no errors recorded",
    )


def _tool_outcomes(row: Section) -> str:
    calls = _int(row.get("calls"))
    accepted = _int(row.get("accepted"))
    rejected = _int(row.get("rejected"))
    return (
        f"calls={calls} accepted={accepted} unknown={calls - accepted - rejected} "
        f"rejected={rejected} ({_percent(row.get('rejection_rate'))})"
    )


def _format_tools(section: Section, window: object) -> str:
    lines = ["tools:", *_window_lines(window)]
    totals = _mapping(section.get("totals"))
    lines.append(
        f"calls: {_int(totals.get('calls'))} (accepted={_int(totals.get('accepted'))} "
        f"rejected={_int(totals.get('rejected'))} unknown={_int(totals.get('unknown'))}) "
        f"tools={_int(totals.get('tools'))} tool_time={_duration(totals.get('tool_ms'))}"
    )
    lines.append("latency: p50/p95 are approximate (from duration histograms)")
    lines.append("arguments: not read or included by Statistics")

    lines.append("")
    lines.append("tools:")
    lines.extend(
        _rows(
            section.get("tools"),
            lambda row: (
                f"  {_text(row.get('name'))}: {_tool_outcomes(row)} "
                f"p50={_duration(row.get('p50_ms'))} p95={_duration(row.get('p95_ms'))} "
                f"max={_duration(row.get('max_ms'))} total={_duration(row.get('total_ms'))} "
                f"time_share={_percent(row.get('time_share'))} "
                f"top_rejections={_codes(row.get('top_codes'))}"
            ),
            "  no tool calls recorded",
        )
    )

    lines.append("")
    lines.append("rejection codes:")
    lines.extend(
        _rows(
            section.get("rejection_codes"),
            lambda row: (
                f"  {_text(row.get('code'))}: {_int(row.get('count'))} "
                f"(tools: {_join(row.get('tools'))})"
            ),
            "  no rejections recorded",
        )
    )

    lines.append("")
    lines.append("by agent:")
    lines.extend(
        _rows(
            section.get("by_agent"),
            lambda row: (
                f"  {_text(row.get('agent_id'))}: calls={_int(row.get('calls'))} "
                f"rejected={_int(row.get('rejected'))} "
                f"tool_time={_duration(row.get('tool_ms'))}"
            ),
            "  no tool calls recorded",
        )
    )
    return "\n".join(lines)


def _codes(entries: object) -> str:
    rows = _dict_rows(entries)
    if not rows:
        return _MISSING
    return ",".join(f"{_text(row.get('code'))}:{_int(row.get('count'))}" for row in rows)


def _format_skills(section: Section, window: object) -> str:
    """Render evidence-backed Skill candidates separately from missing offer data."""

    lines = ["skills:", *_window_lines(window)]
    lines.append(f"total skills: {_int(section.get('total_skills'))}")
    lines.append(f"activated skills: {_int(section.get('used_skills'))}")
    lines.append(f"without offer conversion: {_int(section.get('offered_unactivated_skills'))}")
    lines.append(f"without offer data: {_int(section.get('skills_without_offer_data'))}")

    rows = _dict_rows(section.get("skills"))

    lines.append("")
    lines.append("without offer conversion:")
    lines.extend(_offered_unactivated_lines(rows))

    lines.append("")
    lines.append("without offer data:")
    lines.extend(_without_offer_data_lines(rows))

    lines.append("")
    lines.append("per skill:")
    lines.extend(_skill_usage_lines(rows))
    return "\n".join(lines)


def _offered_unactivated_lines(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    candidates = [
        row
        for row in rows
        if _int(row.get("offered_sessions")) > 0
        and _int(row.get("activated_offered_sessions")) == 0
    ]
    if not candidates:
        return ["  no evidence-backed candidates"]
    return [f"  {_text(row.get('name'))} [{_join(row.get('origins'))}]" for row in candidates]


def _without_offer_data_lines(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    missing = [row for row in rows if _int(row.get("offered_sessions")) == 0]
    if not missing:
        return ["  all skills have offer data"]
    return [f"  {_text(row.get('name'))} [{_join(row.get('origins'))}]" for row in missing]


def _skill_usage_lines(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """Per-Skill usage rows with conversion limited to observed offers."""

    if not rows:
        return ["  no skills recorded"]
    lines: list[str] = []
    for row in rows:
        lines.append(
            f"  {_text(row.get('name'))} [{_join(row.get('origins'))}]: "
            f"offered={_int(row.get('offered_sessions'))} "
            f"activated={_int(row.get('activated_sessions'))} "
            f"activated_after_offer={_int(row.get('activated_offered_sessions'))} "
            f"offer_conversion={_number(row.get('usage_rate'))} "
            f"last_activated={_text(row.get('last_activated'), missing=_MISSING)}"
        )
    return lines
