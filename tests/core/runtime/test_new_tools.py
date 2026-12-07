"""New Tools at startup: the first run after the update keeps earlier access unchanged."""

from __future__ import annotations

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
