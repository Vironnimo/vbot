"""Slack and Mattermost: outbound wire contracts, chunking and retry safety."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from markdown_it import MarkdownIt

from core.channels.adapter import FileData
from core.channels.config import ChannelError

from .network_test_support import HttpHandler, make_adapter

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("channel_data_directory")]


def _is_message_post(request: httpx.Request) -> bool:
    return request.url.path.endswith(("/chat.postMessage", "/posts"))


def _message_text(request: httpx.Request) -> str:
    payload = json.loads(request.content)
    return str(payload.get("text", payload.get("message")))


@pytest.mark.parametrize(
    ("platform", "incomplete"),
    [
        ("slack", {"ok": True}),
        ("slack", {"ok": True, "channel": {"is_im": True}}),
        ("slack", {"ok": True, "channel": {"id": "C2", "is_im": True, "user": "U2"}}),
        ("mattermost", {}),
        ("mattermost", {"type": "D", "name": "OTHER__U1"}),
        ("mattermost", {"id": "C2", "type": "D", "name": "BOT__U2"}),
    ],
    ids=[
        "missing-channel",
        "missing-peer",
        "wrong-slack-channel",
        "missing-type",
        "unrelated-dm",
        "wrong-mattermost-channel",
    ],
)
async def test_incomplete_destination_never_posts_or_caches_a_guess(
    tmp_path: Path, platform: str, incomplete: object
) -> None:
    def lookup(request: httpx.Request) -> httpx.Response | None:
        if not recovered and not _is_message_post(request):
            return httpx.Response(200, json=incomplete)
        return None

    recovered = False
    h = make_adapter(tmp_path, platform, http=lookup)
    try:
        with pytest.raises(ChannelError) as error:
            await h.adapter.send("first", "C1")
        assert not error.value.possibly_delivered
        assert len(h.requests) == 4 and not h.posted_texts()
        recovered = True
        await h.adapter.send("second", "C1")
        assert len(h.requests) == 6 and h.posted_texts() == ["second"]
    finally:
        await h.adapter.stop()


@pytest.mark.parametrize(
    ("platform", "mismatch"),
    [
        ("slack", "chat"),
        ("slack", "thread"),
        ("slack", "repeated-id"),
        ("slack", "conflicting-ids"),
        ("mattermost", "chat"),
        ("mattermost", "thread"),
    ],
)
async def test_contradictory_post_receipt_stops_without_replaying(
    tmp_path: Path, platform: str, mismatch: str
) -> None:
    def receipt(request: httpx.Request) -> httpx.Response | None:
        if not _is_message_post(request):
            return None
        first = _message_text(request).startswith("x")
        chat = "C2" if not first and mismatch == "chat" else "C1"
        thread = "B" if not first and mismatch == "thread" else "A"
        if platform == "slack":
            message = {"thread_ts": thread, "text": "reformatted"}
            if not first and mismatch == "conflicting-ids":
                message["ts"] = "902.0"
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "channel": chat,
                    "ts": "900.0" if first or mismatch == "repeated-id" else "901.0",
                    "message": message,
                },
            )
        return httpx.Response(
            201, json={"id": "P1", "channel_id": chat, "root_id": thread, "message": "reformatted"}
        )

    h = make_adapter(tmp_path, platform, http=receipt)
    try:
        with pytest.raises(ChannelError) as error:
            await h.adapter.send("x" * 3500 + "y" * 3500 + "tail", "C1", thread_id="A")
        assert error.value.possibly_delivered and not error.value.retryable
        assert h.posted_texts() == ["x" * 3500, "y" * 3500]
    finally:
        await h.adapter.stop()


async def test_slack_upload_flow_threads_and_auth(tmp_path: Path) -> None:
    def slack(request: httpx.Request) -> None:
        if request.url.host == "files.slack.com":
            # The pre-signed upload URL must never receive the bot token.
            assert "authorization" not in request.headers
            assert request.content == b"payload"
        else:
            assert request.headers["authorization"] == "Bearer secret-BOT"
        if request.url.path == "/api/conversations.info":
            assert request.method == "GET"
            assert request.url.params["channel"] == "C1"
        if request.url.path == "/api/files.getUploadURLExternal":
            assert request.method == "POST"
            assert request.headers["content-type"] == "application/x-www-form-urlencoded"
            assert parse_qs(request.content.decode()) == {"filename": ["test.txt"], "length": ["7"]}

    h = make_adapter(tmp_path, "slack", http=slack)
    try:
        await h.adapter.send(
            "hello", "C1", thread_id="111.2", files=[FileData("test.txt", "text/plain", b"payload")]
        )
        assert [r.url.path for r in h.requests] == [
            "/api/conversations.info",
            "/api/chat.postMessage",
            "/api/files.getUploadURLExternal",
            "/upload/test",
            "/api/files.completeUploadExternal",
        ]
        assert json.loads(h.requests[1].content)["thread_ts"] == "111.2"
        assert json.loads(h.requests[-1].content)["thread_ts"] == "111.2"
        await h.adapter.send("follow-up", "C1")
        assert [r.url.path for r in h.requests[5:]] == ["/api/chat.postMessage"]
        assert "thread_ts" not in json.loads(h.requests[-1].content)
    finally:
        await h.adapter.stop()


@pytest.mark.parametrize(
    ("endpoint", "receipt"),
    [
        (None, None),
        ("/files", {"file_infos": []}),
        ("/files", {"file_infos": [{"id": ""}]}),
        ("/posts", {}),
        ("/posts", {"id": "P1", "file_ids": ["other"]}),
    ],
    ids=["confirmed", "missing-upload", "blank-file-id", "unconfirmed-post", "wrong-file"],
)
async def test_mattermost_upload_and_thread(
    tmp_path: Path, endpoint: str | None, receipt: object
) -> None:
    def mattermost(request: httpx.Request) -> httpx.Response | None:
        assert request.headers["authorization"] == "Bearer secret-BOT"
        if endpoint and request.url.path.endswith(endpoint):
            return httpx.Response(201, json=receipt)
        return None

    h = make_adapter(tmp_path, "mattermost", http=mattermost)
    try:
        delivery = h.adapter.send(
            "hello", "C1", files=[FileData("note.txt", "text/plain", b"payload")], thread_id="ROOT"
        )
        if endpoint:
            with pytest.raises(ChannelError) as error:
                await delivery
            assert error.value.possibly_delivered is (endpoint == "/posts")
            assert not error.value.retryable
        else:
            await delivery
        assert b"payload" in h.requests[1].content
        if endpoint == "/files":
            assert not h.posted_texts()
            return
        assert h.posted_texts() == ["hello"]
        assert json.loads(h.requests[-1].content) == {
            "channel_id": "C1",
            "message": "hello",
            "root_id": "ROOT",
            "file_ids": ["F1"],
        }
    finally:
        await h.adapter.stop()


@pytest.mark.parametrize(
    ("platform", "exhausted"),
    [("slack", False), ("mattermost", True)],
    ids=["slack-recovers", "mattermost-exhausts"],
)
async def test_chunk_retry_never_replays_delivered_text(
    tmp_path: Path, platform: str, exhausted: bool
) -> None:
    def rate_limit_tail(request: httpx.Request) -> httpx.Response | None:
        failing = [r for r in h.requests if _is_message_post(r) and _message_text(r) == "tail"]
        if _is_message_post(request) and failing and (exhausted or len(failing) == 1):
            return httpx.Response(429, headers={"retry-after": "0"})
        return None

    h = make_adapter(tmp_path, platform, http=rate_limit_tail)

    def attempts() -> list[str]:
        return [_message_text(r) for r in h.requests if _is_message_post(r)]

    try:
        if exhausted:
            with pytest.raises(ChannelError) as error:
                await h.adapter.send_text("C1", "x" * 3500 + "tail")
            # Once one chunk exhausts its retries, resending the message would duplicate.
            assert not error.value.retryable
            # The refused tail follows a visible first chunk.
            assert error.value.possibly_delivered
            assert attempts() == ["x" * 3500] + ["tail"] * 4
        else:
            await h.adapter.send_text("C1", "x" * 3500 + "tail")
            assert attempts() == ["x" * 3500, "tail", "tail"]
    finally:
        await h.adapter.stop()


@pytest.mark.parametrize(
    ("before", "after", "size"),
    [
        ("See [Plan].", "[Plan]: https://example.org/may", 3500),
        ("See [Plan].", "[Plan]: https://example.org/may", 3501),
        ("[Plan]: https://example.org/may", "See [Plan].", 3600),
        ("[Plan]: https://example.org/may", "[Plan][]\n\n[plan]: /june", 3600),
        ("[Plan]: https://example.org/june", "[A long label][plan]", 3510),
        ("`[Plan]` [missing] [Plan] [Plan]", "```\n[Plan]\n```\n\n[plan]: /may", 3800),
        ("x" * 3488 + " `code [Plan] test` and [Plan].", "[plan]: /may", 3700),
        (
            ("word " * 800)[:3412] + " [A ![pic][img] B][link]",
            "[link]: https://example.com\n[img]: https://example.com/img.png",
            3600,
        ),
        (
            ("word " * 800)[:3445] + " [A ![pic][img] B][link]",
            "[link]: https://example.com\n[img]: https://example.com/img.png",
            3600,
        ),
        ("![A ![pic][img] B][link]", "[link]: /outer\n[img]: /inner", 3600),
    ],
    ids=[
        "exact",
        "split",
        "preceding",
        "duplicate",
        "full",
        "examples",
        "inline-code-cut",
        "nested-overflow",
        "nested-image-cut",
        "image-description",
    ],
)
async def test_mattermost_resolves_references_in_each_post(
    tmp_path: Path, before: str, after: str, size: int
) -> None:
    renderer = MarkdownIt("commonmark")

    def links(text: str) -> list[str]:
        # Compare complete rendered links, including images inside a label and their alt text.
        return re.findall(r"<a href=.*?</a>|<img [^>]+/>", renderer.render(text), flags=re.DOTALL)

    h = make_adapter(tmp_path, "mattermost")
    padding = "x" * (size - len(before) - len(after) - 4)
    message = f"{before}\n\n{padding}\n\n{after}"
    try:
        await h.adapter.send_text("C1", message, thread_id="ROOT")
        posts = h.posted_texts()
        assert all(len(post) <= 3500 for post in posts)
        assert all(
            json.loads(r.content)["root_id"] == "ROOT" for r in h.requests if _is_message_post(r)
        )
        assert links(message) == [link for post in posts for link in links(post)]
        if size <= 3500:
            assert posts == [message]
    finally:
        await h.adapter.stop()


async def test_mattermost_keeps_later_links_after_an_oversized_reference(tmp_path: Path) -> None:
    h = make_adapter(tmp_path, "mattermost")
    message = "[![pic][small]][big] and [B][small].\n\n[big]: /" + "x" * 3500 + "\n[small]: /short"
    try:
        await h.adapter.send_text("C1", message)
        posts = h.posted_texts()
        assert all(len(post) <= 3500 for post in posts)
        assert '<a href="/short">B</a>' in MarkdownIt("commonmark").render(posts[0])
    finally:
        await h.adapter.stop()


@pytest.mark.parametrize(
    ("message", "starts", "keep_second_section"),
    [
        ("2024. " + "x" * 3480 + "\n\n[t]: /example\n\n2030. " + "b" * 3480, [2024, 2030], False),
        ("2024. a\n\n[t]: /" + "x" * 3500 + "\n\n2030. b", [2024, 2030], False),
        (
            "2024. " + "x" * 3480 + "\n\n[t]: https://example.com\n\n2030. Target [t]\n",
            [2024, 2030],
            True,
        ),
        ("7. " + "x" * 3465 + "\n1. Target [t]\n\n[t]: https://example.com", [7, 8], False),
        (
            "801) File\n\n[t]: https://example.com\n\n905) Target [t]\n\n" + "x" * 3500,
            [801, 905],
            False,
        ),
        (
            "2024. "
            + ("word " * 696).rstrip()
            + "\n\n[t]: https://example.com\n\n2030. "
            + ("word " * 400).rstrip()
            + "\n      "
            + ("word " * 290).rstrip()
            + " [t]\n",
            [2024, 2030],
            True,
        ),
        (
            "2024. "
            + "x" * 3480
            + "\n\n[t]: https://example.com\n\n2030. Target [t] "
            + "x" * 2000
            + "\n"
            + "y" * 1600,
            [2024, 2030],
            False,
        ),
    ],
    ids=[
        "unused-separator",
        "oversize-separator",
        "definition-at-cut",
        "definition-forces-cut",
        "definition-inside-post",
        "definition-fits-once",
        "oversize-multiline-item",
    ],
)
async def test_mattermost_link_definitions_preserve_list_boundaries(
    tmp_path: Path, message: str, starts: list[int], keep_second_section: bool
) -> None:
    h = make_adapter(tmp_path, "mattermost")
    renderer = MarkdownIt("commonmark")
    try:
        await h.adapter.send_text("C1", message)
        posts = h.posted_texts()
        assert all(len(post) <= 3500 for post in posts)
        for post in posts:
            rendered = renderer.render(post)
            assert rendered.strip() and "[t]:" not in rendered
        if keep_second_section:
            assert posts == message.split("\n\n", 1)
        blocks = [block for post in posts for block in renderer.parse(post)]
        assert [
            block.attrs.get("start", 1) for block in blocks if block.type == "ordered_list_open"
        ] == starts
        assert re.findall(r'<a href="(.*?)"', renderer.render(message)) == [
            token.attrGet("href")
            for block in blocks
            for token in block.children or []
            if token.type == "link_open"
        ]
    finally:
        await h.adapter.stop()


@pytest.mark.parametrize(
    ("intro", "last"),
    [
        ("Milestones:\n2024. ", "2030. Target"),
        ("Milestones:\n2024. ", "2070. Target"),
        ("Milestones:\n2024. ", "\n2030. Target"),
        ("Files:\n801) ", "905) Target"),
        ("Files:\n801) ", "910) Target"),
    ],
)
async def test_mattermost_keeps_numbers_in_paragraphs_and_new_lists(
    tmp_path: Path, intro: str, last: str
) -> None:
    h = make_adapter(tmp_path, "mattermost")
    first = intro.ljust(3498, "x")
    try:
        await h.adapter.send_text("C1", first + "\n" + last)
        assert h.posted_texts() == [first, last.lstrip("\n")]
    finally:
        await h.adapter.stop()


@pytest.mark.parametrize(
    ("start", "continuation"),
    [
        (1, ""),
        (5, ""),
        (1, "\ncontinued line"),
        (1, "\n   continued line"),
        (1, "\n   1. nested\n   1. second nested"),
    ],
)
async def test_mattermost_keeps_ordered_list_numbers_across_posts(
    tmp_path: Path, start: int, continuation: str
) -> None:
    h = make_adapter(tmp_path, "mattermost")
    items = [
        f"P{index} " + ("label" + continuation if continuation else "x" * 53)
        for index in range(1, 260)
    ]
    message = "\n".join(f"{1 if i else start}. {text}" for i, text in enumerate(items))
    try:
        await h.adapter.send_text("C1", message)
        delivered = h.posted_texts()
        assert len(delivered) >= 3
        seen: list[str] = []
        for chunk in delivered:
            assert len(chunk) <= 3500
            assert chunk.startswith(f"{len(seen) + start}. ")
            if continuation:
                assert chunk.endswith(continuation)
                assert chunk.count(continuation) == chunk.count(". P")
            seen.extend(
                line.partition(". ")[2] + continuation
                for line in chunk.replace(continuation, "").splitlines()
            )
        assert seen == items
    finally:
        await h.adapter.stop()


@pytest.mark.parametrize(
    "expression",
    [
        "<https://example.invalid/north|Plan for North>",
        "<!date^1798603200^{date_short} at {time}|Dec 30 at noon>",
    ],
)
async def test_slack_keeps_each_labeled_expression_in_one_post(
    tmp_path: Path,
    expression: str,
) -> None:
    h = make_adapter(tmp_path, "slack")
    intro = ("word " * 700)[: 3499 - expression.index(" ")]
    try:
        await h.adapter.send_text("C1", intro + " " + expression, thread_id="A")
        posts = h.posted_texts()
        assert len(posts) == 2 and all(len(post) <= 3500 for post in posts)
        assert posts[1] == expression
    finally:
        await h.adapter.stop()


@pytest.mark.parametrize(("sign", "underline", "heading"), [("-", "---", "h2"), ("+", "===", "h1")])
async def test_mattermost_preserves_signs_and_headings_at_post_boundaries(
    tmp_path: Path, sign: str, underline: str, heading: str
) -> None:
    h = make_adapter(tmp_path, "mattermost")
    renderer = MarkdownIt("commonmark")
    try:
        gap = " " if sign == "-" else "   "
        await h.adapter.send_text("C1", "Value".rjust(3500, "x") + f"{gap}{sign} 18 C.\n\n  - item")
        rendered = renderer.render(h.posted_texts()[-1])
        assert f"{sign} 18 C." in rendered and rendered.count("<li>") == 1
        intro = "~~~\n" + "x" * 3487 + "\n~~~\n"
        await h.adapter.send_text("C1", intro + f"Plan\n{underline}\nNext\n\n---")
        posts = h.posted_texts()[-2:]
        assert all(len(post) <= 3500 for post in posts)
        rendered = "".join(renderer.render(post) for post in posts)
        assert f"<{heading}>Plan</{heading}>" in rendered and rendered.count("<hr") == 1
    finally:
        await h.adapter.stop()


async def test_long_markdown_is_split_without_breaking_code_fences(tmp_path: Path) -> None:
    h = make_adapter(tmp_path, "slack")
    code = "\n".join(f"print({index})" for index in range(600))
    try:
        await h.adapter.send_text("C1", f"Intro\n\n```python\n{code}\n```\n\nOutro")
    finally:
        await h.adapter.stop()

    delivered = h.posted_texts()
    assert len(delivered) > 1
    assert all(len(chunk) <= 3500 for chunk in delivered)
    assert all(chunk.startswith("```python\n") for chunk in delivered[1:])
    assert all(chunk.endswith("\n```") for chunk in delivered[:-1])


@pytest.mark.parametrize(
    "files", [[], [{"id": "other"}], [{"title": "a.txt"}], [{"id": "F1", "title": "renamed"}]]
)
async def test_slack_completion_matches_reserved_file(
    tmp_path: Path, files: list[dict[str, str]]
) -> None:
    def complete(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("files.completeUploadExternal"):
            return httpx.Response(200, json={"ok": True, "files": files})
        return None

    h = make_adapter(tmp_path, "slack", http=complete)
    try:
        send = h.adapter.send(None, "C1", files=[FileData("a.txt", "text/plain", b"a")])
        if files and files[0].get("id") == "F1":
            await send
        else:
            with pytest.raises(ChannelError) as error:
                await send
            assert error.value.possibly_delivered and not error.value.retryable
        assert len(h.requests) == 4
    finally:
        await h.adapter.stop()


@pytest.mark.parametrize("platform", ["slack", "mattermost"])
@pytest.mark.parametrize("duplicate", [True, False], ids=["reused-id", "distinct-ids"])
async def test_each_attachment_needs_its_own_upload_id(
    tmp_path: Path, platform: str, duplicate: bool
) -> None:
    ids = iter(["F1", "F1" if duplicate else "F2"])
    published: list[str] = []

    def upload(request: httpx.Request) -> httpx.Response | None:
        path = request.url.path
        if path.endswith("/files"):
            return httpx.Response(201, json={"file_infos": [{"id": next(ids)}]})
        if path.endswith("/posts"):
            published.extend(json.loads(request.content)["file_ids"])
            return httpx.Response(
                201, json={"id": "P1", "file_ids": list(dict.fromkeys(published))}
            )
        if path.endswith("/files.getUploadURLExternal"):
            file_id = next(ids)
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "file_id": file_id,
                    "upload_url": f"https://files.slack.com/{file_id}",
                },
            )
        if path.endswith("/files.completeUploadExternal"):
            files = json.loads(request.content)["files"]
            published.append(files[0]["id"])
            return httpx.Response(200, json={"ok": True, "files": files})
        return None

    h = make_adapter(tmp_path, platform, http=upload)
    try:
        files = [FileData("a.txt", "text/plain", b"a"), FileData("b.txt", "text/plain", b"b")]
        delivery = h.adapter.send(None, "C1", files=files)
        if duplicate:
            with pytest.raises(ChannelError) as error:
                await delivery
            assert error.value.possibly_delivered is (platform == "slack")
            assert not error.value.retryable
            assert published == (["F1"] if platform == "slack" else [])
        else:
            await delivery
            assert published == ["F1", "F2"]
        if platform == "slack":
            sent = [r.content for r in h.requests if r.url.host == "files.slack.com"]
            assert sent == ([b"a"] if duplicate else [b"a", b"b"])
    finally:
        await h.adapter.stop()


@pytest.mark.parametrize(
    ("platform", "endpoint"),
    [("slack", "/files.getUploadURLExternal"), ("slack", "/upload/test"), ("mattermost", "/files")],
)
async def test_staging_failure_cannot_publish_a_file(
    tmp_path: Path, platform: str, endpoint: str
) -> None:
    def fail(request: httpx.Request) -> httpx.Response | None:
        return httpx.Response(500) if request.url.path.endswith(endpoint) else None

    h = make_adapter(tmp_path, platform, http=fail)
    try:
        with pytest.raises(ChannelError) as error:
            await h.adapter.send(None, "C1", files=[FileData("a.txt", "text/plain", b"a")])
        assert not error.value.possibly_delivered and not error.value.retryable
        assert sum(r.url.path.endswith(endpoint) for r in h.requests) == 1
        assert not h.posted_texts()
    finally:
        await h.adapter.stop()


@pytest.mark.parametrize(
    ("failing_step", "status", "uploads", "completions", "delivered"),
    [
        ("upload", 429, 2, 1, True),
        ("upload", 500, 1, 0, False),
        ("files.completeUploadExternal", 500, 1, 1, False),
        ("files.getUploadURLExternal", 200, 0, 0, False),
        # The chat lookup before anything is sent only reads, so it is retried.
        ("conversations.info", 500, 1, 1, True),
    ],
    ids=[
        "upload-rate-limited",
        "upload-server-error",
        "complete-server-error",
        "missing-upload-id",
        "lookup-error",
    ],
)
async def test_slack_file_failure_preserves_prior_delivery_and_upload(
    tmp_path: Path,
    failing_step: str,
    status: int,
    uploads: int,
    completions: int,
    delivered: bool,
) -> None:
    calls: list[str] = []

    def fail_once(request: httpx.Request) -> httpx.Response | None:
        step = (
            "upload"
            if request.url.host == "files.slack.com"
            else request.url.path.rsplit("/", 1)[-1]
        )
        calls.append(step)
        if step == failing_step and calls.count(step) == 1:
            if status == 200:
                return httpx.Response(
                    status, json={"ok": True, "upload_url": "https://files.slack.com/upload/test"}
                )
            return httpx.Response(status)
        return None

    h = make_adapter(tmp_path, "slack", http=fail_once)
    try:
        delivery = h.adapter.send("caption", "C1", files=[FileData("a.txt", "text/plain", b"a")])
        if delivered:
            await delivery
        else:
            # The caption was already confirmed before the upload failed.
            with pytest.raises(ChannelError) as error:
                await delivery
            assert error.value.possibly_delivered and not error.value.retryable
        assert calls.count("chat.postMessage") == 1
        assert calls.count("files.getUploadURLExternal") == 1
        assert calls.count("upload") == uploads
        assert calls.count("files.completeUploadExternal") == completions
    finally:
        await h.adapter.stop()


def _rate_limited(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(429, headers={"retry-after": "7"})


def _rate_limited_for_a_fraction(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(429, headers={"retry-after": "1.5"})


def _connection_lost(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadError("secret-url?token=credential", request=request)


def _pool_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.PoolTimeout("secret-url?token=credential", request=request)


@pytest.mark.parametrize(
    ("server", "method", "retryable", "retry_after", "possibly_delivered"),
    [
        (_rate_limited, "chat.postMessage", True, 7, False),
        (_rate_limited_for_a_fraction, "chat.postMessage", True, 1.5, False),
        (_pool_timeout, "chat.postMessage", True, None, False),
        (_connection_lost, "chat.postMessage", False, None, True),
        (lambda _: httpx.Response(200, json={}), "chat.postMessage", False, None, True),
        (lambda _: httpx.Response(200, json=[]), "chat.postMessage", False, None, True),
        (
            lambda _: httpx.Response(200, json={"ok": "false"}),
            "chat.postMessage",
            False,
            None,
            True,
        ),
        (lambda _: httpx.Response(200, json={"ok": False}), "chat.postMessage", False, None, False),
        # Lookups cannot have changed the chat, including the read-only POST methods.
        (_connection_lost, "auth.test", True, None, False),
        (_connection_lost, "conversations.info", True, None, False),
        (lambda _: httpx.Response(200, json={}), "conversations.info", True, None, False),
        (lambda _: httpx.Response(200, content=b"!"), "conversations.info", True, None, False),
    ],
    ids=[
        "rate-limited",
        "fractional-retry-after",
        "no-connection",
        "ambiguous-write",
        "missing-ok",
        "array",
        "string-ok",
        "refused",
        "lost-auth",
        "lost-lookup",
        "missing-lookup-ok",
        "invalid-lookup-json",
    ],
)
async def test_request_failure_keeps_retry_hint_without_request_details(
    tmp_path: Path,
    server: HttpHandler,
    method: str,
    retryable: bool,
    retry_after: float | None,
    possibly_delivered: bool,
) -> None:
    h = make_adapter(tmp_path, "slack", http=server)
    try:
        with pytest.raises(ChannelError) as error:
            await h.adapter.api(method, {})
        assert (error.value.retryable, error.value.retry_after) == (retryable, retry_after)
        assert error.value.possibly_delivered is possibly_delivered
        # Request URLs and tokens never reach the error text or its chained cause.
        assert "secret" not in str(error.value) and "credential" not in str(error.value)
        assert error.value.__cause__ is None
        assert error.value.__context__ is None or error.value.__suppress_context__
    finally:
        await h.adapter.stop()
