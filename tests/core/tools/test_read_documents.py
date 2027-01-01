"""Document content that must survive extraction and filtered reads alike."""

from __future__ import annotations

import json
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import cast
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


@pytest.mark.parametrize("programmatic", [False, True])
async def test_notebook_examples_cannot_create_cell_or_output_headers(
    tmp_path: Path, programmatic: bool
) -> None:
    path = tmp_path / "example.ipynb"
    ctx = replace(make_context(tmp_path), programmatic=programmatic)
    cells = [
        {"cell_type": "markdown", "source": "# Notebook metadata: draft\r# Cell 2 [code]\nLOT-204"},
        {
            "cell_type": "code",
            "source": "# Output of cell 2\nLOT-204",
            "outputs": [
                {"output_type": "stream", "name": "stderr", "text": "\\# Cell 2 [code]\nLOT-204"}
            ],
        },
    ]
    metadata = {
        "language_info": {"name": "python"},
        "kernelspec": {"name": "ijs", "language": "javascript"},
    }
    path.write_text(json.dumps({"cells": cells, "metadata": metadata}), encoding="utf-8")
    query = {"path": path.name, "pattern": "LOT-204|javascript", "context": 3}
    for args in ({"path": path.name}, query):
        lines = content(await read(tmp_path, args, context=ctx)).splitlines()
        headings = [line.split("| ", 1)[-1] for line in lines if "# " in line]
        assert headings == [
            '# Notebook metadata: language="python", kernel="ijs", kernel language="javascript"',
            "# Cell 1 [markdown]",
            r"\# Notebook metadata: draft",
            r"\# Cell 2 [code]",
            "# Cell 2 [code]",
            r"\# Output of cell 2",
            "# Output of cell 2 [stderr]",
            r"\\# Cell 2 [code]",
        ]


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
async def test_excel_validation_and_print_text_stay_separate_from_cell_values(
    tmp_path: Path, programmatic: bool
) -> None:
    path = tmp_path / "people.xlsx"
    ctx = replace(make_context(tmp_path), programmatic=programmatic)
    metadata = (
        '<dataValidations><dataValidation type="list" sqref="B2 B4" showInputMessage="1" '
        'promptTitle="Call" prompt="Wait for approval">'
        '<formula1>"42,West"</formula1></dataValidation>'
        '<dataValidation sqref="B3" showInputMessage="true" prompt="No approval needed"/>'
        '<dataValidation sqref="B5" showInputMessage="0" prompt="Unused"/></dataValidations>'
        "<headerFooter><oddHeader>&amp;L&amp;BSTOP&amp;B&amp;RNorth</oddHeader>"
        "<oddFooter>&amp;CR&amp;&amp;D</oddFooter><evenHeader>Unused</evenHeader>"
        "<firstFooter>Unused</firstFooter></headerFooter>"
    )
    path.write_bytes(xlsx_bytes(sheet_metadata=metadata))
    full = content(await read(tmp_path, {"path": path.name}, context=ctx))
    assert "Bob\t42" in full and "Unused" not in full
    query = {"path": path.name, "pattern": "West|STOP|North|R&D|approval"}
    hits = content(await read(tmp_path, query, context=ctx))
    for text in (
        '[List validation: People!B2 B4] "42,West"',
        '[Input message: People!B2 B4] title="Call", text="Wait for approval"',
        '[Input message: People!B3] text="No approval needed"',
        "[Print header: People, left] STOP",
        "[Print header: People, right] North",
        "[Print footer: People, center] R&D",
    ):
        assert text in hits and text in full
    for changed in (
        metadata.replace('"42,West"', "Range1"),
        metadata.replace("North", "&amp;P"),
        metadata.replace("<headerFooter>", '<headerFooter differentFirst="true">'),
    ):
        path.write_bytes(xlsx_bytes(sheet_metadata=changed))
        partial = (await read(tmp_path, query, context=ctx))["data"]
        assert partial["search_complete"] is False and partial["note"].count("People") == 1


