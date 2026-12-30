"""Document content that must survive extraction and filtered reads alike."""

from __future__ import annotations

from dataclasses import replace
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest

from tests.core.tools.read_test_support import (
    content,
    docx_bytes,
    failure,
    make_context,
    pdf_bytes,
    read,
    xlsx_bytes,
)

pytestmark = pytest.mark.asyncio


async def test_excel_uses_the_referenced_workbook_and_shared_strings(tmp_path: Path) -> None:
    path = tmp_path / "current.xlsx"
    package = "http://schemas.openxmlformats.org/package/2006/relationships"
    base = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    # The conventional workbook and string table are still in the package but obsolete.
    data = BytesIO(xlsx_bytes())
    with ZipFile(data, "a") as archive:
        archive.writestr(
            "_rels/.rels",
            f'<Relationships xmlns="{package}"><Relationship Id="a" '
            f'Type="{base}/officeDocument" Target="/books/current.xml"/></Relationships>',
        )
    path.write_bytes(data.getvalue())
    failure(await read(tmp_path, {"path": path.name}), "document_unreadable")
    with ZipFile(data, "a") as archive:
        archive.writestr(
            "books/current.xml",
            f'<workbook xmlns:r="{base}"><sheets><sheet name="Team" r:id="b"/></sheets></workbook>',
        )
        archive.writestr(
            "books/_rels/current.xml.rels",
            f'<Relationships xmlns="{package}"><Relationship Id="b" Type="{base}/worksheet" '
            'Target="../xl/worksheets/sheet1.xml"/>'
            f'<Relationship Id="c" Type="{base}/sharedStrings" Target="labels.xml"/>'
            "</Relationships>",
        )
    path.write_bytes(data.getvalue())
    partial = (await read(tmp_path, {"path": path.name, "pattern": "Bob"}))["data"]
    assert partial["search_complete"] is False and "Team!A1" in partial["note"]
    assert "Bob\t42" in partial["content"]
    with ZipFile(data, "a") as archive:
        archive.writestr(
            "books/labels.xml", "<sst><si><t>Member</t></si><si><t>Years</t></si></sst>"
        )
    path.write_bytes(data.getvalue())
    full = (await read(tmp_path, {"path": path.name}))["data"]
    assert "note" not in full and "# Sheet: Team\nMember\tYears" in full["content"]
    assert "Name\tAge" not in full["content"]


@pytest.mark.parametrize("programmatic", [False, True])
async def test_excel_notes_keep_their_sheet_and_cell(tmp_path: Path, programmatic: bool) -> None:
    path = tmp_path / "notes.xlsx"
    ctx = replace(make_context(tmp_path), programmatic=programmatic)
    data = BytesIO(xlsx_bytes(sheet_state="veryHidden"))
    with ZipFile(data, "a") as archive:
        archive.writestr(
            "xl/worksheets/_rels/sheet1.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="a" Type="http://schemas.openxmlformats.org/officeDocument/'
            '2006/relationships/comments" Target="../comments/notes.xml"/></Relationships>',
        )
    query = {"path": path.name, "pattern": "Call first"}
    for encoding in (None, "foo-no-such", "UTF-7"):
        damaged = BytesIO(data.getvalue())
        if encoding:
            with ZipFile(damaged, "a") as archive:
                archive.writestr(
                    "xl/comments/notes.xml",
                    f'<?xml version="1.0" encoding="{encoding}"?><comments/>',
                )
        path.write_bytes(damaged.getvalue())
        partial = (await read(tmp_path, {"path": path.name, "pattern": "Bob"}, context=ctx))["data"]
        assert partial["search_complete"] is False and "People" in partial["note"]
        assert "Bob\t42" in partial["content"]
    with ZipFile(data, "a") as archive:
        archive.writestr(
            "xl/comments/notes.xml",
            '<comments xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<commentList><comment ref="B2"><text><t>Done</t></text></comment>'
            '<comment ref="A7"><text><r><t>Call </t></r><r><t>first&#10;then go</t></r>'
            "</text></comment></commentList></comments>",
        )
    path.write_bytes(data.getvalue())
    full = (await read(tmp_path, {"path": path.name}, context=ctx))["data"]
    assert "note" not in full and "[Cell note: People!B2] Done" in full["content"]
    assert full["content"].count("Call first") == 1 and "Bob\t42" in full["content"]
    hits = content(await read(tmp_path, query, context=ctx))
    assert r"[veryHidden sheet] [Cell note: People!A7] Call first\nthen go" in hits
    assert "Done" not in hits


