"""The configured calendar day at a Model-request boundary."""

from collections.abc import Callable, Sequence
from datetime import datetime

from core.chat.messages import ChatMessage
from core.utils.timestamps import named_timezone

_PREFIX = "Local date: "


def local_date_reminder(
    messages: Sequence[ChatMessage], *, timezone_name: Callable[[], str]
) -> str | None:
    """Plan a note when the latest date visible to the Model differs from today's."""
    today = datetime.now(named_timezone(timezone_name())).date()
    notice = f"{_PREFIX}{today.isoformat()}."
    for message in reversed(messages):
        if message.role == "compaction_checkpoint":
            # Earlier entries are visible only through this checkpoint's projection.
            for entry in reversed(message.projection or []):
                content = entry.get("content")
                if (
                    entry.get("role") == "note"
                    and isinstance(content, str)
                    and content.startswith(_PREFIX)
                ):
                    return None if content == notice else notice
            break
        if (
            message.role == "note"
            and isinstance(message.content, str)
            and message.content.startswith(_PREFIX)
        ):
            return None if message.content == notice else notice
    return notice
