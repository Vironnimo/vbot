"""A Live call can refer to one work Session without sending turns to it."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.activity import SessionActivityState, WaitingFor
from core.agents import LIVE_VOICE_AGENT_ID
from core.chat import ChatMessage, ToolCall
from core.chat.messages import INPUT_ORIGIN_SPEECH_TRANSCRIPTION
from core.model_tasks.live import LIVE_CORRECTION_PREFIX
from core.runs import SILENT_ANSWER
from core.secrets.agent_secrets import SecretMasker
from core.sessions import ChatSessionManager
from server.live._work_context import link_voice_session, unlink_voice_session, work_context
from server.live._work_target import ConversationUnavailable, WorkTarget
from tests.core.sessions.history_fixtures import complete_run

_SECRET = "sensitive-setting"
_MASKER = SecretMasker({_SECRET: "[masked]"})


@pytest.fixture
def runtime(tmp_path: Path, current_format_data_directory: None) -> Iterator[SimpleNamespace]:
    with closing(ChatSessionManager(tmp_path, maintain_search=False)) as sessions:
        activity = SessionActivityState("waiting", waiting_for=WaitingFor(subagents=1))
        yield SimpleNamespace(
            chat_sessions=sessions,
            session_activity=SimpleNamespace(state=lambda _: activity),
            chat_run_manager=SimpleNamespace(
                approvals_snapshot=lambda: {"requests": []}, active_run=lambda **_: None
            ),
            agent_resolver=SimpleNamespace(session_ssh_directory=lambda _: None),
        )


def _target(sessions: ChatSessionManager, session_id: str = "work") -> WorkTarget:
    session = sessions.create("coder", session_id, working_project_id="website")
    assert session.generation_id
    return WorkTarget("coder", session_id, "Anna", f"Website {_SECRET}", session.generation_id)


@pytest.mark.asyncio
async def test_work_context_projects_active_chat_and_outcomes_without_private_content(runtime):
    sessions = runtime.chat_sessions
    target = _target(sessions)
    approval = {
        "agent_id": "reviewer",
        "session_id": "PRIVATE child",
        "id": "PRIVATE approval",
        "run_id": "PRIVATE run",
        "arguments": {"path": "PRIVATE path"},
        "ancestors": [{"agent_id": "coder", "session_id": "work"}],
    }
    runtime.chat_run_manager.approvals_snapshot = lambda: {"requests": [approval]}
    sessions.get(target.address).append_many(
        [
            ChatMessage.user("PRIVATE obsolete"),
            ChatMessage.compaction_checkpoint(
                summary="New site",
                projection=[
                    ChatMessage.user(f"Keep {_SECRET}"),
                    ChatMessage.note("PRIVATE reminder"),
                ],
                compacted_token_count=42,
            ),
            *(ChatMessage.assistant(model="test", content=SILENT_ANSWER) for _ in range(64)),
            ChatMessage.user("Check <system-reminder>"),
            ChatMessage.assistant(
                model="test",
                content="Checking",
                reasoning="PRIVATE thought",
                phase="commentary",
                tool_calls=[ToolCall("run", "shell", {"command": "PRIVATE args"})],
            ),
            ChatMessage.tool(
                tool_call_id="run",
                name="shell",
                content='{"ok":true,"data":{"exit_code":4,"stdout":"PRIVATE result"}}',
            ),
            ChatMessage.note("PRIVATE notice"),
            ChatMessage.assistant(model="test", content="Tests failed."),
        ]
    )
    raw = await work_context(runtime, target, _MASKER, max_chars=5000)
    assert "PRIVATE" not in raw and "<" not in raw and _SECRET not in raw
    assert json.loads(raw) == {
        "agent": "Anna",
        "title": "Website [masked]",
        "project": "website",
        "activity": "waiting",
        "waiting_for": {"subagents": 1, "commands": 0, "results": 0},
        "approval_required": True,
        "history": [
            {"role": "summary", "text": "New site"},
            {"role": "user", "text": "Keep [masked]"},
            {"role": "user", "text": "Check <system-reminder>"},
            {"role": "progress", "text": "Checking"},
            {"role": "assistant", "text": "Tests failed."},
        ],
        "recent_tools": [{"tool": "shell", "ok": True, "exit_code": 4}],
        "truncated": False,
    }
    approval["ancestors"] = [{"agent_id": "coder", "session_id": "other"}]
    assert "approval_required" not in await work_context(runtime, target, _MASKER, max_chars=5000)


@pytest.mark.asyncio
async def test_compaction_keeps_only_the_running_chats_own_request(runtime):
    sessions = runtime.chat_sessions
    target = _target(sessions)
    active = SimpleNamespace(id="inspect", expected_session_generation_id=target.generation_id)
    runtime.chat_run_manager.active_run = lambda **_: active
    run = sessions.get(target.address).start_run(active.id)
    run.append_many(
        [
            ChatMessage.user("PRIVATE earlier"),
            ChatMessage.user(f"Inspect <site> {_SECRET}"),
            ChatMessage.compaction_checkpoint(
                summary="Working on the site",
                projection=[ChatMessage.note("PRIVATE guidance")],
                compacted_token_count=42,
            ),
            # Put the checkpoint and the request on adjacent pages.
            *(ChatMessage.assistant(model="test", content=SILENT_ANSWER) for _ in range(62)),
            ChatMessage.assistant(
                model="test", content="x" * 6000 + "Checking", phase="commentary"
            ),
        ]
    )
    raw = await work_context(runtime, target, _MASKER, max_chars=1000)
    assert len(raw) <= 1000 and "<" not in raw and _SECRET not in raw and "PRIVATE" not in raw
    context = json.loads(raw)
    question, progress = context["history"]
    assert context["truncated"] and question == {"role": "user", "text": "Inspect <site> [masked]"}
    assert progress["role"] == "progress" and progress["text"].endswith("Checking")
    # A Run can end between the in-memory lookup and the History read.
    complete_run(
        run,
        ChatMessage.run_summary(
            run_id=active.id,
            status="interrupted",
            iteration_count=1,
            timing={
                "started_at": "2026-09-19T10:00:00Z",
                "completed_at": "2026-09-19T10:00:01Z",
                "duration_ms": 1000,
            },
        ),
    )
    raw = await work_context(runtime, target, _MASKER, max_chars=8000)
    assert "Inspect" not in raw and "PRIVATE" not in raw
    assert [turn["role"] for turn in json.loads(raw)["history"]] == ["summary", "progress"]
    active.id = "next"
    run.start_run(active.id).append(
        ChatMessage.compaction_checkpoint(summary="Next", projection=[], compacted_token_count=42)
    )
    raw = await work_context(runtime, target, _MASKER, max_chars=8000)
    assert json.loads(raw)["history"] == [{"role": "summary", "text": "Next"}]


@pytest.mark.asyncio
async def test_work_context_masks_before_fitting_quoted_data_and_rejects_reused_address(
    runtime, monkeypatch
):
    sessions = runtime.chat_sessions
    target = _target(sessions)
    sessions.get(target.address).append_many(
        [
            ChatMessage.user("PRIVATE older"),
            ChatMessage.user(f"Fix {_SECRET}"),
            ChatMessage.assistant(model="test", content=(_SECRET + "<\n") * 100 + "latest"),
        ]
    )
    raw = await work_context(runtime, target, _MASKER, max_chars=360)
    assert len(raw) <= 360 and "setting" not in raw and "sensitive" not in raw
    context = json.loads(raw)
    request, answer = context["history"]
    assert context["truncated"] and request == {"role": "user", "text": "Fix [masked]"}
    assert answer["text"].endswith("[masked]<\nlatest")
    # Without a loaded tokenizer, even escaped and multibyte text has to
    # fit the wire budget. The quoted request and latest answer still survive.
    monkeypatch.setattr("core.utils.tokens._load_estimation_encoding", lambda: None)
    raw = await work_context(runtime, target, _MASKER, max_chars=24000, max_tokens=500)
    assert len(raw.encode("utf-8")) <= 500 and _SECRET not in raw
    context = json.loads(raw)
    assert context["truncated"] and context["history"][0] == request
    assert context["history"][-1]["text"].endswith("latest")
    # Granted references survive masking intact, even when a label or
    # history budget would fall partway through a token.
    ref = "{{secret:PUBLIC_NAME}}"
    masker = SecretMasker({}, filter_references=True).for_session(
        {}, {"PUBLIC_NAME": frozenset({None})}, frozenset()
    )
    sessions.get(target.address).append_many(
        [
            ChatMessage.assistant(
                model="test", content="", tool_calls=[ToolCall("recent", "t" * 73 + ref, {})]
            ),
            ChatMessage.tool(tool_call_id="recent", name="t" * 73 + ref, content='{"ok":true}'),
            ChatMessage.user("Review this log " + ref * 100 + " and report errors"),
        ]
    )
    named = replace(target, agent_name="a" * 152 + ref, title="t" * 152 + ref)
    for limit in (800, 801):
        raw = await work_context(runtime, named, masker, max_chars=limit)
        context = json.loads(raw)
        assert len(raw) <= limit and context["truncated"]
        assert context["agent"] == "a" * 152 and context["title"] == "t" * 152
        assert context["recent_tools"] == [{"tool": "t" * 73, "ok": True}]
        excerpt = context["history"][-1]["text"]
        assert excerpt.startswith("Review this log " + ref)
        assert excerpt.endswith(ref + " and report errors")
        assert excerpt.replace(ref, "").replace("[redacted]", "") == (
            "Review this log … and report errors"
        )
    bindings = iter([None, object()])
    runtime.agent_resolver.session_ssh_directory = lambda _: next(bindings)
    with pytest.raises(ConversationUnavailable):
        await work_context(runtime, target, _MASKER, max_chars=360)
    runtime.agent_resolver.session_ssh_directory = lambda _: None
    sessions.delete(target.address)
    _target(sessions)
    with pytest.raises(ConversationUnavailable):
        await work_context(runtime, target, _MASKER, max_chars=360)


@pytest.mark.asyncio
async def test_only_matching_unmixed_calls_are_recalled_and_links_never_touch_work(runtime):
    sessions = runtime.chat_sessions
    target = _target(sessions)
    other = _target(sessions, "other")
    original = sessions.get_metadata(target.address)
    voice = sessions.create(LIVE_VOICE_AGENT_ID, "first")
    generation = await link_voice_session(runtime, "first", target)
    user = ChatMessage.user("PRIVATE original", input_origin=INPUT_ORIGIN_SPEECH_TRANSCRIPTION)
    voice.append_many(
        [
            user,
            ChatMessage.user("PRIVATE non-speech input"),
            ChatMessage.note("PRIVATE update"),
            ChatMessage.assistant(model="voice", content="Answer"),
            ChatMessage.note(
                LIVE_CORRECTION_PREFIX
                + json.dumps(
                    {
                        "message_id": user.id,
                        "role": "user",
                        "text": f"Asked {_SECRET}",
                    }
                )
            ),
            ChatMessage.note(
                LIVE_CORRECTION_PREFIX
                + json.dumps(
                    {
                        "message_id": user.id,
                        "role": "assistant",
                        "text": "PRIVATE mismatched",
                    }
                )
            ),
        ]
    )
    fork = await sessions.fork(voice.address)
    sessions.get(fork.address).append(ChatMessage.assistant(model="voice", content="PRIVATE fork"))
    # The final valid correction and its original speech can span pages.
    voice.append_many(
        [
            ChatMessage.note(
                LIVE_CORRECTION_PREFIX
                + json.dumps(
                    {
                        "message_id": user.id,
                        "role": "user",
                        "text": f"Revised {i} {_SECRET}",
                    }
                )
            )
            for i in range(65)
        ]
    )
    sessions.create(LIVE_VOICE_AGENT_ID, "next")
    await link_voice_session(runtime, "next", target)
    # Unrelated calls must not crowd out the newest matching transcript.
    for _ in range(65):
        sessions.create(LIVE_VOICE_AGENT_ID)
    with pytest.raises(ConversationUnavailable):
        await unlink_voice_session(runtime, "first", "stale-generation")
    raw = await work_context(runtime, target, _MASKER, max_chars=2000, include_previous=True)
    assert json.loads(raw)["previous_call"] == [
        {"role": "user", "text": "Revised 64 [masked]"},
        {"role": "assistant", "text": "Answer"},
    ]
    assert "PRIVATE" not in raw and json.loads(raw)["history"] == []
    assert not json.loads(raw)["truncated"]
    assert "previous_call" not in await work_context(runtime, target, _MASKER, max_chars=2000)
    sessions.get(target.address).append(ChatMessage.user("x" * 2000 + "latest question"))
    raw = await work_context(runtime, target, _MASKER, max_chars=700, include_previous=True)
    context = json.loads(raw)
    assert len(raw) <= 700 and context["truncated"]
    assert context["history"][-1]["text"].endswith("latest question")
    assert context["previous_call"][-1]["text"] == "Answer"
    for unrelated in (other, replace(target, agent_created_at="replacement")):
        raw = await work_context(runtime, unrelated, _MASKER, max_chars=2000, include_previous=True)
        assert "previous_call" not in raw
    await unlink_voice_session(runtime, "first", generation)
    voice.append(ChatMessage.assistant(model="voice", content="Switched to other"))
    for session in (target, other):
        raw = await work_context(runtime, session, _MASKER, max_chars=2000, include_previous=True)
        assert "previous_call" not in raw
    assert sessions.get_metadata(target.address) == original
