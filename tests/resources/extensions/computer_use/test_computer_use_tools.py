"""The computer Tool through production dispatch: permission, readiness, input and images."""

from __future__ import annotations

import base64
import io
import logging
import random
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PIL import Image, ImageDraw

from core.extensions.extensions import ExtensionAPI, ExtensionDeclarations
from core.extensions.operations import ExtensionHost
from core.storage.temp_files import artifact_owner
from core.tools import ToolContext
from core.tools.availability import ToolAccess
from resources.extensions.computer_use import extension as computer_use
from resources.extensions.computer_use.extension import _new_target as platform_target
from tests.resources.extensions.computer_use.computer_use_test_support import (
    CHROME,
    NOTEPAD,
    PAINT,
    TOOLS,
    VBOT,
    Harness,
    images,
    model_text,
    registered_service,
)


def screenshot_id(context: ToolContext) -> str:
    return str(context.result_media[-1]["filename"]).removesuffix(".png")


pytestmark = pytest.mark.asyncio


async def test_tools_register_as_one_family_with_stop_control(computer: Harness) -> None:
    for name in TOOLS:
        tool = computer.registry.get(name)
        assert not tool.parallel_safe
        assert tool.open_input_schema and "additionalProperties" not in tool.parameters
        assert tool.family == "computer_use" and tool.extension == "computer_use"
    status = await computer.api.operations.invoke("control", {"action": "status"})
    assert await computer.api.operations.invoke("controls", {}) == {"items": []}
    assert len(status.pop("controls")) == 1
    assert status == {
        "available": True,
        "active": False,
        "stopping": False,
        "hotkey_available": False,
    }
    # The global keyboard hook starts with the first call that takes the desktop.
    await computer.call("computer_apps", {"action": "list"})
    assert computer.hotkeys == []
    await computer.computer(action="screenshot")
    assert computer.hotkey.started and computer.hotkey.armed is not None  # armed while in control
    status = await computer.api.operations.invoke("control", {"action": "status"})
    assert status["hotkey_available"] is True
    controls = await computer.api.operations.invoke("controls", {})
    assert len(controls["items"]) == 1
    stop = controls["items"][0]["action"]
    assert stop["operation"] == "control"
    assert stop["params"]["control_id"] == status["controls"][0]["control_id"]
    await computer.api.operations.invoke(stop["operation"], stop["params"])
    assert await computer.api.operations.invoke("controls", {}) == {"items": []}


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("computer", {"action": "screenshot"}),
        ("computer_batch", {"actions": [{"action": "screenshot"}]}),
        ("computer_apps", {"action": "list"}),
    ],
)
async def test_agent_without_the_permission_never_reaches_the_desktop(
    computer: Harness, tool: str, arguments: dict
) -> None:
    computer.agent.tool_access = ToolAccess(denied=(tool,))
    context = computer.context_for(tool)
    result = await computer.call(tool, arguments, context)
    assert result["error"]["code"] == "tool_not_allowed"
    assert f"allow {tool}" in result["error"]["message"]
    assert context.result_media == [] and computer.target.inputs == []


async def test_call_outside_a_session_does_nothing(computer: Harness) -> None:
    context = computer.context_for("computer", session_id="")
    result = await computer.call("computer", {"action": "screenshot"}, context)
    assert result["error"]["code"] == "computer_use_unavailable"
    assert "Session" in result["error"]["message"] and context.result_media == []


