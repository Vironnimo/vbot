"""Exact provenance for Model route ranking, independent of accounting attribution."""

from typing import Literal

from core.runs import UNATTENDED_RUN_KINDS, RunKind

type ChatOrigin = Literal[
    "user", "channel", "automation", "subagent", "extension", "system", "reflection"
]
OWN_CHAT_ORIGINS: tuple[ChatOrigin, ...] = ("user", "channel", "automation")


def classify_chat_origin(run_kind: str | None, *, subagent: bool, owned: bool) -> ChatOrigin | None:
    """Classify a request using facts of its own Run and Session generation."""
    if owned:
        return "extension"
    if subagent or run_kind == RunKind.SUBAGENT:
        return "subagent"
    if run_kind in (RunKind.CRON, RunKind.CALENDAR):
        return "automation"
    if run_kind == RunKind.CHANNEL:
        return "channel"
    if run_kind in UNATTENDED_RUN_KINDS:
        return "reflection"
    if run_kind == RunKind.SYSTEM:
        return "system"
    if run_kind in (RunKind.USER, RunKind.SESSION_MESSAGE, RunKind.LIVE):
        return "user"
    return None
