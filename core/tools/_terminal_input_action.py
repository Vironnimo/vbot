"""Validate and send one Agent input, then report the program response."""

from __future__ import annotations

import contextlib
import json
from typing import Any

from core.permissions import CommandChecker
from core.tools.arguments import (
    optional_int,
    optional_string,
    required_string,
)
from core.tools.contracts import ToolContractError
from core.tools.terminal_manager import (
    TERMINAL_INPUT_MAX_CHARS,
    TerminalClosedError,
    TerminalManager,
    TerminalStaleScreenError,
)
from core.tools.tools import (
    JsonObject,
    ToolContext,
    tool_failure,
    tool_success,
)

from ._terminal_definition import (
    TERMINAL_KEYS,
    TERMINAL_REPLY_SECONDS,
    TERMINAL_WAIT_DEFAULT_SECONDS,
)
from ._terminal_observation import (
    _acknowledge_after_persistence,
    _matched_line,
    _new_output,
    _screen_allowed,
    _wait_end,
    _wait_unless_released,
)
from ._terminal_permissions import (
    PreparationChangedError,
    UnfollowableInput,
    authorize_input,
    permission_scope,
    screen_hidden_note,
)
from ._terminal_results import (
    _PAUSED_TEXT,
    _REPLY_PENDING_TEXT,
    _call,
    _capped_wait_note,
    _terminal_facts,
    _terminal_info,
    _unknown_key_message,
    _unread_output_result,
    _update_result,
    _wait_ended_notes,
    _wait_pattern,
    _wait_seconds,
    _with_notes,
)
from ._terminal_target import (
    _owner,
)


