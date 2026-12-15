"""analyze_image reads image URLs and data: URLs through the guarded public transport.

Every test dispatches through the production Tool path with a fake transport, so
no request reaches the network.
"""

from __future__ import annotations

import base64
import errno
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import quote_from_bytes

import curl_cffi.requests
import pytest
from curl_cffi.requests.exceptions import CertificateVerifyError, DNSError, ReadTimeout

import core.tools._public_http as public_http
from core.attachments import AttachmentStore
from core.attachments import attachments as attachment_module
from core.computers.ssh import SshDirectory
from core.model_tasks import ImageReadError
from core.tools._public_http import PublicResponse
from core.tools.image import ANALYZE_IMAGE_TOOL_NAME
from tests.core.permissions.command_check_support import restricted
from tests.core.tools.image_test_support import (
    PNG,
    ImageService,
    failure,
    image_registry,
    make_context,
    write_image,
)
from tests.core.tools.tools_test_support import dispatch_as_executor
from tests.core.tools.web_fetch_test_support import (
    StreamingSession,
    make_result,
)
from tests.core.tools.web_fetch_test_support import (
    stub_dns_resolution as stub_dns_resolution,
)
from tests.core.tools.web_fetch_test_support import (
    stub_http_session as stub_http_session,
)

JPEG = b"\xff\xd8\xff\xe0" + b"dog pixels"


