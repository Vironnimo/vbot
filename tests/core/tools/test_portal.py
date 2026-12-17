"""The portal built-in Tool and its registry: what it opens, refuses, lists and closes."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from core.chat import ReplySurface
from core.permissions import BoundaryContext, PermissionBoundary, normalize_permission_rules
from core.sessions import SessionAddress
from core.tools.portal import PORTAL_TOOL_NAME, register_portal_tool
from core.tools.portal_registry import MAX_PORTALS_PER_SESSION, PortalRegistry
from core.tools.tools import ToolRegistry
from tests.core.tools.image_test_support import make_context
from tests.core.tools.tools_test_support import dispatch_as_executor

_VBOT_PORT = 22335


class _Listeners:
    """Stands in for the server's listeners: hands out ports and records closes."""

    own_ports = frozenset({_VBOT_PORT})

    def __init__(self) -> None:
        self.next_port = 41000
        self.opened: list[str] = []
        self.closed: list[str] = []

    async def open(self, portal_id: str, _target_port: int) -> int:
        self.opened.append(portal_id)
        self.next_port += 1
        return self.next_port

    def close(self, portal_id: str) -> None:
        self.closed.append(portal_id)


def _setup(probed: list[int] | None = None) -> tuple[ToolRegistry, PortalRegistry, _Listeners]:
    # Only port 5173 has an app listening.
    def probe(port: int) -> Any:
        if probed is not None:
            probed.append(port)
        return asyncio.sleep(0, result=port == 5173)

    portals = PortalRegistry(probe=probe)
    listeners = _Listeners()
    portals.attach(listeners)
    tools = ToolRegistry()
    register_portal_tool(tools, portals)
    return tools, portals, listeners


