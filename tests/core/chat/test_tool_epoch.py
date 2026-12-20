"""The prompt epoch's Tool knowledge: pin payloads, folded announcements and planned changes."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

import pytest

from core.chat import ChatMessage
from core.chat._step_outcomes import (
    TOOL_FINALIZATION_DISABLED_FAILURE_CODE,
    TOOL_ITERATION_LIMIT_FAILURE_CODE,
    _terminal_tool_failure,
)
from core.chat._tool_epoch import (
    LiveToolCatalog,
    ToolChange,
    ToolChangeKind,
    ToolEpochPin,
    ToolEpochView,
    called_tool_names,
    definition_source,
    render_tool_change,
    tool_change_from_note,
    without_other_epoch_tool_changes,
)
from core.chat.messages import ToolCall, ToolCallRejection
from core.chat.tool_dispatch import TOOL_REMOVED_ERROR_CODE
from core.providers.adapter import TERMINAL_OUTCOME_OUTPUT_TRUNCATED
from core.sessions import TOOL_CHANGE_NOTE_PREFIX
from core.tools import tool_failure, tool_success
from resources.extensions.mcp.extension import MCP_PARAMETERS

JsonObject = dict[str, Any]


def _definition(name: str, description: str = "Probe.", **properties: Any) -> JsonObject:
    return {
        "name": name,
        "description": description,
        "parameters": {"type": "object", "properties": properties},
    }


def _catalog(
    *offered: JsonObject,
    usable: tuple[str, ...] = (),
    announce_changes: Mapping[str, tuple[str, ...]] | None = None,
    on_demand: dict[str, str] | None = None,
) -> LiveToolCatalog:
    return LiveToolCatalog(
        usable=frozenset({*usable, *(str(definition["name"]) for definition in offered)}),
        offered=offered,
        sources={str(definition["name"]): definition_source(definition) for definition in offered},
        announce_changes=announce_changes or {},
        on_demand=on_demand or {},
    )


def _pin(*definitions: JsonObject) -> ToolEpochPin:
    return ToolEpochPin.start(_catalog(*definitions))


def _plan(view: ToolEpochView, catalog: LiveToolCatalog) -> list[Any]:
    return [
        (change.change, change.tool, change.listed, change.pinned) for change in view.plan(catalog)
    ]


def test_pin_payload_round_trips_and_an_unreadable_pin_counts_as_missing() -> None:
    # Neither the definitions nor their schemas list their keys alphabetically.
    pin = ToolEpochPin.start(
        _catalog(
            _definition("read"),
            _definition("write", zeta={"type": "string"}, alpha={}),
            _definition("zip"),
            _definition("fetch"),
            on_demand={"zip": "Pack files.", "fetch": "Fetch a page."},
        )
    )
    payload = pin.to_payload()
    # The Session store sorts the keys of the JSON objects it persists.
    stored = json.loads(json.dumps(payload, sort_keys=True))

    restored = ToolEpochPin.from_payload(stored)
    assert restored == pin
    assert restored is not None and json.dumps(restored.definitions) == json.dumps(pin.definitions)
    # On-demand Tools are pinned by name and summary only, as the System Prompt lists them.
    assert pin.names == ("read", "write")
    assert payload["on_demand"] == [["fetch", "Fetch a page."], ["zip", "Pack files."]]
    # A pin without On-demand Tools keeps the payload shape of earlier versions.
    assert "on_demand" not in _pin(_definition("read")).to_payload()
    older = _pin(_definition("mcp_reader"), _definition("unrelated"))
    before_groups = older.to_payload()
    before_groups.pop("tool_groups")
    assert ToolEpochPin.from_payload(before_groups) == older
    for broken in (
        {**payload, "on_demand": {"zip": "Pack files."}},
        {**payload, "on_demand": [["zip"]]},
        {**payload, "on_demand": [["", "Nameless."]]},
        {**payload, "on_demand": [["zip", None]]},
        # A Tool is either listed with its definition or loaded on demand.
        {**payload, "on_demand": [["read", "Read files."]]},
        {**payload, "on_demand": [["zip", "Pack."], ["zip", "Pack again."]]},
        None,
        {**payload, "v": 1},
        {**payload, "epoch": ""},
        {**payload, "definitions": [_definition("read")]},
        {**payload, "definitions": "[{"},
        {**payload, "definitions": json.dumps([_definition("read"), _definition("read")])},
        {**payload, "definitions": json.dumps([{"name": "read", "description": "Read."}])},
        {**payload, "sources": {"read": 1}},
    ):
        assert ToolEpochPin.from_payload(broken) is None


def test_plan_announces_additions_removals_and_schema_changes_once() -> None:
    kept, removed = _definition("kept"), _definition("removed")
    view = ToolEpochView(pin=_pin(kept, removed))
    added = _definition("added", path={"type": "string"})
    catalog = _catalog(
        _definition("kept", "New description."),
        added,
        # Usable but not offered (not ready or route-gated): nothing to announce.
        usable=("dormant",),
    )

    # A change the Tool does not name stays silent.
    assert _plan(view, catalog) == [
        ("removed", "removed", False, False),
        ("added", "added", False, False),
    ]

    view = view.with_changes(view.plan(catalog))
    assert _plan(view, catalog) == []
    assert view.allowed_names == ("kept", "added")
    assert view.removed_names == frozenset({"removed"})
    assert view.announced_names == ("added",)
    assert view.definitions() == [kept, added]
    assert view.request_tools() == [kept, removed]
    fallback = view.fallback_request_tools({})
    assert fallback == [kept, removed, added]

    # A changed Tool is pinned only when the pinned list shows its previous definition.
    changed = _definition("kept", count={"type": "integer"})
    reshaped = _definition("added", path={"type": "integer"})
    back = _catalog(
        changed,
        removed,
        reshaped,
        announce_changes={"kept": ("parameters",), "added": ("parameters",)},
    )
    assert _plan(view, back) == [
        ("changed", "kept", True, True),
        ("added", "removed", True, True),
        ("changed", "added", False, False),
    ]
    view = view.with_changes(view.plan(back))
    assert view.definitions() == [changed, removed, reshaped]
    # Pinned Tools keep their pinned bytes.
    assert view.request_tools() == [kept, removed]
    assert _plan(view, back) == []
    assert view.fallback_request_tools({}) == fallback
    gone = view.with_changes(view.plan(_catalog(changed, removed)))
    assert gone.removed_names == {"added"}
    assert gone.fallback_request_tools({}) == fallback


def test_fold_keeps_only_the_announcements_of_the_pinned_epoch() -> None:
    pin = _pin(_definition("kept"))
    current = ToolChange("added", "late", pin.epoch, source="s", definition=_definition("late"))
    other = ToolChange("added", "stale", "other-epoch", source="s", definition=_definition("stale"))
    messages = [
        ChatMessage.user("Hello"),
        ChatMessage.note(other.note_content()),
        ChatMessage.note(current.note_content()),
    ]

    view = ToolEpochView.fold(pin, messages)

    assert view.allowed_names == ("kept", "late")
    assert without_other_epoch_tool_changes(messages, pin.epoch) == [messages[0], messages[2]]


def test_a_pinned_tool_enabled_again_keeps_its_last_announced_definition() -> None:
    probe = _definition("probe", a={"type": "string"})
    view = ToolEpochView(pin=_pin(probe))
    changed = _definition("probe", b={"type": "integer"})
    announced = {"probe": ("parameters",)}
    view = view.with_changes(view.plan(_catalog(changed, announce_changes=announced)))
    view = view.with_changes(view.plan(_catalog(usable=())))
    assert view.removed_names == frozenset({"probe"})

    back = _catalog(changed, announce_changes=announced)
    assert _plan(view, back) == [("added", "probe", True, True)]
    view = view.with_changes(view.plan(back))
    assert view.definitions() == [changed]
    assert view.request_tools() == [probe]


@pytest.mark.parametrize(
    ("announce", "announced"),
    [
        ((), set()),
        (("description",), {"description"}),
        (("parameters",), {"limit", "added", "required"}),
        (("parameters.limit",), {"limit"}),
        (("parameters.text",), {"required"}),
    ],
    ids=["nothing", "description", "parameters", "one-parameter", "required"],
)
def test_a_tool_change_is_announced_only_for_the_parts_the_tool_names(
    announce: tuple[str, ...], announced: set[str]
) -> None:
    known = _definition(
        "probe",
        "Lists a and b.",
        limit={"type": "integer", "description": "Omit for 12 results."},
        text={"type": "string"},
    )
    view = ToolEpochView(pin=_pin(known))
    edits = {
        "description": lambda definition: definition.update(description="Lists a, b and c."),
        "limit": lambda definition: definition["parameters"]["properties"]["limit"].update(
            description="Omit for 7 results."
        ),
        "added": lambda definition: definition["parameters"]["properties"].update(
            count={"type": "integer"}
        ),
        "required": lambda definition: definition["parameters"].update(required=["text"]),
    }

    def changed(edit: Any) -> bool:
        current = copy.deepcopy(known)
        edit(current)
        catalog = _catalog(current, announce_changes={"probe": announce})
        return [change.change for change in view.plan(catalog)] == ["changed"]

    assert {part for part, edit in edits.items() if changed(edit)} == announced


def test_on_demand_tools_are_known_by_name_until_a_silent_load_records_the_definition() -> None:
    read, fetch = _definition("read"), _definition("fetch")
    search = _definition("search", query={"type": "string"})
    on_demand = {"search": "Search the web.", "fetch": "Fetch a page."}
    catalog = _catalog(read, search, fetch, on_demand=on_demand)
    view = ToolEpochView(pin=ToolEpochPin.start(catalog))

    # Callable before loading; dispatch has no definition the Model was given yet.
    assert view.allowed_names == ("read", "fetch", "search")
    assert view.loadable_names == ("fetch", "search")
    assert view.definitions() == [read]
    assert _plan(view, catalog) == []

    loads = view.loads(catalog)
    assert sorted(loads) == ["fetch", "search"]
    # A fallback lists every callable Tool, and a load changes nothing in that list.
    fallback_tools = view.fallback_request_tools(loads)
    assert fallback_tools == [read, fetch, search]
    note = ChatMessage.note(loads["search"].note_content())
    assert tool_change_from_note(note) == loads["search"]

    view = ToolEpochView.fold(view.pin, [note])
    assert view.loadable_names == ("fetch",)
    assert view.definitions() == [read, search]
    assert view.request_tools() == [read]
    assert view.fallback_request_tools(view.loads(catalog)) == fallback_tools
    assert _plan(view, catalog) == []

    # Removed and enabled again: the loaded Tool returns with its definition; the Tool known by
    # name only is announced for loading again.
    view = view.with_changes(view.plan(_catalog(read)))
    assert view.allowed_names == ("read",)
    assert _plan(view, catalog) == [
        ("on_demand", "fetch", False, False),
        ("added", "search", False, False),
    ]
    view = view.with_changes(view.plan(catalog))
    assert view.loadable_names == ("fetch",)
    assert view.request_tools() == [read]


def test_a_tool_enabled_mid_epoch_is_announced_for_loading_when_the_agent_loads_it_on_demand() -> (
    None
):
    read, loader = _definition("read"), _definition("load_tools")
    view = ToolEpochView(pin=ToolEpochPin.start(_catalog(read)))
    catalog = _catalog(
        read,
        _definition("search"),
        _definition("fetch"),
        loader,
        on_demand={"search": "Search the web", "fetch": ""},
    )

    changes = view.plan(catalog)

    # Enabling On-demand adds the loader ahead of the notes that name it.
    assert [(change.change, change.tool, change.definition) for change in changes] == [
        ("added", "load_tools", loader),
        ("on_demand", "search", None),
        ("on_demand", "fetch", None),
    ]
    restored = [
        tool_change_from_note(ChatMessage.note(change.note_content())) for change in changes
    ]
    assert restored == list(changes)
    view = view.with_changes(changes)
    assert view.loadable_names == ("search", "fetch")
    assert view.request_tools() == [read]
    assert _plan(view, catalog) == []
    # A removal of a Tool known by name only is announced like any other; load_tools stays
    # while a usable Tool is on demand.
    gone = _catalog(read, _definition("search"), loader, on_demand={"search": "Search."})
    assert _plan(view, gone) == [("removed", "fetch", False, False)]


def test_an_app_is_searchable_after_compaction_or_conversion_from_a_callable_tool() -> None:
    group, caller, loader = _definition("app"), _definition("call_tool"), _definition("load_tools")
    catalog = replace(
        _catalog(group, caller, loader, on_demand={"app": "Test app."}),
        tool_groups=frozenset({"app"}),
    )
    pinned = ToolEpochPin.start(catalog, keep=["app"])
    assert ToolEpochPin.from_payload(pinned.to_payload()) == pinned
    assert pinned.names == ("call_tool", "load_tools")
    assert pinned.tool_groups == {"app"}
    assert pinned.on_demand == (("app", "Test app."),)

    # The older pin listed the connection itself, and a fallback used to list it too.
    old = _pin(group, caller, loader)
    changes = ToolEpochView(pin=old).plan(catalog)
    assert len(changes) == 1 and changes[0].group and changes[0].definition is None
    view = ToolEpochView.fold(old, [ChatMessage.note(changes[0].note_content())])
    assert view.allowed_names == ("app", "call_tool", "load_tools")
    assert view.request_tools() == view.fallback_request_tools({}) == [caller, loader]
    assert view.loads(catalog) == {}
    assert view.plan(catalog) == ()
    revoked = view.with_changes(view.plan(_catalog(caller, loader)))
    assert "app" not in revoked.allowed_names
    assert revoked.request_tools() == [caller, loader]


def test_retired_group_notes_cannot_restore_a_wrapper_on_fallback() -> None:
    old = _pin(_definition("read"))
    legacy = {**_definition("mcp_legacy"), "parameters": MCP_PARAMETERS}
    kinds: tuple[ToolChangeKind, ...] = ("added", "loaded")
    for kind in kinds:
        change = ToolChange(change=kind, tool="mcp_legacy", epoch=old.epoch, definition=legacy)
        data = json.loads(change.note_content().removeprefix(TOOL_CHANGE_NOTE_PREFIX))
        del data["group"]
        note = ChatMessage.note(TOOL_CHANGE_NOTE_PREFIX + json.dumps(data))
        assert tool_change_from_note(note) is None
        assert without_other_epoch_tool_changes([note], old.epoch) == []
        assert ToolEpochView.fold(old, [note]).fallback_request_tools({}) == [_definition("read")]


def test_the_proxy_joins_an_epoch_once_a_tool_exists_that_the_pin_does_not_list() -> None:
    read = _definition("read")
    extra = _definition("extra")
    proxy = _definition("call_tool")
    view = ToolEpochView(pin=_pin(read))

    assert _plan(view, _catalog(read, proxy)) == []
    assert _plan(view, _catalog(read, _definition("load_tools"), proxy)) == [
        ("added", "call_tool", True, False),
        ("added", "load_tools", True, False),
    ]

    catalog = _catalog(read, extra, proxy)
    assert _plan(view, catalog) == [
        ("added", "call_tool", True, False),
        ("added", "extra", False, False),
    ]
    view = view.with_changes(view.plan(catalog))
    assert view.request_tools() == [read, proxy]
    assert "through call_tool" in render_tool_change(view.changes[-1])

    # Revoking all access also disables the proxy. The fallback keeps the
    # same list, without suddenly naming the revoked target.
    assert view.fallback_request_tools({}) == [read, proxy]
    revoked = view.with_changes(view.plan(_catalog()))
    assert not revoked.allowed_names
    assert revoked.fallback_request_tools({}) == [read, proxy]

    # If only the proxy is unavailable the fallback still needs a direct call.
    without = view.with_changes(view.plan(_catalog(read, extra)))
    assert without.removed_names == {"call_tool"}
    assert without.definitions() == [read, extra]
    assert without.request_tools() == [read, proxy]
    assert without.fallback_request_tools({}) == [read, proxy, extra]
    assert _plan(without, catalog)[0] == ("added", "call_tool", True, False)
    restored = without.with_changes(without.plan(catalog))
    assert restored.request_tools() == [read, proxy]
    assert restored.fallback_request_tools({}) == [read, proxy]
    assert "call_tool" in restored.allowed_names


def test_switching_on_demand_loading_mid_epoch_keeps_every_tool_the_model_knows() -> None:
    read, search = _definition("read"), _definition("search")
    loader = _definition("load_tools")
    view = ToolEpochView(
        pin=ToolEpochPin.start(_catalog(read, search, loader, on_demand={"search": "Search."}))
    )

    # Switched off: load_tools goes, the Tools known by name only arrive with their definition.
    off = _catalog(read, search)
    assert _plan(view, off) == [
        ("removed", "load_tools", False, False),
        ("added", "search", False, False),
    ]
    view = view.with_changes(view.plan(off))
    assert view.loadable_names == ()
    assert view.definitions() == [read, search]

    # Switched on again: the pinned load_tools returns, and Tools with a known definition stay
    # as they are.
    on = _catalog(read, search, loader, on_demand={"search": "Search."})
    assert _plan(view, on) == [("added", "load_tools", True, True)]


def test_a_new_epoch_keeps_listing_the_tools_kept_through_compaction() -> None:
    catalog = _catalog(
        _definition("read"),
        _definition("search"),
        _definition("fetch"),
        _definition("load_tools"),
        on_demand={"search": "Search.", "fetch": "Fetch."},
    )

    pin = ToolEpochPin.start(catalog, keep=frozenset({"search", "unknown"}))

    assert pin.names == ("read", "search", "load_tools")
    assert pin.on_demand == (("fetch", "Fetch."),)

    # Even when Compaction keeps every target, the loader stays pinned.
    pin = ToolEpochPin.start(catalog, keep=frozenset({"search", "fetch"}))

    assert pin.names == ("read", "search", "fetch", "load_tools")
    assert pin.on_demand == ()
    assert _plan(ToolEpochView(pin=pin), catalog) == []


def test_called_tool_names_counts_the_calls_of_the_current_agent_whose_tool_ran() -> None:
    rejection = ToolCallRejection(code="unknown_tool", message="Unknown Tool.", fingerprint="f")
    # The codes of the Results that dispatch and the Run write for calls that never ran.
    not_run = [
        "tool_not_found",
        "tool_not_allowed",
        TOOL_REMOVED_ERROR_CODE,
        TOOL_FINALIZATION_DISABLED_FAILURE_CODE,
        TOOL_ITERATION_LIMIT_FAILURE_CODE,
        _terminal_tool_failure(TERMINAL_OUTCOME_OUTPUT_TRUNCATED)[0],
        _terminal_tool_failure(None)[0],
    ]

    def calls(*names: str, rejected: str | None = None) -> ChatMessage:
        return ChatMessage.assistant(
            model="model",
            content="",
            tool_calls=[
                ToolCall(
                    id=f"call-{name}",
                    name=name,
                    rejection=rejection if name == rejected else None,
                )
                for name in names
            ],
        )

    def result(name: str, envelope: JsonObject) -> ChatMessage:
        return ChatMessage.tool(
            tool_call_id=f"call-{name}", name=name, content=json.dumps(envelope)
        )

    refused = [f"refused-{index}" for index in range(len(not_run))]
    messages = [
        calls("old"),
        ChatMessage.compaction_checkpoint(
            summary="Summary.", projection=[], compacted_token_count=0
        ),
        # The Agent that handed the Session over called this one.
        calls("previous"),
        result("previous", tool_success({})),
        ChatMessage.agent_takeover(from_address="coder", to_address="writer"),
        calls("search", "fetch", "edit", "pending", rejected="fetch"),
        result("search", tool_success({})),
        # Invalid arguments reached the Tool's contract: the Agent uses that Tool.
        result("edit", tool_failure("invalid_arguments", "Fix the arguments.")),
        ChatMessage.user("Next."),
        # The Provider reuses the successful search and edit ids in another turn.
        ChatMessage.assistant(
            model="model",
            content=None,
            tool_calls=[
                ToolCall(id="call-search", name="read"),
                ToolCall(id="call-edit", name="write"),
            ],
        ),
        replace(result("read", tool_success({})), tool_call_id="call-search"),
        replace(
            result("write", tool_failure("tool_not_allowed", "Not run.")), tool_call_id="call-edit"
        ),
        calls(*refused),
        *(
            result(name, tool_failure(code, "Not run."))
            for name, code in zip(refused, not_run, strict=True)
        ),
        replace(calls("child"), programmatic=True, parent_tool_call_id="call-pending"),
        replace(
            result("child", tool_success({})),
            programmatic=True,
            parent_tool_call_id="call-pending",
        ),
        # A script in a different batch used the same id as the later proxy.
        ChatMessage.assistant(
            model="model", content=None, tool_calls=[ToolCall(id="call-call_tool", name="python")]
        ),
        replace(calls("script_child"), programmatic=True, parent_tool_call_id="call-call_tool"),
        replace(result("python", tool_success({})), tool_call_id="call-call_tool"),
        replace(calls("early"), programmatic=True, parent_tool_call_id="call-call_tool"),
        calls("call_tool"),
        replace(calls("proxied"), programmatic=True, parent_tool_call_id="call-call_tool"),
        replace(
            result("proxied", tool_success({})),
            programmatic=True,
            parent_tool_call_id="call-call_tool",
        ),
    ]

    assert called_tool_names(messages) == frozenset(
        {"search", "edit", "read", "pending", "python", "call_tool", "early", "proxied"}
    )
