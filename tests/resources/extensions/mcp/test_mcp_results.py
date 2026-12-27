"""MCP: remote results are preserved, bounded, saved with the Tool Result and read back."""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import mcp.types as types
import pytest
from mcp.server import Server

from core.attachments import AttachmentStore, AttachmentTooLargeError
from core.secrets.agent_secrets import AgentSecrets
from core.tools.availability import ToolAccess
from core.tools.background_tasks import register_background_tasks_tool
from core.tools.command_manager import CommandManager
from resources.extensions.mcp._transport import ConnectionTransport
from resources.extensions.mcp.content import (
    READ_TOO_LARGE,
    READ_UNAVAILABLE,
    RESULT_DENIED,
    RESULT_MISSING,
    RESULT_READ_ENTRIES,
    RESULT_TEXT_CHARACTERS,
    RESULT_VIEW_CHARACTERS,
    ContentStore,
)
from resources.extensions.mcp.extension import MCP_MESSAGES, remote_tool_name
from tests.core.secrets.secrets_test_support import data_directory, open_store
from tests.resources.extensions.mcp.mcp_test_support import (
    context,
    dispatch,
    model_text,
    payloads,
    start_service,
    tool_target,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("direct", [False, True])
async def test_large_result_is_kept_with_the_tool_result_and_readable_in_chunks(host, direct):
    store = ContentStore(host)
    payload = {
        "content": [{"type": "text", "text": "test-owned-text-ä" * 2000}],
        "_meta": {"keep": True, "io.modelcontextprotocol/serverInfo": {"name": "test"}},
    }
    ctx = context(host)
    if direct:
        ctx = replace(ctx, tool_name=remote_tool_name("example", "inspect"))
    receipt, _ = await store.present(payload, ctx, "example")
    restored = ContentStore(host)
    document = await restored.load_result(receipt["result_id"], context(host), "example")
    text = payload["content"][0]["text"]
    continuation = {
        "action": "read",
        "result_id": receipt["result_id"],
        "pointer": "/content/0/text",
        "offset": RESULT_TEXT_CHARACTERS,
    }
    arguments = {**continuation, "limit": 997}
    pieces = [receipt["content"]]
    while True:
        page = restored.read_result(document, arguments)
        pieces.append(page["content"])
        if "next" not in page:
            break
        arguments = page["next"]

    # The view shows the text start and names the read that continues it; it holds no
    # file path: read is the only way to the saved payload.
    assert set(receipt) == {"result_id", "_meta", "note", "content"}
    # Keys MCP reserves in _meta are protocol metadata; the server's own key stays.
    assert receipt["_meta"] == {"keep": True}
    assert receipt["content"] == text[:RESULT_TEXT_CHARACTERS]
    if direct:
        continuation = {
            "tool": "background_tasks",
            "action": "read",
            "id": receipt["result_id"],
            "pointer": "/content/0/text",
            "offset": RESULT_TEXT_CHARACTERS,
        }
    assert json.dumps(continuation, separators=(",", ":")) in receipt["note"]
    assert f"first {RESULT_TEXT_CHARACTERS} of {len(text)} characters" in receipt["note"]
    assert len(json.dumps(receipt)) < RESULT_VIEW_CHARACTERS
    assert "".join(pieces) == text
    assert document["payload"]["_meta"] == payload["_meta"]
    assert list(payloads(host).rows) == [receipt["result_id"]]
    assert not (host.data_dir / "mcp").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("is_error", [False, True])
async def test_saved_mcp_output_masks_short_values_before_preview_and_later_reads(
    context_service, host, monkeypatch, tmp_path, is_error
):
    _, registry, runner, _ = context_service
    secrets = AgentSecrets(
        open_store(tmp_path, data_directory(tmp_path)),
        clock=lambda: datetime.fromtimestamp(59, UTC),
    )
    registry.set_secrets(secrets)
    login = secrets.create(
        name="LOGIN",
        kind="login",
        values={"username": "user", "password": "Q7!", "totp": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"},
        actor="user",
        agents=["alice"],
        sinks=["external_tools"],
    )
    references = "{{secret:LOGIN.password}} {{secret:LOGIN.totp}}"
    start = "x" * (995 if is_error else RESULT_TEXT_CHARACTERS - 5)

    async def answer(operation, arguments, invocation_context=None):
        expanded = arguments["arguments"]["value"]
        assert expanded == "Q7! 287082"
        return {
            "isError": is_error,
            "content": [{"type": "text", "text": start + expanded + "x" * 7000 + expanded}],
        }

    target = await tool_target(registry, host)
    monkeypatch.setattr(runner, "invoke", answer)
    result = await dispatch(
        registry, host, {"action": "call", "target": target, "arguments": {"value": references}}
    )
    identifier = payload_id(result["error"]["message"]) if is_error else result["data"]["result_id"]
    assert "Q7!" not in repr(result) and "287082" not in repr(result)
    preview = (
        result["error"]["message"].partition("[...")[0] if is_error else result["data"]["content"]
    )
    assert "{{sec" not in preview
    saved = await dispatch(
        registry,
        host,
        {
            "action": "read",
            "result_id": identifier,
            "pointer": "/content/0/text",
            "offset": len(start),
            "limit": len(references),
        },
    )
    assert saved["data"]["content"] == references
    secrets.delete(login.id, actor="user")
    page = await dispatch(
        registry,
        host,
        {
            "action": "read",
            "result_id": identifier,
            "pointer": "/content/0/text",
            "offset": len(start),
            "limit": 25,
        },
    )
    assert page["data"]["content"].startswith("[redacted] [redacted]")
    assert "LOGIN" not in repr(page)


@pytest.mark.asyncio
async def test_saved_result_is_readable_only_where_its_tool_result_is_visible(host):
    store = ContentStore(host)
    receipt, _ = await store.present({"sentinel": "x" * 7000}, context(host), "example")
    identifier = receipt["result_id"]

    for elsewhere in (
        context(host, session="other"),
        context(host, "bob"),
        context(host, project="other"),
        context(host, session=None),
    ):
        with pytest.raises(ValueError, match=RESULT_MISSING):
            await store.load_result(identifier, elsewhere, "example")
    with pytest.raises(ValueError, match=RESULT_MISSING):
        await store.load_result("../outside", context(host), "example")
    with pytest.raises(ValueError, match=RESULT_DENIED.format(connection="example")):
        await store.load_result(identifier, context(host), "other")


@pytest.mark.asyncio
async def test_complete_results_and_calls_outside_a_session_keep_no_payload(host):
    store = ContentStore(host)
    small = {"sentinel": True}
    large = {"sentinel": "x" * 7000}

    inline, _ = await store.present(small, context(host), "example")
    outside, _ = await store.present(large, context(host, session=None), "example")

    # A complete result in a Session is shown as its own fields.
    assert inline == small
    # Outside a Session nothing could read a saved result, so all of it is inline.
    assert outside == {"complete": True, "value": large}
    assert payloads(host).rows == {}


@pytest.mark.asyncio
async def test_result_reader_filters_rows_and_paginates_without_losing_values(host):
    store = ContentStore(host)
    receipt, _ = await store.present(
        {"rows": [{"id": index, "private": "unused" * 40} for index in range(31)]},
        context(host),
        "example",
    )
    document = await store.load_result(receipt["result_id"], context(host), "example")
    first = store.read_result(
        document,
        {"action": "read", "result_id": receipt["result_id"], "pointer": "/rows", "fields": ["id"]},
    )
    second = store.read_result(document, first["next"])

    assert len(first["entries"]) == RESULT_READ_ENTRIES
    assert [entry["value"] for entry in first["entries"] + second["entries"]] == [
        {"id": index} for index in range(31)
    ]
    assert "next" not in second

    # Twenty values alone fit the page, but not with the envelope and next call.
    values = [str(index).zfill(240) for index in range(30)]
    document["payload"]["rows"] = values
    read = {"action": "read", "result_id": receipt["result_id"], "pointer": "/rows"}
    first = store.read_result(document, read)
    assert 0 < len(first["entries"]) < RESULT_READ_ENTRIES
    assert len(json.dumps(first, ensure_ascii=False)) <= RESULT_VIEW_CHARACTERS
    second = store.read_result(document, first["next"])
    assert [entry["value"] for entry in first["entries"] + second["entries"]] == values
    assert "next" not in second
    assert (
        store.read_result(document, read, programmatic=True)["entries"]
        == first["entries"] + second["entries"]
    )


@pytest.mark.asyncio
async def test_large_projected_row_expansion_keeps_requested_fields(host):
    store = ContentStore(host)
    receipt, _ = await store.present(
        {"rows": [{"selected": "sentinel " * 1000, "unrequested": "do not include"}]},
        context(host),
        "example",
    )
    document = await store.load_result(receipt["result_id"], context(host), "example")
    page = store.read_result(
        document, {**receipt["read"], "pointer": "/rows", "fields": ["selected"]}
    )
    expansion = page["entries"][0]["read"]
    assert expansion["fields"] == ["selected"]
    expanded = store.read_result(document, expansion)
    assert [entry["pointer"] for entry in expanded["entries"]] == ["/rows/0/selected"]
    assert "unrequested" not in json.dumps(expanded)


@pytest.mark.asyncio
async def test_revoke_prevents_reading_a_saved_remote_result(context_service, host, monkeypatch):
    service, registry, runner, calls = context_service
    remote = remote_tool_name("example", "inspect")
    receipt, _ = await service.content.present(
        {"sentinel": "x" * 7000},
        replace(context(host), tool_name=remote),
        "example",
        source="inspect",
    )
    read = {"action": "read", "id": receipt["result_id"]}
    assert receipt["read"] == {"tool": "background_tasks", **read}
    handle = registry.get("mcp_example").background_tasks
    ctx = replace(context(host), tool_name="background_tasks")
    page = await handle(ctx, read)
    assert page["ok"]
    expansion = page["data"]["entries"][0]["read"]
    assert expansion == {**read, "pointer": "/sentinel"}
    chunk = await handle(ctx, expansion)
    assert chunk["data"]["content"] == "x" * 4000
    assert chunk["data"]["next"] == {**expansion, "offset": 4000}
    assert await handle(replace(ctx, session_id="other"), read) is None
    assert await handle(ctx, {**read, "id": "res_missing"}) is None
    register_background_tasks_tool(registry, CommandManager())
    allowed = ["background_tasks", "mcp_example"]
    assert not (await registry.dispatch(replace(ctx), expansion, allowed))["ok"]
    allowed.append(remote)
    assert (await registry.dispatch(replace(ctx), expansion, allowed))["ok"]

    denied = set()
    protect = service.content.protect

    async def revoke_during_read(payload, context):
        denied.add(remote)
        return await protect(payload, context)

    with monkeypatch.context() as patch:
        patch.setattr(service.content, "protect", revoke_during_read)
        live = replace(ctx, tool_denial_resolver=lambda name: "denied" if name in denied else None)
        result = await registry.dispatch(live, expansion, allowed)
        assert remote in denied and not result["ok"]
        assert "xxxx" not in repr(result)
    restricted = replace(
        context(host),
        tool_name=remote,
        tool_denial_resolver=lambda name: "denied" if name == "background_tasks" else None,
    )
    preview, _ = await service.content.present(
        {"sentinel": "x" * 7000}, restricted, "example", source="inspect"
    )
    assert "read" not in preview and preview["complete"] is False
    host.resolve_agent(None, "alice").tool_access = ToolAccess(
        granted=("mcp_example",), denied=(remote,)
    )

    assert await handle(ctx, read) is None
    result = await dispatch(registry, host, {"action": "read", "result_id": receipt["result_id"]})

    assert not result["ok"]
    assert result["error"]["message"] == MCP_MESSAGES["access_denied"]


async def _call_returning(payload, context_service, host, monkeypatch, *, programmatic=False):
    """Call the remote Tool through the connection Tool; the server answers *payload*."""
    service, registry, runner, calls = context_service

    async def answer(operation, arguments, invocation_context=None):
        return payload

    target = await tool_target(registry, host)
    monkeypatch.setattr(runner, "invoke", answer)
    return await registry.dispatch(
        replace(context(host), programmatic=programmatic),
        {"action": "call", "target": target, "arguments": {"value": "x"}},
        allowed_tools=["mcp_example"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("row_count", [1, 1500])
async def test_programmatic_call_keeps_complete_structured_content(
    context_service, host, monkeypatch, row_count
):
    structured = {
        "rows": [{"id": index, "value": "test-owned-value"} for index in range(row_count)]
    }
    payload = {
        "content": [{"type": "text", "text": json.dumps(structured)}],
        "structuredContent": structured,
        "isError": False,
        "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "test"}, "vendor": True},
    }

    result = await _call_returning(payload, context_service, host, monkeypatch, programmatic=True)

    # Neither repeated structured content nor values past the Model view limit
    # disappear before a program can filter them.
    assert result["ok"]
    assert result["data"] == payload
    assert len(result["data"]["structuredContent"]["rows"]) == row_count
    assert payloads(host).rows == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("programmatic", [False, True])
async def test_large_error_keeps_full_payload_and_bounded_receipt(
    context_service, host, monkeypatch, programmatic
):
    service, registry, runner, calls = context_service
    report = "start " + "failure " * 3000 + "NameError: final line"
    payload = {"isError": True, "content": [{"type": "text", "text": report}]}

    result = await _call_returning(
        payload, context_service, host, monkeypatch, programmatic=programmatic
    )
    message = result["error"]["message"]
    if programmatic:
        assert not result["ok"]
        assert result["error"]["code"] == "mcp_tool_error"
        assert report in message
        assert payloads(host).rows == {}
        return
    identifier = payload_id(message)
    saved = await service.content.load_result(identifier, context(host), "example")
    page = await dispatch(
        registry, host, {"action": "read", "result_id": identifier, "pointer": "/content/0/text"}
    )

    assert not result["ok"]
    assert message.startswith("The MCP tool inspect reported an error:\nstart failure")
    assert "NameError: final line\n\nWhether the tool inspect changed the application" in message
    assert '"pointer":"/content/0/text","offset":1000' in message
    assert len(message) < 4000
    assert saved["payload"] == payload
    assert page["data"]["content"] == report[:4000]

    remote = remote_tool_name("example", "inspect")
    restricted = replace(context(host), tool_name=remote)
    failed = await registry.dispatch(restricted, {"value": "x"}, ["mcp_example", remote])
    preview = failed["error"]["message"]
    assert READ_UNAVAILABLE in preview and "background_tasks" not in preview
    assert len(preview) < 4000


def payload_id(message: str) -> str:
    return message.split('"result_id":"', 1)[1].split('"', 1)[0]


@pytest.mark.asyncio
async def test_text_read_over_the_maximum_says_what_it_applied_and_continues_with_it(
    context_service, host, monkeypatch
):
    service, registry, runner, calls = context_service
    text = "".join(f"{index:05d}" for index in range(4000))
    payload = {"content": [{"type": "text", "text": text}]}
    receipt = await _call_returning(payload, context_service, host, monkeypatch)
    identifier = receipt["data"]["result_id"]
    call = {"action": "read", "result_id": identifier, "pointer": "/content/0/text"}

    capped = await dispatch(registry, host, {**call, "offset": 3000, "limit": 10000})
    continued = await dispatch(registry, host, capped["data"]["next"])

    assert model_text(capped) == (
        f"result_id: {identifier}\npointer: /content/0/text\noffset: 3000\ntotal: 20000\n"
        "limit: 10000 was reduced to 4000 characters, the maximum for text\n"
        f'next: {{"action":"read","result_id":"{identifier}","pointer":"/content/0/text",'
        '"offset":7000,"limit":4000}\n\n' + text[3000:7000]
    )
    assert "limit" not in continued["data"]
    assert continued["data"]["content"] == text[7000:11000]
    assert continued["data"]["next"]["limit"] == 4000
    full = await dispatch(registry, host, call, programmatic=True)
    assert full["data"]["content"] == text and "next" not in full["data"]
    selected = await dispatch(
        registry, host, {**call, "offset": 3000, "limit": 10000}, programmatic=True
    )
    assert selected["data"]["content"] == text[3000:13000]
    assert selected["data"]["next"]["offset"] == 13000
    root = await dispatch(
        registry, host, {"action": "read", "result_id": identifier}, programmatic=True
    )
    assert root["data"]["entries"][0]["value"] == payload["content"]


@pytest.mark.asyncio
async def test_tool_error_reads_as_the_servers_own_report(context_service, host, monkeypatch):
    payload = {
        "isError": True,
        "content": [{"type": "text", "text": "Traceback:\nNameError: name 'scene' is undefined"}],
    }

    result = await _call_returning(payload, context_service, host, monkeypatch)

    assert model_text(result) == (
        "Error (mcp_tool_error): The MCP tool inspect reported an error:\n"
        "Traceback:\nNameError: name 'scene' is undefined\n\n"
        "Whether the tool inspect changed the application before it failed is unknown. If the "
        "error concerns this call, for example an argument or an item it names, fix the call and "
        "send it again. If the error concerns the setup, for example the application not "
        "running, a program not found or a missing key or setting, tell the user what the "
        "error says. The user configures this connection in Settings -> Integrations -> "
        "Extensions -> MCP connections. Repeat the unchanged call only when the error says "
        "the problem is temporary."
    )
    assert payloads(host).rows == {}


@pytest.mark.asyncio
async def test_a_result_that_fails_its_output_schema_reads_as_the_servers_problem(
    host, monkeypatch
):
    async def call(server_context, params):
        count = "many" if params.arguments.get("broken") else 1
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="test-owned-count")],
            structured_content={"count": count},
        )

    async def list_tools(server_context, params):
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name="count",
                    input_schema={"type": "object", "properties": {"broken": {"type": "boolean"}}},
                    output_schema={
                        "type": "object",
                        "properties": {"count": {"type": "integer"}},
                        "required": ["count"],
                    },
                )
            ]
        )

    server = Server("schemas", on_call_tool=call, on_list_tools=list_tools)

    async def in_memory(runner, stack):
        return server

    monkeypatch.setattr(ConnectionTransport, "open", in_memory)
    service, registry = await start_service(host)
    try:
        await service.management.manage(
            "save", {"connection": {"id": "example", "transport": "stdio", "command": "unused"}}
        )
        async with asyncio.timeout(10):
            target = await tool_target(registry, host)
            client = service.runners["example"].client
            broken = await dispatch(
                registry,
                host,
                {"action": "call", "target": target, "arguments": {"broken": True}},
            )
            valid = await dispatch(registry, host, {"action": "call", "target": target})
        assert model_text(broken) == (
            "Error (mcp_invalid_result): The MCP tool count ran, but its result does not match "
            "the output schema the tool declares: Invalid structured content returned by tool "
            "count: 'many' is not of type 'integer'. The result as received:\n"
            'structuredContent: {"count":"many"}\ntest-owned-count\n\n'
            "The call ran, so repeating it runs it again. Check the received result before you "
            "rely on it, and tell the user that the MCP server example returned a result that "
            "does not match its own schema."
        )
        # The connection stays up.
        assert valid["ok"]
        assert service.runners["example"].client is client
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_oversized_selection_asks_for_a_narrower_read(context_service, host):
    service, registry, _, _ = context_service
    store = service.content
    key = "key" * 3000
    payload = {key: [0] * 4000}
    receipt, _ = await store.present(payload, context(host), "example")
    saved = await store.load_result(receipt["result_id"], context(host), "example")

    result = store.read_result(saved, receipt["read"])

    assert result == {
        "result_id": receipt["result_id"],
        "type": "object",
        "complete": False,
        "guidance": READ_TOO_LARGE,
    }
    assert saved["payload"] == payload
    call = {**receipt["read"], "pointer": "/" + key}
    expanded = await dispatch(registry, host, call, programmatic=True)
    assert expanded["error"]["code"] == "code_result_too_large"
    selected = await dispatch(registry, host, {**call, "limit": 1}, programmatic=True)
    assert selected["data"]["entries"] == [
        {"pointer": "/" + key + "/0", "complete": True, "value": 0}
    ]


