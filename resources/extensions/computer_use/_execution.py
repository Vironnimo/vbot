"""Single-action feedback and atomic batches sharing the same native steps."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from core.utils.workers import settle_before_cancelling

from ._actions import Action
from ._desktop import CallRefusedError, Desktop
from ._presentation import _STOPPED_ADVICE, _batch_error
from .target import CaptureChangedError, InputInterrupted, TargetError

if TYPE_CHECKING:
    from .extension import ComputerUseService

# After input, the screen gets this long to react before the result's screenshot.
SETTLE_SECONDS = 0.5
# Between two input actions of a batch, so menus and focus can follow.
STEP_SETTLE_SECONDS = 0.2


class ActionExecution:
    """An admitted call on one desktop, with frames resolved before input."""

    def __init__(self, control: ComputerUseService, desktop: Desktop) -> None:
        self.control = control
        self.desktop = desktop

    async def single(self, action: Action) -> str:
        desktop = self.desktop
        frame = await self.control._on_worker(desktop.frame, action)
        desktop.check_bounds(action, frame)
        lines: list[str] = []
        try:
            if action.sends_input:
                self.control._check_stop()
            done = await self._step(action, frame)
            if action.name == "wait":
                lines.append(f"Waited {action.seconds:g} s.")
                lines.append(await self.control._capture_image(desktop.screenshot))
            elif action.sends_input:
                desktop.completed_action = f"Done: {done}."
                lines.append(desktop.completed_action)
                if action.name != "left_mouse_down":
                    await self.control._pause(SETTLE_SECONDS)
                    lines.append(await self.control._capture_image(desktop.screenshot))
            else:
                lines.append(done)
        except InputInterrupted:
            if desktop.completed_action is not None:
                raise TargetError(
                    f"{self.control._stopped_text()} before the following screenshot. "
                    f"Held keys and buttons were released. {_STOPPED_ADVICE}",
                    "computer_use_interrupted",
                ) from None
            sent = desktop.input_started and action.sends_input
            raise TargetError(
                f"{self.control._stopped_text()} during {action.describe()}"
                + ("; it may have been partly sent" if sent else "")
                + f". Held keys and buttons were released. {_STOPPED_ADVICE}",
                "computer_use_interrupted",
            ) from None
        except CaptureChangedError:
            raise
        except Exception:
            await self.control._screen_after_failure(desktop)
            raise
        return "\n".join([*lines, *action.notes])

    async def _act(self, action: Action, frame: Any) -> str:
        desktop = self.desktop
        failed = False
        try:
            done = await self.control._on_worker(
                desktop.act, action, frame, interrupt_on_cancel=True
            )
            if action.name == "hold_key":
                await self.control._pause(action.seconds)
        except BaseException as error:
            failed = True
            if isinstance(error, asyncio.CancelledError):
                self.control.interrupt(source="run_cancel")
            if action.name == "left_mouse_up":
                await self.control._release_button(desktop.context)
            raise
        finally:
            if action.name == "hold_key" and self.control._executor is not None:
                try:
                    await settle_before_cancelling(
                        asyncio.wrap_future(self.control._executor.submit(desktop.target.end_hold))
                    )
                except Exception:
                    if not failed:
                        raise
                    self.control.api.logger.exception(
                        "Computer Use could not release keys after failure"
                    )
        with self.control._control_lock:
            if action.name == "left_mouse_down" and not self.control._stop.is_set():
                self.control._held_run = desktop.context.run_id or ""
            elif action.name == "left_mouse_up":
                self.control._held_run = None
        return done

    async def batch(self, actions: list[Action]) -> str:
        desktop = self.desktop
        frames = []
        for number, action in enumerate(actions, start=1):
            try:
                frame = await self.control._on_worker(desktop.frame, action)
                desktop.check_bounds(action, frame)
                frames.append(frame)
            except CallRefusedError as refusal:
                raise CallRefusedError(
                    refusal.code, f"Action {number}: {refusal} Nothing was run."
                ) from None
        lines: list[str] = []
        sent = False
        number = 0
        step_started = False
        try:
            for number, (action, frame) in enumerate(zip(actions, frames, strict=True), start=1):
                step_started = False
                if action.sends_input and sent:
                    await self.control._pause(STEP_SETTLE_SECONDS)
                self.control._check_stop()
                step_started = True
                lines.append(f"{number}. {await self._step(action, frame)}")
                lines.extend(f"   {note}" for note in action.notes)
                sent = sent or action.sends_input
        except Exception as error:
            if not isinstance(error, CallRefusedError | TargetError):
                self.control.api.logger.exception("Computer Use computer_batch call failed")
                error = TargetError("Computer Use failed unexpectedly.", "computer_use_failed")
            if not isinstance(error, InputInterrupted | CaptureChangedError):
                await self.control._screen_after_failure(desktop)
            raise _batch_error(
                error,
                actions,
                number,
                lines,
                self.control._stopped_text(),
                desktop.failure_screen,
                input_started=desktop.input_started,
                step_started=step_started,
            ) from None
        if sent and actions[-1].name != "screenshot":
            try:
                await self.control._pause(SETTLE_SECONDS)
                lines.append(await self.control._capture_image(desktop.screenshot))
            except InputInterrupted:
                raise TargetError(
                    f"{self.control._stopped_text()} after all {len(actions)} actions ran, before "
                    f"the final screenshot. {_STOPPED_ADVICE}\n" + "\n".join(lines),
                    "computer_use_interrupted",
                ) from None
            except Exception as error:
                code = "computer_use_failed"
                if isinstance(error, CallRefusedError | TargetError):
                    code = error.code
                    if code == "invalid_arguments":
                        code = "screen_changed"
                else:
                    self.control.api.logger.exception("Computer Use final batch screenshot failed")
                raise TargetError(
                    f"All requested actions ran, but the final screenshot failed: {error}. "
                    "Take a screenshot before repeating any input.\nActions that ran:\n"
                    + "\n".join(lines),
                    code,
                ) from None
        return f"Ran {len(actions)} actions:\n" + "\n".join(lines)

    async def _step(self, action: Action, frame: Any) -> str:
        desktop = self.desktop
        if action.name == "screenshot":
            return await self.control._capture_image(
                desktop.screenshot, action.display, action.view, action.window_id
            )
        if action.name == "inspect":
            return await self.control._on_worker(desktop.inspect, action)
        if action.name == "zoom":
            return await self.control._capture_image(desktop.zoom, frame, action)
        if action.name == "cursor_position":
            return await self.control._on_worker(desktop.cursor, frame)
        if action.name == "wait":
            await self.control._pause(action.seconds)
            return action.describe()
        return await self._act(action, frame)
