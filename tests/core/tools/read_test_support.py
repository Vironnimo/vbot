"""Shared fakes, dispatch helpers, and document builders for the read Tool tests."""

from __future__ import annotations

import json
import zlib
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZIP_LZMA, ZipFile

from core.attachments import AttachmentTooLargeError
from core.model_tasks import SpeechTranscriptionResult
from core.permissions import PermissionBoundary
from core.tools import (
    READ_TOOL_NAME,
    ChangeTracker,
    FileReadState,
    ToolContext,
    ToolRegistry,
    is_tool_result_envelope,
    register_read_tool,
)
from core.tools.model_names import SHELL_MODEL_NAME

SPEECH_LIMIT = 20_971_520


@dataclass(frozen=True)
class _Record:
    id: str
    filename: str
    media_type: str


class FakeAttachmentStore:
    """Records ``store()`` calls and enforces a size limit like the real store."""

    def __init__(self, *, max_size_bytes: int = 20_971_520) -> None:
        self.max_size_bytes = max_size_bytes
        self.stored: list[tuple[str, bytes]] = []

    def ensure_within_limit(self, reported_size_bytes: int | None) -> None:
        if reported_size_bytes is not None and reported_size_bytes > self.max_size_bytes:
            raise AttachmentTooLargeError(
                f"Attachment size {reported_size_bytes} exceeds limit {self.max_size_bytes}"
            )

    def store(self, filename: str, data: bytes) -> _Record:
        self.stored.append((filename, data))
        return _Record(id="att-123", filename=filename, media_type="image/png")


class FakeSpeech:
    """Returns a fixed transcription; optionally raises a ``SpeechError``."""

    def __init__(self, *, text: str = "transcribed words", error: Exception | None = None) -> None:
        self._text = text
        self._error = error
        self.calls: list[tuple[bytes, str, str]] = []

    async def transcribe(
        self, audio: bytes, *, filename: str, media_type: str
    ) -> SpeechTranscriptionResult:
        self.calls.append((audio, filename, media_type))
        if self._error is not None:
            raise self._error
        return SpeechTranscriptionResult(text=self._text)


def make_context(
    workspace: Path,
    tool_name: str = READ_TOOL_NAME,
    *,
    cwd: Path | None = None,
    change_tracker: ChangeTracker | None = None,
) -> ToolContext:
    return ToolContext(
        agent_id="agent-1",
        session_id="session-1",
        session_generation_id="session-1",
        run_id="run-1",
        tool_call_id="call-1",
        tool_name=tool_name,
        tool_call_index=0,
        workspace=workspace,
        vbot_root=workspace.parent,
        data_root=workspace.parent / "data",
        cwd=cwd,
        change_tracker=change_tracker,
        permissions=PermissionBoundary.UNRESTRICTED,
    )


def read_registry(
    *,
    store: Any = None,
    speech: Any = None,
    file_state: FileReadState | None = None,
    speech_max_size_bytes: int = SPEECH_LIMIT,
) -> ToolRegistry:
    registry = ToolRegistry()
    register_read_tool(
        registry,
        attachment_store=store or FakeAttachmentStore(),
        speech_service=speech or FakeSpeech(),
        file_state=file_state or FileReadState(),
        speech_max_size_bytes=speech_max_size_bytes,
    )
    return registry


async def read(
    root: Path,
    arguments: dict[str, Any],
    *,
    context: ToolContext | None = None,
    **services: Any,
) -> dict[str, Any]:
    """Dispatch one read call as Chat does: normalizer, contract, then handler."""
    result = await read_registry(**services).dispatch(context or make_context(root), arguments)
    assert is_tool_result_envelope(result) is True
    assert result["artifacts"] == []
    return result


def content(result: dict[str, Any]) -> str:
    assert result["ok"] is True, result
    assert result["error"] is None
    assert {"content"} <= set(result["data"]) <= {"content", "next_offset"}
    return str(result["data"]["content"])


def failure(result: dict[str, Any], code: str) -> str:
    assert result["ok"] is False, result
    assert result["data"] is None
    assert result["error"]["code"] == code
    assert result["error"]["message"]
    return str(result["error"]["message"])


