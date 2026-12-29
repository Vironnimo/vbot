"""Live Extension Tool catalogs and management operations."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.extensions.operations import ExtensionOperations
from core.tools import _tool_catalog
from core.tools.availability import ToolAccess, resolve_tool_access
from core.tools.tools import ToolRegistry, tool_success


def declaration(name, handler=None):
    return {
        "name": name,
        "description": "test-owned-description",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        "handler": handler or (lambda context, arguments: tool_success({})),
    }


def test_catalog_replacement_is_atomic_and_owned_per_catalog():
    registry = ToolRegistry()
    builtin = registry.register(**declaration("builtin"))
    operations = ExtensionOperations("example")
    operations.bind(registry)
    operations.replace_tools("server", [declaration("first")])

    operations.replace_tools("server", [declaration("second")])

    # Replacing one catalog leaves every other owner's Tools in place.
    assert [tool.name for tool in registry.list_tools()] == ["builtin", "second"]
    assert registry.get("builtin") is builtin
    previous = registry.get("second")
    # An invalid replacement keeps the entire previous catalog.
    with pytest.raises(ValueError):
        operations.replace_tools("server", [declaration("third"), declaration("bad-name")])
    # Another catalog cannot take over a name this one owns.
    with pytest.raises(ValueError):
        operations.replace_tools("other", [declaration("second")])
    assert registry.list_tools() == [builtin, previous]

    def staged_during_retirement():
        yield declaration("late")
        # Suspend publication at the same boundary as a synchronous worker
        # whose owner is disabled while it is collecting declarations.
        operations.retire()

    # A retired Extension cannot republish; its catalogs are gone.
    with pytest.raises(RuntimeError):
        operations.replace_tools("server", staged_during_retirement())
    with pytest.raises(RuntimeError):
        operations.replace_tools("server", [declaration("late")])
    assert operations.tool_names == ()
    assert registry.list_tools() == [builtin]

    # Synchronous registry listeners see the current ownership even inside
    # replace_tools and can retire the owner without leaving a Tool behind.
    fresh = ExtensionOperations("example")
    fresh.bind(registry)
    fresh.replace_tools("server", [declaration("old")])
    fresh.replace_tools("other", [declaration("companion")])
    changes = []
    registry.add_change_listener(
        lambda: changes.append((fresh.tool_names, tuple(t.name for t in registry.list_tools())))
    )
    registry.add_change_listener(fresh.retire)
    fresh.replace_tools("server", [declaration("replacement")])
    assert changes == [
        (("replacement", "companion"), ("builtin", "companion", "replacement")),
        ((), ("builtin",)),
    ]
    assert fresh.tool_names == ()
    assert registry.list_tools() == [builtin]


def test_live_catalog_cannot_restore_another_extensions_disabled_tool(monkeypatch):
    registry = ToolRegistry()
    static = registry.register(**declaration("static"), extension="other")
    operations = ExtensionOperations("example")
    operations.bind(registry)
    operations.replace_tools("server", [declaration("old")])
    replacing = threading.Event()
    disabling = threading.Event()
    retire = _tool_catalog.retire_tool_readiness

    def pause_after_snapshot(tool, replacement):
        if tool.name == "old":
            replacing.set()
            assert disabling.wait(5)
        retire(tool, replacement)

    monkeypatch.setattr(_tool_catalog, "retire_tool_readiness", pause_after_snapshot)
    with ThreadPoolExecutor(max_workers=1) as worker:
        publication = worker.submit(operations.replace_tools, "server", [declaration("new")])
        assert replacing.wait(5)
        # Live disable removes static Tools directly through the registry.
        disabling.set()
        registry.replace_owned_tools([static], ())
        publication.result()
    assert [tool.name for tool in registry.list_tools()] == ["new"]


def test_dynamic_hidden_catalog_tool_stays_registered_for_dispatch_ownership():
    registry = ToolRegistry()
    operations = ExtensionOperations("example")
    operations.bind(registry)
    private = declaration("private")
    private["catalog_visible"] = False

    operations.replace_tools("session", [private])

    assert operations.tool_names == ("private",)
    assert operations.catalog_visible_tool_names == ()
    assert registry.get("private").catalog_visible is False
    assert [tool.name for tool in registry.list_tools(include_catalog_hidden=False)] == []


def test_dynamic_followers_stay_with_their_owners_capability():
    registry = ToolRegistry()
    registry.register(**declaration("read"))
    registry.register(**declaration("other"), extension="other")
    operations = ExtensionOperations("example")
    operations.bind(registry)
    # The opt-in marker of earlier API versions withholds nothing.
    parent = {**declaration("parent"), "requires_opt_in": True}
    follower = {
        **declaration("child"),
        "activation": "follows",
        "activation_source": "parent",
    }
    # One live catalog can contain its parent and follower in either order.
    operations.replace_tools("connection", [follower, parent])
    policy = ToolAccess(mode="selected", allowed=("parent",))
    assert set(resolve_tool_access(policy, registry.list_tools(), "always").allowed_tools) == {
        "parent",
        "child",
    }
    assert registry.get("parent").legacy_opt_in
    previous = registry.list_tools()
    # Built-ins, foreign owners and absent parents cannot activate this Extension.
    for source in ("read", "other", "missing", ("parent", "read")):
        with pytest.raises(ValueError):
            operations.replace_tools(
                "connection", [parent, {**follower, "activation_source": source}]
            )
        assert registry.list_tools() == previous
    # A catalog cannot leave its followers dangling for another owner to claim.
    operations.replace_tools("companion", [{**follower, "name": "companion"}])
    with pytest.raises(ValueError):
        operations.replace_tools("connection", [])
    assert registry.get("parent").extension == "example"
    operations.replace_tools("companion", [])
    operations.replace_tools("connection", [])
    assert {tool.name for tool in registry.list_tools()} == {"read", "other"}


@pytest.mark.asyncio
async def test_management_validation_does_not_disclose_secret_values():
    operations = ExtensionOperations("example")
    called = []

    async def handler(arguments):
        called.append(arguments)
        return {}

    operations.register(
        "secret",
        "test-owned-description",
        {"type": "object", "properties": {"value": {"const": "expected"}}},
        handler,
        secret=True,
    )

    with pytest.raises(ValueError) as error:
        await operations.invoke("secret", {"value": "must-never-leak"})

    assert "must-never-leak" not in str(error.value)
    assert called == []


@pytest.mark.asyncio
async def test_management_handler_failure_leaves_its_catalog_usable():
    operations = ExtensionOperations("example")

    async def handler(arguments):
        if arguments.get("exit"):
            raise SystemExit(2)
        if arguments.get("cancel"):
            raise asyncio.CancelledError
        if arguments.get("malformed"):
            return {"nested": [object()]}
        return {"available": True}

    operations.register("status", "Status", {"type": "object"}, handler)
    with pytest.raises(RuntimeError) as error:
        await operations.invoke("status", {"exit": True})
    assert isinstance(error.value.__cause__, SystemExit)
    with pytest.raises(RuntimeError):
        await operations.invoke("status", {"cancel": True})
    with pytest.raises(TypeError):
        await operations.invoke("status", {"malformed": True})
    with pytest.raises(ValueError):
        operations.register("bad", "Bad", {"type": "object", "default": object()}, handler)
    assert [row["name"] for row in operations.describe()] == ["status"]
    assert await operations.invoke("status", {}) == {"available": True}
