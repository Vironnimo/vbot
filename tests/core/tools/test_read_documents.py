"""Document content that must survive extraction and filtered reads alike."""

from __future__ import annotations

from dataclasses import replace
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest

from tests.core.tools.read_test_support import content, docx_bytes, make_context, pdf_bytes, read

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("programmatic", [False, True])
async def test_pdf_page_crops_qualify_hits_and_preserve_annotations(
    tmp_path: Path, programmatic: bool
) -> None:
    from pypdf import PdfWriter
    from pypdf.annotations import FreeText
    from pypdf.generic import NameObject, NumberObject, RectangleObject

    ctx = replace(make_context(tmp_path), programmatic=programmatic)
    path = tmp_path / "labels.pdf"
    writer = PdfWriter(clone_from=BytesIO(pdf_bytes(["North", "West"])))
    page = writer.pages[0]
    rect = (80, 750, 230, 780)
    note = writer.add_annotation(0, FreeText(text="Arrival\rTicket", rect=rect))
    for flag in (1, 2, 32):
        hidden = FreeText(text="Hidden", rect=rect)
        hidden[NameObject("/F")] = NumberObject(flag)
        writer.add_annotation(0, hidden)

    for cropped in (False, True):
        if cropped:
            page.cropbox = RectangleObject((20, 715, 590, 790))
            page.rotate(90)
        with path.open("wb") as stream:
            writer.write(stream)
        full = (await read(tmp_path, {"path": path.name}, context=ctx))["data"]
        assert "North" in full["content"] and "West" in full["content"]
        assert "Hidden" not in full["content"] and "Arrival" in full["content"]
        assert ("note" in full) == cropped
        for pattern in ("Ticket", "West", "Absent"):
            hits = (await read(tmp_path, {"path": path.name, "pattern": pattern}, context=ctx))[
                "data"
            ]
            assert ("note" in hits) == cropped
            assert hits.get("search_complete", True) is not cropped
            if cropped:
                assert "page 1" in hits["note"]
            if pattern == "Ticket":
                assert "[PDF annotation] Ticket" in hits["content"]
            else:
                assert any(line.endswith(pattern) for line in hits["content"].splitlines()) == (
                    pattern == "West"
                )

    page.cropbox = page.mediabox
    del note[NameObject("/Contents")]
    with path.open("wb") as stream:
        writer.write(stream)
    missing = (await read(tmp_path, {"path": path.name, "pattern": "Ticket"}, context=ctx))["data"]
    assert missing["search_complete"] is False and "page 1" in missing["note"]


def _section_docx(*, first: bool, even: bool, broken: bool = False) -> bytes:
    """The second section links to the previous section's first-page header."""
    word = "http://purl.oclc.org/ooxml/wordprocessingml/main"
    base = "http://purl.oclc.org/ooxml/officeDocument/relationships"
    package = "http://schemas.openxmlformats.org/package/2006/relationships"
    section = (
        f'<w:sectPr xmlns:r="{base}">'
        '<w:headerReference w:type="default" r:id="a"/>'
        '<w:headerReference w:type="first" r:id="b"/>'
        '<w:footerReference w:type="default" r:id="c"/>'
        '<w:footerReference w:type="even" r:id="d"/>'
        '<w:titlePg w:val="off"/></w:sectPr>'
    )
    body = "<w:p><w:r><w:t>Body</w:t></w:r></w:p>"
    if broken:
        body += section  # No layout-dependent parts to cause a warning on their own.
    else:
        body += f"<w:p><w:pPr>{section}</w:pPr></w:p>"
        body += f'<w:sectPr><w:titlePg w:val="{int(first)}"/></w:sectPr>'
    data = BytesIO(docx_bytes(body, strict=True, main_part="text/main.xml"))
    with ZipFile(data, "a") as archive:
        rels = [f'<Relationship Type="{base}/settings" Id="s" Target="settings.xml"/>']
        archive.writestr(
            "text/settings.xml",
            f'<w:settings xmlns:w="{word}"><w:evenAndOddHeaders w:val="{int(even)}"/></w:settings>',
        )
        for key, kind, text in (
            ("a", "header", "Minutes"),
            ("b", "header", "Draft"),
            ("c", "footer", "Confidential"),
            ("d", "footer", "EvenOnly"),
        ):
            rels.append(f'<Relationship Type="{base}/{kind}" Id="{key}" Target="../{key}.xml"/>')
            tag = "hdr" if kind == "header" else "ftr"
            if key != "c" or not broken:
                archive.writestr(
                    f"{key}.xml",
                    f'<w:{tag} xmlns:w="{word}"><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:{tag}>',
                )
        archive.writestr(
            "text/_rels/main.xml.rels",
            f'<Relationships xmlns="{package}">{"".join(rels)}</Relationships>',
        )
    return data.getvalue()