def binary_notice(label: str, *, shell: bool = True) -> str:
    inspect = f" A {SHELL_MODEL_NAME} command for this file type can inspect it." if shell else ""
    return f"[{label} is a binary file, so it is not shown as text.{inspect}]"


def docx_bytes(
    body_xml: str,
    *,
    wrap_body: bool = True,
    strict: bool = False,
    main_part: str = "word/document.xml",
    target: str | None = None,
    numbering: str = "",
    styles: str = "",
) -> bytes:
    namespace = (
        "http://purl.oclc.org/ooxml/wordprocessingml/main"
        if strict
        else "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    )
    buffer = BytesIO()
    relationships = "http://schemas.openxmlformats.org/package/2006/relationships"
    base = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
        content = f"<w:body>{body_xml}</w:body>" if wrap_body else body_xml
        archive.writestr(
            main_part,
            f'<w:document xmlns:w="{namespace}">{content}</w:document>',
        )
        if target or main_part != "word/document.xml":
            archive.writestr(
                "_rels/.rels",
                f'<Relationships xmlns="{relationships}"><Relationship Id="rId1" '
                f'Type="{base}/officeDocument" Target="{target or main_part}"/></Relationships>',
            )
        if numbering:
            folder, name = main_part.rsplit("/", 1)
            archive.writestr(
                f"{folder}/_rels/{name}.rels",
                f'<Relationships xmlns="{relationships}"><Relationship Id="rId1" '
                f'Type="{base}/numbering" Target="positions.xml"/><Relationship Id="rId2" '
                f'Type="{base}/styles" Target="styles.xml"/></Relationships>',
            )
            archive.writestr(
                f"{folder}/positions.xml",
                f'<w:numbering xmlns:w="{namespace}">{numbering}</w:numbering>',
            )
            if styles:
                archive.writestr(
                    f"{folder}/styles.xml",
                    f'<w:styles xmlns:w="{namespace}">{styles}</w:styles>',
                )
    return buffer.getvalue()


def unreadable_docx(*, encrypted: bool = False, compression: int = 99) -> bytes:
    """A ZIP member flagged as encrypted or with an unusable compression method."""
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        # A version and five-byte properties length, followed by invalid LZMA properties.
        body = b"\x09\x04\x05\x00" + b"\xff" * 13 if compression == ZIP_LZMA else b"<document/>"
        archive.writestr("word/document.xml", body)
    data = bytearray(buffer.getvalue())
    # File flags and compression follow the version in both ZIP headers.
    offset, value = (6, 1) if encrypted else (8, compression)
    data[offset] = data[data.index(b"PK\x01\x02") + offset + 2] = value
    return bytes(data)


def xlsx_bytes(
    *,
    worksheet_target: str | None = "worksheets/sheet1.xml",
    worksheet_mode: str = "Internal",
    extra_rows: str = "",
    sheet_state: str = "visible",
    columns: str = "",
    sheet_metadata: str = "",
    missing_sheet: bool = False,
    defined_names: str = "",
) -> bytes:
    """A one-sheet workbook; ``worksheet_target=None`` omits the workbook parts."""
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr(
            "xl/sharedStrings.xml",
            f'<sst xmlns="{main}"><si><t>Name</t><rPh sb="0" eb="4"><t>ネーム</t></rPh></si>'
            "<si><t>Age</t></si></sst>",
        )
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            f'<worksheet xmlns="{main}">{columns}<sheetData>'
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
            '<row r="2"><c r="A2" t="str"><v>Bob</v></c><c r="B2"><v>42</v></c>'
            '<c r="C2"><f>1+2</f></c><c r="IW2"><v>9</v></c></row>'
            f"{extra_rows}</sheetData>{sheet_metadata}</worksheet>",
        )
        if worksheet_target is not None:
            missing = '<sheet name="South" sheetId="2" r:id="rId2"/>' if missing_sheet else ""
            archive.writestr(
                "xl/workbook.xml",
                f'<workbook xmlns="{main}" xmlns:r="http://schemas.openxmlformats.org/'
                'officeDocument/2006/relationships"><sheets>'
                f'<sheet name="People" sheetId="1" r:id="rId1" state="{sheet_state}"/>'
                f"{missing}</sheets>{defined_names}</workbook>",
            )
            archive.writestr(
                "xl/_rels/workbook.xml.rels",
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
                f'relationships"><Relationship Id="rId1" Target="{worksheet_target}" '
                f'TargetMode="{worksheet_mode}"/>'
                '<Relationship Id="rId2" Target="worksheets/sheet2.xml"/>'
                "</Relationships>",
            )
    return buffer.getvalue()


