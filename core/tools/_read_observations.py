"""Record only reads whose results passed delivery and permission checks."""

from __future__ import annotations

from dataclasses import dataclass, field

from core.tools import _programmatic_results as bridge
from core.tools._ssh_files import SshFile
from core.tools._tool_results import with_call_note
from core.tools.file_state import FileReadState
from core.tools.tools import JsonObject, ToolContext


@dataclass
class _RemoteObservation:
    # Publish remote bytes, worked paths and read authority together after the
    # post-read permission check. A refused result must not carry media bytes.
    resolved: SshFile | None = None
    stamp: bytes | None = None
    media: list[JsonObject] = field(default_factory=list)

    def publish(self, context: ToolContext, result: JsonObject, state: FileReadState) -> None:
        if self.resolved is None:
            return
        context.record_worked_paths(self.resolved)
        context.result_media.extend(self.media)
        if result.get("ok") and self.stamp is not None:
            state.record_tool_read(context, self.resolved, self.stamp)


def _checked(context: ToolContext, result: JsonObject) -> JsonObject:
    """Do not record read authority for text that Python cannot receive."""
    if context.programmatic and result.get("ok"):
        note = context.ignored_fields_note
        if not bridge.fits_response(with_call_note(result, note) if note else result):
            return bridge.result_too_large()
    return result