async def test_other_hosts_hide_the_tools_and_explain_why(
    computer: Harness, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(computer_use, "_new_target", platform_target)
    monkeypatch.setattr(computer_use.sys, "platform", "linux")
    declarations = ExtensionDeclarations()
    api = ExtensionAPI("computer_use", declarations, config={}, logger=logging.getLogger("test"))
    computer_use.register(api)
    service = registered_service(declarations)
    host = SimpleNamespace(resolve_tool_agent=None, publish_change=None)
    await service.start(cast(ExtensionHost, host))
    monkeypatch.undo()
    try:
        assert not service.ready()
        assert all(
            item.readiness_hint == computer_use.READINESS_HINT for item in declarations.tools
        )
        result = await service.computer(computer.context, {"action": "screenshot"})
        assert result["error"] == {
            "code": "computer_use_unavailable",
            "message": computer_use.UNSUPPORTED,
            "retryable": False,
        }
    finally:
        await service.close()


async def test_a_target_that_becomes_unusable_refuses_calls(computer: Harness) -> None:
    computer.target.reason = "The desktop is locked."
    result = await computer.computer(action="screenshot")
    assert result["error"] == {
        "code": "computer_use_unavailable",
        "message": "The desktop is locked.",
        "retryable": False,
    }
    assert not computer.service.ready()
    computer.target.reason = None
    # Dispatch is hidden while unready locally, but exact remote dispatch reaches
    # the service directly; it must recheck without a connected event.
    result = await computer.service.computer(
        computer.context_for("computer"), {"action": "screenshot"}
    )
    assert result["ok"] and computer.service.ready()


@pytest.mark.parametrize("tool", ["computer", "computer_batch"])
@pytest.mark.parametrize(
    "change", ["cover", "elevated", "moved", "approval", "bounds", "no_coordinate"]
)
async def test_mouse_release_survives_input_guards(
    computer: Harness, change: str, tool: str
) -> None:
    await computer.computer(action="screenshot")
    await computer.computer(action="left_mouse_down", coordinate=[20, 20])
    if change in {"cover", "no_coordinate"}:
        computer.target.windows_.insert(
            0, replace(computer.target.windows_[1], left=100, top=100, right=600, bottom=500)
        )
    elif change == "elevated":
        computer.target.windows_[0] = replace(computer.target.windows_[0], elevated=True)
    elif change == "moved":
        computer.target.windows_[0] = replace(computer.target.windows_[0], left=110)
    elif change == "approval":
        computer.ask_per_app()
    before = len(computer.target.inputs)
    arguments: dict[str, Any] = {"action": "left_mouse_up"}
    if change != "no_coordinate":
        arguments["coordinate"] = [100000 if change == "bounds" else 20, 20]
    result = await computer.call(
        tool, {"actions": [arguments]} if tool == "computer_batch" else arguments
    )
    assert result["ok"] is (change == "no_coordinate")
    assert computer.target.inputs[before:] == [("button", "left", False)]
    assert computer.service._held_run is None


async def test_shell_foreground_uses_the_display_view(computer: Harness) -> None:
    computer.target.windows_.insert(0, replace(computer.target.windows_[-1], shell=True))
    context = computer.context_for("computer")
    assert (await computer.call("computer", {"action": "screenshot"}, context))["ok"]
    assert images(context)[0].size == (1280, 720)


async def test_screenshot_coordinates_use_returned_pixels_and_keep_the_display(
    computer: Harness,
) -> None:
    context = computer.context_for("computer")
    result = await computer.call("computer", {"action": "screenshot", "view": "display"}, context)
    assert model_text(result) == (
        f'Screenshot of display 1 of 2 "Main", screenshot_id="{screenshot_id(context)}".'
    )
    assert [image.size for image in images(context)] == [(1280, 720)]
    # Images are temporary files that the storage retention sweep removes.
    saved = Path(context.result_media[0]["path"])
    # The image lies in the Session's own folder, which a restricted Session may read.
    context = computer.context
    owner = artifact_owner(context.project_id, context.agent_id, context.session_id)
    assert saved.parent == context.data_root / "artifacts" / "temp" / "computer_use" / owner
    assert saved.is_file()

    context = computer.context_for("computer")
    result = await computer.call("computer", {"action": "screenshot", "display": "2"}, context)
    # A reduced image names no size, ratio or reduction: Agents converted with them.
    assert "pixels" not in model_text(result) and "reduced" not in model_text(result)
    assert [image.size for image in images(context)] == [(1568, 500)]
    wide_id = screenshot_id(context)
    # One pixel of the 1568x500 image covers 2x2 physical pixels; input hits the centre.
    computer.target.pointer = (-2736, 400)
    result = await computer.computer(action="cursor_position")
    assert model_text(result).startswith("The pointer is at [200, 200]")
    result = await computer.computer(action="left_click", coordinate=[200, 200])
    assert result["ok"], result
    assert computer.target.inputs[-1] == ("click", -2735, 401, "left", 1, [])
    # Input returned a new image, but the explicit earlier reference still works.
    for alias in ["screenshotId", "image_id"]:
        result = await computer.computer(
            action="mouse_move", coordinate=[200, 200], **{alias: wide_id}
        )
        assert result["ok"]
        assert computer.target.inputs[-1] == ("move", -2735, 401)
    before = list(computer.target.inputs)
    result = await computer.computer(
        action="left_click", coordinate=[200, 200], screenshot_id=wide_id, image_id="shot_unknown"
    )
    assert result["error"]["code"] == "invalid_arguments" and computer.target.inputs == before
    result = await computer.computer(
        action="left_click", screenshot_id=wide_id, coordinate=[1568, 10]
    )
    assert result["error"]["code"] == "invalid_arguments"
    computer.target.front(NOTEPAD)  # the clicks brought Paint on "Wide" to the front
    result = await computer.computer(action="screenshot")
    assert '"Wide"' in model_text(result)
    result = await computer.computer(action="screenshot", display="auto")
    assert '"Main"' in model_text(result)

    result = await computer.computer(action="screenshot", display="Projector")
    assert result["error"]["code"] == "invalid_arguments"
    assert '1. "Main" 1280x720 (primary, current)\n2. "Wide" 3136x1000' in model_text(result)


async def test_quick_chat_clicks_map_printed_pixels_and_return_focus_to_the_exact_window(
    computer: Harness,
) -> None:
    target = computer.target
    paint = replace(target.windows_[5], left=-3128, top=8, right=-8, bottom=992)
    target.windows_[5] = paint
    target.windows_.insert(0, replace(paint, handle=8))  # another document in the same app
    target.front(VBOT)
    target.quick_chat[("paint", "a" * 64)] = paint, (-3136, 0, 0, 1000)
    bind = computer.api.operations._quick_chat_screenshot
    assert bind is not None
    capture: dict[str, Any] = {
        "computer_id": "server",
        "receipt": "paint",
        "digest": "a" * 64,
        "width": 3136,
        "height": 1000,
    }
    refs = await bind(computer.context, **capture)
    assert refs is not None
    assert refs["computer_id"] == "server"
    assert target.foreground().app == VBOT
    assert not (target.inputs or target.activity or target.inspections or computer.hotkeys)

    # A failed later capture must not let implicit input refocus an older source.
    target.front(CHROME)
    assert await bind(computer.context, **{**capture, "receipt": "stale"}) is None
    result = await computer.computer(action="type", text="x")
    assert result["error"]["code"] == "focus_changed"
    assert target.foreground().app == CHROME and target.inputs == []
    target.front(PAINT)  # a different document of the same application
    result = await computer.computer(action="left_click", coordinate=[200, 200])
    assert result["error"]["code"] == "invalid_arguments"
    assert "screenshot_id" in model_text(result)
    assert target.foreground().handle == 8 and target.inputs == []
    target.front(VBOT)
    # PrintWindow includes the invisible border. Coordinates are in the fitted 1568x500 image.
    result = await computer.computer(
        action="left_click",
        coordinate=[200, 200],
        window_id=refs["window_id"],
        screenshot_id=refs["screenshot_id"],
    )
    assert result["ok"], result
    assert target.foreground() == paint
    assert target.inputs == [("click", -2735, 401, "left", 1, [])]

    # Rebuilding history finds the same references and does not make the user image latest again.
    target.front(NOTEPAD)
    context = computer.context_for("computer")
    assert (await computer.call("computer", {"action": "screenshot"}, context))["ok"]
    assert await bind(computer.context, lookup_only=True, **capture) == refs
    assert await bind(computer.context, **capture) == refs
    assert (await computer.computer(action="left_click", coordinate=[20, 20]))["ok"]
    assert target.inputs[-1][:3] == ("click", 120, 120)
    result = await computer.computer(
        action="key", text="ctrl+c", screenshot_id=refs["screenshot_id"]
    )
    assert result["ok"] and target.foreground() == paint


async def test_quick_chat_apps_only_references_do_not_replace_the_latest_screenshot(
    computer: Harness,
) -> None:
    assert (await computer.computer(action="screenshot"))["ok"]
    target = computer.target
    target.quick_chat[("browser", "e" * 64)] = target.windows_[1], (700, 100, 1200, 500)
    apps = computer.context_for("computer_apps")
    bind = computer.service.quick_chat_screenshot
    capture: dict[str, Any] = {
        "computer_id": "server",
        "receipt": "browser",
        "digest": "e" * 64,
        "width": 500,
        "height": 400,
    }
    refs = await bind(apps, **capture)
    assert refs and set(refs) == {"computer_id", "window_id"}
    assert await bind(apps, lookup_only=True, **capture) == refs
    assert (await computer.computer(action="left_click", coordinate=[10, 10]))["ok"]
    assert target.inputs[0][:3] == ("click", 110, 110)
    result = await computer.call(
        "computer_apps", {"action": "open", "window_id": refs["window_id"]}, apps
    )
    assert result["ok"] and target.foreground().app == CHROME


async def test_quick_chat_preflights_explicit_window_conflicts_and_document_changes(
    computer: Harness,
) -> None:
    target = computer.target
    source = target.foreground()
    target.quick_chat[("editor", "b" * 64)] = source, (100, 100, 600, 500)
    target.front(CHROME)
    context = computer.context_for("computer")
    result = await computer.call("computer", {"action": "screenshot"}, context)
    other = re.search(r'window_id="([^"]+)"', model_text(result))
    assert other
    refs = await computer.service.quick_chat_screenshot(
        computer.context,
        computer_id="server",
        receipt="editor",
        digest="b" * 64,
        width=500,
        height=400,
    )
    assert refs
    result = await computer.call(
        "computer_batch",
        {
            "actions": [
                {"action": "left_click", "coordinate": [2, 2]},
                {
                    "action": "type",
                    "text": "x",
                    "screenshot_id": refs["screenshot_id"],
                    "window_id": other[1],
                },
            ]
        },
    )
    assert result["error"]["code"] == "invalid_arguments"
    assert target.inputs == [] and target.foreground().app == CHROME
    target.windows_[target.windows_.index(source)] = replace(source, title="Another document")
    result = await computer.computer(action="type", text="x")
    assert result["error"]["code"] == "invalid_arguments"
    assert target.inputs == [] and target.foreground().app == CHROME
    # The same window may still be explicitly selected for a fresh observation.
    result = await computer.computer(action="screenshot", window_id=refs["window_id"])
    assert result["ok"] and target.foreground().app == NOTEPAD


def desktop_like(width: int, height: int) -> Image.Image:
    """Windows with text over a gradient, plus a noise patch any lossy encoding alters."""
    rng = random.Random(7)
    image = Image.linear_gradient("L").resize((width, height)).convert("RGB")
    draw = ImageDraw.Draw(image)
    for top in range(40, height - 60, 180):
        for left in range(30, width - 300, 420):
            draw.rectangle((left, top, left + 380, top + 160), (250, 250, 250), (90, 90, 90))
            for line in range(8):
                ink = (rng.randrange(80), rng.randrange(80), rng.randrange(80))
                draw.text((left + 10, top + 8 + line * 18), f"Line {rng.random():.12f}", ink)
    noise = Image.frombytes("RGB", (160, 90), rng.randbytes(160 * 90 * 3))
    image.paste(noise, (width - 200, height - 120))
    return image


async def test_screenshots_carry_the_captured_pixels_as_compact_lossless_png(
    computer: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = desktop_like(1280, 720)
    monkeypatch.setattr(computer.target, "capture", lambda display: source.copy())
    context = computer.context_for("computer")
    result = await computer.call("computer", {"action": "screenshot", "view": "display"}, context)
    assert result["ok"], result
    [media] = context.result_media
    assert media["preserve_pixels"] is True
    assert media["screenshot_id"] == screenshot_id(context)
    assert media["screenshot_id"] in model_text(result)
    assert re.fullmatch(r"[a-f0-9]{64}", media["screenshot_target"])
    assert media["screenshot_target"] not in model_text(result)
    sent = base64.b64decode(media["base64"])
    assert media["media_type"] == "image/png" and media["filename"].endswith(".png")
    # The Model, the displayed file and Chat's Attachment copy get the same bytes.
    assert Path(media["path"]).read_bytes() == sent
    # Agents read small text and exact colours: every pixel arrives unchanged.
    with Image.open(io.BytesIO(sent)) as image:
        assert (image.format, image.mode, image.size) == ("PNG", "RGB", source.size)
        assert image.tobytes() == source.tobytes()
    # Every later request uploads the screenshot again, so it is stored smaller than
    # the fastest setting would store it.
    fastest = io.BytesIO()
    source.save(fastest, format="PNG", compress_level=1)
    assert len(sent) < len(fastest.getvalue())


async def test_zoom_is_for_looking_only(computer: Harness) -> None:
    await computer.computer(action="screenshot", display="Wide")
    context = computer.context_for("computer")
    result = await computer.call(
        "computer", {"action": "zoom", "region": [100, 100, 300, 200]}, context
    )
    # The region spans 400x200 screen pixels and is shown at screen resolution, never enlarged.
    assert [image.size for image in images(context)] == [(400, 200)]
    assert context.result_media[0]["preserve_pixels"] is True
    assert "screenshot_target" not in context.result_media[0]
    assert "screenshot_id" not in context.result_media[0]
    assert model_text(result).endswith("Coordinates still refer to the latest screenshot.")
    assert "pixels" not in model_text(result) and "screenshot_id" not in model_text(result)
    zoom_file = screenshot_id(context)
    # Coordinates stay on the screenshot, and the zoom never becomes a coordinate basis.
    result = await computer.computer(action="left_click", coordinate=[50, 50])
    assert result["ok"]
    assert computer.target.inputs[-1] == ("click", -3035, 101, "left", 1, [])
    result = await computer.computer(
        action="left_click", coordinate=[50, 50], screenshot_id=zoom_file
    )
    assert result["error"]["code"] == "invalid_arguments"


async def test_screenshot_targets_track_the_mapping_even_with_identical_pixels(
    computer: Harness,
) -> None:
    async def capture() -> dict[str, Any]:
        context = computer.context_for("computer")
        result = await computer.call("computer", {"action": "screenshot"}, context)
        assert result["ok"]
        [media] = context.result_media
        return media

    window = computer.target.windows_[0]
    first = await capture()
    computer.target.windows_[0] = replace(window, title="Another title")
    repeated = await capture()
    assert repeated["screenshot_id"] != first["screenshot_id"]
    assert repeated["screenshot_target"] == first["screenshot_target"]

    computer.target.windows_[0] = replace(window, process_id=17)
    replaced = await capture()
    computer.target.windows_[0] = replace(window, left=window.left + 1, right=window.right + 1)
    moved = await capture()
    computer.target.windows_[0] = window
    computer.service.sessions.clear()
    restarted = await capture()
    for changed in (replaced, moved, restarted):
        assert changed["base64"] == first["base64"]
        assert changed["screenshot_target"] != first["screenshot_target"]


async def test_window_view_includes_owned_popups_and_spans_displays(
    computer: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # This window spans the display at a negative origin and the primary display.
    computer.target.windows_[0] = replace(
        computer.target.windows_[0], left=-200, top=100, right=400, bottom=500
    )
    context = computer.context_for("computer")
    result = await computer.call("computer", {"action": "screenshot"}, context)
    assert result["ok"] and images(context)[0].size == (600, 400)
    assert 'foreground window "Notepad"' in model_text(result)
    image = images(context)[0]
    assert image.getpixel((0, 0)) == image.getpixel((599, 399)) == (60, 185, 70)
    result = await computer.computer(action="left_click", coordinate=[300, 50])
    assert result["ok"]
    assert computer.target.inputs[-1] == ("click", 100, 150, "left", 1, [])
    # A deliberate display capture remains available; window view can be restored.
    await computer.computer(action="screenshot", display="1")
    context = computer.context_for("computer")
    await computer.call("computer", {"action": "screenshot", "view": "window"}, context)
    assert images(context)[0].size == (600, 400)
    root = computer.target.foreground()
    popup = replace(root, handle=8, left=400, right=600, bottom=300, owner=root.handle)
    computer.target.windows_.insert(0, popup)
    monkeypatch.setattr(computer.target, "foreground", lambda: root)
    context = computer.context_for("computer")
    result = await computer.call("computer", {"action": "screenshot"}, context)
    assert result["ok"] and images(context)[0].size == (800, 400)
    result = await computer.computer(action="left_click", coordinate=[650, 50])
    assert result["ok"], result
    assert computer.target.inputs[-1] == ("click", 450, 150, "left", 1, [])


@pytest.mark.parametrize("tool", ["computer", "computer_batch"])
@pytest.mark.parametrize(
    ("reason", "action"),
    [
        (reason, {"action": "left_click", "coordinate": [100, 50]})
        for reason in ("missing", "other_session", "expired", "layout", "window")
    ]
    + [
        (reason, action)
        for reason in ("missing", "other_session", "expired")
        for action in (
            {"action": "type", "text": "x"},
            {"action": "key", "text": "enter"},
            {"action": "hold_key", "text": "shift", "duration": 0.1},
        )
    ],
)
async def test_image_references_refuse_missing_or_changed_targets_before_input(
    computer: Harness, tool: str, reason: str, action: dict[str, Any]
) -> None:
    context = computer.context_for("computer")
    await computer.call("computer", {"action": "screenshot"}, context)
    reference = screenshot_id(context)
    request_context = computer.context_for(tool)
    if reason == "missing":
        reference = "shot_unknown"
    elif reason == "other_session":
        request_context = computer.context_for(tool, session_id="other")
    elif reason == "expired":
        now = computer.service.sessions.clock()
        computer.service.sessions.clock = lambda: now + 1801
    elif reason == "layout":
        computer.target.displays_[0] = replace(computer.target.displays_[0], left=1)
    else:
        computer.target.windows_[0] = replace(computer.target.windows_[0], left=101)
    arguments = {**action, "screenshot_id": reference}
    if tool == "computer_batch":
        # A later invalid reference must also prevent an earlier valid key.
        arguments = {"actions": [{"action": "key", "text": "enter"}, arguments]}
    result = await computer.call(tool, arguments, request_context)
    assert result["error"]["code"] == "invalid_arguments"
    assert computer.target.inputs == []


@pytest.mark.parametrize("tool", ["computer", "computer_batch"])
async def test_coordinates_require_an_observation(computer: Harness, tool: str) -> None:
    arguments = {"action": "left_click", "coordinate": [200, 150]}
    if tool == "computer_batch":
        arguments = {"actions": [{"action": "screenshot"}, arguments]}
    context = computer.context_for(tool)
    result = await computer.call(tool, arguments, context)
    assert result["error"]["code"] == "invalid_arguments"
    assert 'Take a new screenshot with {"action":"screenshot"}' in result["error"]["message"]
    assert computer.target.inputs == []
    assert context.result_media == []


async def paint_on_the_wide_display(computer: Harness) -> None:
    computer.target.front(PAINT)
    await computer.computer(action="screenshot", view="display")
    computer.target.pointer = (-2000, 500)
    computer.target.inputs.clear()
    computer.sleeps.clear()


# Wide display: frame 1568x500 at x=-3136. Image pixel [x, y] covers physical
# [-3136 + 2x, 2y] to [-3135 + 2x, 2y + 1]; input lands on [-3135 + 2x, 2y + 1].
@pytest.mark.parametrize(
    ("arguments", "inputs"),
    [
        (
            {"action": "left_click", "coordinate": [100, 200]},
            [("click", -2935, 401, "left", 1, [])],
        ),
        (
            {"action": "right_click", "coordinate": [100, 200], "text": "shift"},
            [("click", -2935, 401, "right", 1, ["shift"])],
        ),
        ({"action": "middle_click"}, [("click", -2000, 500, "middle", 1, [])]),
        (
            {"action": "double_click", "coordinate": [100, 200]},
            [("click", -2935, 401, "left", 2, [])],
        ),
        (
            {"action": "triple_click", "coordinate": [100, 200]},
            [("click", -2935, 401, "left", 3, [])],
        ),
        ({"action": "mouse_move", "coordinate": [500, 250]}, [("move", -2135, 501)]),
        (
            {
                "action": "left_click_drag",
                "start_coordinate": [100, 100],
                "coordinate": [200, 150],
                "text": "alt",
            },
            [("drag", [(-2935, 201), (-2735, 301)], 0.25, ["alt"])],
        ),
        (
            {"action": "left_click_drag", "coordinate": [200, 150]},
            [("drag", [(-2000, 500), (-2735, 301)], 0.25, [])],
        ),
        (
            {
                "action": "left_click_drag",
                "path": [[100, 100], [700, 100], [700, 400], [100, 400]],
                "start_coordinate": [100, 100],
                "coordinate": [100, 400],
            },
            [("drag", [(-2935, 201), (-1735, 201), (-1735, 801), (-2935, 801)], 1.5, [])],
        ),
        (
            {"action": "left_mouse_up", "coordinate": [300, 300]},
            [("move", -2535, 601), ("button", "left", False)],
        ),
        (
            {
                "action": "scroll",
                "coordinate": [400, 200],
                "scroll_direction": "down",
                "scroll_amount": 5,
                "text": "ctrl",
            },
            [("scroll", -2335, 401, "down", 5, ["ctrl"])],
        ),
        ({"action": "scroll", "scroll_direction": "left"}, [("scroll", -2000, 500, "left", 3, [])]),
        ({"action": "type", "text": "héllo\nwörld"}, [("type", "héllo\nwörld")]),
        (
            {"action": "key", "text": "ctrl+shift+t Return", "repeat": 2},
            [("keys", ["ctrl", "shift", "t"], 1), ("keys", ["enter"], 1)] * 2,
        ),
        ({"action": "key", "text": "Page_Down", "repeat": 3}, [("keys", ["pagedown"], 3)]),
        (
            {"action": "hold_key", "text": "shift", "duration": 2},
            [("start_hold", ["shift"]), ("end_hold",)],
        ),
        # Above 100, a hold or drag duration can only mean milliseconds.
        (
            {"action": "hold_key", "text": "shift", "duration": 500},
            [("start_hold", ["shift"]), ("end_hold",)],
        ),
    ],
)
async def test_input_actions_map_frame_coordinates_and_return_a_screenshot(
    computer: Harness, arguments: dict, inputs: list
) -> None:
    await paint_on_the_wide_display(computer)
    context = computer.context_for("computer")
    result = await computer.call("computer", arguments, context)
    assert result["ok"], result
    assert computer.target.inputs == inputs
    waits = [computer_use.SETTLE_SECONDS]
    if arguments["action"] == "hold_key":
        waits.insert(0, 2.0 if arguments["duration"] == 2 else 0.5)
    assert computer.sleeps == waits
    assert len(images(context)) == 1
    assert model_text(result).startswith("Done: ")


async def test_mouse_down_and_cursor_position_return_no_screenshot(computer: Harness) -> None:
    await paint_on_the_wide_display(computer)
    context = computer.context_for("computer")
    result = await computer.call("computer", {"action": "left_mouse_down"}, context)
    assert model_text(result) == "Done: left_mouse_down at the pointer."
    assert computer.target.inputs == [("button", "left", True)] and context.result_media == []
    result = await computer.computer(action="cursor_position")
    assert model_text(result).startswith('The pointer is at [568, 250] in image "shot_')
    assert "1568x500 pixels" in model_text(result)
    computer.target.pointer = (300, 300)
    result = await computer.computer(action="cursor_position")
    assert 'outside image "shot_' in model_text(result)
    assert 'on display "Main"' in model_text(result)


async def test_wait_pauses_then_shows_the_screen(computer: Harness) -> None:
    context = computer.context_for("computer")
    result = await computer.call("computer", {"action": "wait", "duration": 2}, context)
    assert computer.sleeps == [2] and len(images(context)) == 1
    assert model_text(result).startswith("Waited 2 s.\nScreenshot")
    # A wait is always in seconds: 120 waits the longest wait, 100 s, and says so.
    result = await computer.computer(action="wait", duration=120)
    assert computer.sleeps[-1] == 100
    assert model_text(result).startswith("Waited 100 s.")
    assert "capped at 100 s" in model_text(result)
    result = await computer.computer(action="wait", duration=1, screenshot_id="shot_unknown")
    assert result["ok"]
    assert model_text(result).endswith("Ignored screenshot_id: wait does not use it.")


async def test_keys_are_refused_when_another_app_came_to_the_front(computer: Harness) -> None:
    context = computer.context_for("computer")
    await computer.call("computer", {"action": "screenshot"}, context)
    notepad = screenshot_id(context)
    computer.target.front(CHROME)  # for example, the user clicked into another app
    computer.target.inputs.clear()
    for tool, arguments in [
        ("computer", {"action": "type", "text": "x"}),
        ("computer_batch", {"actions": [{"action": "key", "text": "enter"}]}),
    ]:
        result = await computer.call(tool, arguments)
        message = result["error"]["message"]
        assert result["error"]["code"] == "focus_changed"
        assert f'Notepad was in front in image "{notepad}", but the foreground window' in message
        assert "now belongs to Google Chrome, so" in message
    assert computer.target.inputs == []
    # A click before the keys in the same call decides where they go.
    result = await computer.call(
        "computer_batch",
        {
            "actions": [
                {"action": "left_click", "coordinate": [50, 50]},
                {"action": "type", "text": "x"},
            ]
        },
    )
    assert result["ok"], result
    assert computer.target.inputs == [("click", 150, 150, "left", 1, []), ("type", "x")]
    # After a screenshot of Chrome, keys go through, unless they name the Notepad image.
    computer.target.front(CHROME)
    await computer.computer(action="screenshot")
    result = await computer.computer(action="key", text="enter")
    assert result["ok"] and computer.target.inputs[-1] == ("keys", ["enter"], 1)
    result = await computer.computer(action="key", text="enter", screenshot_id=notepad)
    assert result["error"]["code"] == "focus_changed"


@pytest.mark.parametrize(("view", "point"), [("display", [200, 150]), ("window", [100, 50])])
async def test_pointer_input_is_refused_where_another_app_lies_than_in_the_image(
    computer: Harness, view: str, point: list[int]
) -> None:
    context = computer.context_for("computer")
    await computer.call("computer", {"action": "screenshot", "view": view}, context)
    shot = screenshot_id(context)
    # The user brings vBot to the front, over the point where the image shows Notepad.
    vbot = next(item for item in computer.target.windows_ if item.app == VBOT)
    computer.target.windows_.remove(vbot)
    computer.target.windows_.insert(0, replace(vbot, left=0, top=0, right=1280, bottom=720))
    computer.target.pointer = (200, 150)
    computer.target.inputs.clear()
    for arguments in [
        {"action": "left_click", "coordinate": point},
        {"action": "scroll", "scroll_direction": "down"},  # at the pointer, in the same place
    ]:
        result = await computer.call("computer", arguments)
        assert result["error"]["code"] == "screen_changed", result
        message = result["error"]["message"]
        assert f'Image "{shot}" shows Notepad at {point}, but vBot is there now' in message
    assert computer.target.inputs == []
    # A menu of the same app over the point is fine: Notepad still lies there.
    computer.target.front(NOTEPAD)
    notepad = computer.target.windows_[0]
    menu = replace(notepad, handle=8, left=150, top=150, right=350, bottom=300, owner=1)
    computer.target.windows_.insert(0, menu)
    result = await computer.computer(action="left_click", coordinate=point)
    assert result["ok"], result
    assert computer.target.inputs == [("click", 200, 150, "left", 1, [])]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"action": "left_click", "coordinate": [1300, 100]}, "outside image"),
        ({"action": "screenshot", "view": "window", "display": "1"}, "Omit display"),
        ({"action": "type", "text": "x", "coordinate": [200, 150]}, "computer_batch"),
        ({"action": "mouse_move"}, '"coordinate": [x, y]'),
        ({"action": "left_click_drag"}, '"start_coordinate" and "coordinate", or "path"'),
        (
            {"action": "left_click_drag", "path": [[200, 150], [300, 200]], "coordinate": [1, 1]},
            None,
        ),
        (
            {
                "action": "left_click_drag",
                "path": [[200, 150], [300, 200]],
                "start_coordinate": [201, 150],
                "coordinate": [300, 200],
            },
            None,
        ),
        ({"action": "left_click_drag", "path": [[200, 150]]}, '"path" needs at least 2 items'),
        (
            {"action": "left_click_drag", "path": [[200, 150], [300, 200], [1300, 200]]},
            "path point 3 [1300, 200] is outside image",
        ),
        ({"action": "mouse_move", "path": [[200, 150], [300, 200]]}, "does not take a path"),
        ({"action": "scroll", "coordinate": [200, 150]}, '"scroll_direction"'),
        ({"action": "hold_key", "text": "shift"}, '"duration"'),
        ({"action": "hold_key", "text": "a b", "duration": 1}, "one key or chord"),
        ({"action": "left_click", "coordinate": [200, 150], "text": "a"}, "not a modifier"),
        ({"action": "left_click", "coordinate": [200, 150], "text": "invoice"}, "not a modifier"),
        ({"action": "left_click", "coordinate": [200, 150], "text": "cmd"}, "Mac key"),
        ({"action": "left_clik"}, 'Did you mean "left_click"?'),
        ({"action": "key", "text": "cmd+s"}, "Mac key"),
        ({"action": "key", "text": "hyper"}, 'Unknown key "hyper"'),
    ],
)
async def test_unclear_actions_are_refused_before_input(
    computer: Harness, arguments: dict, message: str | None
) -> None:
    await computer.computer(action="screenshot")
    computer.target.inputs.clear()
    result = await computer.computer(**arguments)
    assert result["error"]["code"] == "invalid_arguments"
    if message is not None:
        assert message in result["error"]["message"]
    assert computer.target.inputs == []


