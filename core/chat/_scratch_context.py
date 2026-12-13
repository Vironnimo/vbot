"""Scratch folder announcements and the notes Compaction keeps verbatim."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import replace
from typing import TYPE_CHECKING

from core.chat._message_history import effective_compaction_messages
from core.chat.messages import ChatMessage
from core.runs import RunKind
from core.sessions import SESSION_GOAL_NOTE_PREFIX

if TYPE_CHECKING:
    from core.tools.scratch_areas import ScratchFolder

SCRATCH_ANNOUNCED_META_KEY = "scratch_announced"
_FILE_TOOLS = frozenset({"bash", "terminal", "write", "edit", "apply_patch"})
SCRATCH_RUN_KINDS = frozenset(
    {
        RunKind.USER,
        RunKind.SESSION_MESSAGE,
        RunKind.CHANNEL,
        RunKind.CRON,
        RunKind.CALENDAR,
        RunKind.SUBAGENT,
        RunKind.SYSTEM,
    }
)


def uses_scratch(run_kind: RunKind, tool_names: Collection[str]) -> bool:
    return run_kind in SCRATCH_RUN_KINDS and not _FILE_TOOLS.isdisjoint(tool_names)


def history_for_scratch_announcement(
    messages: list[ChatMessage], current_note_id: object
) -> list[ChatMessage] | None:
    """Return the Model's projected history when it needs a new folder announcement."""
    effective = effective_compaction_messages(messages)
    if current_note_id is not None and any(
        message.role == "note" and message.id == current_note_id for message in effective
    ):
        return None
    return effective


def scratch_note(folder: ScratchFolder) -> ChatMessage:
    return ChatMessage.note(
        f"Your Scratch folder is {folder.own.as_posix()}. "
        "Use it for temporary files such as helper scripts, downloads and intermediate "
        "results, unless the user requests another location. Save deliverables in the "
        "working directory or the location requested by the user.\n\n"
        "When testing with sample data, keep existing inputs intact. "
        "Create the sample files in Scratch.\n\n"
        "Within Scratch, write only in your own folder; you can read the others. "
        "When delegating, pass input paths and let each Sub-Agent use its own Scratch "
        "folder for intermediate files."
    )


def preserve_notes(
    checkpoint: ChatMessage,
    session_messages: list[ChatMessage],
    note_ids: Collection[object],
    *,
    run_id: str | None,
) -> ChatMessage:
    """Keep the named notes verbatim, including across mid-Run Compaction.

    Keep the current Run's Model switches as well: successive switches can
    inherit the direct inputs announced by the preceding one.
    """
    if checkpoint.projection is None:
        return checkpoint
    projected = {entry.get("id") for entry in checkpoint.projection}
    kept = [
        message.to_dict()
        for message in effective_compaction_messages(session_messages)
        if message.role == "note"
        and message.id not in projected
        and (
            message.id in note_ids
            or (
                run_id is not None
                and message.run_id == run_id
                and message.model_fallback is not None
            )
        )
    ]
    if not kept:
        return checkpoint
    # Keep the mandatory summary first and the retained Tool cycles intact.
    return replace(
        checkpoint,
        projection=[checkpoint.projection[0], *kept, *checkpoint.projection[1:]],
    )


def latest_goal_note_id(session_messages: list[ChatMessage]) -> str | None:
    """The id of the newest note that set the Session goal, if it is still visible."""
    for message in reversed(effective_compaction_messages(session_messages)):
        if (
            message.role == "note"
            and isinstance(message.content, str)
            and (
                (message.goal_event is not None and message.goal_event.event == "set")
                or message.content.startswith(SESSION_GOAL_NOTE_PREFIX)
            )
        ):
            return message.id
    return None
