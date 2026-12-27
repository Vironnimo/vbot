"""Sub-Agent scope and status projection for background tasks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from core.sessions import SessionAddress
from core.tools._shell_results import stop_call
from core.tools.command_manager import CommandReport
from core.tools.tools import JsonObject

if TYPE_CHECKING:
    # Imported for annotations only: ``core.subagents`` imports the Tool package.
    from core.subagents import SubAgentState


# Sub-Agent statuses whose answers are still to come.
_WORKING = frozenset({"working", "queued"})
_UNFINISHED_RUN_STATUSES = frozenset({"cancelled", "interrupted", "failed"})
_LIST_RESUME_NOTE = (
    "An idle Sub-Agent whose last turn stopped unfinished keeps its Session history; "
    "send it a message with subagent action send to continue."
)
_LIST_FAILED_NOTE = (
    "After a failed turn, a message fails again while the cause of the failure lasts."
)


@dataclass(frozen=True)
class _Tree:
    """The caller's complete Sub-Agent tree and its background command scopes."""

    subagents: Sequence[SubAgentState]
    # Each Session with the id of the Sub-Agent working in it; the caller's own is None.
    sessions: Mapping[SessionAddress, str | None]
    ssh_host: str | None = None
    ssh_allowed: bool = False

    def permits(self, report: CommandReport) -> bool:
        return report.ssh_host == self.ssh_host and (self.ssh_host is None or self.ssh_allowed)

    def subagent(self, subagent_id: str) -> SubAgentState | None:
        return next((item for item in self.subagents if item.id == subagent_id), None)

    def working_in(self, session_id: str) -> SubAgentState | None:
        """The one Sub-Agent below the caller working in *session_id*."""
        matches = [item for item in self.subagents if item.session.session_id == session_id]
        return matches[0] if len(matches) == 1 else None


def _subagent_identity(subagent: SubAgentState) -> JsonObject:
    data: JsonObject = {
        "id": subagent.id,
        "type": "subagent",
        "agent_id": subagent.agent_id,
        "session_id": subagent.session.session_id,
    }
    if subagent.session.project_id is not None:
        data["project_id"] = subagent.session.project_id
    return data


def _subagent_fields(
    subagent: SubAgentState, *, local_files: bool, with_project: bool = False
) -> JsonObject:
    """One Sub-Agent in a list, or with its Project for its status."""
    data: JsonObject = {
        "id": subagent.id,
        "type": "subagent",
        "title": subagent.title,
        "agent_id": subagent.agent_id,
        "session_id": subagent.session.session_id,
    }
    if with_project and subagent.session.project_id is not None:
        data["project_id"] = subagent.session.project_id
    if subagent.parent_id is not None:
        data["parent_id"] = subagent.parent_id
    data["status"] = subagent.status
    if (last_turn := _unfinished_last_turn(subagent)) is not None:
        data["last_turn"] = last_turn
    if subagent.reply_target == "user":
        data["reply_to"] = "user"
    if subagent.status == "working":
        if subagent.waiting_for_resume_upload:
            data["waiting_for"] = "initial upload after restart"
        if subagent.last_tool is not None:
            data["last_tool"] = subagent.last_tool
    if local_files and subagent.activity_file is not None:
        data["activity_file"] = subagent.activity_file
    return data


def _is_user_cancelled(subagent: SubAgentState) -> bool:
    return subagent.last_run_status == "cancelled" and subagent.last_run_reason == "user"


def _is_resumable_unfinished(subagent: SubAgentState) -> bool:
    """A direct, Parent-addressed idle Sub-Agent whose last turn stopped without user cancel."""
    return (
        subagent.parent_id is None
        and subagent.status == "idle"
        and subagent.reply_target != "user"
        and subagent.last_run_status in _UNFINISHED_RUN_STATUSES
        and not _is_user_cancelled(subagent)
    )


