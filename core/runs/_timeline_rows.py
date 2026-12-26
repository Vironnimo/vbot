"""Row identities, snapshot invalidation and buffered deltas shared across the Run."""

from typing import Any

JsonObject = dict[str, Any]


class TimelineRows:
    """Allocate stable child slots across streaming, finalization and retries."""

    def __init__(self, run: JsonObject) -> None:
        self.run = run
        self.dirty: set[str] = set()
        self.counts: dict[str, int] = {}
        self.text_parts: dict[str, list[str]] = {}
        self.argument_parts: dict[str, list[str]] = {}

    def new_id(self, kind: str) -> str:
        count = self.counts.get(kind, 0)
        self.counts[kind] = count + 1
        return f"{self.run['id']}-{kind}-{count}"

    def join_parts(self, child: JsonObject) -> None:
        """Move a row's pending streamed text into it."""
        if parts := self.text_parts.pop(child["id"], None):
            child["content"] += "".join(parts)
        if parts := self.argument_parts.pop(child["id"], None):
            child["partialArgumentsText"] = (child.get("partialArgumentsText") or "") + "".join(
                parts
            )

    def recount_slots(self, kinds: tuple[str, ...]) -> None:
        for kind in kinds:
            # A dropped interleaved draft can leave gaps. Counting rows would
            # reuse an id still held by a later settled step.
            self.counts[kind] = 1 + max(
                (
                    int(item["id"].rsplit("-", 1)[1])
                    for item in self.run["items"]
                    if item["type"] == kind and not item.get("programmatic")
                ),
                default=-1,
            )

    def reset_attempt_slots(self) -> None:
        self.recount_slots(("reasoning", "assistant_output", "tool_call"))
        retained = {item["id"] for item in self.run["items"]}
        self.text_parts = {key: value for key, value in self.text_parts.items() if key in retained}
        self.argument_parts = {
            key: value for key, value in self.argument_parts.items() if key in retained
        }