@pytest.mark.parametrize("programmatic", [False, True])
async def test_excel_names_keep_their_scope_and_expression(
    tmp_path: Path, programmatic: bool
) -> None:
    path = tmp_path / "names.xlsx"
    ctx = replace(make_context(tmp_path), programmatic=programmatic)
    path.write_bytes(
        xlsx_bytes(
            extra_rows='<row r="3"><c r="A3"><f>SUM(Allowed)</f></c></row>',
            defined_names=(
                '<definedNames><definedName name="Allowed">People!$B$2:$B$3</definedName>'
                '<definedName name="Allowed" localSheetId="0">People!$B$4:$B$5</definedName>'
                '<definedName name="Unused">OFFSET(People!B2,1,0)</definedName></definedNames>'
            ),
        )
    )
    full = content(await read(tmp_path, {"path": path.name}, context=ctx))
    assert "=SUM(Allowed)" in full and "Unused = OFFSET(People!B2,1,0)" in full
    hits = content(await read(tmp_path, {"path": path.name, "pattern": "Allowed"}, context=ctx))
    assert "[Defined name (workbook)] Allowed = People!$B$2:$B$3" in hits
    assert "[Defined name (sheet People)] Allowed = People!$B$4:$B$5" in hits
    assert "Unused" not in hits