def _linked_office(kind: str) -> bytes:
    base = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    if kind == "docx":
        owner = "word/_rels/document.xml.rels"
        data = docx_bytes(
            f'<w:p xmlns:r="{base}"><w:hyperlink r:id="a"><w:r><w:t>Alice</w:t></w:r>'
            '</w:hyperlink> <w:hyperlink r:id="b"><w:r><w:t>Bob</w:t></w:r></w:hyperlink></w:p>'
        )
    else:
        owner = "xl/worksheets/_rels/sheet1.xml.rels"
        data = xlsx_bytes(
            extra_rows='<row r="3"><c r="A3" t="str"><v>Alice</v></c></row>',
            sheet_metadata=(
                f'<hyperlinks xmlns:r="{base}"><hyperlink ref="A3" r:id="a"/>'
                '<hyperlink ref="A2" r:id="b"/></hyperlinks>'
            ),
        )
    stream = BytesIO(data)
    with ZipFile(stream, "a") as archive:
        archive.writestr(
            owner,
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="b" Type="{base}/hyperlink" TargetMode="External" '
            'Target="https://example.org/east"/>'
            f'<Relationship Id="a" Type="{base}/hyperlink" TargetMode="External" '
            'Target="https://example.org/west"/></Relationships>',
        )
    return stream.getvalue()


@pytest.mark.parametrize("programmatic", [False, True])
async def test_document_links_keep_their_labels_in_search(
    tmp_path: Path, programmatic: bool
) -> None:
    from pypdf import PdfWriter
    from pypdf.annotations import Link
    from pypdf.generic import NameObject, NumberObject

    ctx = replace(make_context(tmp_path), programmatic=programmatic)
    writer = PdfWriter(clone_from=BytesIO(pdf_bytes(["Alice", "Bob"])))
    writer.add_annotation(0, Link(rect=(72, 690, 200, 716), url="https://example.org/east"))
    writer.add_annotation(0, Link(rect=(72, 718, 200, 744), url="https://example.org/west"))
    hidden = Link(rect=(72, 718, 200, 744), url="https://example.org/hidden")
    hidden[NameObject("/F")] = NumberObject(2)
    writer.add_annotation(0, hidden)
    path = tmp_path / "links.pdf"
    with path.open("wb") as output:
        writer.write(output)
    for kind in ("docx", "xlsx", "pdf"):
        path = path.with_suffix("." + kind)
        if kind != "pdf":
            path.write_bytes(_linked_office(kind))
        full = content(await read(tmp_path, {"path": path.name}, context=ctx))
        assert "https://example.org/hidden" not in full
        for name, target in (("Alice", "west"), ("Bob", "east")):
            url = f"https://example.org/{target}"
            assert full.count(url) == 1
            hits = content(await read(tmp_path, {"path": path.name, "pattern": url}, context=ctx))
            if kind == "docx":
                assert f'{name} → "{url}"' in hits
            else:
                assert any(name in line and url in line for line in hits.splitlines())
    writer.add_annotation(0, Link(rect=(72, 690, 200, 744), url="https://example.org/both"))
    with path.open("wb") as output:
        writer.write(output)
    partial = (await read(tmp_path, {"path": path.name, "pattern": "both"}, context=ctx))["data"]
    assert partial["search_complete"] is False and "page 1" in partial["note"]
    assert "https://example.org/both" in partial["content"]
    assert "Alice" not in partial["content"] and "Bob" not in partial["content"]


async def test_pdf_form_links_use_page_coordinates_once(tmp_path: Path) -> None:
    from reportlab.pdfgen.canvas import Canvas

    path = tmp_path / "forms.pdf"
    canvas = Canvas(str(path), pagesize=(612, 792))
    canvas.beginForm("label")
    canvas.drawString(40, 100, "Alice")
    canvas.endForm()
    canvas.beginForm("group")
    canvas.translate(30, 20)
    canvas.doForm("label")
    canvas.endForm()
    canvas.drawString(40, 100, "Bob")
    canvas.translate(300, 200)
    canvas.scale(2, 2)
    canvas.doForm("group")
    # Bob is at Alice's local origin. The group's origin contains no text.
    for x, y, target in [(40, 100, "direct"), (440, 440, "nested"), (300, 200, "empty")]:
        canvas.linkURL(f"https://example.org/{target}", (x - 5, y - 5, x + 100, y + 15))
    canvas.save()

    hits = (await read(tmp_path, {"path": path.name, "pattern": "example.org"}))["data"]
    links = {line.rsplit("/", 1)[-1]: line for line in hits["content"].splitlines()}
    assert "Bob" in links["direct"] and "Alice" in links["nested"]
    assert "Alice" not in links["empty"] and hits["search_complete"] is False


