"""The secrets Tool through production dispatch: values reach the store, never the Agent."""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from core.chat import ReplySurface
from core.chat.wire_shaping import model_facing_request
from core.permissions import PermissionBoundary
from core.providers.adapter import tool_result_text
from core.runs import RunKind
from core.secrets.agent_secrets import AgentSecrets, SourceBinding
from core.secrets.requests import SecretRequests
from core.secrets.sources import SourceStatus
from core.sessions import ChatSessionManager, SessionAddress
from core.storage import initialize_data_directory
from core.tools.secrets import register_secrets_tool
from core.tools.tools import ToolContext, ToolRegistry, tool_success
from tests.core.secrets.secrets_test_support import data_directory, open_store
from tests.core.secrets.test_agent_secrets import FakeSource
from tests.core.tools.tools_test_support import dispatch_as_executor

pytestmark = pytest.mark.asyncio

PASSWORD = "hunter2-very-secret"
_ADDRESS = SessionAddress(None, "main", "s1")


class _Tool:
    def __init__(self, tmp_path: Path, *, timeout: float = 60.0) -> None:
        clock = lambda: datetime(2026, 10, 21, 12, tzinfo=UTC)  # noqa: E731
        self.secrets = AgentSecrets(open_store(tmp_path, data_directory(tmp_path)), clock=clock)
        self.secrets.reload()
        self.requests = SecretRequests(self.secrets, clock=clock, timeout=timeout)
        self.registry = ToolRegistry()
        self.registry.set_secrets(self.secrets)
        register_secrets_tool(self.registry, self.secrets, self.requests)
        self.tmp_path = tmp_path

    async def call(
        self,
        arguments: dict[str, object],
        *,
        surface: ReplySurface | None = None,
        run_kind: RunKind = RunKind.USER,
        address: SessionAddress = _ADDRESS,
        subagent_session: bool = False,
        generation_id: str | None = None,
    ) -> tuple[bool, str]:
        context = ToolContext(
            agent_id=address.agent_id,
            project_id=address.project_id,
            session_id=address.session_id,
            session_generation_id=generation_id,
            subagent_session=subagent_session,
            run_id="run-1",
            tool_call_id="call",
            tool_name="secrets",
            tool_call_index=0,
            workspace=self.tmp_path,
            vbot_root=self.tmp_path,
            data_root=self.tmp_path,
            run_kind=run_kind,
            reply_surface=surface,
            permissions=PermissionBoundary.UNRESTRICTED,
        )
        result = await dispatch_as_executor(self.registry, context, arguments)
        messages, _ = model_facing_request(
            [{"role": "tool", "name": "secrets", "content": json.dumps(result)}],
            [],
            self.secrets.masker_for(address, passed_only=subagent_session),
        )
        return bool(result["ok"]), str(tool_result_text(messages[0]["content"]))

    async def pending(self, project_id: str | None = None) -> dict[str, object]:
        for _ in range(100):
            if listed := self.requests.list(SessionAddress(project_id, "main", "s1")):
                return listed[0]
            await asyncio.sleep(0)
        raise AssertionError("no request appeared")


async def test_list_remains_responsive_while_a_secret_source_status_stalls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _Tool(tmp_path)
    source = FakeSource({})
    tool.secrets.replace_sources([source])
    tool.secrets.create(
        name="external",
        kind="token",
        values={},
        agents=["main"],
        actor="user",
        source=SourceBinding("vault", "entry"),
        source_fields={"value": "value"},
    )
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def delayed_status() -> SourceStatus:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return SourceStatus("available")

    monkeypatch.setattr(source, "status", delayed_status)
    monkeypatch.setattr("core.secrets.agent_secrets.SECRET_SOURCE_STATUS_TIMEOUT", 0.25)
    listing = asyncio.create_task(tool.call({"action": "list"}))
    try:
        async with asyncio.timeout(3):
            await started.wait()
            ok, content = await listing
            assert ok and "EXTERNAL" in content and "unavailable" in content
    finally:
        release.set()
        await listing