def ipynb_bytes() -> bytes:
    notebook = {
        "cells": [
            {"cell_type": "markdown", "source": ["# Title\n", "intro"]},
            {
                "cell_type": "code",
                "source": "print('hi')",
                "outputs": [
                    {"output_type": "stream", "name": "stdout", "text": ["saved", " text"]},
                    {
                        "output_type": "execute_result",
                        "data": {
                            "text/plain": "value42",
                            "text/markdown": "**value42**",
                            "image/png": "ignored",
                        },
                    },
                    {"output_type": "display_data", "data": {"text/markdown": ["**East**"]}},
                    {"output_type": "execute_result", "data": {"application/json": {"ok": False}}},
                    {
                        "output_type": "error",
                        "ename": "ValueError",
                        "evalue": "\x1b[31mProbeSouth\x1b[0m",
                        "traceback": [
                            "line 1",
                            "\x1b[0;31mValueError\x1b[0m: \x1b[31mProbeSouth\x1b[0m\n",
                        ],
                    },
                    {
                        "output_type": "error",
                        "ename": "MeterError",
                        "evalue": "ProbeWest",
                        "traceback": ["frame 27"],
                    },
                    {
                        "output_type": "error",
                        "ename": "OSError",
                        "evalue": "ProbeFallback",
                        "traceback": [],
                    },
                ],
            },
        ]
    }
    return json.dumps(notebook).encode("utf-8")


def pdf_bytes(lines: list[str], *, compressed: bool = False, form: bool = False) -> bytes:
    """A minimal single-page PDF drawing ``lines``; no lines means no text layer.

    Cross-reference offsets come from the real byte layout so pypdf reads the file
    directly. ``compressed`` Flate-encodes the page content stream.
    """
    operators = b"BT /F1 24 Tf 72 720 Td "
    for line in lines:
        operators += b"(" + line.encode("latin-1") + b") Tj 0 -28 Td "
    operators += b"ET"
    stream = b"<< /Length %d >>\nstream\n%s\nendstream" % (len(operators), operators)
    if compressed:
        packed = zlib.compress(operators)
        stream = b"<< /Length %d /Filter /FlateDecode >>\nstream\n%s\nendstream" % (
            len(packed),
            packed,
        )
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        stream,
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    if form:
        fields = b"[8 0 R 9 0 R 10 0 R 11 0 R 12 0 R 14 0 R]"
        objects[0] = objects[0][:-2] + b"/AcroForm << /Fields " + fields + b" >> >>"
        objects[2] = objects[2][:-2] + b"/Annots [7 0 R 8 0 R 9 0 R 10 0 R 13 0 R 14 0 R] >>"
        widget = b"<< /Subtype /Widget /Rect [72 600 172 620] "
        objects.extend(
            [
                b"<< /FT /Tx /T (Amount) /V (27 EURO) /Parent 11 0 R /Kids [7 0 R] >>",
                widget + b"/Parent 6 0 R /F 4 >>",
                widget + b"/FT /Tx /T (Hidden) /V (28 EURO) /F 2 >>",
                widget + b"/FT /Tx /T (Password) /V (secret) /Ff 8192 >>",
                widget + b"/FT /Tx /T (Blank) /V () >>",
                b"<< /T (East) /Kids [6 0 R] >>",
                b"<< /T (West) /Kids [13 0 R] >>",
                widget + b"/FT /Tx /T (Amount) /V (13 EURO) /Parent 12 0 R >>",
                widget + b"/FT /Tx /T (Total) /V (40 EURO) >>",
            ]
        )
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