async def _call(
    tools: ToolRegistry, tmp_path: Path, arguments: dict[str, Any], **context: Any
) -> tuple[dict[str, Any], Any]:
    context.setdefault("result_payload_hook", lambda *_args: "res")
    tool_context = make_context(tmp_path, PORTAL_TOOL_NAME, **context)
    result = await dispatch_as_executor(tools, tool_context, arguments)
    return result, tool_context


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target", "page"),
    [
        ({"url": "http://localhost:5173/docs"}, "/docs"),
        ({"arguments": {"localUrl": "localhost:5173/docs"}}, "/docs"),
        (
            {"port": 5173, "path": "/docs?source=https://example.org"},
            "/docs?source=https://example.org",
        ),
        (
            {"url": "localhost:5173/docs?source=https://example.org"},
            "/docs?source=https://example.org",
        ),
        ({"url": "http://localhost:5173/search?q=1#top"}, "/search?q=1#top"),
        ({"path": "http://localhost:5173/#/dashboard"}, "/#/dashboard"),
        ({"url": "http://localhost:5173", "path": "docs"}, "/docs"),
        (
            {
                "url": "http://localhost:5173/docs",
                "address": "localhost:5173/docs",
                "target_port": "5173",
                "route": "docs",
            },
            "/docs",
        ),
    ],
)
async def test_open_shows_a_card_and_points_the_agent_at_it(
    tmp_path: Path, target: dict[str, Any], page: str
) -> None:
    tools, portals, _listeners = _setup()

    opened, context = await _call(tools, tmp_path, {"action": "open", **target, "title": "Docs"})
    again, _context = await _call(
        tools, tmp_path, {"action": "open", "port": 5173, "path": page, "title": "Another title"}
    )
    waiting, _context = await _call(tools, tmp_path, {"action": "open", "port": 3000})
    listed, _context = await _call(tools, tmp_path, {"action": "list", "path": "unused field"})

    [first, second] = portals.list(SessionAddress(None, context.agent_id, context.session_id))
    assert (first.target_port, first.path) == (5173, page)
    assert context.presentation_portal == {"id": first.id, "title": "Docs", "port": 5173}
    assert opened["data"]["content"] == (
        f"Opened portal {first.id} for localhost:5173. The user opens it from the card in the chat."
    )
    assert first.id in again["data"]["content"] and first.title in again["data"]["content"]
    assert waiting["data"]["content"].endswith(
        'Nothing answers on port 3000 yet; the card shows "waiting" until the app does.'
    )
    assert second.title == "localhost:3000" and second.listening is False
    first_row, second_row = listed["data"]["content"].splitlines()[1:]
    assert all(value in first_row for value in (first.id, first.title, page, "5173"))
    assert all(value in second_row for value in (second.id, second.title, "3000"))
    await portals.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "context", "code", "message"),
    [
        ({"action": "open", "port": _VBOT_PORT}, {}, "own_port", "Port 22335 is vBot itself"),
        ({"action": "open", "port": 5173}, {}, "listener_failed", None),
        ({"action": "open"}, {}, "invalid_arguments", "portal open needs port"),
        ({"action": "close", "id": "p00000000"}, {}, "portal_not_found", "No portal p00000000"),
        (
            {"action": "open", "port": 5173},
            {"result_payload_hook": None},
            "session_required",
            "Portals belong to a chat Session",
        ),
        (
            {"action": "open", "url": "http://localhost:5173/docs", "port": 3000},
            {},
            "invalid_arguments",
            None,
        ),
        (
            {"action": "open", "arguments": {"targetURL": "localhost:5173"}, "port": 3000},
            {},
            "invalid_arguments",
            None,
        ),
        (
            {"action": "open", "port": 3000, "target": {"port": 5173}},
            {},
            "invalid_arguments",
            None,
        ),
        (
            {"action": "open", "url": "http://localhost:5173/docs", "path": "/admin"},
            {},
            "invalid_arguments",
            None,
        ),
        (
            {"action": "open", "url": "http://localhost:5173/", "path": "/admin"},
            {},
            "invalid_arguments",
            None,
        ),
        (
            {
                "action": "open",
                "url": "http://localhost:5173/docs",
                "address": "http://localhost:5173/",
            },
            {},
            "invalid_arguments",
            None,
        ),
        (
            {
                "action": "open",
                "url": "http://localhost:5173/",
                "address": "http://localhost:5173/docs",
            },
            {},
            "invalid_arguments",
            None,
        ),
        (
            {"action": "open", "url": "http://localhost:5173", "address": "http://localhost:3000"},
            {},
            "invalid_arguments",
            None,
        ),
        ({"action": "open", "url": "https://localhost:5173/docs"}, {}, "invalid_arguments", None),
        ({"action": "open", "path": "https://localhost:5173/docs"}, {}, "invalid_arguments", None),
        (
            {"action": "open", "url": "http://user:password@localhost:5173/docs"},
            {},
            "invalid_arguments",
            None,
        ),
        (
            {"action": "open", "url": "http://user:password@elsewhere:3000"},
            {},
            "invalid_arguments",
            None,
        ),
        (
            {"action": "open", "url": "http://user:password@localhost:bad"},
            {},
            "invalid_arguments",
            None,
        ),
    ],
)
async def test_refused_calls_change_nothing_and_say_why(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: dict[str, Any],
    context: dict[str, Any],
    code: str,
    message: str | None,
) -> None:
    probed: list[int] = []
    tools, _portals, listeners = _setup(probed)
    if code == "listener_failed":
        monkeypatch.setattr(listeners, "open", AsyncMock(side_effect=OSError("bind")))

    result, _context = await _call(tools, tmp_path, arguments, **context)

    assert result["error"]["code"] == code
    assert "password" not in result["error"]["message"]
    if message is not None:
        assert message in result["error"]["message"]
        assert result["error"]["message"].startswith("Nothing was")
    assert listeners.next_port == 41000
    assert probed == []


