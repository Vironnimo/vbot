"""App access: every app by default; with ask_per_app, approvals per Session and masking."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import pytest

from core.tools.availability import ToolAccess
from tests.resources.extensions.computer_use.computer_use_test_support import (
    CHROME,
    GRAY,
    NOTEPAD,
    PAINT,
    TERMINAL,
    VBOT,
    Harness,
    color,
    images,
    model_text,
    window,
)
from tests.resources.extensions.computer_use.computer_use_test_support import (
    app as installed_app,
)

pytestmark = pytest.mark.asyncio


async def test_quick_chat_requires_verified_pixels_and_existing_session_authority(
    computer: Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions = computer.service.sessions
    clock = 0.0
    sessions.clock = lambda: clock
    target = computer.target
    target.quick_chat[("original", "c" * 64)] = target.foreground(), (100, 100, 600, 500)
    bind = computer.service.quick_chat_screenshot
    capture: dict[str, Any] = {
        "computer_id": "server",
        "receipt": "original",
        "digest": "c" * 64,
        "width": 500,
        "height": 400,
    }
    computer.ask_per_app()
    assert await bind(computer.context, **capture) is None
    assert (await computer.grant("Google Chrome"))["ok"]
    assert await bind(computer.context, **capture) is None
    assert (await computer.grant("Notepad"))["ok"]
    assert await bind(computer.context, **{**capture, "digest": "a" * 64}) is None
    assert await bind(computer.context, **{**capture, "width": 499}) is None
    assert await bind(computer.context, lookup_only=True, **capture) is None
    async with computer.service._lock:
        async with asyncio.timeout(1):
            assert await bind(computer.context, **capture) is None
    refs = await bind(computer.context, **capture)
    assert refs and not computer.hotkeys and not target.activity
    recreated = computer.context_for("computer", session_generation_id="replacement")
    assert await bind(recreated, lookup_only=True, **capture) is None
    assert await bind(recreated, **capture) is None
    clock += sessions.idle - 1
    assert await bind(computer.context, lookup_only=True, **capture) == refs
    prior = computer.agent.tool_access
    computer.agent.tool_access = ToolAccess(mode="none")
    assert await bind(computer.context, lookup_only=True, **capture) is None
    computer.agent.tool_access = prior
    reads = 0

    async def expire_during_lookup(_context):
        nonlocal reads, clock
        reads += 1
        clock += 2
        return computer.agent

    monkeypatch.setattr(computer.service.host, "resolve_tool_agent_async", expire_during_lookup)
    assert await bind(computer.context, lookup_only=True, **capture) is None
    assert await bind(computer.context, lookup_only=True, **capture) is None
    assert reads == 1
    assert await bind(computer.context, **capture) is None
    assert target.inputs == []


@pytest.mark.parametrize("changed", ["tool", "apps", "stop"])
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("computer", {"action": "type", "text": "must not arrive"}),
        ("computer_batch", {"actions": [{"action": "type", "text": "must not arrive"}]}),
        ("computer_apps", {"action": "open", "app": "Notepad"}),
    ],
)
async def test_waiting_input_rechecks_the_current_tool_and_app_permissions(
    computer: Harness, monkeypatch: pytest.MonkeyPatch, changed: str, tool: str, arguments: dict
) -> None:
    queued = asyncio.Event()
    active_call = computer.service._active_call

    @asynccontextmanager
    async def observe_queue(context, desktop, app=None):
        queued.set()
        async with active_call(context, desktop, app):
            yield

    if changed == "stop":
        assert (await computer.computer(action="screenshot"))["ok"]
    monkeypatch.setattr(computer.service, "_active_call", observe_queue)
    async with computer.service._lock:
        pending = asyncio.create_task(computer.call(tool, arguments))
        await queued.wait()
        if changed == "tool":
            computer.agent.tool_access = ToolAccess(mode="none")
        else:
            computer.ask_per_app()
            if changed == "stop":
                computer.hotkey.press_double_escape()
    result = await pending
    expected = {
        "tool": "tool_not_allowed",
        "apps": "access_required",
        "stop": "computer_use_interrupted",
    }
    assert result["error"]["code"] == expected[changed]
    assert computer.target.inputs == []
    assert computer.target.opened == []


async def test_by_default_every_app_takes_input_without_approval(computer: Harness) -> None:
    for app, arguments in (
        (CHROME, {"action": "type", "text": "news"}),
        (TERMINAL, {"action": "key", "text": "ctrl+c"}),
        (VBOT, {"action": "left_click", "coordinate": [1250, 50], "text": "shift"}),
    ):
        computer.target.front(app)
        await computer.computer(action="screenshot", view="display")
        assert (await computer.computer(**arguments))["ok"]
    assert len(computer.target.inputs) == 3

    context = computer.context_for("computer")
    result = await computer.call("computer", {"action": "screenshot"}, context)
    assert "Hidden apps" not in model_text(result)
    (image,) = images(context)
    assert image.getpixel((800, 300)) == color(2)  # Google Chrome, not masked

    listing = model_text(await computer.call("computer_apps", {"action": "list"}))
    assert listing.startswith("Access: you may operate every app; no approval is needed.\n")
    assert "Running apps: File Explorer, Google Chrome, Notepad, Paint, Slack, vBot, " in listing
    computer.target.apps_.extend(installed_app(f"Viewer {i:02}", running=False) for i in range(30))
    search = {"action": "list", "query": "viewer"}
    assert "Viewer 29" not in model_text(await computer.call("computer_apps", search))
    script = computer.context_for("computer_apps", programmatic=True)
    assert "Viewer 29" in model_text(await computer.call("computer_apps", search, script))
    result = await computer.call("computer_apps", {"action": "request", "apps": ["Slack"]})
    assert model_text(result).startswith("No approval is needed: you may operate every app.")
    assert computer.api.operations.pending_inputs() == []  # type: ignore[misc]
    # open says whether it brought an open window to the front or started the app.
    result = await computer.call("computer_apps", {"action": "open", "app": "paint"})
    activated = model_text(result)
    assert activated.startswith("Brought the open window of Paint to the front;")
    assert '\nScreenshot of display 2 of 2 "Wide"' in activated
    result = await computer.call("computer_apps", {"action": "open", "app": "Calculator"})
    assert model_text(result).startswith("Started Calculator, which had no open window.")
    assert computer.target.opened == ["Paint", "Calculator"]


@pytest.mark.parametrize("ask", [False, True])
async def test_elevated_windows_refuse_input(computer: Harness, ask: bool) -> None:
    if ask:
        computer.ask_per_app()
        await computer.grant("Notepad")
    computer.target.windows_[0] = replace(computer.target.windows_[0], elevated=True)
    result = await computer.computer(action="type", text="x")
    assert result["error"]["code"] == "target_elevated"
    assert "runs as administrator" in result["error"]["message"]
    assert computer.target.inputs == []


@pytest.mark.parametrize("revoked", [None, "tool", "state"])
async def test_accepted_request_approves_apps_for_the_session(
    computer: Harness, revoked: str | None
) -> None:
    computer.ask_per_app()
    task = asyncio.ensure_future(
        computer.call(
            "computer_apps",
            {
                "action": "request",
                "apps": ["notepad", "Chrome"],
                "reason": "Copy the totals into the report",
            },
        )
    )
    request = await computer.pending()
    assert request == {
        "id": request["id"],
        "kind": "computer_access",
        "payload": {
            "message": (
                'Agent "Helper" asks to use these apps on the vBot server\'s desktop:\n'
                "- Notepad\n"
                "- Google Chrome\n"
                "Reason: Copy the totals into the report\n"
                "The Agent moves the real mouse and keyboard while it works; apps you have not "
                "approved stay hidden from it. Approval ends 30 minutes after its last Computer "
                "Use action in this Session. Accept to allow, or decline."
            )
        },
        "session_id": "session",
    }
    if revoked == "tool":
        computer.agent.tool_access = ToolAccess(mode="none")
    elif revoked == "state":
        computer.service.sessions.clear()
    answer = await computer.api.operations.invoke(
        "respond", {"request_id": request["id"], "response": {"action": "accept"}}
    )
    assert answer == {"id": request["id"], "answered": True}
    result = await task
    if revoked:
        assert result["error"]["code"] == (
            "tool_not_allowed" if revoked == "tool" else "computer_use_state_expired"
        )
        assert computer.service.sessions.use((None, "agent", "session", None)).grants == []
        assert computer.api.operations.pending_inputs() == []  # type: ignore[misc]
        return
    assert model_text(result).startswith(
        "The user approved Notepad, Google Chrome in this Session.\nNext: bring the app to the "
        'front with computer_apps {"action":"open","app":"Notepad"}'
    )
    assert computer.api.operations.pending_inputs() == []  # type: ignore[misc]
    changes = [change for change in computer.published if change[0] == "pending_inputs"]
    assert [ids for _, ids, _ in changes] == [[request["id"]], [request["id"]]]

    result = await computer.call("computer_apps", {"action": "request", "apps": ["Notepad"]})
    assert model_text(result).startswith(
        "Already approved in this Session: Notepad, Google Chrome."
    )
    listing = model_text(await computer.call("computer_apps", {"action": "list", "query": "calc"}))
    assert listing.startswith(
        "Access: the user approves each app for this Session. Approved: Notepad, Google "
        'Chrome.\nDisplays:\n1. "Main" 1280x720 (primary)\n2. "Wide" 3136x1000\n'
        "Running apps: File Explorer (not approved), Google Chrome, Notepad, Paint (not "
        "approved), Slack (not approved), vBot (not approved), Windows Terminal (not approved).\n"
        'Installed apps matching "calc": Calculator (not approved), LibreOffice Calc (not '
        "approved)."
    )
    computer.target.front(CHROME)
    assert (await computer.computer(action="type", text="x"))["ok"]


@pytest.mark.parametrize("answer", ["decline", "cancel"])
async def test_declined_request_approves_nothing(computer: Harness, answer: str) -> None:
    computer.ask_per_app()
    result = await computer.grant("Notepad", answer=answer)
    assert result["error"]["code"] == "access_declined"
    assert "do not request them again unless the user asks" in result["error"]["message"]
    result = await computer.computer(action="type", text="x")
    assert result["error"]["code"] == "access_required"


async def test_unanswered_request_counts_as_declined(computer: Harness) -> None:
    computer.ask_per_app()
    computer.service.access.timeout = 0.01
    result = await computer.call("computer_apps", {"action": "request", "apps": ["Notepad"]})
    assert result["error"]["code"] == "access_declined"
    assert "within 5 minutes" in result["error"]["message"]
    assert computer.api.operations.pending_inputs() == []  # type: ignore[misc]


async def test_cancelled_run_withdraws_its_request(computer: Harness) -> None:
    computer.ask_per_app()
    callbacks: list = []
    context = computer.context_for("computer_apps", cancel_registration_hook=callbacks.append)
    task = asyncio.ensure_future(
        computer.call("computer_apps", {"action": "request", "apps": ["Notepad"]}, context)
    )
    await computer.pending()
    for callback in callbacks:
        callback()
    result = await task
    assert result["error"]["code"] == "computer_use_interrupted"
    assert computer.api.operations.pending_inputs() == []  # type: ignore[misc]
    with pytest.raises(ValueError, match="no longer exists"):
        await computer.api.operations.invoke(
            "respond", {"request_id": "req_missing", "response": {"action": "accept"}}
        )


@pytest.mark.parametrize(
    ("apps", "message"),
    [
        (["Calc"], '"Calc" matches several apps: Calculator, LibreOffice Calc.'),
        (["Notpad"], '"Notpad" was not found. Did you mean: Notepad?'),
    ],
)
async def test_unclear_app_names_are_not_requested(
    computer: Harness, apps: list[str], message: str
) -> None:
    computer.ask_per_app()
    result = await computer.call("computer_apps", {"action": "request", "apps": apps})
    assert result["error"]["code"] == "invalid_arguments"
    assert message in result["error"]["message"]
    assert computer.api.operations.pending_inputs() == []  # type: ignore[misc]


async def test_request_asks_only_for_names_that_resolve(computer: Harness) -> None:
    computer.ask_per_app()
    task = asyncio.ensure_future(
        computer.call("computer_apps", {"action": "request", "apps": ["Notepad", "Wordpad"]})
    )
    request = await computer.pending()
    assert "- Notepad\n" in request["payload"]["message"]
    assert "Wordpad" not in request["payload"]["message"]
    await computer.api.operations.invoke(
        "respond", {"request_id": request["id"], "response": {"action": "accept"}}
    )
    assert '"Wordpad" was not found' in model_text(await task)


@pytest.mark.parametrize(
    ("front", "arguments", "message"),
    [
        (
            CHROME,
            {"action": "scroll", "scroll_direction": "down"},
            "The foreground window belongs to Google Chrome, which the user has not approved",
        ),
        (
            NOTEPAD,
            {"action": "left_click", "coordinate": [800, 600]},
            "The window at [800, 600] belongs to Slack, which the user has not approved in this "
            'Session, so left_click was not sent. Ask the user for it with computer_apps {"action":'
            '"request","apps":["Slack"],"reason":"..."}.',
        ),
        (
            NOTEPAD,
            {"action": "left_click_drag", "start_coordinate": [200, 200], "coordinate": [800, 200]},
            "The window at [800, 200] belongs to Google Chrome",
        ),
    ],
)
async def test_asking_refuses_input_unless_the_foreground_app_and_each_point_are_approved(
    computer: Harness, front, arguments: dict, message: str
) -> None:
    computer.ask_per_app()
    await computer.grant("Notepad")
    computer.target.front(front)
    await computer.computer(action="screenshot", view="display")
    computer.target.inputs.clear()
    result = await computer.computer(**arguments)
    assert result["error"]["code"] == "access_required"
    assert message in result["error"]["message"]
    assert computer.target.inputs == []


async def test_asking_hides_every_window_of_apps_not_approved(computer: Harness) -> None:
    computer.ask_per_app()
    await computer.grant("Notepad")
    windows = computer.target.windows_
    windows.insert(0, window(8, CHROME, (150, 150, 250, 250)))
    windows.insert(2, window(9, PAINT, (400, 300, 500, 400)))
    context = computer.context_for("computer")
    result = await computer.call("computer", {"action": "screenshot", "view": "display"}, context)
    assert model_text(result).endswith(
        "Hidden apps (gray, not approved): Google Chrome, Windows Terminal, Slack, vBot, "
        "File Explorer."
    )
    (image,) = images(context)
    assert image.getpixel((300, 300)) == color(1)  # Notepad
    assert image.getpixel((450, 350)) == color(1)  # Notepad fully covers Paint
    for point in ((200, 200), (800, 300), (300, 600), (800, 600), (1250, 50), (650, 50)):
        assert image.getpixel(point) == GRAY


async def test_approvals_and_display_choice_expire_after_idle_time(computer: Harness) -> None:
    computer.ask_per_app()
    now = [1000.0]
    computer.service.sessions.clock = lambda: now[0]
    await computer.grant("Notepad")
    await computer.computer(action="screenshot", display="Wide")
    now[0] += 29 * 60
    assert '"Wide"' in model_text(await computer.computer(action="screenshot"))
    now[0] += 31 * 60
    assert '"Main"' in model_text(await computer.computer(action="screenshot"))
    result = await computer.computer(action="type", text="x")
    assert result["error"]["code"] == "access_required"


async def test_asking_opens_only_approved_apps(computer: Harness) -> None:
    computer.ask_per_app()
    refused = await computer.call("computer_apps", {"action": "open", "app": "Slack"})
    assert refused["error"]["code"] == "access_required"
    assert computer.target.activity == [] and computer.hotkeys == []
    await computer.grant("Paint")
    context = computer.context_for("computer_apps")
    result = await computer.call("computer_apps", {"action": "open", "app": "paint"}, context)
    assert computer.target.opened == ["Paint"]

    assert computer.target.foreground().app == PAINT
    assert computer.sleeps[-1] == 1.5 and len(images(context)) == 1

    result = await computer.call("computer_apps", {"action": "open", "app": "Slack"})
    assert result["error"]["code"] == "access_required"
    assert '{"action":"request","apps":["Slack"],"reason":"..."}' in result["error"]["message"]
    result = await computer.call("computer_apps", {"action": "open", "app": "Wordpad"})
    assert result["error"]["code"] == "invalid_arguments"
    assert computer.target.opened == ["Paint"]


@pytest.mark.parametrize("change", ["close", "move", "reorder", "continuous"])
@pytest.mark.parametrize("action", ["screenshot", "zoom"])
async def test_capture_never_publishes_pixels_with_a_changed_window_stack(
    computer: Harness, monkeypatch: pytest.MonkeyPatch, change: str, action: str
) -> None:
    computer.ask_per_app()
    await computer.grant("Notepad")
    private = replace(computer.target.windows_[1], left=100, top=100, right=300, bottom=300)
    computer.target.windows_.insert(0, private)
    if action == "zoom":
        assert (await computer.computer(action="screenshot", view="display"))["ok"]
    capture = computer.target.capture
    captures = 0

    def moving(display):
        nonlocal captures
        image = capture(display)
        captures += 1
        if captures == 1 or change == "continuous":
            if change == "close":
                computer.target.windows_.remove(private)
            elif change == "reorder":
                computer.target.windows_.append(computer.target.windows_.pop(0))
            else:
                item = computer.target.windows_[0]
                computer.target.windows_[0] = replace(item, left=item.left + 10)
        return image

    monkeypatch.setattr(computer.target, "capture", moving)
    context = computer.context_for("computer")
    arguments = (
        {"action": "screenshot", "view": "display"}
        if action == "screenshot"
        else {"action": "zoom", "region": [100, 100, 400, 400]}
    )
    result = await computer.call("computer", arguments, context)
    assert computer.sleeps == [0.2] * (2 if change == "continuous" else 1)
    if change == "continuous":
        assert result["error"]["code"] == "screen_changed"
        assert not context.result_media
    else:
        assert result["ok"] and captures == 2
        image = images(context)[0]
        # Private Chrome pixels in the first capture were never published.
        assert color(2) not in set(image.get_flattened_data())


@pytest.mark.parametrize("ask", [False, True])
async def test_app_examples_preserve_quoted_names(computer: Harness, ask: bool) -> None:
    name = 'Notes "daily" \\ archive'
    computer.target.apps_[0] = replace(NOTEPAD, name=name)
    if ask:
        computer.ask_per_app()
        result = await computer.grant(name)
    else:
        result = await computer.call("computer_apps", {"action": "request", "apps": [name]})
    assert result["ok"]
    example = model_text(result).split("computer_apps ", 1)[1]
    call, _ = json.JSONDecoder().raw_decode(example)
    assert call == {"action": "open", "app": name}
