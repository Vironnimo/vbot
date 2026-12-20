"""Immediate local and background Model-generated Session titles."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast, override

import pytest

from core.chat import ChatMessage
from core.chat.content_blocks import (
    ContentBlock,
    FileBlock,
    FileMentionBlock,
    MediaBlock,
    TextBlock,
)
from core.chat.messages import MessageSender
from core.database import DatabaseUnavailableError
from core.models.pricing import TokenPricing, TokenRates
from core.providers.accounts import ConnectionRef
from core.providers.errors import ProviderError
from core.secrets.agent_secrets import EMPTY_MASKER, SecretMasker
from core.sessions import ChatSessionManager, OwnedSessionSummary, SessionAddress, SessionReadCursor
from core.sessions.titles import (
    GENERATED_TITLE_MAX_CHARACTERS,
    TITLE_INPUT_HEAD_BYTES,
    TITLE_INPUT_TAIL_BYTES,
    TITLE_OMISSION_MARKER,
    TITLE_SYSTEM_PROMPT,
    SessionTitleService,
    _generated_title,
)
from tests.core.chat.usage_recorder_support import RecordingUsageRecorder
from tests.core.providers.adapter_test_support import AdapterHookDefaults, response_deltas


def _address(agent_id: str, session_id: str, project_id: str | None = None) -> SessionAddress:
    return SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session_id)


class StubStorage:
    def __init__(self, *, enabled: bool, model: str = "") -> None:
        self.settings = {"enabled": enabled, "model": model}

    def load_session_title_settings(self) -> dict[str, Any]:
        return dict(self.settings)


class StubAdapter(AdapterHookDefaults):
    def __init__(
        self,
        title: str = "Generated title",
        error: Exception | None = None,
        usage: dict[str, int] | None = None,
    ) -> None:
        self.title = title
        self.error = error
        self.usage = usage
        self.requests: list[dict[str, Any]] = []
        self.closed = False
        self.debug_context: Any = None

    @override
    def set_debug_context(self, context: Any) -> None:
        self.debug_context = context

    @override
    async def stream(self, messages: list[Any], **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        self.requests.append({"messages": messages, **kwargs})
        if self.error is not None:
            raise self.error
        response = {"content": self.title, **({"usage": self.usage} if self.usage else {})}
        for delta in response_deltas(response):
            yield delta

    async def aclose(self) -> None:
        self.closed = True


class StubModels:
    def __init__(self, prices: dict[str, tuple[float, float]] | None = None) -> None:
        self._prices = prices or {}

    def pricing_for(self, model_reference: str) -> TokenPricing | None:
        price = self._prices.get(model_reference.split("::", 1)[0])
        if price is None:
            return None
        return TokenPricing("catalog", TokenRates(input=price[0], output=price[1]))


class StubRuntime:
    def __init__(
        self,
        chat_sessions: ChatSessionManager,
        *,
        enabled: bool,
        configured_model: str = "",
        adapters: list[StubAdapter] | None = None,
        prices: dict[str, tuple[float, float]] | None = None,
    ) -> None:
        self.chat_sessions = chat_sessions
        self.storage = StubStorage(enabled=enabled, model=configured_model)
        self.models = StubModels(prices)
        self._adapters = list(adapters or [StubAdapter()])
        self.adapter_calls: list[tuple[str, str]] = []

    def get_adapter(self, connection: ConnectionRef) -> StubAdapter:
        self.adapter_calls.append((connection.provider_id, connection.connection_id))
        return self._adapters.pop(0)


def _append_first_user(runtime: StubRuntime, content: Any) -> None:
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(ChatMessage.user(content))


async def _wait_for_background(service: SessionTitleService) -> None:
    tasks = list(service._background_tasks)
    if tasks:
        await asyncio.gather(*tasks)


def _notify(
    service: SessionTitleService, run_id: str = "run-one", cursor: SessionReadCursor | None = None
) -> None:
    service.notify_user_message(
        agent_id="coder",
        session_id="session-one",
        project_id=None,
        agent=SimpleNamespace(model="openai/agent::main"),
        run_id=run_id,
        cursor=cursor,
    )


async def _title_first_message(service: SessionTitleService) -> None:
    _notify(service)
    await _wait_for_background(service)


def _metadata(runtime: StubRuntime) -> dict[str, Any]:
    metadata: dict[str, Any] = runtime.chat_sessions.get_metadata(_address("coder", "session-one"))
    return metadata


@pytest.mark.asyncio
async def test_aclose_cancels_and_drains_generated_title_tasks(manager) -> None:
    started = asyncio.Event()

    class BlockingAdapter(StubAdapter):
        @override
        async def stream(self, messages: list[Any], **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
            started.set()
            await asyncio.Event().wait()
            async for delta in super().stream(messages, **kwargs):
                yield delta

    adapter = BlockingAdapter()
    runtime = StubRuntime(
        manager,
        enabled=True,
        configured_model="openai/title::cheap",
        adapters=[adapter],
    )
    _append_first_user(runtime, "A title request")
    service = SessionTitleService(cast(Any, runtime))
    _notify(service)
    await started.wait()

    await service.aclose()

    assert service._background_tasks == set()
    assert adapter.closed is True
    _notify(service, run_id="run-two")
    assert service._background_tasks == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["archive", "edit", "edit-followup", "append"])
async def test_a_late_title_only_lands_while_its_source_entries_are_current(
    manager, change
) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    class SlowAdapter(StubAdapter):
        @override
        async def stream(self, messages: list[Any], **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
            started.set()
            await release.wait()
            async for delta in super().stream(messages, **kwargs):
                yield delta

    runtime = StubRuntime(
        manager, enabled=True, configured_model="openai/title::cheap", adapters=[SlowAdapter()]
    )
    service = SessionTitleService(cast(Any, runtime))
    if change == "edit-followup":
        _append_first_user(runtime, "Hello")
        await _title_first_message(service)
        session = manager.get(_address("coder", "session-one"))
        session.append(ChatMessage.user("Archived conversation"))
    else:
        _append_first_user(runtime, "Archived conversation")
    _notify(service)
    await started.wait()

    if change == "archive":
        await manager.archive(_address("coder", "session-one"))
        _append_first_user(runtime, "New conversation")
    else:
        session = manager.get(_address("coder", "session-one"))
        if change in ("edit", "edit-followup"):
            session.apply_edit(session.load_active()[-1].id, [ChatMessage.user("New conversation")])
        else:
            session.append(ChatMessage.assistant(content="An answer", model="openai/agent"))
    release.set()
    await _wait_for_background(service)

    if change == "append":
        assert _metadata(runtime)["auto_title"] == "Generated title"
    else:
        assert "auto_title" not in _metadata(runtime)
        if change == "edit-followup":
            runtime.storage.settings["enabled"] = False
            await _title_first_message(service)
            assert _metadata(runtime)["auto_title"] == "New conversation"


@pytest.mark.parametrize(
    ("opening", "defer"),
    [
        ("Hi!", True),
        ("Hallo 👋", True),
        ("Hey, wie geht’s?", True),
        ("GOOD MORNING! How are you doing today?", True),
        ("How’s it going?", True),
        ("Hi, wie geht’s mit dem Import weiter?", False),
        ("Hey, what's up with backups?", False),
        ("Login kaputt", False),
        (
            [
                TextBlock(type="text", text="Hello"),
                FileBlock(
                    type="file",
                    attachment_id="logfile",
                    filename="error.log",
                    media_type="text/plain",
                ),
            ],
            False,
        ),
    ],
)
@pytest.mark.asyncio
async def test_only_a_standalone_greeting_waits_one_user_message(manager, opening, defer) -> None:
    adapter = StubAdapter("Session topic")
    runtime = StubRuntime(manager, enabled=True, adapters=[adapter])
    _append_first_user(runtime, opening)
    service = SessionTitleService(cast(Any, runtime))
    await _title_first_message(service)
    if not defer:
        assert len(adapter.requests) == 1
        return
    assert runtime.adapter_calls == []
    assert _metadata(runtime)["auto_title"] == opening
    await service.aclose()
    service = SessionTitleService(cast(Any, runtime))
    session = manager.get(_address("coder", "session-one"))
    session.append(ChatMessage.assistant(model="openai/agent", content="assistant-only text"))
    session.append(
        ChatMessage.user("peer-only text", sender=MessageSender("peer", "Peer", kind="session"))
    )
    second = "Hi there!" if opening == "Hi!" else "Investigate the backup"
    session.append(ChatMessage.user(second))
    _notify(service, "run-two")
    _notify(service, "run-two")
    await _wait_for_background(service)
    assert len(runtime.adapter_calls) == 1
    value = adapter.requests[0]["messages"][1]["content"]
    assert value.index(opening) < value.index(second)
    assert "assistant-only text" not in value and "peer-only text" not in value
    assert _metadata(runtime)["auto_title"] == "Session topic"


@pytest.mark.asyncio
async def test_back_to_back_inputs_title_only_the_opening_and_first_followup(manager) -> None:
    adapter = StubAdapter()
    runtime = StubRuntime(manager, enabled=True, adapters=[adapter])
    service = SessionTitleService(cast(Any, runtime))
    session = manager.create("coder", session_id="session-one")
    attachment = FileBlock(
        type="file", attachment_id="receipt", filename="receipt.pdf", media_type="application/pdf"
    )
    for message in (
        ChatMessage.user("Hello"),
        ChatMessage.user([attachment]),
        ChatMessage.user("Third input"),
    ):
        session.append(message)
        batch = session.load_since()
        assert batch is not None
        _notify(service, cursor=batch.cursor)
    await _wait_for_background(service)
    assert len(runtime.adapter_calls) == 1
    value = adapter.requests[0]["messages"][1]["content"]
    assert value.index("Hello") < value.index("receipt.pdf")
    assert "Third input" not in value


@pytest.mark.asyncio
@pytest.mark.parametrize("edited_before_preparation", [False, True])
async def test_disabled_generation_keeps_local_title_without_adapter(
    manager, edited_before_preparation
) -> None:
    runtime = StubRuntime(manager, enabled=False, adapters=[])
    content = "  Investigate\n login   failures in production  " + "x" * 50
    _append_first_user(runtime, content)
    service = SessionTitleService(cast(Any, runtime))

    _notify(service)
    if edited_before_preparation:
        session = manager.get(_address("coder", "session-one"))
        session.apply_edit(session.load_active()[0].id, [ChatMessage.user("Replacement request")])
    await _wait_for_background(service)

    metadata = _metadata(runtime)
    # The local title collapses whitespace and is capped at 40 characters.
    assert metadata["auto_title"] == (
        "Replacement request"
        if edited_before_preparation
        else "Investigate login failures in productio…"
    )
    assert metadata["auto_title_initialized"] is True
    assert runtime.adapter_calls == []


@pytest.mark.asyncio
async def test_closed_session_database_skips_the_title_with_a_warning(
    manager, caplog: pytest.LogCaptureFixture
) -> None:
    runtime = StubRuntime(manager, enabled=True, configured_model="openai/title::main")
    _append_first_user(runtime, "Investigate login failures")
    runtime.chat_sessions.close()
    service = SessionTitleService(cast(Any, runtime))

    with caplog.at_level(logging.WARNING, logger="vbot.sessions.titles"):
        await _title_first_message(service)

    assert "Session title initialization failed" in caplog.text
    assert runtime.adapter_calls == []


@pytest.mark.asyncio
async def test_configured_title_model_replaces_local_title_with_bounded_request(
    manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = StubAdapter('Title: "Review report private-token".')
    runtime = StubRuntime(
        manager,
        enabled=True,
        configured_model="openai/title::cheap",
        adapters=[adapter],
    )
    secret = "must-not-reach-title-model"
    content: list[ContentBlock] = [
        TextBlock(
            type="text",
            text="Please review {{secret:OLD}}\n" + "x" * 7000 + "\nand summarize risks",
        ),
        FileBlock(
            type="file",
            attachment_id="attachment-one",
            filename="report.pdf",
            media_type="application/pdf",
        ),
        MediaBlock(
            type="media",
            attachment_id="attachment-two",
            filename="voice.ogg",
            media_type="audio/ogg",
            transcription="also check the budget private-token",
        ),
        FileMentionBlock(
            type="file_mention",
            path="docs/private.txt",
            status="inlined",
            text=secret,
            size_bytes=999,
        ),
    ]
    _append_first_user(runtime, content)
    masker = SecretMasker({"private-token": "[redacted]"}, filter_references=True)
    service = SessionTitleService(cast(Any, runtime), secret_masker=lambda: masker)
    loop_thread = threading.get_ident()
    original_adapter = runtime.get_adapter

    def prepare_adapter(connection: ConnectionRef) -> StubAdapter:
        assert threading.get_ident() != loop_thread
        return original_adapter(connection)

    monkeypatch.setattr(runtime, "get_adapter", prepare_adapter)

    await _title_first_message(service)

    assert runtime.adapter_calls == [("openai", "openai:cheap")]
    request = adapter.requests[0]
    assert len(request["messages"]) == 2
    assert request["messages"][0] == {"role": "system", "content": TITLE_SYSTEM_PROMPT}
    assert request["messages"][1]["role"] == "user"
    # A bounded projection of the text and what a voice message said; attachments
    # are named, never included.
    title_input = request["messages"][1]["content"]
    assert TITLE_OMISSION_MARKER in title_input
    assert "also check the budget [redacted]" in title_input
    assert "Please review [redacted]" in title_input
    assert "report.pdf (application/pdf)" in title_input
    assert "private.txt (mentioned file, 999 bytes)" in title_input
    assert secret not in title_input
    text_bound = TITLE_INPUT_HEAD_BYTES + TITLE_INPUT_TAIL_BYTES
    assert len(title_input.encode("utf-8")) <= text_bound + 200
    assert "max_tokens" not in request
    assert request["thinking_effort"] == "none"
    assert "temperature" not in request
    assert _metadata(runtime)["auto_title"] == "Review report [redacted]"
    assert adapter.closed is True
    assert adapter.debug_context.run_id == "title-run-one"


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (None, "Reasoning is mandatory for this endpoint."),
        (400, "Unsupported value 'none' for reasoning_effort."),
    ],
)
@pytest.mark.asyncio
async def test_reasoning_mandatory_endpoint_retries_with_default_effort(
    manager, status: int | None, detail: str
) -> None:
    """A rejected explicit disable retries once at the provider-default effort."""

    class RejectingAdapter(StubAdapter):
        @override
        def request_context_kwargs(self, **kwargs: Any) -> dict[str, Any]:
            assert kwargs == {
                "agent_id": "coder",
                "session_id": "session-one",
                "project_id": None,
                "session_generation_id": manager.get(
                    _address("coder", "session-one")
                ).generation_id,
                "request_kind": "utility",
            }
            return {"routing_sentinel": "title-session"}

        @override
        async def stream(self, messages: list[Any], **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
            if kwargs.get("thinking_effort") == "none":
                self.requests.append({"messages": messages, **kwargs})
                yield {"type": "usage", "input_tokens": 12, "output_tokens": 0}
                error = ProviderError(detail)
                error.status_code = status
                raise error
            async for delta in super().stream(messages, **kwargs):
                yield delta

    adapter = RejectingAdapter(
        'Title: "Mandatory reasoning"', usage={"input_tokens": 50, "output_tokens": 5}
    )
    runtime = StubRuntime(
        manager,
        enabled=True,
        configured_model="openrouter/stealth/ox-alpha::api-key",
        adapters=[adapter],
    )
    recorder = RecordingUsageRecorder()
    _append_first_user(runtime, "Please fix the scroll bug")
    service = SessionTitleService(cast(Any, runtime), usage_recorder=cast(Any, recorder))

    await _title_first_message(service)

    assert [request["thinking_effort"] for request in adapter.requests] == ["none", ""]
    assert [request["routing_sentinel"] for request in adapter.requests] == [
        "title-session",
        "title-session",
    ]
    assert adapter.requests[0]["messages"] == adapter.requests[1]["messages"]
    assert adapter.requests[1]["messages"][0] == {
        "role": "system",
        "content": TITLE_SYSTEM_PROMPT,
    }
    assert _metadata(runtime)["auto_title"] == "Mandatory reasoning"
    assert adapter.closed is True
    # Both attempts are accounted: the rejected one as failed, with the Usage
    # reported before it failed.
    failed, completed = recorder.calls
    assert failed["status"] == "failed"
    assert (failed["usage"]["input_tokens"], failed["usage"]["output_tokens"]) == (12, 0)
    assert completed["kind"] == "session_title"
    assert completed["model"] == "openrouter/stealth/ox-alpha"
    assert completed["connection_id"] == "openrouter:api-key"
    assert completed["group_id"] is None
    assert (completed["usage"]["input_tokens"], completed["usage"]["output_tokens"]) == (50, 5)


# The parser carries its own contract: it must pick one title out of free-form
# Model output, so its cases are listed here directly. Reasoning arrives
# already split from the content (``split_inline_reasoning``).
@pytest.mark.parametrize(
    "response",
    [
        # Final content only; Reasoning never becomes the title.
        {
            "content": "Session naming audit",
            "reasoning": "The user is asking me to inspect the naming agent",
            "reasoning_meta": {"reasoning_details": [{"text": "Internal analysis"}]},
        },
        {
            "content": [
                {"type": "reasoning", "text": "The user wants a title"},
                {"type": "text", "text": "Session naming audit"},
            ]
        },
        # Unambiguous plain-text wrappers.
        {"content": "```\nSession naming audit\n```"},
        {"content": "~~~plaintext\r\nSession naming audit\r\n~~~"},
        {"content": "Title:\nSession naming audit"},
        {"content": 'Titel:\n"Session naming audit"'},
        {"content": "```text\nTitle:\nSession naming audit\n```"},
        {"content": "**Title:** Session naming audit"},
        {"content": "**Titel**:\nSession naming audit"},
        {"content": "Title:\nTitle: Session naming audit"},
        # One explicit block, with straight or typographic quotes.
        {"content": "[title=Session naming audit]"},
        {"content": '[title="Session naming audit"]'},
        {"content": "[title=„Session naming audit“]"},
        {"content": "[title=«Session naming audit»]"},
        {"content": "[ TITLE =  'Session naming audit'  ]"},
        {"content": '"[title=Session naming audit]"'},
        {"content": "Explanation before.\n[title=Session naming audit]\nExplanation after."},
        {"content": "```text\n[title=Session naming audit]\n```"},
        {"content": "[title=Session naming audit][title=Session naming audit]"},
        # The first complete, non-empty block wins over later candidates.
        {"content": "[title=Session naming audit]\n[title=Other candidate]"},
        {"content": "[title=]\n[title=Session naming audit]"},
        {"content": "[title=Session naming audit] [title=Unfinished"},
        {"content": "[title=Session naming\naudit]"},
        # The Model stopped right before the closing bracket.
        {"content": "[title=Session naming audit"},
        # Misspelled keys still mark a block. Canonical blocks take priority.
        {"content": "[Ntitle=Session naming audit]"},
        {"content": "[TİTLE=Session naming audit]"},
        {"content": "[éTitle=Session naming audit]"},
        {"content": "Draft. [titzle=Session naming audit] Done."},
        {"content": "[tilte=Session naming audit][Ntitle=Second]"},
        {"content": "[ TITLE : Session naming audit ]"},
        {"content": "```text\n[Titel=Session naming\naudit]\n```"},
        {"content": "«[tilte=Session naming audit]»"},
        {"content": "[tittle=Session naming audit"},
        {"content": "[Ntitle=Other candidate]\n[title=Session naming audit]"},
        {"content": "**Title:** **[Ntitle=Session naming audit]**"},
        {"content": "# [Titel: Session naming audit]"},
    ],
)
def test_generated_title_extracts_one_unambiguous_title(response: dict[str, Any]) -> None:
    assert _generated_title(response) == "Session naming audit"


def test_generated_title_counts_only_the_title() -> None:
    longest = "x" * GENERATED_TITLE_MAX_CHARACTERS
    assert _generated_title({"content": longest}) == longest
    assert _generated_title({"content": f"[title={longest}]"}) == longest
    assert _generated_title({"content": f"[Ntitle={longest}]"}) == longest


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ("[Ntitle=Nebenläufigkeit & Lebenszyklus prüfen]", "Nebenläufigkeit & Lebenszyklus prüfen"),
        ("# Migration zu C# #", "Migration zu C#"),
        ("""[title="Fix O'Brien's parser"]""", "Fix O'Brien's parser"),
        ("[title='Fix O'Brien's parser']", "Fix O'Brien's parser"),
        ('[Ntitle=Fehler in "Login"]', 'Fehler in "Login"'),
        ("[Ntitle=„Start“ oder „Stopp“]", "„Start“ oder „Stopp“"),
        ("[Ntitle=__init__ und __eq__]", "__init__ und __eq__"),
        ("`__init__`", "__init__"),
        ("[RFC] Update", "[RFC] Update"),
        ("[subtitle=Entwurf]", "[subtitle=Entwurf]"),
        ("[tile=32]", "[tile=32]"),
        ("Explain [Titel: Entwurf]", "Explain [Titel: Entwurf]"),
        ("[Titel: A] vs. [Titel: B]", "[Titel: A] vs. [Titel: B]"),
        ("[Titel: [WIP]] Changelog prüfen", "[Titel: [WIP]] Changelog prüfen"),
    ],
)
def test_generated_title_preserves_title_content(response: str, expected: str) -> None:
    assert _generated_title({"content": response}) == expected


@pytest.mark.parametrize(
    "response",
    [
        # No complete, non-empty block.
        "[title=Nested [brackets]]",
        "[title=Unfinished\nmore text",
        "[title=]",
        '[title=""]',
        "[title=" + "x" * (GENERATED_TITLE_MAX_CHARACTERS + 1) + "]",
        '[Ntitle=""]',
        "[tilte=Nested [brackets]]",
        "[Titel: Unfinished\nmore text",
        "Title: [Ntitle=]",
        "[Ntitle=" + "x" * (GENERATED_TITLE_MAX_CHARACTERS + 1) + "]",
        "[Titel: The user is asking for a session naming audit]",
        # Ambiguous, unfinished or empty plain text.
        "First candidate\nSecond candidate",
        "Here is your title:\nSession naming audit",
        "Session naming audit\nThis title summarizes the request.",
        "```\nFirst candidate\nSecond candidate\n```",
        "```\nSession naming audit\n~~~",
        "```\nSession naming audit",
        "```\n```",
        "Title:\n",
        "",
        "x" * (GENERATED_TITLE_MAX_CHARACTERS + 1),
        # Descriptions of the request instead of a title.
        "The user is asking me to perform a session naming audit",
        '[Ntitle="The user is asking about scheduling]',
        "Was macht der User in dieser Session",
    ],
)
def test_generated_title_rejects_invalid_ambiguous_or_meta_output(response: str) -> None:
    with pytest.raises(ValueError):
        _generated_title({"content": response})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "accepted"),
    [
        ('Explanation\n[title="Session naming audit"]\nDone.', True),
        ("[Ntitle=Session naming audit]", True),
        ("private-candidate-one\nprivate-candidate-two", False),
        ("<think>The user is asking me to perform a naming audit", False),
        # Reasoning whose opening tag the chat template supplied, with candidates.
        ('Maybe [title=Draft] or "Other".</think>[title=Session naming audit]', True),
    ],
)
async def test_title_validation_preserves_fallback_and_logs_without_content_or_trace(
    manager, caplog: pytest.LogCaptureFixture, response: str, accepted: bool
) -> None:
    adapter = StubAdapter(response)
    runtime = StubRuntime(manager, enabled=True, adapters=[adapter])
    _append_first_user(runtime, "Inspect session naming")
    service = SessionTitleService(cast(Any, runtime))
    caplog.set_level(logging.WARNING, logger="vbot.sessions.titles")

    await _title_first_message(service)

    metadata = _metadata(runtime)
    assert metadata["auto_title"] == (
        "Session naming audit" if accepted else "Inspect session naming"
    )
    assert metadata["auto_title_initialized"] is True
    assert len(adapter.requests) == 1
    assert adapter.closed is True
    records = [record for record in caplog.records if record.name == "vbot.sessions.titles"]
    assert len(records) == (0 if accepted else 1)
    for record in records:
        assert record.levelno == logging.WARNING
        assert record.exc_info is None
        assert record.args
        assert response not in record.getMessage()


@pytest.mark.asyncio
async def test_empty_title_model_selection_uses_resolved_agent_model(manager) -> None:
    adapter = StubAdapter("Agent-generated title")
    runtime = StubRuntime(manager, enabled=True, configured_model="", adapters=[adapter])
    _append_first_user(runtime, "Investigate login failure")
    service = SessionTitleService(cast(Any, runtime))

    await _title_first_message(service)

    assert runtime.adapter_calls == [("openai", "openai:main")]
    assert adapter.requests[0]["model_id"] == "agent"
    assert _metadata(runtime)["auto_title"] == "Agent-generated title"


@pytest.mark.asyncio
async def test_failed_configured_model_keeps_local_title_without_agent_retry(
    manager, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = StubAdapter(error=ProviderError("OpenCode Zen allowance exhausted", retryable=False))
    runtime = StubRuntime(
        manager,
        enabled=True,
        configured_model="openai/title::cheap",
        adapters=[adapter],
    )
    _append_first_user(runtime, "Investigate login failure")
    service = SessionTitleService(cast(Any, runtime))

    await _title_first_message(service)

    assert len(adapter.requests) == 1
    assert runtime.adapter_calls == [("openai", "openai:cheap")]
    assert _metadata(runtime)["auto_title"] == "Investigate login failure"
    records = [record for record in caplog.records if record.name == "vbot.sessions.titles"]
    assert len(records) == 1
    assert records[0].exc_info is not None
    assert adapter.closed is True


@pytest.mark.asyncio
async def test_existing_session_is_marked_without_backfill_or_model_request(
    manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = StubRuntime(manager, enabled=True, adapters=[])
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    session.append(ChatMessage.user("Old first request"))
    session.append(ChatMessage.assistant(model="openai/agent", content="Old answer"))
    session.append(ChatMessage.user("New request"))
    monkeypatch.setattr(
        session,
        "load_active",
        lambda: (_ for _ in ()).throw(
            AssertionError("title initialization must not load the complete active history")
        ),
    )
    service = SessionTitleService(cast(Any, runtime))

    _notify(service, run_id="run-two")
    await _wait_for_background(service)

    metadata = _metadata(runtime)
    assert metadata["auto_title_initialized"] is True
    assert "auto_title" not in metadata
    assert runtime.adapter_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("session_kind", ["manual-name", "ephemeral"])
async def test_manual_name_or_ephemeral_session_skips_model_but_keeps_local_title(
    manager, session_kind: str
) -> None:
    runtime = StubRuntime(manager, enabled=True, adapters=[])
    _append_first_user(runtime, "Investigate login failure")
    address = _address("coder", "session-one")
    if session_kind == "manual-name":
        runtime.chat_sessions.set_title(address, "Manual name")
    else:
        runtime.chat_sessions.set_metadata(address, {"ephemeral": True})
    service = SessionTitleService(cast(Any, runtime))

    await _title_first_message(service)

    metadata = _metadata(runtime)
    assert metadata.get("title") == ("Manual name" if session_kind == "manual-name" else None)
    assert metadata["auto_title"] == "Investigate login failure"
    assert runtime.adapter_calls == []


def _participant(participant_id: str, model: str | None) -> OwnedSessionSummary:
    return OwnedSessionSummary(
        address=_address(f"tmp_{participant_id}", f"ses_{participant_id}"),
        owner_name="swarm",
        group_id="swr_one",
        group_title=None,
        participant_id=participant_id,
        participant_name=participant_id.title(),
        model=model,
        summary={},
    )


async def _group_title(
    runtime: StubRuntime,
    *participants: OwnedSessionSummary,
    usage_recorder: Any = None,
    source_text: str = "  Rework the\n parser   error recovery  ",
    masker: SecretMasker = EMPTY_MASKER,
) -> str | None:
    service = SessionTitleService(
        cast(Any, runtime), usage_recorder=usage_recorder, secret_masker=lambda: masker
    )
    return await service.generate_group_title(
        owner_name="swarm",
        group_id="swr_one",
        source_text=source_text,
        participants=participants,
    )


async def _stored_group_title(runtime: StubRuntime) -> str | None:
    titles = await runtime.chat_sessions.temporary_group_titles_async(
        owner_name="swarm", group_ids=["swr_one"]
    )
    return titles.get("swr_one")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["new-request", "deleted"])
async def test_late_group_title_only_replaces_its_own_local_revision(manager, change) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    class SlowAdapter(StubAdapter):
        @override
        async def stream(self, messages: list[Any], **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
            started.set()
            await release.wait()
            async for delta in super().stream(messages, **kwargs):
                yield delta

    runtime = StubRuntime(
        manager, enabled=True, adapters=[SlowAdapter("Train plan"), StubAdapter("Bus plan")]
    )
    participant = _participant("ada", "openai/small::main")
    first = asyncio.create_task(_group_title(runtime, participant, source_text="Bus plan\n\nTrain"))
    await started.wait()
    try:
        if change == "new-request":
            # Even an identical local title belongs to a different request.
            expected = await _group_title(runtime, participant, source_text="Bus plan\n\nBus")
            assert expected == "Bus plan"
        else:
            await manager.delete_temporary_group(owner_name="swarm", group_id="swr_one")
            expected = None
    finally:
        release.set()
    assert await first == expected
    assert await _stored_group_title(runtime) == expected


@pytest.mark.asyncio
async def test_group_title_uses_configured_title_model_for_the_group(manager) -> None:
    adapter = StubAdapter("Parser recovery rework")
    runtime = StubRuntime(
        manager, enabled=True, configured_model="openai/title::cheap", adapters=[adapter]
    )

    title = await _group_title(
        runtime,
        _participant("ada", "anthropic/big::main"),
        source_text="Rework {{secret:PRIVATE}}",
        masker=SecretMasker({}, filter_references=True),
    )
    assert "Rework [redacted]" in adapter.requests[0]["messages"][1]["content"]

    assert title == "Parser recovery rework"
    assert await _stored_group_title(runtime) == "Parser recovery rework"
    assert runtime.adapter_calls == [("openai", "openai:cheap")]
    assert adapter.requests[0]["messages"][0] == {"role": "system", "content": TITLE_SYSTEM_PROMPT}
    assert adapter.debug_context.run_id == "title-swr_one"
    assert adapter.debug_context.session_id == "ses_ada"
    assert adapter.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prices", "expected"),
    [
        # The cheapest priced participant Model wins.
        ({"anthropic/big": (3.0, 15.0), "openai/small": (0.1, 0.4)}, ("openai", "openai:fast")),
        # Without prices, the first participant that has a Model.
        ({}, ("google", "google:main")),
    ],
    ids=["priced", "unpriced"],
)
async def test_group_title_without_title_model_picks_a_participant_model(
    manager, prices, expected
) -> None:
    runtime = StubRuntime(
        manager, enabled=True, adapters=[StubAdapter("Parser recovery rework")], prices=prices
    )

    await _group_title(
        runtime,
        _participant("none", None),
        _participant("unpriced", "google/unpriced::main"),
        _participant("big", "anthropic/big::main"),
        _participant("small", "openai/small::fast"),
    )

    assert runtime.adapter_calls == [expected]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_text", "expected"),
    [
        # A wrapped sentence stays one title.
        ("  Rework the\n parser   error recovery  ", "Rework the parser error recovery"),
        # A brief's heading is its title; the body after the blank line is not.
        (
            "\n## Release 2.4 readiness review\n \nWe plan to ship **2.4** next Tuesday.",
            "Release 2.4 readiness review",
        ),
        (
            "Check the docs folder for broken links and report them.",
            "Check the docs folder for broken links…",
        ),
    ],
    ids=["wrapped", "heading", "long"],
)
async def test_disabled_group_title_generation_stores_local_title_only(
    manager, source_text, expected
) -> None:
    runtime = StubRuntime(manager, enabled=False, adapters=[])

    title = await _group_title(
        runtime, _participant("ada", "openai/small::main"), source_text=source_text
    )

    assert title == expected
    assert await _stored_group_title(runtime) == expected
    assert runtime.adapter_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["provider", "invalid-title", "replacement"])
async def test_failed_group_title_keeps_local_title_after_one_accounted_attempt(
    manager: ChatSessionManager, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    if failure == "provider":
        adapter = StubAdapter(error=RuntimeError("provider down"))
    else:
        adapter = StubAdapter(
            "[title=]" if failure == "invalid-title" else "New title",
            usage={"input_tokens": 50, "output_tokens": 5},
        )
    if failure == "replacement":
        store = manager.set_temporary_group_title_async

        async def reject_replacement(**kwargs: Any) -> str | None:
            if kwargs.get("expected_revision") is not None:
                raise DatabaseUnavailableError("busy")
            return await store(**kwargs)

        monkeypatch.setattr(manager, "set_temporary_group_title_async", reject_replacement)
    runtime = StubRuntime(manager, enabled=True, adapters=[adapter, StubAdapter()])
    recorder = RecordingUsageRecorder()

    title = await _group_title(
        runtime,
        _participant("ada", "openai/a::main"),
        _participant("bo", "openai/b::main"),
        usage_recorder=recorder,
    )

    assert title == "Rework the parser error recovery"
    assert await _stored_group_title(runtime) == "Rework the parser error recovery"
    assert runtime.adapter_calls == [("openai", "openai:main")]
    (call,) = recorder.calls
    assert (call["kind"], call["group_id"]) == ("group_title", "swr_one")
    if failure != "provider":
        assert (call["usage"]["input_tokens"], call["usage"]["output_tokens"]) == (50, 5)
    else:
        assert call["status"] == "failed"