async def _handle_input(
    terminal_manager: TerminalManager,
    context: ToolContext,
    arguments: JsonObject,
    command_checker: CommandChecker | None,
) -> JsonObject:
    terminal_id = required_string(arguments.get("terminal_id"), field_name="terminal_id")
    raw_data = arguments.get("data")
    if raw_data is not None and not isinstance(raw_data, str):
        raise ToolContractError("terminal was not run: data must be text.")
    if raw_data == "":
        raw_data = None
    text = arguments.get("text")
    if text is not None and not isinstance(text, str):
        raise ToolContractError("terminal was not run: text must be text.")
    if text == "":
        text = None
    key = optional_string(arguments.get("key"), field_name="key")
    if key == "":
        key = None
    if raw_data is not None and (text is not None or key is not None):
        raise ToolContractError(
            "terminal was not run: data is sent exactly as given, so it cannot be combined "
            'with text or key; put the whole sequence in data (end it with "\\r" to press '
            "Enter), or send text and key without data."
        )
    if key is not None and key not in TERMINAL_KEYS:
        raise ToolContractError(_unknown_key_message(key))
    # The schema checked references. The terminal receives their substituted values.
    for field, value in (("text", text), ("data", raw_data)):
        if isinstance(value, str) and len(value) > TERMINAL_INPUT_MAX_CHARS:
            raise ToolContractError(
                f"No input was sent. {field} exceeds {TERMINAL_INPUT_MAX_CHARS} characters "
                "after expanding references. Use smaller inputs and send the final key only once."
            )
    # A pattern or a longer wait after input is accepted for other harnesses'
    # habits, not advertised; a pattern makes input wait as wait does.
    pattern, pattern_notes = await _wait_pattern(arguments)
    seconds, notes, capped = _wait_seconds(
        arguments,
        default=TERMINAL_WAIT_DEFAULT_SECONDS if pattern is not None else TERMINAL_REPLY_SECONDS,
    )
    notes.extend(pattern_notes)
    expected_revision = optional_int(
        arguments.get("expected_screen_revision"),
        field_name="expected_screen_revision",
        default=None,
        minimum=0,
    )
    owner = _owner(context)
    info = terminal_manager.terminal(terminal_id, owner)
    prior_attention_revision = info.attention_revision if info.attention is not None else None
    revision_before_input = info.attention_revision
    scope = permission_scope(context.permissions)

    def prompt_identity() -> tuple[Any, ...]:
        current = terminal_manager.shell_state(terminal_id, owner)
        shell = terminal_manager.terminal(terminal_id, owner).shell
        if current is None:
            return (shell, None)
        return (
            shell,
            current,
            current.at_prompt,
            current.prompt_count,
            current.cwd,
            current.line(),
        )

    prepared_prompt = prompt_identity()
    live_call = context._weak_call()

    async def check_input_state() -> None:
        if permission_scope(live_call().permissions) != scope:
            raise PreparationChangedError(
                "No input was sent. Permission Rules changed while the terminal was "
                "prepared. Call terminal again."
            )
        if prompt_identity() != prepared_prompt:
            raise PreparationChangedError(
                "No input was sent. The terminal prompt changed while the input was "
                "prepared. Call terminal again."
            )
        current = terminal_manager.terminal(terminal_id, owner)
        if current.finished or current.finished_at is not None:
            raise TerminalClosedError("Terminal Session is no longer running")
        if expected_revision is not None and expected_revision != current.screen_revision:
            raise TerminalStaleScreenError("Terminal screen changed")

    context.add_permission_recheck(check_input_state)
    await check_input_state()
    checked = await authorize_input(
        command_checker,
        context,
        terminal_manager.shell_state(terminal_id, owner),
        info.shell,
        data=raw_data,
        text=text,
        key=key,
        arguments=context.public_arguments or arguments,
    )
    if isinstance(checked, UnfollowableInput):
        return tool_failure("permission_denied", checked.message(), retryable=False)
    if scope is None and checked is None:
        # An unrestricted unfollowable key intentionally forgets the tracked line.
        prepared_prompt = prompt_identity()
    if context.permissions.restricted and checked is not None and expected_revision is None:
        expected_revision = info.screen_revision
    await context.revalidate_permissions()
    await context.commit_prepared_secrets()
    await context.revalidate_permissions()
    sent = await terminal_manager.send_input(
        terminal_id,
        owner,
        data=raw_data if isinstance(raw_data, str) else None,
        text=text if isinstance(text, str) else None,
        key=key,
        expected_screen_revision=expected_revision,
        origin_run_id=context.run_id,
        execution_owner=context.execution_owner,
    )
    if checked is not None:
        checked.sent(pasted=bool(sent.get("pasted")))
    if not sent["characters_sent"]:
        return tool_success(
            {
                "terminal_id": terminal_id,
                "note": "Nothing was typed, because text, key and data were empty. To see what "
                f"the terminal shows, call terminal {_call('status', terminal_id)}.",
            }
        )
    if prior_attention_revision is not None:
        context.after_result_persisted(
            lambda: terminal_manager.acknowledge_attention(
                terminal_id, owner, prior_attention_revision
            )
        )
    typed: JsonObject = {}
    if isinstance(text, str) and ("\n" in text or "\r" in text):
        # Whether the lines went as one pasted block, or each line break as Enter.
        typed["pasted"] = bool(sent.get("pasted"))
    if typed.get("pasted") and isinstance(text, str) and "\x1b[201~" in text:
        notes.append("The embedded bracketed-paste end marker was removed from text.")
    if isinstance(text, str) and key is None and raw_data is None:
        notes.insert(
            0,
            "Line breaks pressed Enter; the last line was sent without Enter."
            if typed.get("pasted") is False
            else "Sent without Enter.",
        )
    key_unsent = sent.get("key_unsent")
    if key_unsent == "ended":
        # The program ended on the text, as on "q" for quit: typing it again
        # would repeat what it did.
        notes.insert(0, f'Text was typed, but key "{key}" was not sent: terminal input had closed.')
    elif key_unsent == "refused":
        press = json.dumps({"action": "input", "terminal_id": terminal_id, "key": key})
        notes.insert(
            0,
            f'Text was typed, but the terminal refused key "{key}". To press it, call '
            f"terminal {press}.",
        )
    matched: list[str] = []
    try:
        if pattern is not None:
            # A long wait is no typing: the program works without the focus.
            await terminal_manager.release_focus(terminal_id, owner)
            ended = await _wait_unless_released(
                context,
                terminal_manager.wait(
                    terminal_id,
                    owner,
                    seconds=seconds,
                    pattern=pattern,
                    after_revision=revision_before_input,
                    on_match=matched.append,
                ),
            )
        else:
            # The reply: the output pauses after the input, as start's first screen does.
            ended = await terminal_manager.wait_for_reply(
                terminal_id,
                owner,
                seconds=seconds,
                after_quiet=None if key_unsent == "ended" else int(sent["quiet_boundaries"]),
            )
        snapshot = await _new_output(terminal_manager, context, terminal_id, owner)
    except Exception as error:
        # The input was sent: a screen that cannot be read must not hide that.
        data = _unread_output_result(
            terminal_manager, terminal_id, error, done="The input was sent"
        )
        return tool_success(_with_notes({**data, **typed}, notes))
    finally:
        with contextlib.suppress(Exception):
            await terminal_manager.release_focus(terminal_id, owner)
    if not await _screen_allowed(terminal_manager, context, terminal_id, owner):
        current = _terminal_info(terminal_manager, terminal_id)
        data = {**_terminal_facts(current, owner), "note": screen_hidden_note()}
        return tool_success(_with_notes({**data, **typed}, notes))
    notes.extend(_wait_ended_notes(ended, pattern=pattern is not None, seconds=seconds))
    if capped and ended == "timeout":
        notes.append(_capped_wait_note())
    data = _update_result(snapshot)
    _acknowledge_after_persistence(terminal_manager, context, owner, snapshot)
    if pattern is not None:
        data["wait_ended"] = _wait_end(ended, data)
    elif snapshot.get("state") == "working":
        # The reply paused or ran out of time while the program still works.
        data["next"] = _REPLY_PENDING_TEXT
    elif data["state"] == "running" and snapshot.get("idle_reason") != "declared":
        # Its work ended only by evidence: it can go on without declaring it.
        data["next"] = _PAUSED_TEXT
    if matched:
        data["matched"] = _matched_line(matched[0], programmatic=context.programmatic)
    result = _with_notes({**data, **typed}, notes)
    if "next" in result:
        # What to do next closes the result, after what was typed.
        result["next"] = result.pop("next")
    return tool_success(result)