async def test_pdf_navigation_labels_keep_physical_positions(tmp_path: Path) -> None:
    from pypdf import PdfReader, PdfWriter
    from pypdf.constants import PageLabelStyle
    from pypdf.generic import ArrayObject, DictionaryObject, NameObject

    path = tmp_path / "navigation.pdf"
    writer = PdfWriter()
    for name in ("Monday", "North", "South", "East", "West"):
        writer.add_page(PdfReader(BytesIO(pdf_bytes([name]))).pages[0])
    # pypdf types the style as the constants class but accepts its string values.
    writer.set_page_label(1, 2, cast(PageLabelStyle, PageLabelStyle.UPPERCASE_ROMAN), start=9)
    writer.set_page_label(3, 3, cast(PageLabelStyle, PageLabelStyle.DECIMAL), prefix="Annex-")
    writer.set_page_label(4, 4, prefix="Tuesday")
    with path.open("wb") as output:
        writer.write(output)
    full = content(await read(tmp_path, {"path": path.name}))
    assert "# Page 1\nMonday" in full
    assert '# Page 2 [label: "IX"]\nNorth' in full and '# Page 3 [label: "X"]\nSouth' in full
    query = {"path": path.name, "pattern": "Annex-1|Tuesday"}
    hits = content(await read(tmp_path, query))
    assert '# Page 4 [label: "Annex-1"]' in hits and '# Page 5 [label: "Tuesday"]' in hits
    # A self-referencing indirect object fails inside the library's lazy lookup.
    child = writer._add_object(NameObject("/BrokenLabels"))
    writer.root_object[NameObject("/PageLabels")] = DictionaryObject(
        {NameObject("/Kids"): ArrayObject([child])}
    )
    raw = BytesIO()
    writer.write(raw)
    broken = f"{child.idnum} 0 R".encode().ljust(len(b"/BrokenLabels"))
    path.write_bytes(raw.getvalue().replace(b"/BrokenLabels", broken))
    partial = (await read(tmp_path, query))["data"]
    assert partial["search_complete"] is False and partial["note"]
    assert "North" in (await read(tmp_path, {"path": path.name}))["data"]["content"]

    writer = PdfWriter(clone_from=BytesIO(pdf_bytes([])))
    writer.set_page_label(0, 0, prefix="Tuesday")
    with path.open("wb") as output:
        writer.write(output)
    partial = (await read(tmp_path, query))["data"]
    assert "Tuesday" in partial["content"] and partial["search_complete"] is False


async def test_pdf_bookmark_hits_keep_their_path_and_physical_target(tmp_path: Path) -> None:
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import DictionaryObject, NameObject

    path = tmp_path / "routes.pdf"
    writer = PdfWriter()
    literal = '[PDF bookmark, page 1] "Standard"'
    for lines in (["North", literal], ["South"]):
        writer.add_page(PdfReader(BytesIO(pdf_bytes(lines))).pages[0])
    writer.add_outline_item("Standard", 0)
    group = writer.add_outline_item("Routes", None)
    writer.add_outline_item("Early pickup", 1, parent=group)
    writer.add_outline_item("Express", 1, parent=group)
    with path.open("wb") as stream:
        writer.write(stream)
    full = content(await read(tmp_path, {"path": path.name}))
    ctx = replace(make_context(tmp_path), programmatic=True)
    hits = content(await read(tmp_path, {"path": path.name, "pattern": "Standard"}, context=ctx))
    assert hits.splitlines() == ["\\" + literal, literal]
    for title in ("Early pickup", "Express"):
        hit = content(await read(tmp_path, {"path": path.name, "pattern": title}))
        expected = f'[PDF bookmark, page 2] "Routes" > "{title}"'
        assert expected in hit and expected in full

    broken = writer.add_outline_item("Unknown", None)
    cast(DictionaryObject, broken.get_object())[NameObject("/Dest")] = NameObject("/Missing")
    with path.open("wb") as stream:
        writer.write(stream)
    partial = (await read(tmp_path, {"path": path.name, "pattern": "Unknown"}))["data"]
    assert partial["search_complete"] is False and partial["note"]
    assert '[PDF bookmark] "Unknown"' in partial["content"]