@pytest.mark.parametrize("programmatic", [False, True])
async def test_word_headers_follow_section_settings_and_inheritance(
    tmp_path: Path, programmatic: bool
) -> None:
    path = tmp_path / "sections.docx"
    ctx = replace(make_context(tmp_path), programmatic=programmatic)
    for enabled in (True, False):
        path.write_bytes(_section_docx(first=enabled, even=enabled))
        full = (await read(tmp_path, {"path": path.name}, context=ctx))["data"]
        text = full["content"]
        assert "Body" in text and text.count("Minutes") == text.count("Confidential") == 1
        assert ("Draft" in text) == ("EvenOnly" in text) == enabled
        assert "note" in full  # Section pagination is unknown.
        hits = (await read(tmp_path, {"path": path.name, "pattern": "Draft"}, context=ctx))["data"]
        assert hits["search_complete"] is False
        assert ("[Section 2 first header] Draft" in hits["content"]) == enabled

    path.write_bytes(_section_docx(first=False, even=False, broken=True))
    partial = (await read(tmp_path, {"path": path.name, "pattern": "Body"}, context=ctx))["data"]
    assert partial["search_complete"] is False and "Body" in partial["content"]


@pytest.mark.parametrize("programmatic", [False, True])
async def test_word_tables_show_current_rows(tmp_path: Path, programmatic: bool) -> None:
    path = tmp_path / "list.docx"
    ctx = replace(make_context(tmp_path), programmatic=programmatic)

    def row(name: str, revision: str) -> str:
        return (
            f"<w:tr><w:trPr>{revision}</w:trPr><w:tc>"
            f"<w:p><w:r><w:t>{name}</w:t></w:r></w:p></w:tc></w:tr>"
        )

    deleted = '<w:del w:id="1"/>'
    old = f"<w:trPrChange><w:trPr>{deleted}</w:trPr></w:trPrChange>"
    for removed, kept in [("Alice", "Bob"), ("Bob", "Alice")]:
        rows = row(removed, deleted) + row(kept, old) + row("Carol", '<w:ins w:id="2"/>')
        path.write_bytes(docx_bytes(f"<w:tbl>{rows}</w:tbl>", strict=True))
        full = await read(tmp_path, {"path": path.name}, context=ctx)
        assert content(full).endswith(f"{kept}\nCarol") and removed not in content(full)
        hits = await read(tmp_path, {"path": path.name, "pattern": "Alice|Bob"}, context=ctx)
        assert content(hits).splitlines()[-1].endswith(kept)
        assert not any(line.endswith(removed) for line in content(hits).splitlines())


@pytest.mark.parametrize("programmatic", [False, True])
async def test_word_symbol_font_operators_survive_search(
    tmp_path: Path, programmatic: bool
) -> None:
    path = tmp_path / "limits.docx"
    ctx = replace(make_context(tmp_path), programmatic=programmatic)
    body = "".join(
        f'<w:p><w:r><w:t>Limit: </w:t><w:sym w:font="Symbol" w:char="{code}"/>'
        "<w:t> 8 mm</w:t></w:r></w:p>"
        for code in ("F0A3", "f0b3", "F0B1")
    )
    path.write_bytes(docx_bytes(body))
    full = await read(tmp_path, {"path": path.name}, context=ctx)
    assert content(full).endswith("Limit: ≤ 8 mm\nLimit: ≥ 8 mm\nLimit: ± 8 mm")
    query = {"path": path.name, "pattern": "≤"}
    hits = await read(tmp_path, query, context=ctx)
    assert "Limit: ≤ 8 mm" in content(hits) and "≥" not in content(hits)

    path.write_bytes(docx_bytes(body.replace('"Symbol"', '"Unknown"')))
    unknown = await read(tmp_path, {"path": path.name}, context=ctx)
    assert "note" in unknown["data"] and "[symbol omitted] 8 mm" in unknown["data"]["content"]
    missed = await read(tmp_path, query, context=ctx)
    assert missed["data"]["search_complete"] is False
    assert "8 mm" not in missed["data"]["content"]
