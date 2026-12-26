"""Object wrappers, placeholders and corrected calls shared by calendar and cron."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from core.tools.contracts import ToolContractError

_TEMPLATE = re.compile(r"^\s*<[^<>]+>\s*$")


def _json_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            loaded = json.loads(value)
        except ValueError:
            return None
        return loaded if isinstance(loaded, dict) else None
    return None


class _Problems:
    """Refusals collected while a call is read, reported together with one corrected call."""

    def __init__(self, prefix: str, render: Callable[..., str]) -> None:
        self._prefix = prefix
        self._render = render
        self.texts: list[str] = []
        self.choice: tuple[str, list[dict[str, Any]]] | None = None
        self.overrides: dict[str, Any] = {}

    def add(self, text: str, **overrides: Any) -> None:
        """Refuse the call; ``overrides`` replace refused values in the corrected call."""
        self.texts.append(text)
        self.overrides.update(overrides)

    def choose(self, text: str, alternatives: list[dict[str, Any]]) -> None:
        """Refuse a call with several plausible readings; each alternative overrides fields."""
        if self.choice is None:
            self.choice = (text, alternatives)
        else:
            self.texts.append(text)

    def raise_if_any(self, arguments: Mapping[str, Any]) -> None:
        call = {**arguments, **self.overrides}
        if self.choice is not None:
            text, alternatives = self.choice
            calls = " or ".join(self._render(call, **overrides) for overrides in alternatives)
            raise ToolContractError(self._prefix + " ".join([*self.texts, text, calls]))
        if self.texts:
            texts = " ".join(self.texts)
            raise ToolContractError(f"{self._prefix}{texts} Send: {self._render(call)}")