@pytest.mark.asyncio
async def test_a_restricted_agent_opens_only_ports_its_web_rules_reach(tmp_path: Path) -> None:
    probed: list[int] = []
    tools, portals, listeners = _setup(probed)
    unrestricted, _context = await _call(tools, tmp_path, {"action": "open", "port": 5173})
    [portal_id] = [portal.id for portal in portals.list(SessionAddress(None, "agent", "session"))]

    def boundary(rules: dict[str, Any]) -> PermissionBoundary:
        return PermissionBoundary.build(
            normalize_permission_rules(rules),
            BoundaryContext(workdir=tmp_path, home=tmp_path, data_dir=tmp_path / "data"),
        )

    listed_only = boundary({"web": "listed", "allow": ["Web(example.com)"]})
    denied = boundary({"deny": ["Web(localhost)"]})
    allowed = boundary({"web": "listed", "allow": ["Web(localhost)"]})
    probed_before = list(probed)
    refusals = [
        (await _call(tools, tmp_path, {"action": "open", "port": port}, permissions=rules))[0]
        for port, rules in ((3000, listed_only), (5173, listed_only), (3000, denied))
    ]
    probed_after_refusals = list(probed)
    # A refusing boundary still lists and closes the Session's own Portals.
    listed, _context = await _call(tools, tmp_path, {"action": "list"}, permissions=denied)
    closed, _context = await _call(
        tools, tmp_path, {"action": "close", "id": portal_id}, permissions=denied
    )
    reached, _context = await _call(
        tools, tmp_path, {"action": "open", "port": 3000}, permissions=allowed
    )

    assert unrestricted["data"]["content"].startswith("Opened portal ")
    for refused in refusals:
        assert refused["error"]["code"] == "permission_denied"
        assert refused["error"]["message"].startswith("portal was not run: the permission rules")
    # Neither a listener nor a probe for a refused port.
    assert probed_after_refusals == probed_before and len(listeners.opened) == 2
    assert portal_id in listed["data"]["content"]
    assert closed["data"]["content"].startswith(f"Closed portal {portal_id}.")
    assert reached["data"]["content"].startswith("Opened portal ")
    await portals.aclose()


@pytest.mark.asyncio
async def test_portal_approval_is_exact_and_vbot_port_never_asks(tmp_path: Path) -> None:
    tools, portals, listeners = _setup()
    boundary = PermissionBoundary.build(
        normalize_permission_rules({"web": "listed"}),
        BoundaryContext(workdir=tmp_path, home=tmp_path, data_dir=tmp_path / "data"),
    )
    requests: list[Any] = []

    async def approve(
        _context: Any, _reason: str, requirements: Any, _arguments: Any, _cwd: Any
    ) -> bool:
        assert listeners.opened == []
        requests.append(requirements)
        return True

    async def refresh(_force: bool) -> tuple[PermissionBoundary, dict[str, Any]]:
        return boundary, {"computer_id": "server", "allowed_computer_ids": ["server"]}

    refused, _ = await _call(
        tools,
        tmp_path,
        {"action": "open", "port": _VBOT_PORT},
        permissions=boundary,
        approval_hook=approve,
        approval_refresh_hook=refresh,
    )
    assert refused["error"]["code"] == "own_port" and requests == []
    opened, _ = await _call(
        tools,
        tmp_path,
        {"action": "open", "port": 5173},
        permissions=boundary,
        approval_hook=approve,
        approval_refresh_hook=refresh,
    )
    assert opened["ok"] and len(requests) == 1
    assert requests[0][0].kind == "url" and ":5173/" in requests[0][0].target
    await portals.aclose()


@pytest.mark.asyncio
async def test_a_session_holds_a_bounded_number_of_portals_until_one_closes(
    tmp_path: Path,
) -> None:
    tools, portals, listeners = _setup()
    for port in range(3000, 3000 + MAX_PORTALS_PER_SESSION):
        await _call(tools, tmp_path, {"action": "open", "port": port})

    refused, _context = await _call(tools, tmp_path, {"action": "open", "port": 4000})
    first_id = refused["error"]["message"].split("(")[1].split(",")[0]
    closed, _context = await _call(tools, tmp_path, {"action": "close", "id": first_id})
    reopened, _context = await _call(tools, tmp_path, {"action": "open", "port": 4000})

    assert refused["error"]["code"] == "limit"
    assert closed["ok"] and first_id in closed["data"]["content"]
    assert listeners.closed == [first_id]
    assert reopened["data"]["content"].startswith("Opened portal ")
    await portals.aclose()


@pytest.mark.asyncio
async def test_listeners_leave_every_portals_app_port_free() -> None:
    _tools, portals, listeners = _setup()
    owner = SessionAddress(None, "coder", "current")
    # The next two ports suggested for the second listener are both app ports.
    first, _ = await portals.open(owner, target_port=41002, title="first", path="/")
    second, _ = await portals.open(owner, target_port=41003, title="second", path="/")

    assert not portals.is_own_port(first.target_port)
    assert not portals.is_own_port(second.target_port)
    assert listeners.closed == [second.id, second.id]
    await portals.aclose()