async def test_a_requested_secret_reaches_the_agent_only_as_a_reference(tmp_path: Path) -> None:
    tool = _Tool(tmp_path)

    call = asyncio.create_task(
        tool.call(
            {"action": "request", "name": "github", "kind": "password", "reason": "push to vbot"}
        )
    )
    pending = await tool.pending()
    other_call = asyncio.create_task(
        tool.call(
            {"action": "request", "name": "github", "kind": "login"},
            address=SessionAddress("alpha", "main", "s1"),
        )
    )
    other = await tool.pending("alpha")
    assert len(tool.requests.list()) == 2
    scoped = tool.requests.pending_for(SessionAddress("alpha", "main", "s1"), "GITHUB")
    assert scoped is not None and scoped.id == other["id"]
    assert pending["name"] == "GITHUB" and pending["kind"] == "login"
    assert pending["description"] == "push to vbot"
    await tool.requests.answer(str(pending["id"]), {"username": "julian", "password": PASSWORD})
    ok, text = await call

    assert ok and PASSWORD not in text
    assert "username julian" in text and "{{secret:GITHUB.password}}" in text
    assert tool.secrets.substitute(
        SessionAddress(None, "main", "s1"), "{{secret:GITHUB.password}}", "terminal"
    )[0] == (PASSWORD)
    assert [item["id"] for item in tool.requests.list()] == [other["id"]]
    tool.requests.decline(str(other["id"]))
    await other_call
    assert tool.secrets.usable(SessionAddress("alpha", "main", "s1")) == []
    ok, listed = await tool.call({"action": "list"})
    assert ok and "- GITHUB (login, this session)" in listed and PASSWORD not in listed
    assert 'env_keys ["GITHUB"]' in text and 'env_keys ["GITHUB"]' in listed
    environment = tool.secrets.environment(_ADDRESS, "GITHUB")
    assert environment is not None and environment[0]["GITHUB_PASSWORD"] == PASSWORD


async def test_a_request_ends_declined_or_expired_without_a_secret(tmp_path: Path) -> None:
    tool = _Tool(tmp_path)
    call = asyncio.create_task(tool.call({"action": "request", "name": "API"}))
    tool.requests.decline(str((await tool.pending())["id"]))
    ok, declined = await call

    expiring = _Tool(tmp_path / "other", timeout=0)
    ok_expired, expired = await expiring.call(
        {"action": "request", "name": "API", "kind": "login", "lifetime": "once"}
    )

    assert ok and "declined" in declined and "API" not in declined
    assert ok_expired and "expired" in expired and "API" not in expired
    assert "/secret <name> --once --kind login --user <username> <password>" in expired
    assert tool.secrets.all() == [] and expiring.requests.list() == []

    login = expiring.secrets.create(
        name="API", kind="login", values={"password": PASSWORD}, agents=["main"], actor="user"
    )
    ok, replacement = await expiring.call({"action": "request", "name": "API", "lifetime": "once"})
    assert ok and "expired" in replacement and "WebUI" in replacement
    assert "/secret API" not in replacement and "--once" not in replacement
    history = [
        {
            "role": "tool",
            "name": "secrets",
            "content": json.dumps(tool_success({"content": replacement})),
        }
    ]
    expiring.secrets.delete(login.id, actor="user")
    for has_namesake in (False, True):
        if has_namesake:
            expiring.secrets.create(
                name="API",
                kind="login",
                values={"password": "second-account-password"},
                agents=["main"],
                actor="user",
            )
        [replayed], _ = model_facing_request(history, [], expiring.secrets.masker_for(_ADDRESS))
        body = tool_result_text(replayed["content"])
        assert "expired" in body and "API" not in body and "<username>" not in body


async def test_a_channel_user_gets_the_command_instead_of_a_form(tmp_path: Path) -> None:
    tool = _Tool(tmp_path)
    telegram = ReplySurface(
        kind="channel",
        platform="telegram",
        platform_display_name="Telegram",
        channel_id="chat-1",
        conversation_kind="direct",
    )

    ok, text = await tool.call(
        {"action": "request", "name": "CODE", "lifetime": "once"}, surface=telegram
    )

    assert ok and "/secret <name> --once <value>" in text and "CODE" not in text
    ok, group = await tool.call(
        {"action": "request", "name": "CODE"}, surface=replace(telegram, conversation_kind="group")
    )
    assert ok and "WebUI" in group and "<value>" not in group
    ok, cli = await tool.call({"action": "request", "name": "CODE"}, surface=ReplySurface.cli())
    assert ok and "WebUI" in cli and "<value>" not in cli
    ok, unattended = await tool.call(
        {"action": "request", "name": "CODE", "kind": "text"}, run_kind=RunKind.CRON
    )
    assert not ok and "no_user" in unattended and "CODE" not in unattended
    assert "WebUI" in unattended and "<value>" not in unattended
    assert tool.requests.list() == []