@pytest.mark.parametrize("programmatic", [False, True])
async def test_pdf_page_crops_qualify_hits_and_preserve_annotations(
    tmp_path: Path, programmatic: bool
) -> None:
    from pypdf import PdfWriter
    from pypdf.annotations import FreeText
    from pypdf.generic import FloatObject, NameObject, NumberObject, RectangleObject

    ctx = replace(make_context(tmp_path), programmatic=programmatic)
    path = tmp_path / "labels.pdf"
    writer = PdfWriter(clone_from=BytesIO(pdf_bytes(["North", "West"])))
    page = writer.pages[0]
    rect = (80, 750, 230, 780)
    note = writer.add_annotation(0, FreeText(text="Arrival\rTicket", rect=rect))
    for opacity, label in [(0, "Hidden"), (0.5, "Partial")]:
        annotation = FreeText(text=label, rect=rect)
        annotation[NameObject("/CA")] = FloatObject(opacity)
        writer.add_annotation(0, annotation)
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
        assert "Partial" in full["content"]
        assert ("note" in full) == cropped
        for pattern in ("Ticket", "West", "Hidden", "Absent"):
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
async def test_word_dropdowns_show_only_the_saved_selection(
    tmp_path: Path, programmatic: bool
) -> None:
    path = tmp_path / "dispatch.docx"
    ctx = replace(make_context(tmp_path), programmatic=programmatic)

    def field(index: str | None, *choices: str, cache: str = "") -> str:
        result = f'<w:result w:val="{index}"/>' if index is not None else ""
        entries = "".join(f'<w:listEntry w:val="{value}"/>' for value in choices)
        cached = f"<w:r><w:t>{cache}</w:t></w:r>" if cache else ""
        return (
            '<w:r><w:fldChar w:fldCharType="begin"><w:ffData><w:ddList>'
            f'{result}<w:default w:val="0"/>{entries}</w:ddList></w:ffData></w:fldChar></w:r>'
            "<w:r><w:instrText> FORMDROPDOWN </w:instrText></w:r>"
            '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
            f'{cached}<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        )

    choices = ("North", "West", "East", "Closed")
    body = (
        "<w:p><w:r><w:t>Route: </w:t></w:r>"
        + field("0", *choices)
        + "<w:r><w:t> to </w:t></w:r>"
        + field("1", *choices, cache="West")
        + "<w:r><w:t> via </w:t></w:r>"
        + field("2", *choices)
        + "<w:r><w:t>.</w:t></w:r></w:p>"
        + "<w:p>"
        + field("0", "East", "Closed")
        + "</w:p>"
    )
    path.write_bytes(docx_bytes(body))
    full = (await read(tmp_path, {"path": path.name}, context=ctx))["data"]
    assert "note" not in full and full["content"].endswith("Route: North to West via East.\nEast")
    hits = await read(tmp_path, {"path": path.name, "pattern": "North"}, context=ctx)
    assert "Route: North to West via East." in content(hits)
    assert "Closed" not in full["content"]
    miss = await read(tmp_path, {"path": path.name, "pattern": "Closed"}, context=ctx)
    assert "Route:" not in content(miss)

    for previous, current in (("del", "ins"), ("moveFrom", "moveTo")):
        revisions = (
            f'<w:p><w:{previous} w:id="1" w:author="Editor">{field("0", *choices)}'
            f"<w:r><w:txbxContent><w:p>{field('2', *choices)}</w:p></w:txbxContent></w:r>"
            f'</w:{previous}><w:{current} w:id="2" w:author="Editor">'
            f"{field('1', *choices)}</w:{current}></w:p>"
        )
        path.write_bytes(docx_bytes(revisions))
        full = (await read(tmp_path, {"path": path.name}, context=ctx))["data"]
        assert "note" not in full and full["content"].splitlines()[-1] == "West"
        assert "North" not in full["content"] and "East" not in full["content"]

    for index in (None, "4", "-1", "0_1"):
        path.write_bytes(docx_bytes("<w:p>" + field(index, *choices) + "</w:p>", strict=True))
        full = (await read(tmp_path, {"path": path.name}, context=ctx))["data"]
        assert "note" in full and "[dropdown selection omitted]" in full["content"]
        assert "North" not in full["content"] and "West" not in full["content"]
        miss = await read(tmp_path, {"path": path.name, "pattern": "North"}, context=ctx)
        assert miss["data"]["search_complete"] is False


@pytest.mark.parametrize("programmatic", [False, True])
async def test_word_drawing_description_stays_with_its_position(
    tmp_path: Path, programmatic: bool
) -> None:
    path = tmp_path / "map.docx"
    ctx = replace(make_context(tmp_path), programmatic=programmatic)
    path.write_bytes(
        docx_bytes(
            '<w:p xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">'
            '<w:r><w:t>Map:</w:t><w:drawing><wp:inline><wp:docPr descr="East gate"/>'
            "</wp:inline></w:drawing><w:t>End</w:t></w:r></w:p>"
            '<w:p><w:r><w:drawing><wp:anchor xmlns:wp="http://schemas.openxmlformats.org/'
            'drawingml/2006/wordprocessingDrawing"><wp:docPr name="West gate"/>'
            "</wp:anchor></w:drawing></w:r></w:p>"
        )
    )
    full = content(await read(tmp_path, {"path": path.name}, context=ctx))
    assert full.count("East gate") == 1 and "West gate" not in full
    hits = content(await read(tmp_path, {"path": path.name, "pattern": "East gate"}, context=ctx))
    assert """Map:[Author's alt text: "East gate"]End""" in hits


@pytest.mark.parametrize("programmatic", [False, True])
async def test_word_ruby_keeps_the_base_phrase_searchable(
    tmp_path: Path, programmatic: bool
) -> None:
    path = tmp_path / "cities.docx"
    ctx = replace(make_context(tmp_path), programmatic=programmatic)
    path.write_bytes(
        docx_bytes(
            "<w:p><w:r><w:t>City: </w:t><w:ruby><w:rt><w:r><w:t>とうきょう</w:t></w:r></w:rt>"
            "<w:rubyBase><w:r><w:t>東京</w:t></w:r></w:rubyBase></w:ruby><w:t>!</w:t></w:r></w:p>",
            strict=True,
        )
    )
    full = content(await read(tmp_path, {"path": path.name}, context=ctx))
    assert "City: 東京!" in full and "とうきょう東京" not in full
    hits = content(await read(tmp_path, {"path": path.name, "pattern": "City: 東京!"}, context=ctx))
    assert "[Reading of 東京: とうきょう]" in hits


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
