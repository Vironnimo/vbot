"""Computer Use through the real computer broker and an in-memory native Desktop."""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import asynccontextmanager
from typing import Any

import pytest
from PIL import Image

from core.computers import ComputerRegistry
from core.computers.computers import ComputerConnection
from core.utils.native_capabilities import decode_binary_result, encode_native_frame
from desktop.computer_execution import ComputerExecution
from resources.extensions.computer_use import _remote_wire, extension
from resources.extensions.computer_use.target import TargetError
from tests.resources.extensions.computer_use.computer_use_test_support import (
    FakeHotkey,
    FakeTarget,
    Harness,
    images,
)

pytestmark = pytest.mark.asyncio


class NativeLink:
    def __init__(
        self,
        registry: ComputerRegistry,
        *,
        hotkey_available: bool = True,
        computer_id: str = "pc_laptop",
        name: str = "Laptop",
    ) -> None:
        self.registry = registry
        self.computer_id = computer_id
        self.name = name
        self.target = FakeTarget()

        def hotkey(callback):
            result = FakeHotkey(callback)
            result.available = hotkey_available
            return result

        self.native = ComputerExecution(
            self._emit, target_factory=lambda: self.target, hotkey_factory=hotkey
        )
        self.connection: ComputerConnection | None = None
        self.pump: asyncio.Task | None = None
        self.answers: set[asyncio.Task] = set()
        self.operations: list[str] = []

    async def connect(self, instance_id: str = "app_running") -> None:
        self.connection = await self.registry.connect(
            {
                "type": "hello",
                "protocol": 1,
                "computer_id": self.computer_id,
                "instance_id": instance_id,
                "name": self.name,
                "platform": "win32",
                "key": "test-computer-key-0000000000000000",
                "capabilities": ["computer_use"],
            },
            actor="test",
        )
        self.computer_id = self.connection.info.id
        self.pump = asyncio.create_task(self._pump(self.connection))

    def _emit(self, event: str, data: dict[str, Any]) -> None:
        assert self.connection is not None
        self.registry.receive(
            self.connection,
            {"type": "event", "capability": "computer_use", "event": event, "data": data},
        )

    async def _pump(self, connection: ComputerConnection) -> None:
        while (outgoing := await connection.outgoing.get()) is not None:
            _request_id, frame = outgoing
            task = asyncio.create_task(self._answer(connection, json.loads(frame)))
            self.answers.add(task)
            task.add_done_callback(self.answers.discard)

    async def _answer(self, connection: ComputerConnection, request: dict[str, Any]) -> None:
        self.operations.append(request["operation"])
        try:
            result = await self.native.execute(request["operation"], request["params"])
            response = {"type": "result", "id": request["id"], "ok": True, "result": result}
        except Exception as error:
            response = {
                "type": "result",
                "id": request["id"],
                "ok": False,
                "error": {"code": getattr(error, "code", "unexpected"), "message": str(error)},
            }
        frame = encode_native_frame(response, binary_results=True)
        self.registry.receive(
            connection,
            decode_binary_result(frame) if isinstance(frame, bytes) else json.loads(frame),
        )

    async def disconnect(self) -> None:
        assert self.connection is not None
        self.registry.disconnect(self.connection)
        await self.native.disconnected()
        if self.pump is not None:
            await self.pump
        if self.answers:
            await asyncio.gather(*tuple(self.answers))

    async def close(self, computer: Harness) -> None:
        assert computer.service._routing is not None
        await computer.service._routing.close()
        await self.disconnect()
        await self.native.close()


def remote_context(computer: Harness, link: NativeLink, **changes: Any):
    return computer.context_for(
        "computer",
        execution={
            "computer_id": link.computer_id,
            "allowed_computer_ids": ["server", link.computer_id],
        },
        **changes,
    )