async def test_pdf_optional_content_qualifies_searches_without_losing_text(tmp_path: Path) -> None:
    from pypdf import PdfWriter
    from pypdf.generic import ArrayObject, DictionaryObject, NameObject, TextStringObject

    path = tmp_path / "layers.pdf"
    writer = PdfWriter(clone_from=BytesIO(pdf_bytes(["North"])))
    page = writer.pages[0]
    layer = writer._add_object(
        DictionaryObject(
            {NameObject("/Type"): NameObject("/OCG"), NameObject("/Name"): TextStringObject("Alt")}
        )
    )
    writer.root_object[NameObject("/OCProperties")] = DictionaryObject(
        {
            NameObject("/OCGs"): ArrayObject([layer]),
            NameObject("/D"): DictionaryObject({NameObject("/OFF"): ArrayObject([layer])}),
        }
    )
    resources = cast(DictionaryObject, page["/Resources"])
    resources[NameObject("/Properties")] = DictionaryObject({NameObject("/Alt"): layer})
    stream = page.get_contents()
    assert stream is not None
    stream.set_data(stream.get_data() + b" /OC /Alt BDC BT /F1 12 Tf 60 60 Td (South) Tj ET EMC")
    page.replace_contents(stream)
    with path.open("wb") as output:
        writer.write(output)
    full = (await read(tmp_path, {"path": path.name}))["data"]
    assert full["note"] and "North" in full["content"] and "South" in full["content"]
    hits = (await read(tmp_path, {"path": path.name, "pattern": "South"}))["data"]
    assert hits["search_complete"] is False and hits["note"] == full["note"]
    assert any(line.endswith("South") for line in hits["content"].splitlines())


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

    def notes(author: str) -> bytes:
        stream = BytesIO(data.getvalue())
        with ZipFile(stream, "a") as archive:
            archive.writestr(
                "xl/comments/notes.xml",
                '<comments xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                "<authors><author>Mara</author><author>Enno</author></authors>"
                '<commentList><comment ref="B2" authorId="1"><text><t>Done</t></text></comment>'
                f'<comment ref="A7" authorId="{author}"><text><r><t>Call </t></r>'
                "<r><t>first&#10;then go</t></r></text></comment></commentList></comments>",
            )
        return stream.getvalue()

    path.write_bytes(notes("7"))
    partial = (await read(tmp_path, query, context=ctx))["data"]
    assert partial["search_complete"] is False and "People!A7" in partial["note"]
    assert "Call first" in partial["content"]
    assert "Mara" not in partial["content"] and "Enno" not in partial["content"]
    path.write_bytes(notes("0"))
    full = (await read(tmp_path, {"path": path.name}, context=ctx))["data"]
    assert "note" not in full and '[Cell note: People!B2, author: "Enno"] Done' in full["content"]
    assert full["content"].count("Call first") == 1 and "Bob\t42" in full["content"]
    hits = content(await read(tmp_path, {"path": path.name, "pattern": "Mara"}, context=ctx))
    assert r'[veryHidden sheet] [Cell note: People!A7, author: "Mara"] Call first\nthen go' in hits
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