@pytest.mark.parametrize(
    ("text", "chords"),
    [
        ("Return", [["enter"]]),
        ("KP_Enter", [["enter"]]),
        ("super+e", [["win", "e"]]),
        ("ctrl-shift-t", [["ctrl", "shift", "t"]]),
        ("Control_L+ArrowUp", [["ctrl", "up"]]),
        ("ctrl+plus", [["ctrl", "+"]]),
        ("ctrl++", [["ctrl", "+"]]),
        ("page down", [["pagedown"]]),
        ("ctrl+a Delete", [["ctrl", "a"], ["delete"]]),
        ("Shift + Tab", [["shift", "tab"]]),
        ("F12", [["f12"]]),
        ("ä", [["ä"]]),
    ],
)
async def test_key_names_from_other_harnesses_press_canonical_keys(
    computer: Harness, text: str, chords: list[list[str]]
) -> None:
    computer.target.inputs.clear()
    result = await computer.computer(action="key", text=text)
    assert result["ok"], result
    assert computer.target.inputs == [("keys", chord, 1) for chord in chords]


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (
            computer_use.TargetError("test-input-failure", "computer_use_failed"),
            "computer_use_failed",
        ),
        (
            computer_use.TargetError("test-input-failure", "computer_use_unavailable"),
            "computer_use_unavailable",
        ),
        (TypeError("unexpected native type error"), "computer_use_failed"),
    ],
)
@pytest.mark.parametrize("tool", ["computer", "computer_batch"])
async def test_target_failure_after_input_shows_the_screen(
    computer: Harness,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    code: str,
    tool: str,
) -> None:
    computer.target.fail["type"] = failure
    context = computer.context_for(tool)
    action = {"action": "type", "text": "x"}
    arguments = {"actions": [action]} if tool == "computer_batch" else action
    result = await computer.call(tool, arguments, context)
    assert result["error"]["code"] == code
    shot = screenshot_id(context)
    message = result["error"]["message"]
    if isinstance(failure, computer_use.TargetError):
        assert "test-input-failure" in message
    else:
        assert "TypeError" not in message
        assert "Input may have been sent" in message
    assert shot in message
    assert len(images(context)) == 1
    if isinstance(failure, TypeError) and tool == "computer":
        with monkeypatch.context() as scoped:
            scoped.setattr(
                computer.target,
                "capture",
                lambda _display: (_ for _ in ()).throw(TypeError("unexpected pre-input failure")),
            )
            pre_input = await computer.computer(action="screenshot")
        assert pre_input["error"]["code"] == "computer_use_failed"
        assert "TypeError" not in pre_input["error"]["message"]
        assert "No input was sent" in pre_input["error"]["message"]
    computer.target.fail["move"] = computer_use.TargetError("The pointer is blocked.")
    await computer.computer(action="screenshot", view="display")
    result = await computer.computer(action="mouse_move", coordinate=[200, 150])
    assert "Input may have been sent" in result["error"]["message"]