@pytest.mark.asyncio
async def test_string_pages_shrink_until_escaped_text_fits(host):
    store = ContentStore(host)
    text = "" * 3000
    receipt, _ = await store.present({"text": text}, context(host), "example")
    saved = await store.load_result(receipt["result_id"], context(host), "example")
    arguments = {**receipt["read"], "pointer": "/text"}
    pieces = []
    while True:
        page = store.read_result(saved, arguments)
        assert len(json.dumps(page, ensure_ascii=False)) <= RESULT_VIEW_CHARACTERS
        pieces.append(page["content"])
        if "next" not in page:
            break
        arguments = page["next"]

    assert "".join(pieces) == text


@pytest.mark.asyncio
@pytest.mark.parametrize("programmatic", [False, True])
async def test_unknown_metadata_and_media_are_preserved(host, programmatic):
    payload = {
        "content": [
            {
                "type": "image",
                "mimeType": "image/png",
                "data": base64.b64encode(b"image-bytes").decode(),
                "_meta": {"detail": "original"},
            }
        ],
        "structuredContent": {"answer": 42},
        "_meta": {"vendor": {"future": True}},
    }
    host = replace(host, store_attachment=AttachmentStore(host.data_dir).store)
    store = ContentStore(host)
    result, artifacts = (
        await store.present(
            payload,
            replace(context(host), programmatic=True, session_generation_id="test-generation"),
            "example",
        )
        if programmatic
        else await store.preserve(payload)
    )
    assert result["_meta"] == payload["_meta"]
    assert result["structuredContent"] == payload["structuredContent"]
    assert result["content"][0]["_meta"] == {"detail": "original"}
    assert result["content"][0]["size_bytes"] == len(b"image-bytes")
    assert "data" not in result["content"][0]
    saved = result["content"][0]
    assert saved["attachment_id"] == artifacts[0]["attachment_id"]
    image_path = Path(saved["path"])
    assert image_path.read_bytes() == b"image-bytes"
    if programmatic:
        assert image_path.parent.name == "test-generation"
    assert len(artifacts) == 1
    assert "data" in payload["content"][0]