@pytest.mark.parametrize("image_format", [None, "png", "webp"])
@pytest.mark.parametrize("guard", ["bytes", "pixels", "dimensions"])
async def test_remote_capture_rejects_out_of_bounds_images_before_opening_them(
    monkeypatch: pytest.MonkeyPatch, image_format: str | None, guard: str
) -> None:
    if image_format == "webp" and _remote_wire.preferred_image_format() != "webp":
        pytest.skip("Pillow was built without WebP")
    data = _remote_wire.image_data(Image.new("RGB", (2, 2)), image_format=image_format)
    if guard == "bytes":
        monkeypatch.setattr(_remote_wire, "MAX_SCREENSHOT_BYTES", 1)
    elif guard == "pixels":
        monkeypatch.setattr(_remote_wire, "MAX_CAPTURE_PIXELS", 3)
    expected_size = (1, 2) if guard == "dimensions" else (2, 2)

    def unexpected_open(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Out-of-bounds image reached Pillow")

    monkeypatch.setattr(Image, "open", unexpected_open)
    with pytest.raises(TargetError):
        _remote_wire.image_value(data, expected_size=expected_size)


async def test_quick_chat_remote_window_belongs_only_to_its_connected_computer(
    computer: Harness,
) -> None:
    link = NativeLink(computer.computers)
    await link.connect()
    try:
        link.target.quick_chat[("capture", "d" * 64)] = (
            link.target.windows_[1],
            (700, 100, 1200, 500),
        )
        capture: dict[str, Any] = {
            "computer_id": link.computer_id,
            "receipt": "capture",
            "digest": "d" * 64,
            "width": 500,
            "height": 400,
        }
        bind = computer.service.quick_chat_screenshot
        remote = remote_context(computer, link)
        assert await bind(computer.context, **capture) is None
        assert await bind(remote, **{**capture, "computer_id": link.name}) is None
        assert await bind(remote, lookup_only=True, **capture) is None
        assert link.operations == []
        refs = await bind(remote, **capture)
        assert refs and refs["computer_id"] == link.computer_id
        assert link.operations == ["quick_chat_window"]
        assert not link.target.activity and not link.target.inputs
        link.operations.clear()
        assert await bind(remote, lookup_only=True, **capture) == refs
        assert link.operations == []
        click = {
            "action": "left_click",
            "coordinate": [4, 8],
            "screenshot_id": refs["screenshot_id"],
        }
        assert not (await computer.call("computer", click))["ok"]
        assert (await computer.call("computer", click, remote))["ok"]
        assert computer.target.inputs == []
        assert link.target.inputs[0][:3] == ("click", 704, 108)
        await link.disconnect()
        await link.connect()
        assert await bind(remote_context(computer, link), lookup_only=True, **capture) is None
    finally:
        await link.close(computer)


@pytest.mark.parametrize("hotkey_available", [True, False])
async def test_remote_calls_keep_policy_images_and_input_on_the_selected_computer(
    computer: Harness,
    hotkey_available: bool,
) -> None:
    link = NativeLink(computer.computers, hotkey_available=hotkey_available)
    await link.connect()
    try:
        server_context = computer.context_for("computer")
        assert (await computer.call("computer", {"action": "screenshot"}, server_context))["ok"]
        server_image = server_context.result_media[-1]["filename"].removesuffix(".png")
        remote = remote_context(computer, link)
        result = await computer.call(
            "computer", {"action": "screenshot", "computer_id": "Laptop"}, remote
        )
        assert result["ok"]
        local_image, remote_image = images(server_context)[0], images(remote)[0]
        assert remote_image.format == "PNG"
        assert remote_image.size == local_image.size
        assert remote_image.tobytes() == local_image.tobytes()
        assert (
            remote.result_media[-1]["screenshot_target"]
            != server_context.result_media[-1]["screenshot_target"]
        )
        assert "Ignored computer_id" not in result["data"]["content"]
        filtered_release = await computer.call(
            "computer_apps",
            {"action": "release", "filter": "Paint", "computer_id": "Laptop"},
            computer.context_for("computer_apps", execution=remote.execution),
        )
        assert (
            not filtered_release["ok"] and "whole desktop" in filtered_release["error"]["message"]
        )
        status = await computer.api.operations.invoke("control", {"action": "status"})
        assert status["computer_id"] == link.computer_id
        assert status["hotkey_available"] is hotkey_available
        remote_image = remote.result_media[-1]["filename"].removesuffix(".png")
        assert remote_image != server_image
        wrong = await computer.call(
            "computer",
            {"action": "left_click", "coordinate": [10, 10], "screenshot_id": server_image},
            remote_context(computer, link),
        )
        assert wrong["error"]["code"] == "invalid_arguments"
        assert link.target.inputs == computer.target.inputs == []
        result = await computer.call(
            "computer",
            {"action": "left_click", "coordinate": [10, 10], "screenshot_id": remote_image},
            remote_context(computer, link),
        )
        assert result["ok"]
        assert link.target.inputs[0][:3] == ("click", 110, 110)
        assert computer.target.inputs == []

        denied = await computer.call(
            "computer", {"action": "type", "text": "no", "computer_id": "Laptop"}
        )
        assert denied["error"]["code"] == "computer_not_allowed"
        assert len(link.target.inputs) == 1

        # A server with no native desktop still exposes the remote capability.
        computer.service._unready = "No interactive server desktop"
        assert computer.service.ready()
        assert (
            await computer.call(
                "computer", {"action": "screenshot"}, remote_context(computer, link)
            )
        )["ok"]
        status = await computer.api.operations.invoke("control", {})
        assert {item["computer_id"] for item in status["controls"] if item["active"]} == {
            "server",
            link.computer_id,
        }
        stopped = await computer.api.operations.invoke(
            "control", {"action": "stop", "control_id": status["control_id"]}
        )
        assert {item["computer_id"] for item in stopped["controls"] if item["active"]} == {"server"}
        action = {"action": "type", "text": "must not arrive"}
        refused = await computer.call("computer", action, remote)
        assert refused["error"]["code"] == "computer_use_interrupted"
        await link.disconnect()
        await link.connect("replacement")
        # A restart must preserve the user's stop and its reason on this Computer only.
        assert (await computer.call("computer", action, remote))["error"] == refused["error"]
        assert len(link.target.inputs) == 1
        local = await computer.call("computer", {"action": "cursor_position"}, server_context)
        assert local["ok"]
        await computer.service.run_end(remote)
        assert (await computer.call("computer", {"action": "screenshot"}, remote))["ok"]
    finally:
        await link.close(computer)


@pytest.mark.parametrize("transient", [False, True])
async def test_remote_readiness_recovers_without_reconnecting(
    computer: Harness, monkeypatch: pytest.MonkeyPatch, transient: bool
) -> None:
    link = NativeLink(computer.computers)
    await link.connect()
    try:
        link.target.reason = "temporarily unavailable"
        if transient:
            readiness = link.target.readiness

            def unavailable():
                raise TargetError("temporary native request failure", "computer_timeout")

            monkeypatch.setattr(link.target, "readiness", unavailable)
        result = await computer.call(
            "computer", {"action": "screenshot"}, remote_context(computer, link)
        )
        assert result["error"]["code"] == (
            "computer_timeout" if transient else "computer_use_unavailable"
        )
        link.target.reason = None
        if transient:
            monkeypatch.setattr(link.target, "readiness", readiness)
        result = await computer.call(
            "computer", {"action": "screenshot"}, remote_context(computer, link)
        )
        assert result["ok"]
    finally:
        await link.close(computer)


async def test_slow_native_start_does_not_block_another_computer(
    computer: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow = NativeLink(computer.computers, computer_id="pc_slow", name="Slow desktop")
    fast = NativeLink(computer.computers)
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def readiness():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return None

    monkeypatch.setattr(slow.target, "readiness", readiness)
    await slow.connect()
    await fast.connect()
    context = computer.context_for(
        "computer",
        execution={"computer_id": slow.computer_id, "allowed_computer_ids": [slow.computer_id]},
    )
    pending = asyncio.create_task(computer.call("computer", {"action": "screenshot"}, context))
    try:
        await entered.wait()
        result = await computer.call(
            "computer", {"action": "screenshot"}, remote_context(computer, fast)
        )
        assert result["ok"] and not pending.done()
    finally:
        release.set()
        await pending
        await fast.close(computer)
        await slow.close(computer)


@pytest.mark.parametrize("cancel_hook", [False, True])
async def test_run_end_retires_all_computers_while_another_run_holds_one_desktop(
    computer: Harness, monkeypatch: pytest.MonkeyPatch, cancel_hook: bool
) -> None:
    busy = NativeLink(computer.computers, computer_id="pc_busy", name="Busy")
    stopped = NativeLink(computer.computers)
    await busy.connect()
    await stopped.connect()
    entered, finish = asyncio.Event(), asyncio.Event()

    async def pause(seconds: float, stop: asyncio.Event) -> bool:
        entered.set()
        await finish.wait()
        return stop.is_set()

    pending = None
    try:
        busy.target.pointer = computer.target.pointer = (200, 150)
        press = {"action": "left_mouse_down"}
        assert (await computer.call("computer", press, remote_context(computer, busy)))["ok"]
        other = remote_context(computer, stopped)
        assert (await computer.call("computer", {"action": "screenshot"}, other))["ok"]
        stopped.native._stop_from_hotkey(stopped.native._owner)
        refused = await computer.call("computer", {"action": "cursor_position"}, other)
        assert refused["error"]["code"] == "computer_use_interrupted"
        assert (await computer.computer(**press))["ok"]

        monkeypatch.setattr(extension, "_sleep", pause)
        waiting = remote_context(computer, busy, run_id="other")
        pending = asyncio.create_task(
            computer.call("computer", {"action": "wait", "duration": 100}, waiting)
        )
        await entered.wait()
        hook = asyncio.create_task(computer.service.run_end(computer.context))
        await asyncio.sleep(0)  # let the Hook reach its first wait
        assert computer.target.activity == [True, False]
        if cancel_hook:
            hook.cancel()
            with pytest.raises(asyncio.CancelledError):
                await hook
        else:
            await hook
        await computer.service._on_worker(lambda: None)
        assert computer.target.released == 1
        assert (await computer.call("computer", {"action": "screenshot"}, other))["ok"]
        assert not pending.done() and busy.target.released == 0

        finish.set()
        assert (await pending)["ok"]
        # A subsequent call observes the release ordered behind the active call.
        assert (await computer.call("computer", {"action": "cursor_position"}, waiting))["ok"]
        assert busy.target.released == 1
    finally:
        finish.set()
        if pending is not None:
            await pending
        await busy.close(computer)
        await stopped.close(computer)


@pytest.mark.parametrize("late_reply", [False, True])
async def test_lost_native_stop_is_reconciled_before_a_new_control(
    computer: Harness, monkeypatch: pytest.MonkeyPatch, late_reply: bool
) -> None:
    link = NativeLink(computer.computers)
    await link.connect()
    try:
        assert (
            await computer.call(
                "computer", {"action": "screenshot"}, remote_context(computer, link)
            )
        )["ok"]
        link.native._emit = lambda *_: None
        assert link.native._hotkey is not None
        link.native._stop_from_hotkey(link.native._owner)
        # Simulate idle expiry before another reply/event can reach the server.
        assert computer.service._routing is not None
        service = computer.service._routing._remotes[link.computer_id].service
        service._end_control()
        if late_reply:
            execute = link.native.execute

            async def delay_notification(operation, params):
                result = await execute(operation, params)
                if operation == "readiness":
                    result.pop("stopped_control_ids", None)
                return result

            monkeypatch.setattr(link.native, "execute", delay_notification)
        result = await computer.call(
            "computer",
            {"action": "type", "text": "must not arrive"},
            remote_context(computer, link),
        )
        assert result["error"]["code"] == "computer_use_interrupted"
        assert link.target.inputs == []
        fresh = await computer.call(
            "computer", {"action": "screenshot"}, remote_context(computer, link, run_id="next_run")
        )
        assert fresh["ok"]
        await link.disconnect()
        await link.connect("replacement")
        apps = computer.context_for(
            "computer_apps", execution=remote_context(computer, link).execution
        )
        computer.ask_per_app()
        # Stop wins over the replacement's missing approval and lost window references.
        for target in ({"app": "Notepad"}, {"window_id": "expired"}):
            refused = await computer.call("computer_apps", {"action": "open", **target}, apps)
            assert refused["error"]["code"] == "computer_use_interrupted"
        assert not link.target.opened
        assert (await computer.call("computer_apps", {"action": "list"}, apps))["ok"]
        assert (await computer.grant("Notepad", context=apps))["ok"]
        assert (await computer.call("computer_apps", {"action": "release"}, apps))["ok"]
    finally:
        await link.close(computer)


async def test_remote_drag_batches_hit_tests_and_capture_is_bounded(
    computer: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    link = NativeLink(computer.computers)
    display = replace(link.target.displays_[0], width=5120, height=2880)
    link.target.displays_ = [display]
    monkeypatch.setattr(link.target, "capture", lambda _: Image.new("RGB", (5120, 2880), "white"))
    await link.connect()
    try:
        context = remote_context(computer, link)
        result = await computer.call(
            "computer", {"action": "screenshot", "view": "display"}, context
        )
        assert result["ok"]
        assert images(context)[0].width <= 1568
        link.operations.clear()
        result = await computer.call(
            "computer",
            {"action": "left_click_drag", "path": [[40 + i % 20, 40] for i in range(200)]},
            remote_context(computer, link),
        )
        assert result["ok"]
        assert link.operations.count("snapshot") <= 3
        assert "window_at" not in link.operations and "capture" not in link.operations
        assert link.operations.count("capture_region") == 1
    finally:
        await link.close(computer)


@pytest.mark.parametrize(
    ("tool", "arguments", "expected"),
    [
        ("computer", {"action": "type", "text": "no"}, "computer_use_interrupted"),
        ("computer_batch", {"actions": [{"action": "screenshot"}]}, "computer_use_interrupted"),
        ("computer_apps", {"action": "open", "app": "Notepad"}, "computer_use_interrupted"),
        ("computer_apps", {"action": "list"}, "computer_use_state_expired"),
    ],
)
async def test_disconnect_after_readiness_reports_the_stop_only_for_calls_taking_control(
    computer: Harness, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict, expected: str
) -> None:
    link = NativeLink(computer.computers)
    await link.connect()
    try:
        context = remote_context(computer, link)
        assert (await computer.call("computer", {"action": "screenshot"}, context))["ok"]
        answer = link._answer

        async def disconnect_after_reply(connection, request):
            await answer(connection, request)
            if request["operation"] == "readiness":
                link.registry.disconnect(connection)

        monkeypatch.setattr(link, "_answer", disconnect_after_reply)
        call = computer.context_for(tool, execution=context.execution)
        result = await computer.call(tool, arguments, call)
        assert result["error"]["code"] == expected
        assert not link.target.inputs and not link.target.opened
        await link.disconnect()
        await link.connect()
    finally:
        await link.close(computer)


@pytest.mark.parametrize("instance_id", ["app_running", "replacement"])
async def test_reconnect_stops_the_old_run_and_invalidates_its_screen_references(
    computer: Harness, monkeypatch: pytest.MonkeyPatch, instance_id: str
) -> None:
    link = NativeLink(computer.computers)
    await link.connect()
    try:
        context = remote_context(computer, link)
        assert (await computer.call("computer", {"action": "screenshot"}, context))["ok"]
        screenshot_id = context.result_media[-1]["filename"].removesuffix(".png")
        assert computer.service._routing is not None
        service = computer.service._routing._remotes[link.computer_id].service
        queued = asyncio.Event()
        active_call = service._active_call

        @asynccontextmanager
        async def observe_queue(context, desktop):
            queued.set()
            async with active_call(context, desktop):
                yield

        monkeypatch.setattr(service, "_active_call", observe_queue)
        await service._lock.acquire()
        pending = asyncio.create_task(
            computer.call(
                "computer",
                {"action": "type", "text": "must not survive reconnect"},
                remote_context(computer, link, run_id="queued_run"),
            )
        )
        try:
            await queued.wait()
            await link.disconnect()
            await computer.service._routing._remotes[link.computer_id].target.drain()
        finally:
            # Hold admission until the same native instance has reconnected.
            await link.connect()
            service._lock.release()
        assert (await pending)["error"]["code"] == "computer_use_state_expired"
        computer.ask_per_app()
        apps = computer.context_for("computer_apps", execution=context.execution, run_id="next_run")
        listed = await computer.call("computer_apps", {"action": "list"}, apps)
        assert listed["ok"], listed
        assert (await computer.grant("Notepad", context=apps))["ok"]
        await link.disconnect()
        offline = await computer.call(
            "computer", {"action": "type", "text": "no"}, remote_context(computer, link)
        )
        assert offline["error"]["code"] == "computer_offline"
        await link.connect(instance_id)
        stopped = await computer.call(
            "computer", {"action": "type", "text": "no"}, remote_context(computer, link)
        )
        assert stopped["error"]["code"] == "computer_use_interrupted"
        stale = await computer.call(
            "computer",
            {"action": "left_click", "coordinate": [10, 10], "screenshot_id": screenshot_id},
            remote_context(computer, link, run_id="next_run"),
        )
        assert stale["error"]["code"] == "invalid_arguments"
        denied = await computer.call(
            "computer",
            {"action": "type", "text": "no"},
            remote_context(computer, link, run_id="next_run"),
        )
        assert denied["error"]["code"] == "access_required"
        assert link.target.inputs == []
        assert (await computer.grant("Notepad", context=apps))["ok"]
        fresh = await computer.call(
            "computer", {"action": "screenshot"}, remote_context(computer, link, run_id="next_run")
        )
        assert fresh["ok"]
        current = computer.service._routing._remotes[link.computer_id].service
        await link.disconnect()
        await computer.computers.forget(link.computer_id)
        routing = computer.service._routing
        await asyncio.gather(*tuple(routing._closing))
        assert link.computer_id not in routing._remotes
        for retired in (service, current):
            assert retired._closed
            assert retired._executor is not None and retired._executor._shutdown
    finally:
        await link.close(computer)
