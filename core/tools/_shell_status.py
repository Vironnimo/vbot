"""Recover background command statuses from persisted results and deliveries."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from core.tools.availability import BACKGROUND_TASKS_TOOL_NAME
from core.tools.model_names import BASH_TOOL_NAME
from core.utils.surrogates import replace_lone_surrogates

# The durable records the status fold reads: results of these Tools, and the
# delivered results of background commands, which start with this text.
COMMAND_STATUS_TOOL_NAMES = (BASH_TOOL_NAME, BACKGROUND_TASKS_TOOL_NAME)
COMMAND_STATUS_NOTE_MARKER = "The background command "
_DELIVERY_STATUS = re.compile(
    r"The background command (?P<command>cmd_[a-z0-9]+) \(.*\) "
    r"(?:exited with code (?P<code>-?\d+) after [^.]*\."
    r"|exited after [^;]*; its exit code is unknown\."
    r"|(?P<not_run>did not run:)"
    r"|(?P<stopped>was stopped) after [^:]*:)"
)


def background_command_statuses(records: Sequence[Any]) -> dict[str, str]:
    """Fold durable command results and deliveries into the statuses of background commands.

    Maps each command id to ``running``, ``completed`` (exit code 0),
    ``failed`` (another or an unknown exit code) or ``stopped``. Folding a later
    range of records onto an earlier fold equals folding both ranges at once.
    """
    statuses: dict[str, str] = {}
    for record in records:
        role = getattr(record, "role", None)
        content = getattr(record, "content", None)
        if not isinstance(content, str):
            continue
        if role == "tool" and getattr(record, "name", None) in COMMAND_STATUS_TOOL_NAMES:
            _fold_result(statuses, content)
        elif role == "note" and COMMAND_STATUS_NOTE_MARKER in content:
            _fold_delivery(statuses, content)
    return statuses


def _fold_delivery(statuses: dict[str, str], content: str) -> None:
    """Read framed deliveries, never headers a command printed in its output.

    Older bodies did not delimit source or output. After either field there
    is no reliable way to distinguish more deliveries from literal text, so
    the remainder cannot establish another status.
    """
    lines = iter(content.splitlines())
    in_delivery = False
    fence: str | None = None
    fence_ends_delivery = False
    for line in lines:
        if fence is not None:
            if line == fence:
                fence = None
                in_delivery = not fence_ends_delivery
            continue
        if in_delivery:
            if line in ("Output: (none)", "Command output: (none)"):
                in_delivery = False
            elif line in ("Command:", "Command output:"):
                opener = next(lines, "")
                if re.fullmatch(r"`{3,}", opener) is None:
                    return
                fence = opener
                fence_ends_delivery = line == "Command output:"
            elif line == "Output:" or line.startswith("Command:"):
                return
            continue
        match = _DELIVERY_STATUS.match(line)
        if match is not None:
            statuses[match["command"]] = _delivered_status(match)
            in_delivery = not bool(match["not_run"])


def _delivered_status(match: re.Match[str]) -> str:
    if match["stopped"]:
        return "stopped"
    return "completed" if match["code"] == "0" else "failed"


def _fold_result(statuses: dict[str, str], content: str) -> None:
    """A result that names a background command: running, or the end it showed."""
    # Most shell Results were never handed off. Skip their output without
    # excluding an imported document with a Unicode-escaped JSON key.
    if "command_id" not in content and "\\u" not in content:
        return
    try:
        envelope = json.loads(content)
    except ValueError, RecursionError:
        return
    data = envelope.get("data") if isinstance(envelope, dict) and envelope.get("ok") else None
    if not isinstance(data, dict):
        return
    command_id = data.get("command_id")
    if not isinstance(command_id, str) or not command_id:
        return
    # An escape in stored JSON can decode to a lone surrogate.
    command_id = replace_lone_surrogates(command_id)
    status = data.get("status")
    if status == "running":
        # A result taken before the end never overrides the end.
        statuses.setdefault(command_id, "running")
    elif status == "stopped":
        statuses[command_id] = "stopped"
    elif status == "not_run":
        statuses[command_id] = "failed"
    elif status == "exited":
        statuses[command_id] = "completed" if data.get("exit_code") == 0 else "failed"
