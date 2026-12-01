"""ChatGPT's opaque sticky-routing token for one Run, conversation and account."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

TURN_STATE_HEADER = "x-codex-turn-state"


@dataclass
class CodexTurnState:
    owner: tuple[str, str]
    value: str | None = field(default=None, repr=False)

    def capture(self, headers: Iterable[tuple[str, object]]) -> None:
        """Keep the first usable token from HTTP headers or their JSON representation."""
        if self.value is not None:
            return
        for name, value in headers:
            if name.lower() != TURN_STATE_HEADER:
                continue
            if isinstance(value, list) and value:
                value = value[0]
            if (
                isinstance(value, str)
                and value
                and value.isascii()
                and value.isprintable()
                and value.strip() == value
            ):
                self.value = value
                return