async def test_generate_stores_a_password_the_agent_never_sees(tmp_path: Path) -> None:
    tool = _Tool(tmp_path)

    ok, text = await tool.call(
        {
            "action": "generate",
            "name": "SHOP",
            "secret_name": "shop",
            "username": "julian@example.com",
            "email": "julian@example.com",
            "symbols": False,
            "length": "12",
            "context_label": "signup",
        }
    )
    again_ok, again = await tool.call({"action": "generate", "name": "shop"})

    (secret,) = tool.secrets.usable(SessionAddress(None, "main", "s1"))
    password = tool.secrets.substitute(
        SessionAddress(None, "main", "s1"), "{{secret:SHOP.password}}", "terminal"
    )[0]
    assert ok and password not in text and "{{secret:SHOP.password}}" in text
    assert len(password) == 12 and password.isalnum()
    assert "context_label" in text
    assert secret.lifetime == "permanent" and secret.agents == ("main",)
    tool.secrets.remove_session(SessionAddress(None, "main", "s1"))
    assert tool.secrets.lookup(SessionAddress(None, "main", "s2"), "SHOP") is not None
    assert not again_ok and "already exists" in again


async def test_generated_session_login_follows_only_its_live_session_and_grants(
    tmp_path: Path,
) -> None:
    root = initialize_data_directory(tmp_path / "data").layout.root
    sessions = ChatSessionManager(root)
    try:
        owner = sessions.create("main", session_id="same", project_id="alpha")
        child = sessions.create("main", session_id="child", project_id="alpha").address
        namesake = sessions.create("main", session_id="same", project_id="beta").address
        other_agent = sessions.create("other", session_id="same", project_id="alpha").address
        tool = _Tool(tmp_path)
        tool.secrets.bind_session_generations(sessions.live_generations())
        args: dict[str, object] = {"action": "generate", "name": "SHOP", "lifetime": "session"}
        ok, receipt = await tool.call(
            args, address=owner.address, subagent_session=True, generation_id=owner.generation_id
        )
        assert ok and "SHOP (login, this session)" in receipt
        (login,) = tool.secrets.usable(owner.address, passed_only=True)
        reference = "{{secret:SHOP}}"
        password, _ = tool.secrets.substitute(
            owner.address, reference, "terminal", passed_only=True
        )
        assert password and password not in receipt and reference in receipt
        for address in (child, namesake, other_agent):
            assert tool.secrets.lookup(address, login.name) is None
        assert (await tool.call(args, address=namesake))[0]
        tool.secrets.pass_to_session(owner.address, [login.name], child, passed_only=True)

        restarted = _Tool(tmp_path)
        restarted.secrets.bind_session_generations(sessions.live_generations())
        ok, listed = await restarted.call({"action": "list"}, address=child, subagent_session=True)
        assert ok and reference in listed
        inherited = restarted.secrets.substitute(child, reference, "terminal", passed_only=True)[0]
        assert inherited == password
        ok, refusal = await restarted.call(args, address=child, subagent_session=True)
        assert not ok and "already exists" in refusal

        archived = await sessions.archive(owner.address)
        assert owner.generation_id is not None
        assert restarted.secrets.remove_archived_sessions(
            archived.entry_id, (owner.address,), frozenset((owner.generation_id,))
        )
        restarted.secrets.reload()
        assert restarted.secrets.get(login.id) is None
        ok, listed = await restarted.call({"action": "list"}, address=child, subagent_session=True)
        assert ok and "SHOP" not in listed
        assert restarted.secrets.lookup(namesake, login.name) is not None
        replacement = sessions.create("main", session_id="same", project_id="alpha")
        assert replacement.generation_id != owner.generation_id
        before = restarted.secrets.all()
        ok, refusal = await restarted.call(
            args, address=owner.address, subagent_session=True, generation_id=owner.generation_id
        )
        assert not ok and "Session" in refusal
        assert restarted.secrets.all() == before
        assert restarted.secrets.lookup(replacement.address, login.name) is None
    finally:
        sessions.close()


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"action": "remove"}, "list, request or generate"),
        ({"action": "request"}, "request needs name"),
        ({"action": "request", "name": "X1", "lifetime": "weekly"}, "lifetime"),
        ({"action": "generate", "name": "X1", "length": 4}, "from 8 to 128"),
        ({"action": "generate", "name": "X1", "secret_name": "X2"}, "Aliases"),
        ({"action": "generate", "name": "X1", "username": "alice", "email": PASSWORD}, "Aliases"),
        ({"action": "request", "name": "X1", "dryRun": True}, "dryRun"),
        ({"action": "generate", "name": "X1", "password": PASSWORD}, "value"),
        ({"action": "request", "name": "X1", "api_key": PASSWORD}, "value"),
        ({"action": "generate", "name": "X1", "pwd": PASSWORD}, "value"),
        ({"action": "generate", "name": "X1", "symbols": [PASSWORD]}, "symbols"),
        ({"action": "generate", "name": "X1", "symbols": "é"}, "ASCII"),
        ({"action": "generate", "name": "X1", "lifetime": "once"}, "permanent"),
        ({"action": "generate", "name": "X1", "lifetime": []}, "lifetime"),
        ({"action": "generate", "name": "X1", "length": [""]}, "length"),
        ({"action": "generate", "name": "X1", "ttl": 60}, "permanent"),
        ({"action": "request", "name": "X1", "description": "x" * 501}, "500"),
        ({"action": "generate", "name": "X1", "kind": "token"}, "login"),
    ],
)
async def test_invalid_calls_are_refused_with_what_to_do(
    tmp_path: Path, arguments: dict[str, object], expected: str
) -> None:
    tool = _Tool(tmp_path, timeout=0)

    ok, text = await tool.call(arguments)

    assert not ok and expected in text and PASSWORD not in text
    assert tool.secrets.all() == [] and tool.requests.list() == []


