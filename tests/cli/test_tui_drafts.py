"""Local drafts survive detach without losing concurrent input or replaying a send."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import override

import pytest
from textual.widgets import TextArea

from cli.tui import _timers, run_tui
from cli.tui.app import ConversationApp
from cli.tui.dialogs import Picker
from cli.tui.drafts import DraftStore, draft_record, restore_draft, saved_input_record
from cli.tui.state import Conversation, JsonObject
from cli.tui.transport import ClientError
from core.config_validation import JsonConfigValidationError
from tests.cli.cli_test_support import make_instance
from tests.cli.test_tui import Server


@pytest.mark.parametrize("ssh", [None, {"host": "buildbox", "path": "/srv/repo"}])
def test_draft_storage_preserves_addresses_pending_input_and_unknown_fields(
    tmp_path: Path, ssh: dict[str, str] | None
) -> None:
    store = DraftStore("http://localhost:8420/", directory=tmp_path)
    assert store.load() == {}
    view = Conversation(
        "main@project" if ssh is None else "main",
        ssh_directory=ssh,
        draft="Pending text",
        uncertain=True,
        pending_session_id="ses_example",
        attachments=[{"attachment_id": "att-one", "filename": "file.txt"}],
        mentions=["folder/file.py"],
        mention_roots={"folder/file.py": "buildbox:/srv/repo" if ssh else "/some/project"},
        overrides={"model": "provider/model"},
        uncertain_submission={
            "text": "Earlier text",
            "attachments": [],
            "mentions": [],
            "request": {"input_id": "inp_earlier", "content": "Earlier text"},
        },
    )
    record = draft_record(view)
    assert record is not None
    store.save({view.draft_id: record})
    document = json.loads(store.path.read_text())
    document["future"] = {"enabled": True}
    document["drafts"][view.draft_id]["future_draft"] = "keep"
    store.path.write_text(json.dumps(document), encoding="utf-8")
    reopened = DraftStore("http://localhost:8420", directory=tmp_path)
    restored = restore_draft(view.draft_id, reopened.load()[view.draft_id])
    assert draft_record(restored) == record
    assert restored.mention_roots == view.mention_roots
    if ssh is not None:
        assert restored.params(draft=True, files=True)["ssh_directory"] == ssh
        assert restored.submission("work")["new_session"]["ssh_directory"] == ssh
        assert restored.key != Conversation("main").key
    restored.draft = "Later text"
    changed = draft_record(restored)
    assert changed is not None
    reopened.save({view.draft_id: changed})
    written = json.loads(store.path.read_text())
    assert written["future"] == {"enabled": True}
    assert written["drafts"][view.draft_id]["future_draft"] == "keep"
    assert DraftStore("http://localhost:8421", directory=tmp_path).load() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("settings", [{"model": "test/one::local"}, {"thinking_effort": "minimal"}])
async def test_draft_settings_survive_removing_the_last_text(
    tmp_path: Path, settings: JsonObject
) -> None:
    server = Server()
    store = DraftStore(server.url, directory=tmp_path)
    app = ConversationApp(server, agent_id="main", project_id="one", draft_store=store)
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        view = app.conversation
        assert view is not None and draft_record(view) is None
        view.overrides.update(settings)
        editor = app.query_one("#composer", TextArea)
        editor.load_text("Note")
        await pilot.pause()
        await app.submissions.persist()
        editor.load_text("")
        await pilot.pause()
        await app.submissions.persist()

    assert draft_record(Conversation("main", session="existing", overrides=settings)) is None
    reopened = DraftStore(server.url, directory=tmp_path)
    app = ConversationApp(
        server,
        agent_id="main",
        project_id="one",
        draft_store=reopened,
        restored_drafts=reopened.load(),
    )
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        assert app.conversation is not None and not app.conversation.draft
        assert app.conversation.submission("Hello")["new_session"]["agent_overrides"] == settings
        await pilot.press("f4")
        assert isinstance(app.screen, Picker)
        assert all(value in app.screen.heading for value in settings.values())
        assert not any(method in {"chat.stream", "agent.update"} for method, _ in server.calls)


@pytest.mark.asyncio
async def test_review_distinguishes_workspace_from_the_agent_default_without_replaying() -> None:
    server = Server()
    app = ConversationApp(server, agent_id="main")
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        for selected, project, expected in (
            (False, None, "Agent default"),
            (True, None, "Workspace"),
            (True, "blue", "blue"),
        ):
            view = Conversation("main", project=project, project_selected=selected, uncertain=True)
            request = view.submission("Review me")
            view.uncertain_submission = {"request": copy.deepcopy(request), "text": "Review me"}
            await app.navigation.open(view)
            await pilot.press("ctrl+s", "down", "enter")
            await pilot.pause()
            review = app.screen.query_one("#text", TextArea)
            assert review.read_only and expected in review.text and "Review me" in review.text
            await pilot.press("escape")
            assert view.uncertain_submission["request"] == request and view.uncertain
        assert not any(method == "chat.stream" for method, _ in server.calls)


@pytest.mark.asyncio
async def test_draft_cannot_send_to_a_replacement_at_the_same_session_address() -> None:
    class ReplacingServer(Server):
        @override
        async def rpc(self, method: str, params: JsonObject | None = None) -> JsonObject:
            if method == "chat.stream":
                assert params is not None
                self.calls.append((method, copy.deepcopy(params)))
                assert params["expected_generation_id"] == "original"
                raise ClientError("Original Session replaced", code="domain_error")
            return await super().rpc(method, params)

    server = ReplacingServer()
    server.generation = "original"
    app = ConversationApp(server, agent_id="main")
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        old = app.conversation
        assert old is not None and old.generation_id == "original"
        editor = app.query_one("#composer", TextArea)
        editor.load_text("Draft for the original")
        server.generation = "replacement"
        await app.action_send().wait()
        await app.navigation.refresh(old)

        assert not old.available
        assert editor.text == "Draft for the original"
        await app.action_send().wait()
        assert sum(method == "chat.stream" for method, _ in server.calls) == 1

        selecting = app.action_sessions()
        await pilot.pause()
        await pilot.press("enter")
        await selecting.wait()
        assert app.conversation is not old
        assert app.conversation is not None and app.conversation.generation_id == "replacement"
        assert editor.text == ""
        saved = app.submissions.recovered_drafts[old.draft_id]
        assert saved.generation_id == "original"
        assert saved.draft == "Draft for the original"


@pytest.mark.asyncio
async def test_known_non_delivery_rechecks_selected_files_before_reusing_the_request() -> None:
    class ChangingDirectory(Server):
        root = "/one"
        files = ["first.txt"]
        attempts: list[JsonObject] = []

        @override
        async def rpc(self, method: str, params: JsonObject | None = None) -> JsonObject:
            if method == "files.list":
                assert params is not None
                assert params["session_id"] == "session-one"
                return {"root": self.root, "files": self.files, "entries": []}
            if method == "chat.stream":
                assert params is not None
                self.attempts.append(copy.deepcopy(params))
                if len(self.attempts) == 1:
                    raise ClientError("Server unreachable", state="not_sent")
            return await super().rpc(method, params)

    server = ChangingDirectory()
    app = ConversationApp(server, agent_id="main")
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        view = app.conversation
        assert view is not None
        view.select_mention("first.txt", server.root)
        editor = app.query_one("#composer", TextArea)
        editor.load_text("Use @first.txt now")
        await app.action_send().wait()
        [original] = server.attempts
        assert original["expected_file_root"] == server.root
        for server.root, server.files in (("/other", ["first.txt"]), ("/one", [])):
            await app.action_send().wait()
            assert server.attempts == [original]
            assert editor.text == "Use @first.txt now"
            assert view.retry_submission and view.retry_submission["request"] == original
        server.files = ["first.txt"]
        await app.action_send().wait()
        assert server.attempts == [original, original]
        assert editor.text == ""


@pytest.mark.asyncio
async def test_exact_tui_retry_recovers_receipt_from_a_moved_session() -> None:
    class MovingServer(Server):
        moved = False
        unreachable = False

        @override
        async def rpc(self, method: str, params: JsonObject | None = None) -> JsonObject:
            if method == "chat.stream":
                assert params is not None
                self.calls.append((method, copy.deepcopy(params)))
                if self.unreachable:
                    raise ClientError("Server unreachable", state="not_sent")
                if not self.moved:
                    raise ClientError("Lost response", state="unknown")
                return {
                    "accepted": True,
                    "input_id": params["input_id"],
                    "session_id": "session-one",
                    "agent_id": "moved",
                    "generation_id": "original",
                    "session_moved": True,
                    "session_available": True,
                    "input_state": "started",
                }
            result = await super().rpc(method, params)
            if method == "chat.timeline":
                result["history_generation"] = (
                    "replacement"
                    if self.moved and (params or {}).get("agent_id") == "main"
                    else "original"
                )
            return result

    server = MovingServer()
    app = ConversationApp(server, agent_id="main")
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        view = app.conversation
        assert view is not None and view.generation_id == "original"
        app.query_one("#composer", TextArea).load_text("Send exactly once")
        await app.action_send().wait()
        assert view.uncertain

        server.moved = True
        await app.navigation.refresh(view)
        assert not view.available
        server.unreachable = True
        retry = app.action_send()
        await pilot.pause()
        await pilot.press("down", "down", "down", "down", "enter")
        await retry.wait()
        assert view.uncertain and view.uncertain_submission and view.retry_submission is None

        server.unreachable = False
        retry = app.action_send()
        await pilot.pause()
        await pilot.press("down", "down", "down", "down", "enter")
        await retry.wait()

        first, second, third = [
            params for method, params in server.calls if method == "chat.stream"
        ]
        assert first == second == third
        assert first["expected_generation_id"] == "original"
        assert view.available and not view.uncertain
        assert view.agent == "moved" and view.generation_id == "original"
        assert app.query_one("#composer", TextArea).text == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", ["retry", "restore", "edited", "retired"])
async def test_restored_submission_retains_its_identity_until_the_input_changes(
    tmp_path: Path, recovery: str
) -> None:
    # A first message with a file uses the displayed Project for both the
    # lookup and admission. Its default can change before we reopen the draft.
    implicit_project = recovery in {"restore", "edited", "retry"}
    project_id = None if implicit_project else "one"

    class ReceiptServer(Server):
        admitted = False

        @override
        async def rpc(self, method: str, params: JsonObject | None = None) -> JsonObject:
            params = params or {}
            if method == "agent.list" and implicit_project:
                root = "one" if self.fail_send else "two"
                return {"agents": [{"id": "main", "root_project_id": root}]}
            if method == "files.list" and implicit_project:
                listing = await super().rpc(method, params)
                return {**listing, "root": "/" + params["working_project_id"]}
            if method == "chat.stream":
                self.calls.append((method, copy.deepcopy(params)))
                if self.fail_send:
                    raise ClientError("Lost response", state="unknown")
                self.admitted = True
                self.sent.set()
                await self.release_send.wait()
                return {
                    "accepted": True,
                    "input_id": params["input_id"],
                    "session_id": params["new_session"]["session_id"],
                    "input_state": "removed",
                    "session_available": recovery != "retired",
                    "agent_id": "main" if recovery == "retry" else "renamed",
                }
            if (
                method == "chat.timeline"
                and not self.admitted
                and params.get("session_id") != "session-one"
            ):
                raise ClientError("Not found", code="session_not_found")
            return await super().rpc(method, params)

    server = ReceiptServer()
    server.fail_send = True
    store = DraftStore(server.url, directory=tmp_path)
    app = ConversationApp(server, agent_id="main", project_id=project_id, draft_store=store)
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        text = "Original @first.txt message" if implicit_project else "Original message"
        if implicit_project:
            assert app.conversation is not None
            app.conversation.overrides = {"model": "test/first"}
            app.conversation.select_mention("first.txt", "/one")
        app.query_one("#composer", TextArea).load_text(text)
        await app.action_send().wait()
        await app.submissions.persist()
        original = next(params for method, params in server.calls if method == "chat.stream")
        assert original["input_id"]
        if implicit_project:
            assert ("files.list", {"agent_id": "main", "working_project_id": "one"}) in server.calls
            assert original["new_session"]["working_project_id"] == "one"
            assert original["file_mentions"] == ["first.txt"]
            assert original["expected_file_root"] == "/one"
        await pilot.press("ctrl+q")
        for worker in [worker for worker in app.workers if worker.group == "detach"]:
            await worker.wait()

    reopened_store = DraftStore(server.url, directory=tmp_path)
    next_server = ReceiptServer()
    reopened = ConversationApp(
        next_server,
        agent_id="main",
        project_id=project_id,
        draft_store=reopened_store,
        restored_drafts=reopened_store.load(),
    )
    async with reopened.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        assert not any(method == "chat.stream" for method, _ in next_server.calls)
        assert reopened.conversation is not None and reopened.conversation.uncertain
        earlier_queue_reads = sum(method == "chat.queue_list" for method, _ in next_server.calls)
        later_settings = {"model": "test/next", "thinking_effort": "high"}
        if recovery == "restore":
            # Even an otherwise identical draft owns its own settings.
            reopened.conversation.overrides.update(later_settings)
        if recovery == "retry":
            next_server.release_send.clear()
        worker = reopened.action_send()
        await pilot.pause()
        # Restore keeps the prepared identity, but sends nothing until Enter.
        await pilot.press(*(["down"] * (4 if recovery in {"retry", "retired"} else 3)), "enter")
        if recovery == "retry":
            # The stored receipt still names the Agent from before its rename.
            await next_server.sent.wait()
            await reopened.navigation.resource_changed(
                {"kind": "agents", "scope": {"old_agent_id": "main", "new_agent_id": "renamed"}}
            )
            next_server.release_send.set()
        await worker.wait()
        if recovery not in {"retry", "retired"}:
            assert not any(method == "chat.stream" for method, _ in next_server.calls)
            assert reopened.conversation.mention_roots == {"first.txt": "/one"}
            if recovery == "restore":
                assert reopened.conversation.overrides == {"model": "test/first"}
                (later,) = reopened.submissions.saved_drafts
                await reopened.submissions.persist()
                restored = restore_draft(
                    later["draft_id"], reopened_store.load()[later["draft_id"]]
                )
                assert restored.submission(text)["new_session"]["agent_overrides"] == later_settings
            if recovery == "edited":
                reopened.query_one("#composer", TextArea).load_text("Edited message")
                await pilot.pause()
            await reopened.action_send().wait()
        sent = [params for method, params in next_server.calls if method == "chat.stream"]
        assert len(sent) == 1
        if recovery == "retry":
            # The server can return an existing receipt before checking the
            # original working directory for a fresh admission.
            assert not any(method == "files.list" for method, _ in next_server.calls)
        if recovery == "restore":
            assert (
                "files.list",
                {"agent_id": "main", "working_project_id": "one"},
            ) in next_server.calls
        if recovery == "edited":
            assert sent[0]["input_id"] != original["input_id"]
            assert sent[0]["new_session"]["session_id"] != original["new_session"]["session_id"]
            assert sent[0]["content"] == "Edited message"
            assert "working_project_id" not in sent[0]["new_session"]
        else:
            assert sent[0] == original
        assert not reopened.conversation.uncertain
        assert reopened.conversation.retry_submission is None
        if recovery == "retired":
            assert reopened.conversation.session is None
            assert reopened.conversation.pending_session_id is None
            assert reopened.conversation.agent == "main"
            assert (
                sum(method == "chat.queue_list" for method, _ in next_server.calls)
                == earlier_queue_reads
            )
        else:
            assert reopened.conversation.session == sent[0]["new_session"]["session_id"]
            assert reopened.conversation.agent == "renamed"
            assert any(method == "chat.queue_list" for method, _ in next_server.calls)


@pytest.mark.parametrize("action", ["edit", "clear", "same_pending"])
def test_concurrent_accessors_preserve_conflicting_drafts(tmp_path: Path, action: str) -> None:
    first = DraftStore("http://server", directory=tmp_path)
    view = Conversation("main", session="session-one", draft="Original")
    original = draft_record(view)
    assert original is not None
    first.save({view.draft_id: original})
    second = DraftStore("http://server", directory=tmp_path)
    second.load()
    theirs = {**original, "draft": "Other terminal", "uncertain": action == "same_pending"}
    first.save({view.draft_id: theirs})
    ours = theirs if action == "same_pending" else {**original, "draft": "This terminal"}
    remapped = second.save({view.draft_id: ours} if action != "clear" else {})
    observer = DraftStore("http://server", directory=tmp_path)
    records = observer.load()
    assert records[view.draft_id] == theirs
    if action != "clear":
        assert records[remapped[view.draft_id]] == ours
        if action == "same_pending":
            # Acceptance by one accessor cannot erase an identical pending attempt
            # owned by the other accessor, even after its unchanged checkpoint.
            first.save({})
            second.save({remapped[view.draft_id]: ours})
            assert observer.load() == {remapped[view.draft_id]: ours}
        else:
            # A later local checkpoint updates the fork, not the other terminal's input.
            second.save({remapped[view.draft_id]: {**ours, "draft": "Local continuation"}})
            assert observer.load()[view.draft_id] == theirs
    else:
        assert remapped == {}
        assert len(records) == 1


@pytest.mark.parametrize("invalid", ["syntax", "future", "submission"])
def test_unreadable_drafts_are_never_replaced(tmp_path: Path, invalid: str) -> None:
    store = DraftStore("http://server", directory=tmp_path)
    view = Conversation("main", draft="Keep me")
    record = draft_record(view)
    assert record is not None
    store.save({view.draft_id: record})
    document = json.loads(store.path.read_text())
    if invalid == "future":
        document["format_version"] = 2
    elif invalid == "submission":
        document["drafts"][view.draft_id]["uncertain_submission"] = {"text": []}
    content = "{" if invalid == "syntax" else json.dumps(document)
    store.path.write_text(content, encoding="utf-8")
    reader = DraftStore("http://server", directory=tmp_path)
    with pytest.raises(JsonConfigValidationError):
        reader.load()
    with pytest.raises(JsonConfigValidationError):
        reader.save({view.draft_id: record})
    assert store.path.read_text() == content


@pytest.mark.asyncio
async def test_invalid_local_draft_store_allows_the_tui_to_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from cli.tui import drafts

    instance = make_instance(tmp_path)
    store = DraftStore(instance.url, directory=tmp_path)
    store.path.write_text("{", encoding="utf-8")
    monkeypatch.setattr(drafts, "DraftStore", lambda _url: store)
    opened = False

    async def inspect(app: ConversationApp) -> int:
        nonlocal opened
        opened = True
        assert app.submissions.draft_store is store
        view = Conversation("main", draft="unsaved")
        app.navigation.views[view.key] = view
        return 0

    monkeypatch.setattr(ConversationApp, "run_async", inspect)
    assert await run_tui(target=instance) == 0
    assert opened and store.path.read_text() == "{"
    assert str(store.path) in capsys.readouterr().err


@pytest.mark.asyncio
async def test_edits_checkpoint_before_detach_after_a_delayed_wakeup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = Server()
    store = DraftStore(server.url, directory=tmp_path)
    app = ConversationApp(server, agent_id="main", draft_store=store)
    resume: asyncio.Queue[None] = asyncio.Queue()
    saved: asyncio.Queue[None] = asyncio.Queue()
    persist = app.submissions.persist

    async def delayed_wakeup(delay: float) -> None:
        if delay == 0.75:
            await resume.get()
        else:
            await asyncio.sleep(delay)

    async def observe_save() -> None:
        await persist()
        saved.put_nowait(None)

    monkeypatch.setattr(_timers, "sleep", delayed_wakeup)
    monkeypatch.setattr(app.submissions, "persist", observe_save)
    async with app.run_test(size=(100, 35)) as pilot, asyncio.timeout(5):
        await pilot.pause()
        editor = app.query_one("#composer", TextArea)
        for text in ("First edit", "Newer edit"):
            editor.load_text(text)
            await pilot.pause()
            resume.put_nowait(None)
            await saved.get()
            [draft] = DraftStore(server.url, directory=tmp_path).load().values()
            assert draft["draft"] == text


@pytest.mark.asyncio
async def test_detach_restores_drafts_and_edit_recovery_without_sending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = Server()
    store = DraftStore(server.url, directory=tmp_path)
    app = ConversationApp(server, agent_id="main", draft_store=store, restored_drafts=store.load())
    saving, continue_save = asyncio.Event(), asyncio.Event()
    persist = app.submissions.persist

    async def persist_after_release() -> None:
        saving.set()
        await continue_save.wait()
        await persist()

    monkeypatch.setattr(app.submissions, "persist", persist_after_release)
    saved_edit: JsonObject = {
        "draft_id": "edit-input",
        "agent": "main",
        "session": "session-one",
        "project": None,
        "project_selected": False,
        "text": "Edited text",
        "attachments": [],
        "mentions": [],
        "operation": "chat.edit",
        "message_id": "msg-one",
        "uncertain": True,
        "request": {"content": "Edited text"},
    }
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app.query_one("#composer", TextArea).load_text("Keep this draft after detach")
        await pilot.pause()
        app.submissions.saved_drafts.append(copy.deepcopy(saved_edit))
        await pilot.press("ctrl+q")
        await saving.wait()
        await pilot.pause()
        # UI idle is not a completed detach: persistence may still be waiting.
        # Leaving run_test now would cancel that worker and lose the last snapshot.
        assert app.is_running
        [detaching] = [worker for worker in app.workers if worker.group == "detach"]
        continue_save.set()
        await detaching.wait()
    next_server = Server()
    next_store = DraftStore(server.url, directory=tmp_path)
    restored = next_store.load()
    assert restored["edit-input"] == saved_input_record(saved_edit)
    reopened = ConversationApp(
        next_server,
        agent_id="main",
        draft_store=next_store,
        restored_drafts=restored,
    )
    async with reopened.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        assert reopened.query_one("#composer", TextArea).text == "Keep this draft after detach"
        assert reopened.submissions.saved_drafts == [saved_edit]
        assert not any(method in {"chat.stream", "chat.edit"} for method, _ in next_server.calls)


@pytest.mark.asyncio
async def test_restore_picker_distinguishes_targets_and_attachment_only_drafts() -> None:
    server = Server()
    choices = {
        "blue": Conversation("main", project="blue", project_selected=True, draft="Same"),
        "green": Conversation("main", project="green", project_selected=True, draft="Same"),
        "Workspace": Conversation("main", project_selected=True, draft="Same"),
        "Agent default": Conversation("main", draft="Same"),
        "test/first": Conversation(
            "main",
            project="red",
            project_selected=True,
            draft="Same",
            overrides={"model": "test/first"},
        ),
        "high": Conversation(
            "main",
            project="red",
            project_selected=True,
            draft="Same",
            overrides={"thinking_effort": "high"},
        ),
    }
    for name in ("one.txt", "two.txt"):
        choices[name] = Conversation(
            "main",
            project="blue",
            project_selected=True,
            attachments=[{"attachment_id": name, "filename": name}],
        )
    records = {}
    for view in choices.values():
        record = draft_record(view)
        assert record
        records[view.draft_id] = record
    app = ConversationApp(server, agent_id="main", restored_drafts=records)
    async with app.run_test(size=(80, 30)) as pilot:
        await pilot.pause()
        worker = app._start(app.submissions.restore)
        await pilot.pause()
        picker = app.screen
        assert isinstance(picker, Picker)
        for query, view in choices.items():
            picker.filter(query + (" Same" if view.draft else ""))
            assert [key for _, key in picker.filtered] == [("view", view.draft_id)]
            assert query in picker.filtered[0][0]
        await pilot.press("enter")
        await worker.wait()
        restored = app.conversation
        assert restored and restored.draft_id == choices["two.txt"].draft_id
        assert restored.submission("") == choices["two.txt"].submission("")
        assert not any(method == "chat.stream" for method, _ in server.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["conflict", "displaced"])
async def test_restore_draft_keeps_input_and_follows_rename_during_picker(
    tmp_path: Path, source: str
) -> None:
    server = Server()
    current = Conversation("main", session="session-one", draft="First draft")
    other = Conversation("main", session="session-one", draft="Second draft")
    first, second = draft_record(current), draft_record(other)
    assert first is not None and second is not None
    store = DraftStore(server.url, directory=tmp_path)
    store.save({current.draft_id: first, other.draft_id: second})
    app = ConversationApp(server, agent_id="main", draft_store=store, restored_drafts=store.load())
    if source == "displaced":
        app.submissions.recovered_drafts.pop(other.draft_id)
        app.submissions.saved_drafts.append(
            {**app.submissions.snapshot(other), "draft_id": other.draft_id}
        )
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        worker = app._start(app.submissions.restore)
        await pilot.pause()
        await app.navigation.resource_changed(
            {
                "kind": "agents",
                "scope": {
                    "old_agent_id": "main",
                    "new_agent_id": "renamed",
                },
            }
        )
        await pilot.press("down", "enter")
        await worker.wait()
        assert app.query_one("#composer", TextArea).text == "Second draft"
        assert app.conversation is not None and app.conversation.agent == "renamed"
        assert app.submissions.recovered_drafts[current.draft_id].draft == "First draft"
        assert app.submissions.recovered_drafts[current.draft_id].agent == "renamed"
        await app.submissions.persist()
        assert len(store.load()) == 2
        assert not any(method == "chat.stream" for method, _ in server.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("collision", ["rename", "assignment"])
async def test_displaced_pending_draft_tracks_the_original_submission(
    tmp_path: Path, collision: str
) -> None:
    server = Server()
    server.release_send.clear()
    server.fail_send = collision == "assignment"
    store = DraftStore(server.url, directory=tmp_path)
    app = ConversationApp(server, agent_id="main", draft_store=store)
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        pending = app.conversation
        assert pending is not None
        editor = app.query_one("#composer", TextArea)
        editor.load_text("Original input")
        send = app.action_send()
        await server.sent.wait()
        request = next(params for method, params in server.calls if method == "chat.stream")
        editor.load_text("Later draft" if collision == "rename" else "")
        if collision == "rename":
            await app.navigation.open(Conversation("old", session="session-one"))
            await app.navigation.resource_changed(
                {"kind": "agents", "scope": {"old_agent_id": "old", "new_agent_id": "main"}}
            )
            await app.navigation.resource_changed(
                {"kind": "agents", "scope": {"old_agent_id": "main", "new_agent_id": "renamed"}}
            )
        else:
            new = Conversation("main")
            await app.navigation.open(new)
            app.navigation.move_view(new, "main", "session-one")
        await app.submissions.persist()
        saved = store.load()[pending.draft_id]
        assert saved["uncertain"] and saved["uncertain_submission"]["request"] == request
        assert saved["generation_id"] == "one"
        assert not app.submissions.saved_drafts
        server.release_send.set()
        await send.wait()
        await app.submissions.persist()
        settled = store.load()[pending.draft_id]
        if server.fail_send:
            assert settled == saved
        else:
            assert settled["draft"] == "Later draft"
            assert settled["agent"] == "renamed"
            histories = [params for method, params in server.calls if method == "chat.timeline"]
            assert histories[-1]["agent_id"] == "renamed"
            assert not settled["uncertain"] and settled["uncertain_submission"] is None
        restoring = app._start(app.submissions.restore)
        await pilot.pause()
        await pilot.press("enter")
        await restoring.wait()
        assert app.conversation is pending and pending.uncertain == server.fail_send
        assert sum(method == "chat.stream" for method, _ in server.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("collision", ["draft", "session"])
async def test_back_reclaims_a_displaced_first_send_after_session_assignment(
    collision: str,
) -> None:
    server = Server()
    server.release_send.clear()
    first = draft_record(Conversation("builder@work", draft="First input"))
    session = "new-session" if collision == "session" else None
    second = draft_record(Conversation("builder@work", session=session, draft="Other draft"))
    assert first and second
    app = ConversationApp(
        server, agent_id="builder@work", restored_drafts={"first": first, "second": second}
    )
    async with app.run_test(size=(100, 35)) as pilot:
        await pilot.pause()
        send = app.action_send()
        await server.sent.wait()
        editor = app.query_one("#composer", TextArea)
        editor.load_text("Later draft")
        await app.navigation.open(Conversation("main", session="other"))
        if session:
            # F2 can already list the Session before the HTTP response arrives.
            await app.navigation.open(Conversation("builder@work", session=session))
        else:
            restore = app._start(app.submissions.restore)
            await pilot.pause()
            await pilot.press("down", "enter")
            await restore.wait()
        server.release_send.set()
        await send.wait()
        assert editor.text == "Other draft"
        histories = [params for method, params in server.calls if method == "chat.timeline"]
        assert histories[-1]["agent_id"] == "builder@work"

        await app.action_previous_conversation().wait()
        await app.action_previous_conversation().wait()
        assert editor.text == "Later draft"
        assert app.conversation is not None and app.conversation.agent == "builder@work"
        assert app.conversation.draft_id == "first"
        picker = app._start(app.submissions.restore)
        await pilot.pause()
        assert isinstance(app.screen, Picker)
        assert sorted(value for _, value in app.screen.choices) == [
            ("view", "first"),
            ("view", "second"),
        ]
        await pilot.press("escape")
        await picker.wait()
