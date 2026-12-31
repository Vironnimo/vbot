"""web_fetch content: what a fetched response becomes. Pages keep their facts,
images become attachments, documents become text, binaries become notices, and
bot checks or script-only pages become failures."""

from __future__ import annotations

import builtins
import json
import threading
from dataclasses import dataclass, replace
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_LZMA, ZIP_ZSTANDARD, ZipFile

import pytest

import core.tools.read_extract as read_extract_module
from core.attachments import AttachmentTooLargeError
from core.tools._public_http import PublicResponse
from tests.core.tools.read_test_support import docx_bytes, pdf_bytes, unreadable_docx, xlsx_bytes
from tests.core.tools.web_fetch_test_support import (
    assert_failure_envelope,
    assert_success_envelope,
    fetch,
    install_http_get,
    make_context,
    make_result,
    web_fetch_registry,
)
from tests.core.tools.web_fetch_test_support import stub_dns_resolution as stub_dns_resolution
from tests.core.tools.web_fetch_test_support import stub_http_session as stub_http_session

_WALL_GUIDANCE = "Try another source."
_MAIN_CONTENT_NOTE = (
    "Only the main content is shown; find also searches navigation, sidebars and footers."
)


@dataclass(frozen=True)
class _FakeRecord:
    id: str
    filename: str
    media_type: str


