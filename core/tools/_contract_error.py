"""The refusal type of Tool contracts, apart so argument repair can raise it.

``core.tools.contracts`` exports it; import it from there.
"""

from __future__ import annotations

from typing import Any

from core.tools.model_names import model_tool_name
from core.utils.json_text import conflicting_values_message


class ToolContractError(ValueError):
    """A Tool definition or call violates its contract; nothing was run or changed.

    It is the one refusal type of a Tool call. Dispatch reports it as
    ``invalid_arguments``, whether argument repair, schema validation or the
    handler raised it. A handler raises it only before the call has any effect:
    every other exception escaping a handler reports that the call failed while
    running, with its effects unknown. Registration raises it for an invalid
    definition.
    """

    @classmethod
    def conflicting_values(
        cls,
        field: str,
        first: tuple[str, Any],
        second: tuple[str, Any],
        *,
        tool_name: str | None = None,
    ) -> ToolContractError:
        """Name both supplied instructions so the caller can choose one."""
        prefix = f"{model_tool_name(tool_name)} was not run: " if tool_name else "Nothing was run. "
        return cls(prefix + conflicting_values_message(field, first, second))


__all__ = ["ToolContractError"]