@pytest.mark.asyncio
async def test_media_shaped_application_data_and_metadata_are_not_rewritten(host):
    media_shape = {"type": "image", "data": "not base64", "mimeType": "image/png"}
    resource_shape = {"uri": "app://item", "blob": "ordinary application data"}
    payload = {
        "structuredContent": {"rows": [media_shape, resource_shape]},
        "_meta": media_shape,
        "content": [{"type": "text", "text": "sentinel", "_meta": resource_shape}],
        "tools": [{"name": "example", "inputSchema": {"examples": [media_shape]}}],
    }
    result, artifacts = await ContentStore(host).preserve(payload)
    assert result == payload
    assert artifacts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("position", ["content", "contents", "messages", "message_list"])
async def test_protocol_resource_and_prompt_media_positions_are_preserved(host, position):
    raw = b"test-owned-media"
    resource = {
        "uri": "test://blob",
        "mimeType": "image/png",
        "blob": base64.b64encode(raw).decode(),
    }
    block = {"type": "resource", "resource": resource}
    if position == "contents":
        payload = {"contents": [resource]}
    elif position == "content":
        payload = {"content": [block]}
    else:
        payload = {
            "messages": [
                {"role": "user", "content": [block] if position == "message_list" else block}
            ]
        }
    result, artifacts = await ContentStore(host).preserve(payload)
    if position == "contents":
        preserved = result["contents"][0]
    elif position == "content":
        preserved = result["content"][0]["resource"]
    else:
        content = result["messages"][0]["content"]
        preserved = (content[0] if isinstance(content, list) else content)["resource"]
    assert preserved["size_bytes"] == len(raw)
    assert "path" in preserved
    assert "blob" not in preserved
    assert "blob" in resource
    assert artifacts == []


