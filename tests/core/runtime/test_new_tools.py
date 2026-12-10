"""New Tools at startup: the first run after the update keeps earlier access unchanged."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.agents.agents import AgentStore
from core.database import write_bootstrap_marker
from core.projects.store import ProjectStore
from core.runtime._new_tools import attach_known_tools
from core.sessions import ChatSessionManager
from core.storage import StorageManager
from core.tools import ToolRegistry


def _runtime(tmp_path: Path) -> Any:
    templates = tmp_path / "templates"
    templates.mkdir()
    for filename in ("SOUL.md", "USER.md", "MEMORY.md"):
        (templates / filename).write_text(f"# {filename}\n", encoding="utf-8")
    data_dir = tmp_path / "instance"
    data_dir.mkdir()
    write_bootstrap_marker(data_dir)
    agents = AgentStore(
        data_dir,
        template_dir=templates,
        defaults_provider=dict,
        sessions=ChatSessionManager(data_dir),
    )
    return SimpleNamespace(
        _tools=ToolRegistry(),
        _agents=agents,
        _projects=ProjectStore(data_dir),
        _storage=StorageManager(data_dir),
        _new_tools_publisher=None,
    )


def _register(registry: ToolRegistry, name: str, *, legacy_opt_in: bool = False) -> None:
    registry.register(
        name,
        f"Run {name}.",
        {"type": "object", "properties": {}, "additionalProperties": False},
        lambda context, arguments: {"ok": True},
        legacy_opt_in=legacy_opt_in,
    )


@pytest.mark.parametrize(
    ("fresh_instance", "alpha_access"),
    [
        pytest.param(False, {"mode": "all", "denied": ["computer"]}, id="update"),
        pytest.param(True, {"mode": "all"}, id="fresh-instance"),
    ],
)
def test_first_run_keeps_all_mode_without_the_tools_that_needed_a_grant(
    tmp_path: Path, fresh_instance: bool, alpha_access: dict[str, Any]
) -> None:
    runtime = _runtime(tmp_path)
    runtime._agents.create("alpha", "Alpha", tool_access={"mode": "all"})
    runtime._agents.create("beta", "Beta", tool_access={"mode": "all", "granted": ["computer"]})
    runtime._projects.create("site", "Site", tmp_path)
    runtime._projects.set_override("site", "beta", "tool_access", {"mode": "all"})
    _register(runtime._tools, "read")
    _register(runtime._tools, "computer", legacy_opt_in=True)

    known = attach_known_tools(runtime, fresh_instance=fresh_instance)

    assert runtime._agents.get("alpha").tool_access.to_dict() == alpha_access
    assert runtime._agents.get("beta").tool_access.to_dict() == {
        "mode": "all",
        "granted": ["computer"],
    }
    override = runtime._projects.get("site").overrides["beta"]["tool_access"]
    assert override == ({"mode": "all"} if fresh_instance else alpha_access)
    # An Extension that registers its Tools later in this first run is
    # treated alike: known, not offered, earlier access kept.
    _register(runtime._tools, "weather", legacy_opt_in=True)
    assert known.pending(["read", "computer", "weather"]) == ()
    expected = dict(alpha_access)
    if not fresh_instance:
        expected["denied"] = ["computer", "weather"]
    assert runtime._agents.get("alpha").tool_access.to_dict() == expected
    known.flush()


def test_upgrade_preserves_telegram_denials_once_before_offering_the_tool(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    denied = {"mode": "all", "denied": ["channel_send"]}
    selected = {"mode": "selected", "allowed": ["channel_send"]}
    runtime._agents.create("denied", "Denied", tool_access=denied)
    runtime._agents.create("selected", "Selected", tool_access=selected)
    runtime._agents.create("all", "All", tool_access={"mode": "all"})
    runtime._projects.create("site", "Site", tmp_path)
    runtime._projects.set_override("site", "all", "tool_access", denied)
    runtime._storage.update_settings(
        lambda settings: settings.update({"defaults": {"agent": {"tool_access": denied}}})
    )
    path = runtime._storage.data_dir / "known_tools.json"
    path.write_text('{"format_version":1,"known":["channel_send"]}', encoding="utf-8")

    # An Agent can gain a Telegram Channel later, so the deny must already exist.
    known = attach_known_tools(runtime, fresh_instance=False)
    _register(runtime._tools, "telegram")

    assert known.pending(["telegram"]) == ("telegram",)
    assert runtime._agents.get("denied").tool_access.denied == ("channel_send", "telegram")
    assert runtime._agents.get("selected").tool_access.to_dict() == selected
    assert runtime._agents.get("all").tool_access.denied == ()
    # Project overrides and the starting access of new Agents keep the denial too.
    migrated = {"mode": "all", "denied": ["channel_send", "telegram"]}
    assert runtime._projects.get("site").overrides["all"]["tool_access"] == migrated
    assert runtime._storage.load_defaults()["agent"]["tool_access"] == migrated
    known.flush()

    # A subsequent decision can allow Telegram while channel_send stays denied.
    runtime._agents.update("denied", tool_access=denied)
    reopened = attach_known_tools(runtime, fresh_instance=False)
    assert runtime._agents.get("denied").tool_access.to_dict() == denied
    assert reopened.pending(["telegram"]) == ("telegram",)
    reopened.flush()


@pytest.mark.asyncio
async def test_registry_offers_tools_while_an_earlier_registration_is_being_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.tools import known_tools

    runtime = _runtime(tmp_path)
    path = runtime._storage.data_dir / "known_tools.json"
    path.write_text('{"format_version":1,"known":["read"]}', encoding="utf-8")
    known = attach_known_tools(runtime, fresh_instance=False)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    write = known_tools.write_json_document
    loop_thread = threading.get_ident()

    def held_write(*args: Any, **kwargs: Any) -> None:
        assert threading.get_ident() != loop_thread
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        write(*args, **kwargs)

    monkeypatch.setattr(known_tools, "write_json_document", held_write)
    try:
        _register(runtime._tools, "first")
        await asyncio.wait_for(entered.wait(), 2)
        _register(runtime._tools, "second")
        assert known.pending(["first", "second"]) == ("first", "second")
    finally:
        release.set()
        await known.aflush()
    reloaded = known_tools.KnownTools(path.parent, migrate=lambda _: None)
    assert reloaded.pending(["first", "second"]) == ("first", "second")