async def test_uncertain_generation_preserves_the_saved_password_and_points_to_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    tool = _Tool(tmp_path)
    create = tool.secrets.create

    def lose_confirmation(**kwargs: Any) -> Any:
        create(**kwargs)
        raise OSError(PASSWORD)

    monkeypatch.setattr(tool.secrets, "create", lose_confirmation)
    ok, text = await tool.call({"action": "generate", "name": "SHOP"})
    assert not ok and "list" in text and PASSWORD not in text and PASSWORD not in caplog.text
    assert [secret.name for secret in tool.secrets.all()] == ["SHOP"]


async def test_the_prompt_block_lists_only_the_agents_own_secrets_without_values(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from core.tools.tools import ToolPromptBlockRegistry

    tool = _Tool(tmp_path)
    blocks = ToolPromptBlockRegistry()
    register_secrets_tool(ToolRegistry(), tool.secrets, tool.requests, blocks)
    (definition,) = blocks.block_definitions()
    original = tool.secrets.create(
        name="github",
        description="Epoch description fixture",
        kind="login",
        values={"username": "julian", "password": PASSWORD},
        actor="user",
        agents=["main"],
    )
    tool.secrets.create(name="other", kind="token", values={"value": "x" * 20}, actor="user")
    tool.secrets.create(
        name="session_key",
        kind="token",
        values={"value": "y" * 20},
        actor="user",
        lifetime="session",
        session_id="s1",
        agents=["main"],
    )

    def render(agent_id: str, *, subagent_session: bool = False) -> Any:
        context = SimpleNamespace(
            agent=SimpleNamespace(id=agent_id),
            subagent_session=subagent_session,
            agent_project_id=None,
        )
        return definition.render(context)

    rendered = render("main")
    empty = render("helper")

    assert [key for key, _ in rendered.catalog.entries] == ["GITHUB"]
    assert "username julian" in rendered.text and "{{secret:GITHUB.password}}" in rendered.text
    assert PASSWORD not in rendered.text
    assert empty == ""
    # A Sub-Agent Session of the same Agent has only the Secrets passed to it.
    assert render("main", subagent_session=True) == ""

    from dataclasses import replace

    from core.chat import ChatMessage
    from core.chat._prompt_block_epoch import (
        PromptBlockChange,
        PromptBlockPin,
        plan_prompt_block_change,
    )
    from core.chat._secret_history import mask_secret_catalog_prompt, with_secret_catalog
    from core.chat.wire_shaping import mask_request_messages, note_request_messages
    from core.prompts import RenderedBlock

    pin = PromptBlockPin.start({"tool:secrets": rendered})
    stored = PromptBlockPin.from_payload(json.loads(json.dumps(pin.to_payload())))
    assert stored is not None
    prompt = with_secret_catalog(rendered.text, stored.blocks["tool:secrets"])
    address = SessionAddress(None, "main", "s1")

    def project(content: str) -> str:
        masked = mask_secret_catalog_prompt(content, tool.secrets.masker_for(address))
        assert masked is not None
        return masked

    tool.secrets.update(original.id, actor="user", description="Updated description")
    assert project(prompt) == prompt
    updated = render("main")
    mixed = plan_prompt_block_change(
        pin, [], {"other": RenderedBlock("## Neighbor"), "tool:secrets": updated}
    )
    assert mixed is not None and mixed.secret_section is not None

    def replay(change: PromptBlockChange) -> str:
        canonical = ChatMessage.note(change.note_content())
        [message] = mask_request_messages(
            note_request_messages([canonical]), tool.secrets.masker_for(address)
        )
        content = message["content"]
        assert isinstance(content, str)
        return content

    secrets_only = plan_prompt_block_change(pin, [], {"tool:secrets": updated})
    assert secrets_only is not None and secrets_only.secret_section is None
    tool.secrets.update(original.id, actor="user", description="Current description")
    assert mixed.text in replay(mixed)
    assert secrets_only.text in replay(secrets_only)
    before_addition = render("main")
    addition_pin = PromptBlockPin.start({"tool:secrets": before_addition})
    quoted_row = before_addition.catalog.entries[0][1]
    added_secret = tool.secrets.create(
        name="ADDED",
        kind="login",
        values={"password": PASSWORD},
        description=f"Rows from the manual:\nChanged to:\n{quoted_row}",
        actor="user",
        agents=["main"],
    )
    added = plan_prompt_block_change(addition_pin, [], {"tool:secrets": render("main")})
    assert added is not None and "Added:\n- ADDED" in added.text
    tool.secrets.update(added_secret.id, actor="user", description="A later correction")
    assert added.text in replay(added)
    assert "Updated description" not in replay(replace(mixed, secret_section=None))
    for unproven in (
        replace(secrets_only, text=secrets_only.text + "\nUnverified continuation"),
        replace(secrets_only, text=secrets_only.text.replace("Changed to:", "Removed:")),
        replace(
            secrets_only,
            blocks={
                "tool:secrets": replace(
                    updated, catalog=replace(updated.catalog, entry_fingerprints={})
                )
            },
        ),
    ):
        assert "Updated description" not in replay(unproven)
    # New protected literals must be masked even in an otherwise reusable description.
    tool.secrets.create(
        name="elsewhere",
        kind="text",
        values={"value": original.description},
        actor="user",
        concealed={"value": True},
    )
    assert original.description not in project(prompt)
    tool.secrets.update(original.id, actor="user", concealed={"username": True})
    protected = project(prompt)
    assert "julian" not in protected and "Current description" in protected
    assert "Updated description" not in replay(mixed)
    # The same spelling in another record carries no authority over this old account.
    tool.secrets.update(original.id, actor="user", agents=[])
    assert not project(prompt)
    tool.secrets.create(
        name="github",
        kind="login",
        actor="user",
        agents=["main"],
        session_id="s1",
        lifetime="session",
        values={"username": "other-account", "password": PASSWORD},
        description="Session-only description",
    )
    replacement = project(protected)
    assert "Session-only description" in replacement and "other-account" in replacement
    assert "Current description" not in replacement and "julian" not in replacement
    assert "Updated description" not in replay(mixed)