class _FakeAttachmentStore:
    """Records ``store()`` calls; optionally raises to simulate rejection."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self._error = error
        self.stored: list[tuple[str, bytes]] = []

    def store(self, filename: str, data: bytes) -> _FakeRecord:
        if self._error is not None:
            raise self._error
        self.stored.append((filename, data))
        return _FakeRecord(id="att-web-1", filename=filename, media_type="image/png")


_PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


def _minimal_pdf(lines: list[str]) -> bytes:
    """Build a minimal single-page PDF drawing ``lines`` (empty → no text layer)."""
    operators = b"BT /F1 24 Tf 72 720 Td "
    for line in lines:
        operators += b"(" + line.encode("latin-1") + b") Tj 0 -28 Td "
    operators += b"ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(operators), operators),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf += b"%d 0 obj\n" % index + body + b"\nendobj\n"
    xref_position = len(pdf)
    pdf += b"xref\n0 %d\n" % (len(objects) + 1)
    pdf += b"0000000000 65535 f \n"
    for offset in offsets:
        pdf += b"%010d 00000 n \n" % offset
    pdf += b"trailer\n<< /Size %d /Root 1 0 R >>\n" % (len(objects) + 1)
    pdf += b"startxref\n%d\n%%%%EOF" % xref_position
    return bytes(pdf)


def _minimal_docx(text: str) -> bytes:
    """Build a docx whose ``[Content_Types].xml`` makes it sniff as a Word file."""
    content_types = (
        '<?xml version="1.0"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Override PartName="/word/document.xml" ContentType='
        '"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    document = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("word/document.xml", document)
    return buffer.getvalue()


def _serve(
    monkeypatch: pytest.MonkeyPatch,
    *,
    content_type: str | None = "text/html; charset=utf-8",
    text: str = "",
    content: bytes | None = None,
) -> None:
    """Answer every request with one successful response at the requested URL."""
    headers = {"Content-Type": content_type} if content_type else {}
    install_http_get(
        monkeypatch,
        lambda url: make_result(headers=headers, text=text, content=content, url=url),
    )


@pytest.mark.asyncio
async def test_page_facts_survive_main_content_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop_thread = threading.get_ident()
    parser_import_threads = []
    original_import = builtins.__import__

    def import_off_loop(name, *args, **kwargs):
        if name == "core.tools._web_fetch_html":
            parser_import_threads.append(threading.get_ident())
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_off_loop)
    # Navigation inside the main landmark (a title bar's language list, a page
    # toolbar, a navbox) leaves the main view; the title and plain link lists stay.
    html = """<head><base href="https://example.com/docs/"><title>Reference</title></head>
    <body><nav><a href="/">Navigation</a></nav><main>
    <header><h1>Reference title</h1><ul>
    <li><a hreflang="de" href="https://de.example.com/ref">Deutsch</a></li>
    <li><a hreflang="fr" href="https://fr.example.com/ref">Francais</a></li></ul></header>
    <nav aria-label="Page tools"><a href="/edit">Edit page</a></nav>
    <ul><li><a href="/see-also">See also link</a></li><li><a href="/more">More link</a></li></ul>
    <div role="navigation"><a href="/related">Related navbox</a></div>
    <div class="thread-container">Thread fact</div><div id="download-container">Download fact</div>
    <article class="gdpr">GDPR fact</article>
    <ol start="3"><li>Install <pre><code class="language-sh">pip install useful
    echo `done`</code></pre>Then <b>start</b> it.<ul><li>Child A</li><li>Child B</li></ul></li></ol>
    <ol start="4"><li>Base<li value="9">Jump<ol reversed><li>Two<li>One</ol><li>Continue</ol>
    <ol reversed><li hidden>Unused<li>A<li>B<li>C</ol>
    <ol reversed type="A"><li value="4">Oak<li type="i">Elm<li>Birch</ol>
    <table><caption>Prices in EUR per month</caption><tr><th>Plan</th><th>Price</th></tr>
    <tr><td rowspan="2">Basic</td><td>12</td></tr><tr><td>15</td></tr></table>
    <p><label for="north">North gate</label><label for="south">South gate</label>
    <input id="south" type="checkbox"><input id="north" type="CHECKBOX" checked disabled></p>
    <p><input id="east" type="checkbox" aria-label="East gate" checked></p>
    <div hidden><input type="checkbox" checked aria-label="West gate"></div>
    <a href="install">Install guide</a> <a href="https://other.example/source">Source</a>
    <img data-src="chart.png" alt="Chart">
    <img alt="West" srcset="plan,west.png\t1x, large.png 2x">
    <img alt="East" data-srcset="plan.png?hall=A,East\n320w, large.png 640w">
    <img alt="Simple" srcset="simple.png, large.png 2x">
    <img alt="Map" src="map.svg" srcset="large.png 2x">
    <img alt="Map" src="map.svg#west"><img alt="Map" src="map.svg#east">
    <img alt="Map" src="map.svg?w=400#west">
    <img src="gallery-1.jpg"><figure><img src="diagram.png"><figcaption>Flow</figcaption></figure>
    <img src="/cdn/item.jpg?v=17&amp;width=400" alt="Item" title="Zoom">
    <img src="/cdn/item.jpg?v=17&amp;width=800" alt="Item">
    <img src="/uploads/pump-300x200.jpg" alt="Pump"><img src="/uploads/pump.jpg" alt="Pump, side">
    <img alt="Trend" src="data:image/png;base64,AAAA">
    <a href="/files/photo">
    <img src="photo.jpg?utm_source=site&amp;w=2&amp;utm_campaign=x" alt="Photo"></a>
    <a href="/good"><img src="badge.png" width="20" height="20" alt="Good article badge"></a>
    <img src="spacer.gif" width="1" height="1">
    <table><tr><td><a href="/h"><span style="color:transparent">Hydrogen</span></a></td>
    <td><a href="/he"><span style="color: transparent">Helium</span></a></td></tr></table>
    <p style="display: none !important">Stale price 99</p>
    <div class="ad-container">Advertisement</div>
    </main><footer>License fact
    <label for="north">North in footer</label><label for="east">East in footer</label>
    </footer></body>"""
    _serve(monkeypatch, text=html)
    registry, context = web_fetch_registry(), make_context(tmp_path)

    main = assert_success_envelope(
        await registry.dispatch(context, {"url": "https://example.com/start"})
    )
    page = assert_success_envelope(
        await registry.dispatch(context, {"ref": main["ref"], "scope": "page"})
    )
    assert parser_import_threads and loop_thread not in parser_import_threads

    for expected in (
        "Reference title",
        "See also link",
        "Thread fact",
        "Download fact",
        "GDPR fact",
        "pip install useful",
        "echo `done`",
        "Child A",
        "Child B",
        "Prices in EUR per month",
        "rowspan=2",
        "[x] North gate",
        "[ ] South gate",
        "[x] East gate",
        # Links and images of the page's own site are root-relative paths; others
        # keep their site.
        "[Install guide](/docs/install)",
        "[Source](https://other.example/source)",
        "![Chart](/docs/chart.png)",
        # An image without alt text shows only inside a figure; another size of an
        # image shows once, or only its new alt text.
        "![Image](/docs/diagram.png)",
        "![Item](/cdn/item.jpg?v=17&width=400)",
        "![Pump](/uploads/pump-300x200.jpg)",
        "Pump, side",
        "Trend",
        # A linked image keeps only its own address, without tracking parameters.
        "![Photo](/docs/photo.jpg?w=2)",
        # An icon keeps its alt text without its address.
        "Good article badge",
    ):
        assert expected in main["content"]
    for noise in (
        "/files/photo",
        "utm_",
        "badge.png",
        "spacer.gif",
        "gallery-1.jpg",
        "width=800",
        "Zoom",
        "pump.jpg",
        "Hydrogen",
        "| |",
    ):
        assert noise not in main["content"]
    assert "3." in main["content"] and "Then **start** it." in main["content"]
    for view in (main, page):
        assert "4. Base\n9. Jump\n   2. Two\n   1. One\n10. Continue" in view["content"]
        assert "3. A\n2. B\n1. C" in view["content"]
        assert "D. Oak\niii. Elm\nB. Birch" in view["content"]
        for address in (
            "plan,west.png",
            "plan.png?hall=A,East",
            "simple.png",
            "map.svg",
            "map.svg#west",
            "map.svg#east",
        ):
            assert f"](/docs/{address})" in view["content"]
        assert view["content"].count("![Map]") == 3
        assert "large.png" not in view["content"]
    assert main["title"] == "Reference"
    assert main["note"] == _MAIN_CONTENT_NOTE
    for elsewhere in ("License fact", "Deutsch", "Edit page", "Related navbox"):
        assert elsewhere not in main["content"] and elsewhere in page["content"]
    for hidden in ("data:image", "Advertisement", "Stale price", "West gate"):
        assert hidden not in page["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["text", "markdown"])
async def test_ruby_keeps_base_words_and_readings_searchable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    _serve(
        monkeypatch,
        text=(
            "<main><ruby>東<rp>(</rp><rt>とう</rt><rp>)</rp>京<rt>きょう</rt></ruby>"
            " - <ruby>大<rt>おお</rt></ruby><ruby>阪<rt>さか</rt></ruby></main>"
        ),
    )
    registry, context = web_fetch_registry(), make_context(tmp_path)
    page = assert_success_envelope(
        await registry.dispatch(context, {"url": "https://example.com/", "output": output})
    )
    for term in ("東京", "とうきょう", "大阪", "おおさか"):
        assert term in page["content"]
        result = await registry.dispatch(context, {"ref": page["ref"], "find": [term]})
        assert "shown" in assert_success_envelope(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["text", "markdown"])
async def test_math_annotations_do_not_change_quantities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    _serve(
        monkeypatch,
        text=(
            "<main><p>Pack: <math><semantics><mn>12</mn>"
            '<annotation encoding="application/x-tex">12</annotation>'
            "<annotation-xml><mn>12</mn></annotation-xml>"
            "</semantics></math> units.</p><p>Lot: 1212 units.</p>"
            "<p>Loose: <math><semantics>23<annotation>tex</annotation></semantics></math>.</p>"
            "<p>Split: <math><semantics>1<!--format-->2<annotation>12</annotation>"
            "</semantics></math>.</p>"
            "<p>Signed: <math><semantics>-<mn>12</mn><annotation>-12</annotation>"
            "</semantics></math>.</p>"
            "<p>Nested: <math><semantics> <semantics>34<annotation>tex</annotation></semantics>"
            "<annotation>other</annotation></semantics></math>.</p>"
            "<math><semantics><mrow/><annotation>45</annotation>"
            "<annotation>45</annotation></semantics></math></main>"
        ),
    )
    registry, context = web_fetch_registry(), make_context(tmp_path)
    main = assert_success_envelope(
        await registry.dispatch(context, {"url": "https://example.com/", "output": output})
    )
    page = assert_success_envelope(
        await registry.dispatch(context, {"ref": main["ref"], "scope": "page"})
    )
    for view in (main, page):
        assert "Pack: 12 units." in view["content"] and "Lot: 1212 units." in view["content"]
        assert "Loose: 23." in view["content"] and "Nested: 34." in view["content"]
        assert "Split: 12." in view["content"] and "Signed: -12." in view["content"]
        assert "[Math annotation: 45]" in view["content"] and "4545" not in view["content"]
    for term, found in [("Pack: 12 units", True), ("Pack: 121212 units", False)]:
        result = await registry.dispatch(context, {"ref": main["ref"], "find": [term]})
        assert ("shown" in assert_success_envelope(result)) == found


@pytest.mark.asyncio
async def test_without_main_markup_navigation_and_footer_stay_in_the_page_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(
        monkeypatch,
        content_type=None,
        text=(
            "<nav>Many links</nav><p>Actual article</p>"
            '<img src="chart.png" alt="Sales chart"><footer>Terms</footer>'
        ),
    )
    registry, context = web_fetch_registry(), make_context(tmp_path)

    main = assert_success_envelope(
        await registry.dispatch(context, {"url": "https://example.com/", "output": "text"})
    )
    page = assert_success_envelope(
        await registry.dispatch(context, {"ref": main["ref"], "scope": "page"})
    )

    assert main["content"] == "Actual article\n\nSales chart"
    assert "Many links" in page["content"] and "Terms" in page["content"]
    # Text output drops link and image targets from both views.
    assert "chart.png" not in page["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("html", "expected", "absent", "note"),
    [
        (
            "<html><head><title>Metadata Title</title><style>body { display: none; }</style>"
            "</head><body><script>console.log('hide me')</script><p>Visible Text</p>"
            "</body></html>",
            ["Visible Text"],
            ["console.log", "display: none"],
            None,
        ),
        (
            '<p>Read <a href="javascript:alert(1)">lowercase</a> and '
            '<a href="JaVaScRiPt:alert(1)">mixed case</a> and '
            '<a href="#section">fragment</a>.</p>',
            ["lowercase", "mixed case", "fragment"],
            ["javascript:", "alert(1)"],
            None,
        ),
        (
            '<base href="https://["><p>Read <a href="https://[">broken link</a> and '
            '<a href="docs">docs</a>.</p><img src="/graph" width="²" height="3" alt="Graph">',
            ["broken link", "[docs](/docs)", "![Graph](/graph)"],
            ["https://["],
            None,
        ),
        (
            "<pre><code>first<br>second `tick`</code></pre><svg><text>2026: 42 units</text></svg>",
            ["first\nsecond `tick`", "[Embedded svg: 2026: 42 units]"],
            [],
            "Embedded or interactive content appears as labels or links.",
        ),
        (
            "<div>" * 250 + "Important fact" + "</div>" * 250,
            ["Important fact"],
            [],
            "Complex HTML: text retained, layout and link targets unavailable.",
        ),
        (
            '<header>Page header <img alt="Graph" src="/chart.png"></header>'
            '<main>Article body <img alt="Graph" src="/chart.png"></main>',
            ["Article body", "![Graph](/chart.png)"],
            ["Page header"],
            _MAIN_CONTENT_NOTE,
        ),
        # Flattened, 3.0x10<sup>5</sup> read as 3.0x105 (Swarm run 2026-10-13).
        (
            "<p><sup>289</sup>Fl, 3.0&times;10<sup>5</sup> s, 10<sup>&minus;6</sup>, "
            "H<sub>2</sub>O, Br<sup>&minus;</sup>, 10<sup>n</sup>, T<sub>c</sub>, "
            "<sup>80m</sup>Br, the 1<sup>st</sup> one, a claim"
            '<sup class="reference"><a href="#cite-1">[1]</a></sup>.</p>'
            '<p>x<sup><a href="/guide2">2</a></sup>, '
            'x<sub><a href="/guide2"><b>2</b></a></sub>, x<a href="/guide2">2</a>.</p>'
            '<p>Source<sup><a role="doc-noteref" href="/notes/2">2</a></sup>.</p>'
            '<p>z<sup>1<a href="/guide2">2</a></sup>, z<sub><a href="/guide2">2</a>3</sub>.</p>',
            [
                "²⁸⁹Fl, 3.0×10⁵ s, 10⁻⁶, H₂O, Br⁻, 10^n, T_c, ^(80m)Br, the 1st one, a claim[1].",
                "x[²](/guide2), x[**₂**](/guide2), x[2](/guide2).",
                "Source[2](/notes/2).",
                "z¹[²](/guide2), z[₂](/guide2)₃.",
            ],
            [],
            None,
        ),
        (
            '<p><select disabled multiple aria-label="Hours">'
            '<optgroup label="Monday"><option selected>09:00<option>10:00'
            '<optgroup label="Tuesday"><option>09:00<option selected>10:00</select></p>'
            "<p><select><option selected hidden>Secret<option>North<option>West</select></p>"
            '<p><select><option disabled>Choose<option label="South">S</select></p>'
            "<p><select multiple><option>East</select></p>",
            [
                "Hours: Monday ([x] 09:00; [ ] 10:00); Tuesday ([ ] 09:00; [x] 10:00)",
                "[ ] North; [ ] West",
                "[ ] Choose; [x] South",
                "[ ] East",
            ],
            ["Secret"],
            None,
        ),
    ],
    ids=[
        "scripts-and-styles",
        "javascript-links",
        "malformed-attributes",
        "code-breaks-and-svg",
        "deep-nesting",
        "main-view-has-its-own-first-image",
        "superscripts-and-subscripts",
        "select-options",
    ],
)
async def test_html_becomes_readable_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    html: str,
    expected: list[str],
    absent: list[str],
    note: str | None,
) -> None:
    _serve(monkeypatch, text=html)

    data = assert_success_envelope(await fetch(tmp_path, {"url": "https://example.com/"}))

    for text in expected:
        assert text in data["content"]
    for text in absent:
        assert text not in data["content"]
    assert data.get("note") == note


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "content_type", "body", "expected", "absent"),
    [
        (
            "https://example.com/report.pdf",
            "application/pdf",
            _minimal_pdf(["Hello PDF"]),
            [
                "# Page 1",
                "Hello PDF",
            ],
            [],
        ),
        # The sniffed Word type drives detection when the URL has no extension.
        (
            "https://example.com/download",
            "application/octet-stream",
            _minimal_docx("Web doc body"),
            ["Web doc body"],
            [],
        ),
        (
            "https://example.com/scan.pdf",
            "application/pdf",
            _minimal_pdf([]),
            ["no extractable text"],
            [],
        ),
        (
            "https://example.com/installer.exe",
            "application/octet-stream",
            b"MZ\x90\x00\x03\x00\x00\x00\x04\x00\x00\x00garbage\x00bytes",
            ["Binary content", "application/octet-stream"],
            ["garbage"],
        ),
        # All bytes are ASCII, so the sniffer decodes it as text; the embedded NUL
        # still classifies it as binary.
        (
            "https://example.com/data.bin",
            None,
            b"\x01\x02\x00\x03\x04binary\x00payload",
            ["Binary content"],
            ["payload"],
        ),
        (
            "https://example.com/api/data",
            "application/json",
            b'{"recipe": "cake", "tasty": true}',
            ['{"recipe": "cake", "tasty": true}'],
            ["Binary content"],
        ),
        # Data labelled HTML without any markup keeps its tabs and line breaks.
        (
            "https://example.com/api/series?format=csv",
            "text/html; charset=utf-8",
            b"Latitude:\t52.5\nyear\tmonth\tirradiation\n2020\t1\t21.3\n2020\t2\t40.7\n",
            ["Latitude:\t52.5\nyear\tmonth\tirradiation\n2020\t1\t21.3\n"],
            [],
        ),
    ],
    ids=[
        "pdf",
        "docx-without-extension",
        "scanned-pdf",
        "exe",
        "nul",
        "json",
        "csv-labelled-html",
    ],
)
async def test_non_html_responses_become_text_or_a_binary_notice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    content_type: str | None,
    body: bytes,
    expected: list[str],
    absent: list[str],
) -> None:
    _serve(
        monkeypatch,
        content_type=content_type,
        text=body.decode("utf-8", errors="replace"),
        content=body,
    )

    data = assert_success_envelope(await fetch(tmp_path, {"url": url}))

    for text in expected:
        assert text in data["content"]
    for text in absent:
        assert text not in data["content"]

    if "ref" in data:
        # The address and extraction notices cannot establish a match in the document.
        found = await fetch(tmp_path, {"ref": data["ref"], "find": "example.com"})
        assert found["ok"] and "shown" not in found["data"]


@pytest.mark.asyncio
@pytest.mark.parametrize("programmatic", [False, True])
async def test_document_search_and_continuations_keep_extraction_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, programmatic: bool
) -> None:
    from pypdf import PdfWriter
    from pypdf.generic import RectangleObject

    writer = PdfWriter(clone_from=BytesIO(pdf_bytes(["North", "West"])))
    writer.pages[0].cropbox = RectangleObject((20, 715, 590, 790))
    pdf = BytesIO()
    writer.write(pdf)
    word = docx_bytes(
        '<w:p><w:r><w:sym w:font="Unknown" w:char="F0A3"/><w:t> 8 mm</w:t></w:r></w:p>'
    )
    tool = web_fetch_registry()
    context = replace(make_context(tmp_path), programmatic=programmatic)
    for name, body, term, hit in (
        ("label.pdf", pdf.getvalue(), "West", True),
        ("limit.docx", word, "≤", False),
    ):
        _serve(monkeypatch, content_type="application/octet-stream", content=body)
        fresh = assert_success_envelope(
            await tool.dispatch(context, {"url": f"https://example.com/{name}", "find": term})
        )
        assert ("shown" in fresh) == hit
        ref = fresh["ref"]
        full = assert_success_envelope(await tool.dispatch(context, {"ref": ref}))
        assert fresh["note"] == full["note"]
        for args in ({"find": term}, {"find": [term, "absent"]}, {"offset": 1}):
            saved = assert_success_envelope(await tool.dispatch(context, {"ref": ref, **args}))
            assert saved["note"] == full["note"]


@pytest.mark.asyncio
async def test_python_reads_whole_values_in_json_and_spreadsheets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool, context = web_fetch_registry(), replace(make_context(tmp_path), programmatic=True)
    body = json.dumps({"payload": "data:text/plain;base64,YQ==", "text": "x" * 33_000})
    _serve(monkeypatch, content_type="application/json", text=body)
    direct = assert_success_envelope(
        await tool.dispatch(make_context(tmp_path), {"url": "https://example.com/api"})
    )
    assert "[embedded data omitted]" in direct["content"]
    data = assert_success_envelope(await tool.dispatch(context, {"url": "https://example.com/api"}))
    assert data["content"] == body
    part = assert_success_envelope(
        await tool.dispatch(context, {"ref": data["ref"], "max_chars": 31_000})
    )
    assert part["content"] == body[:31_000] and "note" not in part

    _serve(monkeypatch, content_type="application/octet-stream", content=xlsx_bytes())
    sheet = assert_success_envelope(
        await tool.dispatch(context, {"url": "https://example.com/data.xlsx"})
    )
    assert "Bob\t42\t=1+2\tIW2=9" in sheet["content"]
    _serve(
        monkeypatch, content_type="application/octet-stream", content=xlsx_bytes(missing_sheet=True)
    )
    partial = assert_success_envelope(
        await tool.dispatch(context, {"url": "https://example.com/partial.xlsx"})
    )
    assert "South" in partial["note"] and "South" not in partial["content"]
    found = assert_success_envelope(
        await tool.dispatch(make_context(tmp_path), {"ref": partial["ref"], "find": "South"})
    )
    assert "shown" not in found and "South" in found["note"]


@pytest.mark.asyncio
async def test_text_output_of_markdown_keeps_link_text_without_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The unclosed brackets made link collapsing quadratic: past the test timeout.
    unclosed = "[a" * 100_000 + "[](https://a" * 20_000
    links = "See [the docs](https://example.com/docs) and ![chart](https://example.com/c.png)."
    page = f"{links}\n{unclosed}"
    _serve(monkeypatch, content_type="text/markdown; charset=utf-8", text=page)

    data = assert_success_envelope(
        await fetch(tmp_path, {"url": "https://example.com/readme.md", "output": "text"})
    )

    assert data["content"].startswith("See the docs and chart.\n[a[a")


@pytest.mark.asyncio
async def test_notebook_is_recognized_by_the_final_url_after_a_redirect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start_url = "https://example.com/download"
    final_url = "https://example.com/notebook.ipynb"
    notebook = json.dumps(
        {
            "cells": [
                {"cell_type": "code", "source": ["print('hello')\n"]},
                {"cell_type": "markdown", "source": ["# Title\n"]},
            ]
        }
    )

    def responder(url: str) -> PublicResponse:
        if url == start_url:
            return make_result(status_code=302, headers={"Location": final_url}, url=url)
        return make_result(headers={"Content-Type": "application/json"}, text=notebook, url=url)

    install_http_get(monkeypatch, responder)

    data = assert_success_envelope(await fetch(tmp_path, {"url": start_url}))

    assert data["url"] == final_url
    assert "print('hello')" in data["content"]
    assert "# Title" in data["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "content_type", "body", "code"),
    [
        (
            "https://example.com/large.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            _minimal_docx("x" * 512),
            "document_too_large",
        ),
        (
            "https://example.com/broken.pdf",
            "application/pdf",
            b"%PDF-1.4 not really a pdf \x00 body",
            "document_unreadable",
        ),
        (
            "https://example.com/locked.docx",
            "application/octet-stream",
            unreadable_docx(encrypted=True),
            "document_unreadable",
        ),
        *[
            (
                "https://example.com/broken.docx",
                "application/octet-stream",
                unreadable_docx(compression=codec),
                "document_unreadable",
            )
            for codec in (ZIP_LZMA, ZIP_ZSTANDARD)
        ],
    ],
    ids=["over_limit", "damaged", "encrypted", "lzma", "zstd"],
)
async def test_documents_whose_text_cannot_be_extracted_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    content_type: str,
    body: bytes,
    code: str,
) -> None:
    monkeypatch.setattr(read_extract_module, "_MAX_DOCUMENT_EXTRACTED_BYTES", 128)
    _serve(monkeypatch, content_type=content_type, content=body)

    result = await fetch(tmp_path, {"url": f"{url}?signature=private-value"})

    error = assert_failure_envelope(result, code)
    assert error["retryable"] is False
    assert url in error["message"] and "private-value" not in error["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"output": "raw"}, {"find": ["caption"]}])
async def test_images_are_stored_and_shown_whatever_the_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: dict[str, object]
) -> None:
    url = "https://example.com/photo.png"
    store = _FakeAttachmentStore()
    _serve(monkeypatch, content_type="image/png", content=_PNG_BYTES)
    result = await fetch(tmp_path, {"url": url, **options}, attachment_store=store)

    assert result["ok"] is True
    assert result["data"]["content"] == f"Fetched image photo.png (image/png) from {url}."
    if "find" in options:
        assert "find" in result["data"]["note"] and "text" in result["data"]["note"]
    assert result["artifacts"] == [
        {
            "kind": "read_media",
            "attachment_id": "att-web-1",
            "filename": "photo.png",
            "media_type": "image/png",
        }
    ]
    # The exact fetched bytes were handed to the store under the URL's filename.
    assert store.stored == [("photo.png", _PNG_BYTES)]


@pytest.mark.asyncio
async def test_image_rejected_by_the_attachment_store_is_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _FakeAttachmentStore(error=AttachmentTooLargeError("Attachment size 99 exceeds 4"))
    _serve(monkeypatch, content_type="image/png", content=_PNG_BYTES)

    result = await fetch(tmp_path, {"url": "https://example.com/huge.png"}, attachment_store=store)

    error = assert_failure_envelope(result, "attachment_error")
    assert "99" in error["message"] and "4" in error["message"]
    assert "smaller" in error["message"]
    assert error["retryable"] is False


@pytest.mark.asyncio
async def test_image_without_an_attachment_store_says_it_could_not_be_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://example.com/photo.png"
    _serve(monkeypatch, content_type="image/png", content=_PNG_BYTES)

    error = assert_failure_envelope(await fetch(tmp_path, {"url": url}), "attachment_error")
    assert url in error["message"] and "attach" in error["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "html", "code", "message"),
    [
        (
            "https://www.reddit.com/r/Python/",
            "<html><head><title>Reddit - Prove your humanity</title></head><body>"
            "<h1>Prove your humanity</h1><p>Complete the challenge below and let us know "
            "you're a real person.</p></body></html>",
            "access_denied",
            "Blocked by a bot check at https://www.reddit.com/r/Python/; no readable content.",
        ),
        (
            "https://example.com/guarded",
            "<html><head><title>Just a moment...</title></head>"
            "<body><p>Verifying you are human.</p></body></html>",
            "access_denied",
            "Blocked by a bot check at https://example.com/guarded; no readable content.",
        ),
        (
            "https://example.com/denied",
            "<title>Access denied</title><p>Verify you are human</p>",
            "access_denied",
            "Blocked by a bot check at https://example.com/denied; no readable content.",
        ),
        (
            "https://example.com/guarded",
            "<title>Ihr Browser wird geprüft&nbsp;– reCAPTCHA</title>"
            "<p>Ihr Browser wird geprüft, bevor Sie auf example.com zugreifen können…</p>"
            '<iframe title="reCAPTCHA" src="https://www.google.com/recaptcha/anchor"></iframe>',
            "access_denied",
            "Blocked by a bot check at https://example.com/guarded; no readable content.",
        ),
        (
            "https://example.com/data",
            "<html><head><title>Request Rejected</title></head><body>The requested URL was "
            "rejected. Please consult with your administrator.<br><br>Your support ID is: "
            "1234567890<br><br><a href='javascript:history.back();'>[Go Back]</a></body></html>",
            "rate_limited",
            "example.com's firewall rejected the request for https://example.com/data and "
            'answered with its "Request Rejected" page. This usually follows too many requests '
            "in a short time; the firewall then rejects every request from this machine for a "
            "while, whichever tool sends it. Wait several minutes before fetching from "
            "example.com again, then fetch one page at a time, or try another source.",
        ),
        (
            "https://example.com/app",
            "<div id='root'></div><script>runApp()</script>",
            "no_content",
            "https://example.com/app has no readable content without JavaScript, or shows an "
            "access check instead.",
        ),
        (
            "https://example.com/app",
            "﻿ \n<!-- app -->\n<div id='root'></div><script>runApp()</script>",
            "no_content",
            "https://example.com/app has no readable content without JavaScript, or shows an "
            "access check instead.",
        ),
        (
            "https://example.com/app",
            "<h1>Please enable JavaScript</h1>",
            "no_content",
            "https://example.com/app has no readable content without JavaScript, or shows an "
            "access check instead.",
        ),
        (
            "https://example.com/app",
            "<html><body><noscript>You need to enable JavaScript to run this app."
            "</noscript><div id='root'></div></body></html>",
            "no_content",
            "https://example.com/app has no readable content without JavaScript, or shows an "
            "access check instead.",
        ),
        (
            "https://example.com/app",
            "<h1>Example Web</h1><p>Please, enable JavaScript to open the app.</p>",
            "no_content",
            "https://example.com/app has no readable content without JavaScript, or shows an "
            "access check instead.",
        ),
        (
            "https://example.com/search?q=needle",
            "<html><head><title>Catalog</title></head><body>"
            "<a href='/'><svg aria-label='Catalog Logo'></svg></a><svg></svg>"
            "<p>Catalog</p></body></html>",
            "no_content",
            "https://example.com/search?q=needle has no readable content without JavaScript, "
            "or shows an access check instead.",
        ),
    ],
    ids=[
        "reddit-challenge",
        "challenge-title",
        "access-check",
        "localized-captcha",
        "firewall-block",
        "script-only",
        "bom",
        "js-wall",
        "app-noscript",
        "titled-js-wall",
        "search-title-and-icons",
    ],
)
async def test_pages_standing_in_for_the_requested_one_are_not_retryable_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str, html: str, code: str, message: str
) -> None:
    # No content type: the markup alone identifies these as HTML.
    _serve(monkeypatch, content_type=None, text=html)

    error = assert_failure_envelope(await fetch(tmp_path, {"url": url}), code)

    expected = message if code == "rate_limited" else f"{message} {_WALL_GUIDANCE}"
    assert error["message"] == expected
    assert error["retryable"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "login_url"),
    [
        (
            "https://old.reddit.com/r/Python/",
            "https://old.reddit.com/login/?reason=lor2&dest=%2Fr%2FPython%2F",
        ),
        (
            "https://x.com/example/media",
            "https://x.com/i/jf/onboarding/web?redirect_after_login=%2Fexample%2Fmedia&mode=login",
        ),
        ("https://x.com/example", "https://x.com/i/flow/login"),
        ("https://twitter.com/example", "https://twitter.com/i/flow/login"),
    ],
)
async def test_known_login_redirects_are_login_walls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requested: str, login_url: str
) -> None:
    def responder(request_url: str) -> PublicResponse:
        if request_url == requested:
            return make_result(status_code=302, headers={"Location": login_url}, url=request_url)
        return make_result(
            headers={"Content-Type": "text/html; charset=utf-8"},
            text="<html><head><title>Sign in</title></head>"
            "<body><p>Log in or sign up to personalize your feed.</p></body></html>",
            url=login_url,
        )

    install_http_get(monkeypatch, responder)

    error = assert_failure_envelope(await fetch(tmp_path, {"url": requested}), "access_denied")

    assert error["retryable"] is False


@pytest.mark.asyncio
async def test_raw_output_returns_a_challenge_page_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    html = "<html><head><title>Reddit - Prove your humanity</title></head></html>"
    _serve(monkeypatch, text=html)

    result = await fetch(tmp_path, {"url": "https://www.reddit.com/r/Python/", "output": "raw"})

    assert assert_success_envelope(result)["content"] == html


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "html", "expected"),
    [
        (
            "https://example.com/essay",
            "<html><head><title>Just a moment of joy</title></head>"
            "<body><p>An essay about patience.</p></body></html>",
            "An essay about patience.",
        ),
        (
            "https://example.com/search?q=needle",
            "<html><head><title>Catalog</title></head><body><svg></svg>"
            "<p>No results found.</p></body></html>",
            "No results found.",
        ),
        (
            "https://example.com/login/",
            "<html><head><title>Sign in</title></head>"
            "<body><p>Welcome back. Enter your credentials.</p></body></html>",
            "Welcome back.",
        ),
        (
            "https://x.com/ThePSF/status/2090064027216998893",
            "<html><head>"
            '<title>Python Software Foundation on X: "#PyPI runs on zero cost" / X</title>'
            '<meta property="og:description" content="#PyPI runs on zero cost" /></head><body>'
            '<a href="/i/jf/onboarding/web?mode=login">Log in</a>'
            '<a href="/i/jf/onboarding/web?mode=signup">Sign up</a>'
            "<p>#PyPI runs on zero cost</p></body></html>",
            "#PyPI runs on zero cost",
        ),
        (
            "https://example.com/help",
            "<title>Access denied</title><article>How to diagnose an access denied "
            "error in your application.</article>",
            "How to diagnose an access denied error",
        ),
        (
            "https://example.com/help",
            "<h1>How to enable JavaScript</h1><p>Open browser settings to enable JavaScript.</p>",
            "Open browser settings to enable JavaScript.",
        ),
        (
            "https://example.com/help",
            "<title>Ihr Browser wird geprüft – reCAPTCHA</title>"
            "<article>How to diagnose this browser check.</article>"
            '<iframe title="reCAPTCHA" src="https://www.google.com/recaptcha/anchor"></iframe>',
            "How to diagnose this browser check.",
        ),
        (
            "https://example.com/contact",
            "<title>Contact us</title><p>Send us your question.</p>"
            '<iframe title="reCAPTCHA" src="https://www.google.com/recaptcha/anchor"></iframe>',
            "Send us your question.",
        ),
        (
            "https://example.com/help",
            "<title>Ihr Browser wird geprüft – reCAPTCHA</title>"
            "<p>Ihr Browser wird geprüft, bevor Sie auf example.com zugreifen können…</p>"
            "<article>"
            + "Browser checks can be diagnosed using these steps. " * 100
            + "</article>",
            "Browser checks can be diagnosed",
        ),
    ],
    ids=[
        "similar-title",
        "search-empty-state",
        "login-path-elsewhere",
        "post-with-login-links",
        "article",
        "howto",
        "captcha-help",
        "captcha-widget",
        "substantial-content",
    ],
)
async def test_pages_that_only_mention_logins_or_checks_keep_their_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str, html: str, expected: str
) -> None:
    _serve(monkeypatch, content_type=None, text=html)

    data = assert_success_envelope(await fetch(tmp_path, {"url": url}))

    assert expected in data["content"]