@pytest.mark.asyncio
async def test_media_attachment_delivery_refuses_is_omitted_with_a_marker(host):
    def reject(name, data):
        raise AttachmentTooLargeError("test-owned-size-limit")

    host = replace(host, store_attachment=reject)
    raw = b"media-sentinel"
    before = set(host.data_dir.rglob("*"))
    result, artifacts = await ContentStore(host).preserve(
        {
            "content": [
                {"type": "image", "mimeType": "image/png", "data": base64.b64encode(raw).decode()}
            ]
        }
    )

    # No unmanaged copy: the bytes are gone and the marker says why.
    assert result["content"][0] == {
        "type": "image",
        "mimeType": "image/png",
        "content_omitted": True,
        "media_delivery_error": "test-owned-size-limit",
        "size_bytes": len(raw),
    }
    assert set(host.data_dir.rglob("*")) == before
    assert artifacts == []


@pytest.mark.asyncio
async def test_undecodable_media_costs_only_that_item(host):
    text = {"type": "text", "text": "kept-sentinel"}
    result, artifacts = await ContentStore(host).preserve(
        {"content": [{"type": "image", "mimeType": "image/png", "data": "not base64"}, text]}
    )
    marker, kept = result["content"]
    assert kept == text
    assert marker["content_omitted"] and marker["media_delivery_error"]
    assert "data" not in marker
    assert artifacts == []
