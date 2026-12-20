"""Classify the Tools and apps listed in the System Prompt for discovery.

An Agent's ``tool_loading`` setting controls ordinary Tools. An app is always
one discovery entry for its actions, never a callable Tool definition.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from core.tools._tool_definitions import first_sentence_summary, tool_summary
from core.tools.availability import TOOL_ACCESS_MODE_NONE, ToolAccess
from core.tools.edit import edit_tool_siblings
from core.tools.model_names import model_tool_name
from core.tools.tool_loading import (
    CALL_TOOL_NAME,
    DEFAULT_ALWAYS_LOADED_TOOLS,
    LOAD_TOOLS_TOOL_NAME,
    TOOL_TRANSPORT_NAMES,
)

# The System Prompt producer that lists the On-demand Tools by name and summary.
ON_DEMAND_TOOL_LIST_PRODUCER = "on_demand_tool_list"


@dataclass(frozen=True, slots=True)
class ToolListing:
    """A preview's routed Tool snapshot, including its discovery entries."""

    offered: tuple[dict[str, Any], ...]
    on_demand: Mapping[str, str]
    tool_groups: frozenset[str]

    @property
    def definitions(self) -> list[dict[str, Any]]:
        """All callable Tools, including ordinary On-demand Tools."""
        return [tool for tool in self.offered if tool["name"] not in self.tool_groups]

    @property
    def listed(self) -> list[dict[str, Any]]:
        """Only the Tool definitions sent with the prompt."""
        return [tool for tool in self.definitions if tool["name"] not in self.on_demand]


def loads_tools_on_demand(agent: Any) -> bool:
    """Whether *agent* loads ordinary Tools on demand.

    Only an Agent whose ``tool_loading`` switch is on does. A built-in Agent, an
    Agent with a fixed Tool set (``ToolAccess.fixed``) and an Agent whose Tool
    access is ``none`` never do, whatever their configuration says; an Agent
    without the setting (a temporary Agent) does not either.
    """

    tool_loading = getattr(agent, "tool_loading", None)
    if not isinstance(tool_loading, Mapping) or tool_loading.get("on_demand") is not True:
        return False
    if getattr(agent, "builtin", None) is not None:
        return False
    tool_access = getattr(agent, "tool_access", None)
    return not (
        isinstance(tool_access, ToolAccess)
        and (tool_access.fixed or tool_access.mode == TOOL_ACCESS_MODE_NONE)
    )


def always_loaded_tools(tool_loading: Mapping[str, Any] | None) -> frozenset[str]:
    """Return the Tools *tool_loading* keeps in the Tool list.

    The built-in set applies while ``always_loaded`` is absent. The file edit
    Tools count as one: naming one of them keeps all of them.
    """

    names: Iterable[str] = DEFAULT_ALWAYS_LOADED_TOOLS
    if isinstance(tool_loading, Mapping) and isinstance(tool_loading.get("always_loaded"), list):
        names = tool_loading["always_loaded"]
    selected = set(names)
    return frozenset({*selected, *edit_tool_siblings(selected)})


def tool_group_names(tools: Iterable[Any]) -> frozenset[str]:
    """Identify apps in a registry snapshot, independently of Tool access."""
    return frozenset(
        tool.name for tool in tools if getattr(tool, "catalog_refresh", None) is not None
    )


def is_retired_group_definition(name: str, parameters: Mapping[str, Any]) -> bool:
    """Identify the old connection wrapper in stored definitions predating app groups.

    A removed connection has no registration to consult. Match the historical
    protocol shape, so an unrelated Tool sharing the prefix keeps its pin.
    """
    if not name.startswith("mcp_"):
        return False
    match parameters:
        case {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {"enum": ["search", "describe", "call", "read", "cancel"]},
                "target": {"type": "string"},
                "targets": {"type": "array"},
                "arguments": {"type": "object"},
                "result_id": {"type": "string"},
            },
        }:
            return True
    return False


def on_demand_tools(
    agent: Any,
    tool_names: Iterable[str],
    *,
    session_tool_grants: Collection[str] = (),
    tool_groups: Collection[str] = (),
) -> frozenset[str]:
    """Return which of *tool_names* the Tool list of *agent* leaves to load on demand.

    *tool_names* already reflects policy. An app is listed only if present
    there, even when a caller passes all registered apps in *tool_groups*.
    An always-loaded selection or Session grant keeps ordinary Tools listed.
    """

    if not loads_tools_on_demand(agent):
        return frozenset(tool_groups).intersection(tool_names) if tool_groups else frozenset()
    kept = always_loaded_tools(agent.tool_loading)
    grants = set(session_tool_grants)
    return frozenset(
        name
        for name in tool_names
        if name in tool_groups
        or (name not in TOOL_TRANSPORT_NAMES and name not in kept and name not in grants)
    )


def on_demand_tool_entries(
    tools: Any,
    agent: Any,
    definitions: Iterable[Mapping[str, Any]],
    *,
    session_tool_grants: Collection[str] = (),
    tool_groups: Collection[str] | None = None,
) -> tuple[tuple[str, str], ...]:
    """Return ``(registry name, summary)`` for each of *definitions* left to load on demand.

    *definitions* are the Provider definitions of the Tools *agent* may use,
    after Definition Profiles and routing; :func:`on_demand_tools` decides which
    of them are on demand. A summary is the registered Tool's
    (:func:`~core.tools.tool_summary`, falling back to the first sentence of the
    definition's description when *tools* does not know the Tool). Apps only
    use an explicit summary, never their management description. Entries are
    sorted by Model-facing name, the order the System Prompt lists them in.
    """

    by_name = {
        definition["name"]: definition
        for definition in definitions
        if isinstance(definition.get("name"), str)
    }
    groups = tool_group_names(tools.list_tools()) if tool_groups is None else tool_groups
    entries: list[tuple[str, str]] = []
    for name in on_demand_tools(
        agent, by_name, session_tool_grants=session_tool_grants, tool_groups=groups
    ):
        description = str(by_name[name].get("description") or "")
        try:
            tool = tools.get(name)
        except Exception:  # noqa: BLE001 - a Tool the registry no longer knows
            tool = None
        if name in groups:
            summary = getattr(tool, "summary", None) or ""
        else:
            summary = (
                tool_summary(tool, description)
                if hasattr(tool, "summary")
                else first_sentence_summary(description)
            )
        entries.append((name, "" if summary == name else summary))
    return tuple(sorted(entries, key=lambda entry: (model_tool_name(entry[0]), entry[0])))


__all__ = [
    "CALL_TOOL_NAME",
    "LOAD_TOOLS_TOOL_NAME",
    "ON_DEMAND_TOOL_LIST_PRODUCER",
    "TOOL_TRANSPORT_NAMES",
    "ToolListing",
    "always_loaded_tools",
    "is_retired_group_definition",
    "loads_tools_on_demand",
    "on_demand_tool_entries",
    "on_demand_tools",
    "tool_group_names",
]
