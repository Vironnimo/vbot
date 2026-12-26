"""Edit or steer queued messages, cancel the active Run or stop all Session work."""

from __future__ import annotations

from typing import TYPE_CHECKING

from cli.tui.actions import _current
from cli.tui.dialogs import Picker, TextDialog
from cli.tui.drafts import holds_secret
from cli.tui.mentions import resolve_mentions
from cli.tui.rendering import content_text
from cli.tui.state import JsonObject
from cli.tui.transport import ClientError

if TYPE_CHECKING:
    from cli.tui.app import ConversationApp


def _queue_label(item: JsonObject) -> str:
    if item.get("unavailable"):
        state = "waiting for Session owner"
    elif item.get("steering"):
        state = "steering"
    else:
        state = "queued"
    return f"{state} · {content_text(item.get('content'))}"


async def menu(app: ConversationApp) -> None:
    view = app._require_session("The Queue")
    if view is None:
        return
    key, generation = view.key, view.generation_id

    def still_active() -> bool:
        return _current(app, view, key) and view.generation_id == generation

    response = await app.client.rpc("chat.queue_list", view.params())
    if not still_active():
        return
    app.queue_items = response.get("items", [])
    app._header()
    choices = [(_queue_label(item), item) for item in app.queue_items]
    if not choices:
        app._notice("The Queue is empty.")
        return
    item = await app.push_screen_wait(Picker("Queue · shared with every accessor", choices))
    if not item or not still_active():
        return
    actions = [("Remove from Queue", "remove")]
    if item.get("steerable") and not item.get("steering"):
        actions.insert(0, ("Steer into the current Run", "steer"))
    if item.get("editable"):
        actions.insert(1, ("Edit queued message", "update"))
    action = await app.push_screen_wait(Picker("Queued message", actions))
    if not action or not still_active():
        return
    params = {**view.params(), "item_id": item["id"]}
    if action == "update":
        original = content_text(item.get("content"))
        draft = original
        while True:
            text = await app.push_screen_wait(TextDialog("Edit queued message", draft))
            if text is None or text == original or not still_active():
                return
            if holds_secret(text):
                # The Queue keeps its messages; the composer sends the command alone.
                app._notice(
                    "A /secret command cannot replace a queued message. Send it from the composer."
                )
                return
            try:
                mentions, _ = await resolve_mentions(app.client, view.params(), text)
            except ClientError as error:
                # Only a read failed. Keep the edit for an explicit retry.
                if not still_active():
                    return
                app._notice(str(error), error=True)
                draft = text
                continue
            if not still_active():
                return
            params["content"] = text
            params["expected_content"] = item["content"]
            params["reply_surface"] = "tui"
            if mentions:
                params["file_mentions"] = mentions
            break
    await app.client.rpc(f"chat.queue_{action}", params)
    await app.navigation.refresh(view)


async def stop_run(app: ConversationApp) -> None:
    view = app._require_session("Stopping work")
    if view is None:
        return
    key = view.key
    generation = view.expected_generation_id
    current = await app.client.rpc("chat.timeline", {**view.params(), "limit": 1, "child_limit": 1})
    if not _current(app, view, key):
        return
    if generation and current.get("history_generation") != generation:
        await app.navigation.refresh(view)
        return
    run = current.get("active_run") or {}
    run_id = run.get("run_id", run.get("id"))
    if not run_id:
        app._notice("No active Run. Background work can still continue; use Stop all to end it.")
        return
    await app.client.rpc("chat.cancel", {"run_id": run_id, "reason": "user"})
    app._notice("Stop requested for this Run. Background work continues.")
    await app.navigation.refresh(view)


async def stop_all(app: ConversationApp) -> None:
    view = app._require_session("Stopping work")
    if view is None:
        return
    generation = view.expected_generation_id
    params = view.params()
    if generation:
        params["expected_generation_id"] = generation
    await app.client.rpc("chat.stop_all", params)
    app._notice("Stop all requested. This Session's queued messages remain queued.")
    await app.navigation.refresh(view)