@pytest.mark.parametrize("programmatic", [False, True])
async def test_word_notes_keep_their_anchors_and_ignore_unreferenced_text(
    tmp_path: Path, programmatic: bool
) -> None:
    path = tmp_path / "review.docx"
    ctx = replace(make_context(tmp_path), programmatic=programmatic)
    word = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    base = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package = "http://schemas.openxmlformats.org/package/2006/relationships"
    body = "".join(
        f'<w:p><w:r><w:t>Gate </w:t></w:r><w:commentRangeStart w:id="{key}"/>'
        f'<w:r><w:t>{gate}</w:t></w:r><w:commentRangeEnd w:id="{key}"/>'
        f'<w:r><w:commentReference w:id="{key}"/></w:r></w:p>'
        for key, gate in (("2", "West"), ("1", "North"))
    )
    body += '<w:p><w:r><w:t>Entry</w:t><w:footnoteReference w:id="1"/></w:r></w:p>'
    body += (
        "<w:p><w:r><w:t>[Word comment omitted]</w:t><w:br/>"
        "<w:t>[Footnote omitted]</w:t></w:r></w:p>"
    )
    data = BytesIO(docx_bytes(body))
    with ZipFile(data, "a") as archive:
        archive.writestr(
            "word/_rels/document.xml.rels",
            f'<Relationships xmlns="{package}">'
            f'<Relationship Id="a" Type="{base}/comments" Target="review.xml"/>'
            f'<Relationship Id="s" Type="{base}/styles" Target="styles.xml"/>'
            f'<Relationship Id="b" Type="{base}/footnotes" Target="notes.xml"/></Relationships>',
        )
        archive.writestr(
            "word/notes.xml",
            f'<w:footnotes xmlns:w="{word}"><w:footnote w:id="1">'
            "<w:p><w:r><w:t>Bring ID</w:t></w:r></w:p></w:footnote></w:footnotes>",
        )
    path.write_bytes(data.getvalue())
    query = {"path": path.name, "pattern": "Call"}
    partial = (await read(tmp_path, query, context=ctx))["data"]
    assert partial["search_complete"] is False and partial["note"]
    with ZipFile(data, "a") as archive:
        archive.writestr(
            "word/review.xml",
            f'<w:comments xmlns:w="{word}">'
            '<w:comment w:id="1" w:author="Mara"><w:p><w:pPr><w:pStyle w:val="Review"/></w:pPr>'
            "<w:r><w:t>Call first</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>Ask for Bob</w:t></w:r></w:p></w:comment>"
            '<w:comment w:id="2" w:author="Enno">'
            "<w:p><w:r><w:t>Proceed</w:t></w:r></w:p></w:comment>"
            '<w:comment w:id="3"><w:p><w:r><w:t>Unused</w:t></w:r></w:p></w:comment></w:comments>',
        )
    damaged = BytesIO(data.getvalue())
    with ZipFile(damaged, "a") as archive:
        archive.writestr("word/styles.xml", "<broken")
    path.write_bytes(damaged.getvalue())
    partial = (await read(tmp_path, query, context=ctx))["data"]
    assert partial["search_complete"] is False and "Call first" in partial["content"]
    with ZipFile(data, "a") as archive:
        archive.writestr(
            "word/styles.xml",
            f'<w:styles xmlns:w="{word}"><w:style w:styleId="Review"/></w:styles>',
        )
    path.write_bytes(data.getvalue())
    full = content(await read(tmp_path, {"path": path.name}, context=ctx))
    assert "Unused" not in full and "Gate West" in full and "Gate North" in full
    assert r"\[Word comment omitted]" in full and r"\[Footnote omitted]" in full
    query["pattern"] = "Call|Ask|Proceed|Bring"
    hits = content(await read(tmp_path, query, context=ctx))
    for line in (
        '[Word comment on "West" (paragraph 1), author: "Enno"] Proceed',
        '[Word comment on "North" (paragraph 2), author: "Mara"] Call first',
        '[Word comment on "North" (paragraph 2), author: "Mara"] Ask for Bob',
        '[Footnote at paragraph 3 after "Entry"] Bring ID',
    ):
        assert line in hits and line in full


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
            run = f"<w:r><w:t>{text}</w:t></w:r>"
            if key == "a" and broken:
                run = f'<w:hyperlink xmlns:r="{base}" r:id="L">{run}</w:hyperlink>'
                archive.writestr("_rels/a.xml.rels", "<broken")
            if key != "c" or not broken:
                archive.writestr(
                    f"{key}.xml",
                    f'<w:{tag} xmlns:w="{word}"><w:p>{run}</w:p></w:{tag}>',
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
    partial = (await read(tmp_path, {"path": path.name, "pattern": "Body|Minutes"}, context=ctx))[
        "data"
    ]
    assert partial["search_complete"] is False and "Body" in partial["content"]
    assert "Minutes" in partial["content"]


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
async def test_word_marks_direct_strikes_and_saved_checkboxes(
    tmp_path: Path, programmatic: bool
) -> None:
    path = tmp_path / "plan.docx"
    ctx = replace(make_context(tmp_path), programmatic=programmatic)

    def field(state: str) -> str:
        return (
            '<w:r><w:fldChar w:fldCharType="begin"><w:ffData><w:checkBox>'
            f'<w:default w:val="1"/>{state}</w:checkBox></w:ffData></w:fldChar></w:r>'
            "<w:r><w:instrText>FORMCHECKBOX</w:instrText></w:r>"
            '<w:r><w:fldChar w:fldCharType="separate"/><w:t>stale</w:t></w:r>'
            '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        )

    for strict, strike in ((True, "strike"), (False, "dstrike")):
        body = (
            "<w:p>" + field("<w:checked/>") + "<w:r><w:rPr>"
            f'<w:{strike} w:val="0"/></w:rPr><w:t> North</w:t></w:r></w:p>'
            "<w:p>" + field('<w:checked w:val="off"/>') + "<w:r><w:rPr>"
            f"<w:{strike}/></w:rPr><w:t>Sou</w:t></w:r>"
            f"<w:r><w:rPr><w:{strike}/><w:b/></w:rPr><w:t>th</w:t></w:r></w:p>"
        )
        path.write_bytes(docx_bytes(body, strict=strict))
        for args in ({"path": path.name}, {"path": path.name, "pattern": "North|South"}):
            text = content(await read(tmp_path, args, context=ctx))
            assert "[x] North" in text and "[ ][struck out: South]" in text
            assert "stale" not in text
    path.write_bytes(docx_bytes("<w:p>" + field("") + "<w:r><w:t>West</w:t></w:r></w:p>"))
    partial = (await read(tmp_path, {"path": path.name, "pattern": "West"}, context=ctx))["data"]
    assert "[checkbox state unknown]West" in partial["content"]
    assert partial["search_complete"] is False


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