def _unfinished_last_turn(subagent: SubAgentState) -> str | None:
    """Short label for an idle Sub-Agent whose last turn ended unfinished; None otherwise."""
    if subagent.status != "idle" or subagent.last_run_status not in _UNFINISHED_RUN_STATUSES:
        return None
    status, reason = subagent.last_run_status, subagent.last_run_reason
    if status == "cancelled":
        if reason == "shutdown":
            return "stopped (vBot shut down)"
        if reason == "user":
            return "cancelled by user"
        if reason == "parent_agent":
            return "stopped by you" if subagent.parent_id is None else "stopped by parent"
        return "cancelled"
    if status == "interrupted":
        if reason == "process_restart":
            return "stopped (vBot restarted)"
        return "interrupted"
    return "failed"


def _unfinished_turn_clause(subagent: SubAgentState) -> str | None:
    """Sentence clause explaining why an idle Sub-Agent's last turn ended unfinished."""
    if subagent.status != "idle" or subagent.last_run_status not in _UNFINISHED_RUN_STATUSES:
        return None
    status, reason = subagent.last_run_status, subagent.last_run_reason
    if status == "cancelled":
        if reason == "shutdown":
            return "its last turn stopped before it was complete because vBot shut down."
        if reason == "user":
            return "the user stopped its last turn before it was complete."
        if reason == "parent_agent":
            if subagent.parent_id is None:
                return "you stopped its last turn before it was complete."
            return "its Parent stopped its last turn before it was complete."
        return "its last turn was cancelled before it was complete."
    if status == "interrupted":
        if reason == "process_restart":
            return "its last turn stopped before it was complete because vBot restarted."
        if reason == "network":
            return (
                "its last turn stopped before it was complete because the connection to the "
                "Model provider failed."
            )
        if reason == "timeout":
            return (
                "its last turn stopped before it was complete because the Model provider "
                "stopped responding."
            )
        if reason == "provider":
            return (
                "its last turn stopped before it was complete because the Model provider "
                "returned an error."
            )
        return "its last turn was interrupted before it was complete."
    return "its last turn failed."


def _subagent_next(subagent: SubAgentState, *, can_send: bool) -> str:
    """What the caller can do about the Sub-Agent now; *can_send*: it can call ``subagent``."""
    if subagent.reply_target == "user":
        return (
            "Its final answers currently go to the user. "
            + (
                "Send it a message with subagent to receive its next answer. "
                if can_send and subagent.parent_id is None
                else ""
            )
            + f"To stop it, call {stop_call(subagent.id)}."
        )
    parent_id = subagent.parent_id
    if subagent.status in _WORKING:
        stop = f"To stop it, call {stop_call(subagent.id)}."
        if parent_id is None:
            return (
                "The Sub-Agent is working; its answer arrives as a new message when its turn "
                f"ends, so do not poll for it. {stop}"
            )
        return (
            f"The Sub-Agent is working for your Sub-Agent {parent_id}, which receives its "
            f"answer. {stop}"
        )
    if (unfinished := _unfinished_turn_clause(subagent)) is not None:
        if parent_id is not None:
            return (
                f"The Sub-Agent is idle: {unfinished} Its Session keeps its history; "
                f"only your Sub-Agent {parent_id} can send it messages."
            )
        if not can_send or _is_user_cancelled(subagent):
            return f"The Sub-Agent is idle: {unfinished} Its Session keeps its history."
        if subagent.last_run_status == "failed":
            return (
                f"The Sub-Agent is idle: {unfinished} Its Session keeps its history; a message "
                "with subagent action send continues it, but fails again while the cause lasts."
            )
        return (
            f"The Sub-Agent is idle: {unfinished} Its Session keeps its history; "
            "send it a message with subagent action send to continue."
        )
    if parent_id is None:
        if not can_send:
            return "The Sub-Agent is idle."
        return (
            "The Sub-Agent is idle. To give it more work, send it a message with subagent "
            "action send."
        )
    return f"The Sub-Agent is idle; only your Sub-Agent {parent_id} can send it messages."