@pytest.mark.asyncio
async def test_a_forward_or_close_retires_an_outstanding_watch_probe() -> None:
    now = 0.0
    tick = asyncio.Event()
    probing = asyncio.Event()
    answer = asyncio.Event()
    calls: list[int] = []

    async def probe(port: int) -> bool:
        calls.append(port)
        if now:
            probing.set()
            await answer.wait()
        return False

    async def sleep(_delay: float) -> None:
        await tick.wait()
        tick.clear()

    portals = PortalRegistry(probe=probe, sleep=sleep, clock=lambda: now)
    portals.attach(_Listeners())
    owner = SessionAddress(None, "coder", "current")
    first, _ = await portals.open(owner, target_port=3000, title="first", path="/")
    second, _ = await portals.open(owner, target_port=4000, title="second", path="/")

    now = 12.0
    tick.set()
    await asyncio.wait_for(probing.wait(), 2)
    portals.report_listening(first.id, True)
    portals.close(second.id)
    answer.set()
    await asyncio.sleep(0)

    [remaining] = portals.list(owner)
    assert remaining.listening
    assert calls == [3000, 4000, 3000]
    await portals.aclose()


@pytest.mark.asyncio
async def test_archiving_sessions_closes_only_their_portals() -> None:
    portals = PortalRegistry(probe=lambda _port: asyncio.sleep(0, result=True))
    listeners = _Listeners()
    portals.attach(listeners)
    changed: list[SessionAddress] = []
    portals.subscribe(changed.append)
    archived = SessionAddress(None, "coder", "old")
    kept = SessionAddress("shop", "coder", "current")
    gone, _opened = await portals.open(archived, target_port=5173, title="t", path="/")
    stays, _opened = await portals.open(kept, target_port=5173, title="t", path="/")

    assert portals.close_sessions([archived]) == 1

    assert listeners.closed == [gone.id]
    assert portals.list(kept) == [stays]
    assert changed == [archived, kept, archived]
    await portals.aclose()
    assert listeners.closed == [gone.id, stays.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["caller", "archive", "detach", "shutdown"])
async def test_a_cancelled_open_leaves_no_listener_behind(reason: str) -> None:
    probing = asyncio.Event()

    async def probe(_port: int) -> bool:
        probing.set()
        await asyncio.Event().wait()
        return True

    portals = PortalRegistry(probe=probe)
    listeners = _Listeners()
    portals.attach(listeners)
    owner = SessionAddress(None, "coder", "current")
    opening = asyncio.ensure_future(portals.open(owner, target_port=5173, title="t", path="/"))
    await probing.wait()

    if reason == "caller":
        opening.cancel()
    elif reason == "archive":
        portals.close_sessions([owner])
    elif reason == "detach":
        portals.detach()
    else:
        await portals.aclose()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(opening, 2)

    assert listeners.closed == listeners.opened != []
    assert portals.list(owner) == []
    await portals.aclose()


@pytest.mark.asyncio
async def test_a_renamed_agents_portals_follow_its_sessions() -> None:
    portals = PortalRegistry(probe=lambda _port: asyncio.sleep(0, result=True))
    listeners = _Listeners()
    portals.attach(listeners)
    changed: list[SessionAddress] = []
    old = SessionAddress(None, "coder", "current")
    project = SessionAddress("shop", "coder", "current")
    moved, _opened = await portals.open(old, target_port=5173, title="t", path="/")
    stays, _opened = await portals.open(project, target_port=5173, title="t", path="/")
    portals.subscribe(changed.append)

    assert portals.transfer_agent_scope("coder", "researcher") == 1

    new = SessionAddress(None, "researcher", "current")
    # Same Portal (id, listener, credential), now listed and closed by the moved Session.
    assert portals.list(old) == []
    assert [(portal.id, portal.listen_port) for portal in portals.list(new)] == [
        (moved.id, moved.listen_port)
    ]
    assert portals.list(project) == [stays]
    assert changed == [old, new]
    assert listeners.closed == []
    await portals.aclose()


@pytest.mark.asyncio
async def test_a_user_outside_the_webui_learns_where_the_card_shows(tmp_path: Path) -> None:
    tools, portals, _listeners = _setup()
    surface = ReplySurface.channel(
        platform="telegram", platform_display_name="Telegram", channel_id="c"
    )

    result, _context = await _call(
        tools, tmp_path, {"action": "open", "port": 5173}, reply_surface=surface
    )

    assert result["data"]["content"].endswith(
        "The user is using Telegram, where the card does not show; they open the portal from "
        "this Session in the vBot app."
    )
    await portals.aclose()