class _Web:
    """Fake network seam: canned responses per URL, honoring the download limit."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.responses: dict[str, PublicResponse | Exception] = {}
        self.requested: list[tuple[str, int]] = []
        self.accept: list[str] = []

        async def http_get(
            session: object, url: str, max_bytes: int, *, truncate: bool = False, **_options: Any
        ) -> PublicResponse:
            del session, truncate
            self.requested.append((url, max_bytes))
            response = self.responses.get(url, make_result(status_code=404, url=url))
            if isinstance(response, Exception):
                raise response
            if len(response.content) > max_bytes:
                raise public_http._ResponseTooLargeError(
                    f"response exceeds the {public_http._size_label(max_bytes)} download limit"
                )
            return response

        def session(**kwargs: Any) -> StreamingSession:
            self.accept.append(kwargs["headers"]["Accept"])
            return StreamingSession()

        async def no_sleep(*_args: object) -> None:
            return None

        monkeypatch.setattr(public_http, "_http_get", http_get)
        monkeypatch.setattr(curl_cffi.requests, "AsyncSession", session)
        monkeypatch.setattr(public_http, "sleep_for_retry", no_sleep)

    def image(self, url: str, data: bytes, content_type: str = "image/png") -> None:
        self.responses[url] = make_result(
            headers={"Content-Type": content_type}, url=url, content=data
        )


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> _Web:
    return _Web(monkeypatch)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    write_image(tmp_path / "photos" / "cat.png")
    return tmp_path


class _Call:
    """analyze_image with downloads stored in an attachment store of ``max_size_bytes``."""

    def __init__(self, root: Path, *, max_size_bytes: int = 20 * 1024 * 1024) -> None:
        self.service = ImageService()
        self.store = AttachmentStore(root / "data", max_size_bytes=max_size_bytes)
        self.registry = image_registry(self.service, attachment_store=self.store)
        self.context = make_context(root, ANALYZE_IMAGE_TOOL_NAME)

    async def __call__(self, images: Any) -> dict[str, Any]:
        arguments = {"prompt": "What animals?", "images": images}
        return await dispatch_as_executor(self.registry, self.context, arguments)

    def contents(self) -> list[bytes] | None:
        """The bytes of each image the analysis received, or None when none ran."""
        return None if self.service.analyzed is None else self.service.analyzed["contents"]

    def stored(self) -> list[Path]:
        folder = self.store._attachments_dir
        return sorted(folder.glob("att_*.*")) if folder.exists() else []


@pytest.mark.asyncio
async def test_mixed_image_approval_is_batched_and_does_not_grant_redirects(
    tmp_path: Path, web: _Web
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    local = write_image(tmp_path / "outside.png")
    start = "https://first.example/start"
    redirect = "https://second.example/image.png"
    web.responses[start] = make_result(status_code=302, headers={"Location": redirect}, url=start)
    web.image(redirect, PNG)
    call = _Call(work)
    boundary = restricted(work, web="listed")
    requests: list[Any] = []

    async def approve(
        _context: Any, _reason: str, requirements: Any, _arguments: Any, _cwd: Any
    ) -> bool:
        assert web.requested == []
        requests.append(requirements)
        return True

    async def refresh(_force: bool) -> tuple[Any, dict[str, Any]]:
        return boundary, {"computer_id": "server", "allowed_computer_ids": ["server"]}

    call.context = replace(
        call.context, permissions=boundary, approval_hook=approve, approval_refresh_hook=refresh
    )
    result = await call([str(local), start])
    assert result["error"]["code"] == "permission_denied"
    assert len(requests) == 1 and {item.kind for item in requests[0]} == {"path", "url"}
    assert [url for url, _ in web.requested] == [start]
    assert call.contents() is None and call.stored() == []


@pytest.mark.asyncio
async def test_image_urls_and_local_files_are_analyzed_in_their_order(
    workspace: Path, web: _Web
) -> None:
    web.image("https://example.com/cat.png", PNG)
    web.image("https://example.com/img/dog.jpg", JPEG, "image/jpeg")
    call = _Call(workspace)

    result = await call(
        ["https://example.com/cat.png", "photos/cat.png", "<https:/example.com/img/dog.jpg>"]
    )

    assert result["ok"] is True
    assert call.contents() == [PNG, PNG, JPEG]
    assert call.service.analyzed is not None
    assert call.service.analyzed["paths"][1] == (workspace / "photos" / "cat.png").resolve()
    # Downloads run concurrently; only the analysis and display preserve input order.
    assert sorted(url for url, _ in web.requested) == [
        "https://example.com/cat.png",
        "https://example.com/img/dog.jpg",
    ]
    assert {limit for _, limit in web.requested} == {call.store.max_size_bytes}
    assert all(accept.startswith("image/") for accept in web.accept)
    assert [image["filename"] for image in call.context.presentation_media] == [
        "cat.png",
        "cat.png",
        "dog.jpg",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("data_url", [False, True])
async def test_analysis_failure_names_the_original_downloaded_image(workspace, web, data_url):
    address = (
        "data:image/png;base64," + base64.b64encode(PNG).decode()
        if data_url
        else "https://example.com/broken.png"
    )
    web.image(address, PNG)
    call = _Call(workspace)
    call.service.error = ImageReadError(
        "unreadable image sentinel", image_index=1, source_path=Path("att_internal.png")
    )
    result = await call(["photos/cat.png", address])
    assert result["error"]["code"] == "image_read_error"
    message = result["error"]["message"]
    assert "Image 2" in message
    assert ("data: URL" if data_url else address) in message
    assert "att_internal" not in message
    assert base64.b64encode(PNG).decode() not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["folder", "blob", "metadata"])
async def test_download_storage_failures_never_start_analysis(workspace, web, monkeypatch, phase):
    web.image("https://example.com/cat.png", PNG)
    call = _Call(workspace)
    original_mkdir = Path.mkdir

    def fail(*_args, **_kwargs):
        raise OSError(errno.ENOSPC if phase == "blob" else errno.EACCES, "localized OS sentinel")

    def mkdir(path, *args, **kwargs):
        if path == call.store._attachments_dir:
            fail()
        return original_mkdir(path, *args, **kwargs)

    if phase == "folder":
        monkeypatch.setattr(Path, "mkdir", mkdir)
    else:
        monkeypatch.setattr(
            attachment_module, "write_new_bytes" if phase == "blob" else "atomic_write_text", fail
        )
    result = await call(["https://example.com/cat.png"])
    assert result["error"]["code"] == "storage_error"
    assert result["error"]["retryable"] is False
    assert "localized OS sentinel" not in result["error"]["message"]
    assert str(workspace) not in result["error"]["message"]
    assert call.service.analyzed is None
    assert call.stored() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address",
    [
        "data:image/png;base64," + base64.b64encode(PNG).decode(),
        # Line breaks, lost padding and the URL-safe alphabet from a copied value.
        "data:image/png;base64,"
        + "\n".join(
            base64.urlsafe_b64encode(PNG).decode().rstrip("=")[i : i + 8] for i in (0, 8, 16)
        ),
        "data:;base64," + quote_from_bytes(base64.b64encode(PNG)),
        "data:image/png," + quote_from_bytes(PNG),
        "![cat](data:image/png;base64," + base64.b64encode(PNG).decode() + ")",
    ],
)
async def test_data_urls_are_decoded(workspace: Path, web: _Web, address: str) -> None:
    call = _Call(workspace)

    call.context = replace(call.context, ssh_directory=SshDirectory("host", "/work"))
    result = await call([address])

    assert result["ok"] is True
    assert call.contents() == [PNG]
    assert web.requested == []


@pytest.mark.asyncio
@pytest.mark.parametrize("local", ["/work/cat.png", "file://other-host/work/cat.png"])
async def test_ssh_local_path_refuses_mixed_analysis_before_download(
    workspace: Path, web: _Web, local: str
) -> None:
    call = _Call(workspace)
    call.context = replace(call.context, ssh_directory=SshDirectory("host", "/work"))
    result = await call(["https://example.com/cat.png", local])
    assert result["error"]["code"] == "invalid_arguments"
    assert all(word in result["error"]["message"] for word in ("SSH", "http(s)", "data:"))
    assert web.requested == [] and call.service.analyzed is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "message"),
    [
        (
            "http://localhost:8080/cat.png",
            "localhost is a private or local network address; only public internet "
            "addresses can be fetched.",
        ),
        (
            "http://[::ffff:10.0.0.5]/cat.png",
            "::ffff:10.0.0.5 is a private or local network address; only public internet "
            "addresses can be fetched.",
        ),
        (
            "http://100.64.0.1/cat.png",
            "100.64.0.1 is a private or local network address; only public internet "
            "addresses can be fetched.",
        ),
        (
            "https://user:secret@example.com/cat.png",
            "URLs containing a user name or password cannot be fetched; remove the "
            "credentials from the address.",
        ),
    ],
)
async def test_private_addresses_stay_unreachable(
    workspace: Path, web: _Web, url: str, message: str
) -> None:
    call = _Call(workspace)

    result = await call([url])

    assert result["error"] == failure("blocked_url", message)
    assert web.requested == []
    assert call.service.analyzed is None


@pytest.mark.asyncio
async def test_a_redirect_to_a_private_address_is_not_followed(workspace: Path, web: _Web) -> None:
    web.responses["https://example.com/cat.png"] = make_result(
        status_code=302, headers={"Location": "http://192.168.1.10/cat.png"}
    )
    call = _Call(workspace)

    result = await call(["https://example.com/cat.png"])

    assert result["error"]["code"] == "blocked_url"
    assert result["error"]["message"] == (
        "https://example.com/cat.png redirected to an address that is not followed. "
        "192.168.1.10 is a private or local network address; only public internet addresses "
        "can be fetched."
    )
    assert [url for url, _ in web.requested] == ["https://example.com/cat.png"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "code", "message", "retryable"),
    [
        (
            make_result(status_code=404, url="https://example.com/cat.png"),
            "image_not_found",
            "HTTP 404: there is no image at https://example.com/cat.png. Check the address; "
            "the image may have moved or been removed.",
            False,
        ),
        (
            make_result(status_code=403, url="https://example.com/cat.png"),
            "access_denied",
            "HTTP 403: example.com refused access to https://example.com/cat.png. The site "
            "blocks automated requests or requires a login, so repeating the request will not "
            "help. Try another source.",
            False,
        ),
        (
            ReadTimeout("Operation timed out"),
            "timeout",
            None,
            True,
        ),
        (
            DNSError("curl: (6) Could not resolve host: example.com"),
            "host_not_found",
            'Host "example.com" was not found (DNS lookup failed). Check the address for typos.',
            False,
        ),
        (
            CertificateVerifyError("curl: (60) SSL certificate problem: certificate has expired"),
            "tls_error",
            "The security certificate of example.com could not be verified (it has expired), "
            "so the connection was not trusted. Repeating the request will not help; try "
            "another source.",
            False,
        ),
        (
            make_result(
                headers={"Content-Type": "image/png"},
                url="https://example.com/cat.png",
                content=PNG * 10,
            ),
            "response_too_large",
            "https://example.com/cat.png: response exceeds the 64 bytes download limit. Try a "
            "smaller file or another source.",
            False,
        ),
    ],
)
async def test_download_failures_say_what_went_wrong(
    workspace: Path,
    web: _Web,
    response: PublicResponse | Exception,
    code: str,
    message: str | None,
    retryable: bool,
) -> None:
    web.responses["https://example.com/cat.png"] = response
    call = _Call(workspace, max_size_bytes=64)

    result = await call(["https://example.com/cat.png"])

    assert result["error"]["code"] == code
    if message is not None:
        assert result["error"]["message"] == message
    else:
        assert result["error"]["attempts_made"] == 2
        assert len(web.requested) == 2
    assert result["error"]["retryable"] is retryable
    assert call.service.analyzed is None
    assert call.stored() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content_type", "body", "message"),
    [
        (
            "image/svg+xml",
            b"<!DOCTYPE html><!-- <svg/> --><html><body><svg></svg></body></html>",
            "https://example.com/cat returned a web page, not an image. Pass the address of "
            "the image file itself, not of a page that shows it; the site may also show an "
            "access check instead of the image.",
        ),
        (
            "text/html",
            b"<?xml version='1.0'?><!-- <html/> --><svg xmlns='http://www.w3.org/2000/svg'>"
            b"<foreignObject><body xmlns='http://www.w3.org/1999/xhtml'>note</body>"
            b"</foreignObject></svg>",
            "https://example.com/cat is an SVG drawing, which cannot be analyzed. Pass a PNG, "
            "JPEG, GIF or WebP image instead.",
        ),
        (
            "image/png",
            b"%PDF-1.7 catalogue",
            "https://example.com/cat returned application/pdf content, not an image. Pass an "
            "image file such as PNG, JPEG, GIF or WebP.",
        ),
        (
            "image/png",
            b"",
            "https://example.com/cat returned an empty response, not an image. Try another source.",
        ),
    ],
)
async def test_content_that_is_not_an_image_is_named(
    workspace: Path, web: _Web, content_type: str, body: bytes, message: str
) -> None:
    web.image("https://example.com/cat", body, content_type)
    call = _Call(workspace)

    result = await call(["https://example.com/cat"])

    assert result["error"] == failure("not_an_image", message)
    assert call.stored() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("address", "code", "message"),
    [
        (
            "data:text/plain,hello",
            "not_an_image",
            "The data: URL holds text/plain content, not an image. Pass an image file such as "
            "PNG, JPEG, GIF or WebP.",
        ),
        (
            "data:image/png;base64",
            "invalid_arguments",
            "The data: URL is incomplete: it needs the form data:image/png;base64,<data>, "
            "with a comma before the data.",
        ),
        (
            "data:image/png;base64,iVBORw0KGgo*",
            "invalid_arguments",
            "The data: URL has damaged base64 data; it may have been cut off. Pass the "
            "complete data: URL, or the image file's path.",
        ),
        (
            "data:image/png;base64," + base64.b64encode(PNG * 10).decode(),
            "image_too_large",
            "The data: URL holds more than 64 bytes of data; an image can be at most 64 "
            "bytes. Pass a smaller image.",
        ),
    ],
)
async def test_unusable_data_urls_are_explained(
    workspace: Path, web: _Web, address: str, code: str, message: str
) -> None:
    call = _Call(workspace, max_size_bytes=64)

    result = await call([address])

    assert result["error"] == failure(code, message)
    assert call.service.analyzed is None


@pytest.mark.asyncio
async def test_several_images_name_each_failure_and_store_nothing(
    workspace: Path, web: _Web
) -> None:
    web.image("https://example.com/cat.png", PNG)
    call = _Call(workspace)

    result = await call(
        [
            "https://example.com/cat.png",
            "https://example.com/gone.png",
            "photos/cat.png",
            "data:image/png;base64",
        ]
    )

    assert result["error"] == {
        "code": "image_download_failed",
        "message": "images[1]: HTTP 404: there is no image at https://example.com/gone.png. "
        "Check the address; the image may have moved or been removed.\n"
        "images[3]: The data: URL is incomplete: it needs the form "
        "data:image/png;base64,<data>, with a comma before the data.",
        "retryable": False,
    }
    assert call.service.analyzed is None
    assert call.stored() == []
    # The local image still appears in the row; the failed addresses do not.
    assert [image["filename"] for image in call.context.presentation_media] == ["cat.png"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "images,code",
    [
        pytest.param(["example.com/cat.png"], "image_not_found", id="schemeless-address-is-a-path"),
        pytest.param(
            ["https://example.com/dog.png", "photos/cat.jpg"],
            "image_not_found",
            id="missing-local-file",
        ),
        pytest.param(
            ["data:image/png;base64," + base64.b64encode(PNG).decode(), "photos/cat.jpg"],
            "image_not_found",
            id="missing-local-file-with-inline-image",
        ),
        pytest.param(
            [f"https://example.com/{index}.png" for index in range(7)],
            "invalid_arguments",
            id="too-many-images",
        ),
    ],
)
async def test_unusable_calls_fail_before_any_download(
    workspace: Path, web: _Web, images: list[str], code: str
) -> None:
    web.image("https://example.com/dog.png", PNG)
    call = _Call(workspace)
    result = await call(images)
    assert result["error"]["code"] == code
    if images[0].startswith("data:"):
        assert images[0] not in result["error"]["message"]
        assert "photos/cat.png" in result["error"]["message"]
    assert web.requested == []
    assert call.service.analyzed is None
