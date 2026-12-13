"""Desktop app listing and failure presentation; no desktop-control ownership."""

from __future__ import annotations

from typing import Any

from ._actions import Action
from ._desktop import CallRefusedError, Desktop
from ._screens import describe_displays
from .target import AppInfo, InputInterrupted, TargetError

_LIST_LIMIT = 25
_STOPPED_ADVICE = (
    "Computer Use stays off until the user's next message: do not try to operate the computer "
    "again in this reply. Tell the user what you did and what is left."
)


def _listing(desktop: Desktop, query: Any, programmatic: bool) -> str:
    """The text of ``computer_apps list``; runs on the desktop worker thread."""
    target, access = desktop.target, desktop.access
    apps = target.apps()
    if not access.ask:
        lines = ["Access: you may operate every app; no approval is needed."]
    elif access.state.grants:
        lines = [
            "Access: the user approves each app for this Session. Approved: "
            f"{access.state.describe()}."
        ]
    else:
        lines = [
            "Access: the user approves each app for this Session, and none is approved yet. "
            'Ask with computer_apps {"action":"request","apps":["..."],"reason":"..."}.'
        ]
    lines.append("Displays:\n" + describe_displays(target.displays(), access.state.shown))

    def described(app: AppInfo) -> str:
        return app.name if access.allows(app) else f"{app.name} (not approved)"

    running = sorted({app.name: app for app in apps if app.running}.values(), key=_name)
    lines.append("Running apps: " + (", ".join(described(app) for app in running) or "none") + ".")
    if isinstance(query, str) and query.strip():
        text = query.strip().casefold()
        found = sorted(
            {app.name: app for app in apps if text in app.name.casefold()}.values(), key=_name
        )
        selected = found if programmatic else found[:_LIST_LIMIT]
        shown = ", ".join(described(app) for app in selected)
        more = (
            f", and {len(found) - _LIST_LIMIT} more; use a longer query"
            if len(found) > len(selected)
            else ""
        )
        lines.append(f'Installed apps matching "{query.strip()}": {shown or "none"}{more}.')
    else:
        lines.append('Search installed apps with {"action":"list","query":"..."}.')
    return "\n".join(lines)


def _name(app: AppInfo) -> str:
    return app.name.casefold()


def _sent_text(desktop: Desktop | None) -> str:
    if desktop is not None and desktop.completed_action is not None:
        return desktop.completed_action
    if desktop is not None and desktop.failure_screen is not None:
        return "Input may have been sent."
    if desktop is not None and desktop.input_started:
        return "Input may have been sent; take a screenshot before repeating it."
    return "No input was sent."


def _with_screen(message: str, desktop: Desktop | None) -> str:
    """*message* followed by the screenshot taken after the failure, if any."""
    if desktop is None or desktop.failure_screen is None:
        return message
    return f"{message}\nThe screen now: {desktop.failure_screen}"


def _unexpected_text(desktop: Desktop | None) -> str:
    """Error text for an unexpected handler failure, without leaking Python class names."""
    if desktop is not None and desktop.completed_action is not None:
        return (
            f"{desktop.completed_action}\n"
            "Computer Use failed unexpectedly while taking the following screenshot. "
            "Take a screenshot before repeating any input."
        )
    if desktop is not None and desktop.failure_screen is not None:
        return _with_screen(
            "Input may have been sent. Computer Use failed unexpectedly. "
            "Check the screenshot below before repeating any input.",
            desktop,
        )
    if desktop is not None and desktop.input_started:
        return (
            "Input may have been sent. Computer Use failed unexpectedly. "
            "Take a screenshot before repeating any input."
        )
    return (
        "No input was sent. Computer Use failed unexpectedly. "
        "Try again or take a screenshot; if it keeps failing, tell the user."
    )


def _target_text(error: TargetError, desktop: Desktop | None) -> str:
    message = str(error).rstrip()
    if desktop is not None and desktop.completed_action is not None:
        return f"{desktop.completed_action}\n{message}"
    if error.code in {"computer_use_failed", "computer_use_unavailable"}:
        return f"{message} {_sent_text(desktop)}"
    return message


def _batch_error(
    error: CallRefusedError | TargetError,
    actions: list[Action],
    number: int,
    lines: list[str],
    stopped: str,
    shot: str | None = None,
    *,
    input_started: bool = False,
    step_started: bool = False,
) -> Exception:
    """The error of a batch stopped at action *number*, naming the steps that ran.

    *shot* is the text of a screenshot taken after the failure, which the
    caller appends to the message.
    """
    action = actions[number - 1]
    ran = (
        "Actions that ran"
        + (
            ""
            if shot or isinstance(error, InputInterrupted)
            else " (take a screenshot to see the current state)"
        )
        + ":\n"
        + "\n".join(lines)
        if lines
        else "No action ran before it."
    )
    rest = len(actions) - number
    skipped = f" The remaining {rest} did not run." if rest else ""
    if isinstance(error, InputInterrupted):
        partial = (
            f" Action {number} may have sent some input before it stopped."
            if step_started and action.sends_input
            else f" No input was sent for action {number}."
        )
        message = (
            f"{stopped} during action {number} of {len(actions)} ({action.describe()}).{skipped} "
            f"Held keys and buttons were released.{partial} {_STOPPED_ADVICE}\n{ran}"
        )
        return TargetError(message, "computer_use_interrupted")
    detail = str(error).rstrip()
    if isinstance(error, TargetError) and error.code in {
        "computer_use_failed",
        "computer_use_unavailable",
        "invalid_arguments",
    }:
        if action.sends_input:
            detail += (
                " Input may have been sent."
                if shot
                else " Input may have been sent; take a screenshot before repeating it."
            )
        else:
            detail += " No input was sent."
    message = f"Action {number} of {len(actions)} ({action.name}) failed: {detail}{skipped}\n{ran}"
    if isinstance(error, CallRefusedError):
        code = (
            "screen_changed" if input_started and error.code == "invalid_arguments" else error.code
        )
        return CallRefusedError(code, message)
    code = (
        "computer_use_failed" if input_started and error.code == "invalid_arguments" else error.code
    )
    return TargetError(message, code)
