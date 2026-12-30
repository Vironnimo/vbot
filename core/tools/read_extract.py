"""Text extraction for documents read by the ``read`` and ``web_fetch`` tools.

Renders PDF / ``.docx`` / ``.xlsx`` / ``.ipynb`` bytes as readable plain text so
the read tool shows their content instead of a binary notice (or raw JSON for a
notebook) and web_fetch returns text instead of a binary notice. Office and
notebook rendering uses only the standard library (``zipfile`` + ``xml.etree`` +
``json``); PDF text extraction uses ``pypdf`` (pure Python, no native code).

Both callers hand in the bytes they already hold, so this module never touches
disk — detection keys off the sniffed media type (reliable for a fetched URL
with no usable extension) with the filename extension as a fallback.
"""

from __future__ import annotations

import json
import posixpath
import re
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from string import ascii_letters
from threading import RLock
from typing import TYPE_CHECKING
from xml.etree import ElementTree

from core.utils.surrogates import replace_lone_surrogates

if TYPE_CHECKING:
    from zipfile import ZipFile

    from pypdf import PageObject
    from pypdf.generic import DictionaryObject

# Human label per document kind, used in the extraction header the callers build.
_DOCUMENT_LABELS = {
    "pdf": "PDF document",
    "docx": "Word document",
    "xlsx": "Excel spreadsheet",
    "ipynb": "Jupyter notebook",
}

# Sniffed media types that unambiguously identify a kind from magic bytes alone,
# so a fetched URL without a usable extension is still recognized. ``.ipynb`` has
# no distinct sniffed type (it decodes as text/JSON), so it is extension-only.
_MEDIA_TYPE_KINDS = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
}

_EXTENSION_KINDS = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".xlsx": "xlsx",
    ".ipynb": "ipynb",
}

# Far-right spreadsheet cells are rendered with their address rather than
# padding up to the last column with tabs.
_MAX_COLUMNS = 256
_LAST_XLSX_COLUMN = 16_384  # XFD, including columns rendered as sparse cells.
_MAX_DOCUMENT_EXTRACTED_BYTES = 128 * 1024 * 1024
_MAX_DOCUMENT_EXTRACTED_SIZE_LABEL = "128 MB"
_PDF_DECOMPRESSION_LOCK = RLock()

_OFFICE_RELATIONSHIPS = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "http://purl.oclc.org/ooxml/officeDocument/relationships",
)
_RELATIONSHIPS_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


_BINARY_DETECTION_BYTES = 8192


def _looks_binary(raw: bytes) -> bool:
    """Return whether the leading bytes contain a NUL, marking the file binary.

    Checked only after media routing, so image/audio/video files (which contain
    NUL bytes) are still handled by their own branches. A NUL is the reliable
    text/binary signal: text has none, binaries almost always do — including
    files that decode as valid UTF-8 but are really data.
    """
    return b"\x00" in raw[:_BINARY_DETECTION_BYTES]


class ExtractionError(Exception):
    """Raised when an extractable document is malformed and cannot be rendered.

    ``cause`` says in plain words what is wrong with the file, for the Agent;
    the message keeps the library's detail for logs.
    """

    def __init__(self, message: str, *, cause: str = "its content cannot be parsed") -> None:
        super().__init__(message)
        self.cause = cause


class ExtractionLimitExceededError(ExtractionError):
    """Raised when document processing would exceed its decompression budget."""


class DocumentOpenError(ExtractionError):
    """A file can be unreadable without being damaged."""


class DocumentPasswordError(DocumentOpenError):
    """Raised when a document opens only with a password."""

    def __init__(self, message: str) -> None:
        super().__init__(message, cause="it is protected by a password")


class _ExtractionBudget:
    """Track the total uncompressed document data admitted to an extractor."""

    def __init__(self) -> None:
        self.remaining = _MAX_DOCUMENT_EXTRACTED_BYTES

    def consume(self, size: int) -> None:
        if size > self.remaining:
            raise ExtractionLimitExceededError(
                f"document exceeds the {_MAX_DOCUMENT_EXTRACTED_SIZE_LABEL} extraction limit"
            )
        self.remaining -= size


def detect_extractable_document(filename: str, media_type: str) -> str | None:
    """Return the document kind for a file, or ``None`` when it is not extractable.

    A kind is recognized from the sniffed ``media_type`` first (reliable even for
    a fetched URL whose path has no usable extension) and from the filename
    extension second (covers ``.ipynb``, which has no distinct sniffed type, and
    any file whose bytes were not sniffed into a known document type).
    """
    kind = _MEDIA_TYPE_KINDS.get(media_type)
    if kind is not None:
        return kind
    return _EXTENSION_KINDS.get(Path(filename).suffix.lower())


def document_label(kind: str) -> str:
    """Return a human label for a document kind (for the extraction header)."""
    return _DOCUMENT_LABELS.get(kind, "document")


def identifies_document(media_type: str) -> bool:
    """Whether the sniffed bytes alone name an extractable document kind."""
    return media_type in _MEDIA_TYPE_KINDS


def unreadable_document_problem(kind: str, error: ExtractionError, size: int) -> str:
    """Say, for the Agent, why a document's text cannot be extracted.

    The size and the cause are the evidence Agents otherwise gather themselves
    (a hex dump, a search for the end marker) before telling the user.
    """
    document = f"The {document_label(kind)} ({_size_label(size)})"
    if isinstance(error, DocumentOpenError):
        return f"{document} cannot be opened: {error.cause}."
    return f"{document} is damaged: {error.cause}."


def _size_label(size: int) -> str:
    if size < 1024:
        return f"{size} bytes"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _pdf_damage(data: bytes) -> str:
    """Name what is visibly wrong with a PDF that pypdf could not parse."""
    if not data.lstrip().startswith(b"%PDF-"):
        return "it does not start with a PDF header"
    if b"%%EOF" not in data[-2048:]:
        return "it ends without its end-of-file marker, so it is probably cut off"
    return "its internal structure is broken"


def _archive_damage(data: bytes) -> str:
    """Name what is wrong with an Office file that does not open as a ZIP package."""
    if data.startswith(b"\xd0\xcf\x11\xe0"):
        # Encrypted Office files and legacy .doc/.xls share this container.
        return "it is a password-protected or legacy-format Office file, not a ZIP package"
    return "it is not a complete ZIP package, as Office files are"


def ensure_document_input_size(size_bytes: int) -> int:
    """Reject a document whose compressed/raw input already exceeds the budget."""
    if size_bytes > _MAX_DOCUMENT_EXTRACTED_BYTES:
        raise ExtractionLimitExceededError(
            f"document exceeds the {_MAX_DOCUMENT_EXTRACTED_SIZE_LABEL} extraction limit"
        )
    return _MAX_DOCUMENT_EXTRACTED_BYTES


@dataclass(frozen=True)
class ExtractedDocument:
    """Keep extraction problems separate from the searchable document text."""

    text: str
    warning: str = ""


def extract_document_text(data: bytes, kind: str) -> ExtractedDocument:
    """Render document bytes as plain text.

    ``kind`` is one that ``detect_extractable_document`` returned for the file.
    """
    budget = _ExtractionBudget()
    if kind == "pdf":
        budget.consume(len(data))
        return _extract_pdf(data, budget)
    if kind == "ipynb":
        budget.consume(len(data))
        return _extract_ipynb(data)
    from zipfile import BadZipFile, ZipFile

    try:
        archive = ZipFile(BytesIO(data))
    except NotImplementedError as error:
        raise DocumentOpenError(
            f"cannot open archive: {error}", cause="it uses an unsupported ZIP version"
        ) from error
    except (BadZipFile, OSError, UnicodeDecodeError) as error:
        raise ExtractionError(
            f"cannot open archive: {error}", cause=_archive_damage(data)
        ) from error
    with archive:
        if kind == "docx":
            return _word_document(archive, budget)
        return _extract_xlsx(archive, budget)


def _labeled_text(text: str, prefix: str, output: _ExtractionBudget) -> str:
    """Keep a source label on isolated hits, charging it before expanding breaks."""
    if not prefix:
        output.consume(len(text.encode("utf-8")))
        return text
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    output.consume(len(text.encode("utf-8")) + len(prefix.encode("utf-8")) * (1 + text.count("\n")))
    return prefix + text.replace("\n", "\n" + prefix)


def _extract_pdf(data: bytes, budget: _ExtractionBudget) -> ExtractedDocument:
    """Render a PDF's text layer, page-delimited by ``# Page N`` headers.

    A scanned (image-only) PDF has no text layer, so every page extracts empty;
    that returns ``""`` and the caller surfaces an explicit "no extractable text"
    note rather than a wall of bare page headers. A malformed PDF raises
    ``ExtractionError``, a password-locked one ``DocumentPasswordError``.
    The broad ``except`` is deliberate: pypdf raises a wide, undocumented range on
    a malformed file (and page access is lazy), and a bad document must never take
    the run down — it is converted to a domain error, never swallowed.
    """
    import pypdf.filters as pypdf_filters
    from pypdf import PdfReader

    # pypdf's Flate decoder normally materializes a whole stream at once. Replace
    # it only while this synchronous extraction runs, guarded process-wide because
    # the decoder is a dependency-module global. The lock keeps concurrent callers
    # from observing a partially restored decoder.
    with _PDF_DECOMPRESSION_LOCK:
        original_decompress = pypdf_filters.decompress
        pypdf_filters.decompress = lambda data: _bounded_pdf_decompress(data, budget)
        try:
            reader = PdfReader(BytesIO(data))
            # A PDF is often encrypted with an empty owner password purely to set
            # permissions; that still opens for reading. A real password fails.
            if reader.is_encrypted and not reader.decrypt(""):
                raise DocumentPasswordError("the PDF requires a password")
            # Many widgets can reference the same inherited field value.
            output = _ExtractionBudget()
            page_texts = []
            cropped = _Unreadable()
            uncertain_annotations = _Unreadable()
            for index, page in enumerate(reader.pages, 1):
                text, uncertain = _pdf_page_text(page, output)
                # pypdf reports text runs, not reliable glyph bounds. Filtering by
                # the run origin would drop text crossing the edge of a crop.
                if text and "/CropBox" in page and page.cropbox != page.mediabox:
                    cropped.add(f"page {index}")
                if uncertain:
                    uncertain_annotations.add(f"page {index}")
                page_texts.append(text)
        except ExtractionError:
            raise
        except Exception as error:
            raise ExtractionError(f"cannot read PDF: {error}", cause=_pdf_damage(data)) from error
        finally:
            pypdf_filters.decompress = original_decompress

    warning = []
    if cropped.count:
        warning.append(
            f"PDF page crops were not applied ({cropped.summary()}). "
            "A match can be outside the visible page. Check the displayed page."
        )
    if uncertain_annotations.count:
        warning.append(
            f"Check free-text annotations in the PDF ({uncertain_annotations.summary()}). "
            "Their displayed text can differ from or be missing in this extraction."
        )
    body = ""
    if any(page_texts):
        body = "\n\n".join(f"# Page {i}\n{text}" for i, text in enumerate(page_texts, 1))
    return ExtractedDocument(body, " ".join(warning))


def _pdf_page_text(page: PageObject, output: _ExtractionBudget) -> tuple[str, bool]:
    """Read page text and annotations, flagging unverified free-text appearances."""
    from pypdf.constants import AnnotationFlag, FieldDictionaryAttributes
    from pypdf.generic import DictionaryObject

    hidden = AnnotationFlag.INVISIBLE | AnnotationFlag.HIDDEN | AnnotationFlag.NO_VIEW
    uncertain = False
    parts = []
    text = (page.extract_text() or "").strip()
    if text:
        output.consume(len(text.encode("utf-8")))
        parts.append(text)
    for reference in page.annotations or ():
        annotation = reference.get_object()
        if not isinstance(annotation, DictionaryObject) or "/Subtype" not in annotation:
            continue
        subtype = annotation["/Subtype"]
        if "/F" in annotation:
            flags = annotation["/F"]  # __getitem__ resolves indirect values.
            if not isinstance(flags, int):
                uncertain |= subtype == "/FreeText"
                continue
            if flags & hidden:
                continue
        if subtype == "/FreeText":
            # An explicit appearance can override the annotation's opacity.
            if "/AP" not in annotation and "/CA" in annotation and annotation["/CA"] == 0:
                continue
            if "/Contents" not in annotation:
                uncertain = True
                continue
            contents = annotation["/Contents"]
            if not isinstance(contents, str) or not contents.strip():
                uncertain = True
                continue
            # Rich content or a separate appearance can supersede the plain text.
            uncertain |= "/RC" in annotation or "/AP" in annotation or "/Rect" not in annotation
            output.consume(1)
            parts.append(_labeled_text(contents, "[PDF annotation] ", output))
            continue
        if subtype != "/Widget" or annotation.get_inherited("/FT") != "/Tx":
            continue
        field_flags = annotation.get_inherited("/Ff", 0)
        if (
            not isinstance(field_flags, int)
            or field_flags & FieldDictionaryAttributes.FfBits.Password
        ):
            continue
        value = annotation.get_inherited("/V")
        if not isinstance(value, str) or not value.strip():
            continue
        name = _pdf_field_name(annotation, output)
        output.consume(len(value.encode("utf-8")) + (3 if name else 1))
        parts.append(f"{name}: {value}" if name else value)
    return "\n".join(parts), uncertain


def _pdf_field_name(widget: DictionaryObject, output: _ExtractionBudget) -> str:
    """Each local /T contributes one component, not an inherited name per widget."""
    from pypdf.generic import DictionaryObject

    names: list[str] = []
    seen: set[int] = set()
    current = widget
    while True:
        if id(current) in seen:
            raise ExtractionError("cycle in PDF field parents")
        seen.add(id(current))
        if "/T" in current:
            name = current["/T"]
            if isinstance(name, str) and name:
                output.consume(len(name.encode("utf-8")) + bool(names))
                names.append(name)
        if "/Parent" not in current:
            break
        parent = current["/Parent"]
        if not isinstance(parent, DictionaryObject):
            break
        current = parent
    return ".".join(reversed(names))


def _bounded_pdf_decompress(data: bytes, budget: _ExtractionBudget) -> bytes:
    """Decode one Flate stream without allowing pypdf to inflate beyond the budget."""
    try:
        decoder = zlib.decompressobj()
        expanded = decoder.decompress(data, budget.remaining + 1)
        if len(expanded) > budget.remaining or decoder.unconsumed_tail:
            raise ExtractionLimitExceededError(
                f"document exceeds the {_MAX_DOCUMENT_EXTRACTED_SIZE_LABEL} extraction limit"
            )
        tail = decoder.flush(budget.remaining - len(expanded) + 1)
    except zlib.error as error:
        raise ExtractionError(
            f"cannot decompress PDF stream: {error}", cause="a compressed part of it is corrupt"
        ) from error

    if len(tail) > budget.remaining - len(expanded):
        raise ExtractionLimitExceededError(
            f"document exceeds the {_MAX_DOCUMENT_EXTRACTED_SIZE_LABEL} extraction limit"
        )
    content = expanded + tail
    budget.consume(len(content))
    return content


def _local_name(tag: str) -> str:
    """Strip an ElementTree ``{namespace}local`` tag down to its local name."""
    return tag.rsplit("}", 1)[-1]


def _notebook_text(value: object) -> str:
    if isinstance(value, list):
        return "".join(part for part in value if isinstance(part, str))
    return value if isinstance(value, str) else ""


def _notebook_error(output: dict[str, object]) -> str:
    def plain(text: str) -> str:
        # Jupyter can color both the traceback and the saved error fields.
        return re.sub(r"\x1b\[[0-9;:]*m", "", text).rstrip("\r\n")

    parts = (_notebook_text(output.get(key)) for key in ("ename", "evalue"))
    summary = plain(": ".join(part for part in parts if part))
    # Unlike a stream's text fragments, traceback entries are distinct lines.
    trace = output.get("traceback")
    if isinstance(trace, list):
        text = plain("\n".join(line for line in trace if isinstance(line, str)))
        if text.strip():
            if not summary or text == summary or text.endswith("\n" + summary):
                return text
            return f"{text}\n{summary}"
    return summary


def _notebook_result(bundle: dict[str, object]) -> str:
    """Select a single stored representation without decoding binary output."""
    for mime in ("text/plain", "text/markdown"):
        text = _notebook_text(bundle.get(mime))
        if text.strip():
            return text
    if "application/json" in bundle:
        return json.dumps(bundle["application/json"], ensure_ascii=False, separators=(",", ":"))
    return ""


def _extract_ipynb(data: bytes) -> ExtractedDocument:
    """Render a notebook as ``# Cell N [type]`` blocks joined by blank lines."""
    try:
        document = json.loads(data)
    except (ValueError, RecursionError) as error:
        raise ExtractionError(
            f"cannot parse notebook: {error}", cause="its notebook JSON is invalid"
        ) from error

    if not isinstance(document, dict):
        raise ExtractionError("notebook root is not an object")

    cells = document.get("cells")
    if not isinstance(cells, list):
        raise ExtractionError("notebook has no cells array")

    blocks: list[str] = []
    missing = _Unreadable()
    output_budget = _ExtractionBudget()

    def add_block(block: str) -> None:
        block = replace_lone_surrogates(block)
        output_budget.consume(len(block.encode("utf-8")) + (2 if blocks else 0))
        blocks.append(block)

    for index, cell in enumerate(cells, start=1):
        if not isinstance(cell, dict):
            continue
        cell_type = cell.get("cell_type", "unknown")
        source = _notebook_text(cell.get("source"))
        add_block(f"# Cell {index} [{cell_type}]\n{source}")
        outputs = cell.get("outputs")
        if not isinstance(outputs, list):
            continue
        for output in outputs:
            if not isinstance(output, dict):
                continue
            if output.get("output_type") == "stream":
                text = _notebook_text(output.get("text"))
            elif output.get("output_type") == "error":
                text = _notebook_error(output)
            elif isinstance(bundle := output.get("data"), dict):
                text = _notebook_result(bundle)
                if not text and bundle.keys() - {"text/plain", "text/markdown"}:
                    missing.add(f"cell {index}")
            else:
                continue
            if text:
                add_block(f"# Output of cell {index}\n{text}")

    warning = ""
    if missing.count:
        warning = (
            f"Skipped notebook outputs without a readable representation ({missing.summary()})."
        )
    return ExtractedDocument("\n\n".join(blocks), warning)


def _zip_member(archive: ZipFile, member: str, budget: _ExtractionBudget) -> bytes | None:
    """Read one archive member without exceeding the document's expansion budget."""
    from zipfile import ZIP_LZMA, ZIP_ZSTANDARD, BadZipFile

    try:
        info = archive.getinfo(member)
    except KeyError:
        return None
    budget.consume(info.file_size)
    codec_error: type[Exception] = zlib.error
    try:
        with archive.open(info) as handle:
            # zipfile first checks whether this build has the optional decoder.
            if info.compress_type == ZIP_LZMA:
                import lzma

                codec_error = lzma.LZMAError
            elif info.compress_type == ZIP_ZSTANDARD:
                from compression import zstd

                codec_error = zstd.ZstdError
            content = handle.read(info.file_size + 1)
    except RuntimeError as error:
        # zipfile raises RuntimeError for password protection and its subclass
        # NotImplementedError for unsupported compression and ZIP features.
        if info.flag_bits & 1:
            raise DocumentPasswordError(f"encrypted archive member: {member}") from error
        raise DocumentOpenError(
            f"cannot read {member}: {error}", cause="it uses an unsupported ZIP feature"
        ) from error
    except (BadZipFile, OSError, UnicodeDecodeError, codec_error) as error:
        raise ExtractionError(
            f"cannot read {member}: {error}", cause="a compressed part of it is corrupt"
        ) from error
    if len(content) > info.file_size:
        raise ExtractionLimitExceededError(
            f"document exceeds the {_MAX_DOCUMENT_EXTRACTED_SIZE_LABEL} extraction limit"
        )
    return content


def _parse_xml(data: bytes) -> ElementTree.Element:
    try:
        return ElementTree.fromstring(data)
    except (ElementTree.ParseError, LookupError, ValueError) as error:
        # Unknown and unsupported XML encodings fail outside ParseError.
        raise ExtractionError(
            f"malformed XML: {error}", cause="the XML inside it is malformed"
        ) from error


def _office_targets(
    archive: ZipFile, owner: str, budget: _ExtractionBudget, *, workbook: bool = False
) -> dict[tuple[str, str], str] | None:
    """Resolve internal targets, distinguishing a missing relationship part from an empty one."""
    folder, name = posixpath.split(owner)
    member = posixpath.join(folder, "_rels", name + ".rels")
    raw = _zip_member(archive, member, budget)
    if raw is None:
        return None
    targets: dict[tuple[str, str], str] = {}
    for rel in _parse_xml(raw).iter(f"{{{_RELATIONSHIPS_NS}}}Relationship"):
        base, _, kind = rel.get("Type", "").rpartition("/")
        if workbook and "Type" not in rel.attrib:
            # Minimal workbooks can link sheets by id without declaring a type.
            kind = "worksheet"
        elif base not in _OFFICE_RELATIONSHIPS:
            continue
        key = rel.get("Id", "") if kind in {"header", "footer", "worksheet"} else ""
        target = rel.get("Target")
        if (
            target
            and ":" not in target
            and not target.startswith("//")
            and rel.get("TargetMode", "Internal") == "Internal"
        ):
            targets[kind, key] = posixpath.normpath(posixpath.join("/", folder, target)).lstrip("/")
        elif kind in {"comments", "sharedStrings"}:
            # A broken reference must never select a conventional fallback part.
            targets[kind, key] = ""
    return targets


def _word_document(archive: ZipFile, budget: _ExtractionBudget) -> ExtractedDocument:
    from core.tools._read_word import document_body, page_references, paragraphs

    package = _office_targets(archive, "", budget)
    main_part = "word/document.xml" if package is None else package.get(("officeDocument", ""))
    document_xml = _zip_member(archive, main_part, budget) if main_part else None
    body = document_body(_parse_xml(document_xml)) if document_xml is not None else None
    if not main_part or body is None:
        raise ExtractionError("docx has no main document", cause="it has no document body")
    has_page_parts = any(
        body.find(f".//{{*}}{kind}Reference") is not None for kind in ("header", "footer")
    )
    needs_targets = has_page_parts or any(
        body.find(f".//{{*}}{name}") is not None for name in ("pStyle", "numPr")
    )
    targets = _office_targets(archive, main_part, budget) if needs_targets else {}
    if targets is None:
        folder = posixpath.dirname(main_part)
        targets = {
            ("numbering", ""): posixpath.join(folder, "numbering.xml"),
            ("styles", ""): posixpath.join(folder, "styles.xml"),
        }

    def part(kind: str) -> ElementTree.Element | None:
        member = targets.get((kind, ""))
        raw = _zip_member(archive, member, budget) if member else None
        return _parse_xml(raw) if raw is not None else None

    stories = [("", body)]
    warnings: set[str] = set()
    if has_page_parts:
        seen: set[str] = set()
        for ref in page_references(body, part("settings")):
            key = _relationship_id(ref.node.attrib)
            member = targets.get((ref.kind, key)) if key and ref.variant != "unknown" else None
            if member and member in seen:
                continue
            story = None
            if member:
                seen.add(member)
                raw = _zip_member(archive, member, budget)
                if raw is not None:
                    try:
                        story = _parse_xml(raw)
                    except ExtractionError:
                        story = None
            expected = "hdr" if ref.kind == "header" else "ftr"
            if story is None or _local_name(story.tag) != expected:
                warnings.add(
                    "Some Word headers or footers could not be read. Check the original document."
                )
                continue
            if ref.conditional:
                warnings.add(
                    "Check the Word layout to see which headers and footers appear on each page."
                )
            stories.append((f"[Section {ref.section} {ref.variant} {ref.kind}] ", story))

    styled = any(story.find(".//{*}pStyle") is not None for _, story in stories)
    numbered = any(story.find(".//{*}numPr") is not None for _, story in stories)
    styles = part("styles") if styled else None
    if styles is not None and styles.find(".//{*}numPr") is not None:
        numbered = True
    numbering = part("numbering") if numbered else None

    lines: list[str] = []
    output = _ExtractionBudget()
    for prefix, line, partial in paragraphs(stories, numbering, styles):
        if partial:
            warnings.add("Check the marked omissions in the original Word document.")
        if prefix and not line.strip():
            continue
        if lines:
            output.consume(1)
        lines.append(_labeled_text(line, prefix, output))
    return ExtractedDocument("\n".join(lines), " ".join(sorted(warnings)))


@dataclass
class _Unreadable:
    """Bound the examples in an extraction warning even for damaged exports."""

    examples: list[str] = field(default_factory=list)
    count: int = 0

    def add(self, name: str) -> None:
        self.count += 1
        if len(self.examples) < 12:
            label = name if len(name) <= 80 else name[:80] + "..."
            self.examples.append(json.dumps(label, ensure_ascii=False))

    def summary(self) -> str:
        extra = self.count - len(self.examples)
        return ", ".join(self.examples) + (f" and {extra} more" if extra else "")


@dataclass(frozen=True, slots=True)
class _Worksheet:
    name: str
    member: str
    hidden: str = ""


def _extract_xlsx(archive: ZipFile, budget: _ExtractionBudget) -> ExtractedDocument:
    """Render each worksheet as tab-separated rows, sheets separated by headers."""
    package = _office_targets(archive, "", budget)
    main_part = "xl/workbook.xml" if package is None else package.get(("officeDocument", ""), "")
    workbook = _zip_member(archive, main_part, budget) if main_part else None
    document = _parse_xml(workbook) if workbook is not None else None
    # Minimal exports without package relationships can use conventional paths.
    # Explicit links always win, even when broken or external.
    string_part = "xl/sharedStrings.xml" if package is None else ""
    if document is None and package is None:
        sheets = _fallback_worksheet_targets(archive)
    elif document is not None and _local_name(document.tag) == "workbook":
        targets = _office_targets(archive, main_part, budget, workbook=True) or {}
        sheets = _resolve_worksheet_targets(document, targets)
        string_part = targets.get(("sharedStrings", ""), string_part)
    else:
        sheets = []
    shared_strings = _load_shared_strings(archive, string_part, budget) if string_part else []

    # A small shared-string table can be referenced millions of times. Bound the
    # expanded text independently of the archive before paging or searching.
    output = _ExtractionBudget()
    rendered_sheets: list[str] = []
    missing = _Unreadable()
    invalid = _Unreadable()
    missing_notes = _Unreadable()
    missing_names = _Unreadable()
    for sheet in sheets:
        try:
            sheet_xml = _zip_member(archive, sheet.member, budget) if sheet.member else None
            if sheet_xml is None:
                missing.add(sheet.name)
                continue
            root = _parse_xml(sheet_xml)
        except ExtractionLimitExceededError:
            raise
        except ExtractionError:
            missing.add(sheet.name)
            continue
        if _local_name(root.tag) != "worksheet" or root.find("{*}sheetData") is None:
            missing.add(sheet.name)
            continue
        hidden_columns = _hidden_columns(root)
        body = "\n".join(
            _render_row_cells(row, number, sheet, hidden_columns, shared_strings, output, invalid)
            for number, row in _worksheet_rows(root)
        )
        header = f"# Sheet: {_sheet_field(sheet.name)}" + (
            f" [{sheet.hidden}]" if sheet.hidden else ""
        )
        output.consume(len(header.encode("utf-8")) + (3 if rendered_sheets else 1))
        notes = _cell_notes(archive, sheet, budget, output, missing_notes)
        rendered_sheets.append(f"{header}\n{body}{notes}")

    if not rendered_sheets:
        names_suffix = f" ({missing.summary()})" if missing.count else ""
        raise ExtractionError(
            "no readable worksheet", cause=f"no worksheet could be read{names_suffix}"
        )
    if document is not None:
        names = "\n".join(_defined_names(document, output, missing_names))
        if names:
            rendered_sheets.append(names)
    problems = []
    if missing.count:
        problems.append(f"unreadable sheets {missing.summary()}")
    if invalid.count:
        problems.append(f"invalid text references left blank at {invalid.summary()}")
    if missing_notes.count:
        problems.append(f"unreadable cell notes on {missing_notes.summary()}")
    if missing_names.count:
        problems.append(f"unreadable defined names {missing_names.summary()}")
    warning = ""
    if problems:
        warning = "Workbook extraction is partial (" + ", ".join(problems) + ")."
        warning += " Use an intact copy to check the missing content."
    return ExtractedDocument("\n\n".join(rendered_sheets), warning)


def _sheet_field(text: str) -> str:
    """Only the renderer's own tabs and line breaks separate columns and rows."""
    return text.replace("\\", "\\\\").replace("\t", "\\t").replace("\r", "\\r").replace("\n", "\\n")


def _spreadsheet_text(item: ElementTree.Element) -> str:
    """The cell's text runs exclude pronunciation guides inside rPh."""
    pieces: list[str] = []
    for child in item:
        if _local_name(child.tag) == "t":
            pieces.append(child.text or "")
        elif _local_name(child.tag) == "r":
            pieces.extend(node.text or "" for node in child if _local_name(node.tag) == "t")
    return "".join(pieces)


def _cell_notes(
    archive: ZipFile,
    sheet: _Worksheet,
    budget: _ExtractionBudget,
    output: _ExtractionBudget,
    missing: _Unreadable,
) -> str:
    """Read classic Excel notes independently of values and sparse worksheet rows."""
    try:
        targets = _office_targets(archive, sheet.member, budget) or {}
        member = targets.get(("comments", ""))
        if member is None:
            return ""
        raw = _zip_member(archive, member, budget) if member else None
        if raw is None:
            missing.add(sheet.name)
            return ""
        root = _parse_xml(raw)
    except ExtractionLimitExceededError:
        raise
    except ExtractionError:
        missing.add(sheet.name)
        return ""
    comments = root.find("{*}commentList")
    if comments is None:
        missing.add(sheet.name)
        return ""
    prefix = f"[{sheet.hidden} sheet] " if sheet.hidden else ""
    label = _sheet_field(sheet.name)
    notes = []
    for note in comments.findall("{*}comment"):
        address = note.get("ref")
        text = note.find("{*}text")
        if not address or text is None:
            missing.add(sheet.name)
            continue
        value = _sheet_field(_spreadsheet_text(text))
        line = f"\n{prefix}[Cell note: {label}!{_sheet_field(address)}] {value}"
        output.consume(len(line.encode("utf-8")))
        notes.append(line)
    return "".join(notes)


def _indexed_text(value: str, table: list[str]) -> str | None:
    # Python int also accepts digit separators and non-ASCII numerals.
    digits = value.strip(" \t\r\n").removeprefix("+")
    if not digits.isascii() or not digits.isdecimal():
        return None
    try:
        index = int(digits.lstrip("0") or "0")
    except ValueError:
        return None
    return table[index] if index < len(table) else None


def _defined_names(
    workbook: ElementTree.Element,
    output: _ExtractionBudget,
    missing: _Unreadable,
) -> Iterator[str]:
    """Show the stored expression, without evaluating or following it."""
    labels = [
        _sheet_field(sheet.get("name", "")) for sheet in workbook.iterfind("{*}sheets/{*}sheet")
    ]
    for definition in workbook.iterfind("{*}definedNames/{*}definedName"):
        name = definition.get("name", "")
        expression = definition.text
        scope = "workbook"
        local = definition.get("localSheetId")
        if local is not None:
            label = _indexed_text(local, labels)
            if not label:
                missing.add(name)
                continue
            scope = f"sheet {label}"
        if not name or not expression:
            missing.add(name)
            continue
        line = f"[Defined name ({scope})] {_sheet_field(name)} = {_sheet_field(expression)}"
        output.consume(len(line.encode("utf-8")) + 2)
        yield line


def _load_shared_strings(archive: ZipFile, part: str, budget: _ExtractionBudget) -> list[str]:
    """Read the workbook's shared-string table (cell text is stored once there)."""
    member = _zip_member(archive, part, budget)
    if member is None:
        return []

    root = _parse_xml(member)
    if _local_name(root.tag) != "sst":
        return []
    return [_spreadsheet_text(item) for item in root if _local_name(item.tag) == "si"]


def _resolve_worksheet_targets(
    workbook: ElementTree.Element, targets: dict[tuple[str, str], str]
) -> list[_Worksheet]:
    """Map sheet display names to their archive members in workbook order."""
    # With a workbook, unreferenced ZIP entries can be stale or belong to
    # other parts. Never substitute them for missing sheet relationships.
    sheets: list[_Worksheet] = []
    for sheet in workbook.iterfind("{*}sheets/{*}sheet"):
        name = sheet.attrib.get("name", "Sheet")
        relationship_id = _relationship_id(sheet.attrib)
        member = targets.get(("worksheet", relationship_id), "") if relationship_id else ""
        state = sheet.get("state")
        hidden = state if state in ("hidden", "veryHidden") else ""
        sheets.append(_Worksheet(name, member, hidden))

    return sheets


def _relationship_id(attributes: dict[str, str]) -> str | None:
    for key, value in attributes.items():
        if _local_name(key) == "id":
            return value
    return None


def _fallback_worksheet_targets(archive: ZipFile) -> list[_Worksheet]:
    members = [
        name
        for name in archive.namelist()
        if name.startswith("xl/worksheets/") and name.endswith(".xml")
    ]
    return [_Worksheet(Path(member).stem, member) for member in sorted(members)]


def _hidden_columns(root: ElementTree.Element) -> bytearray:
    """Index inclusive column ranges once, bounded even for a malformed maximum."""
    hidden = bytearray(_LAST_XLSX_COLUMN + 1)
    for col in root.iterfind("{*}cols/{*}col"):
        try:
            first = int(col.get("min", ""))
            last = min(int(col.get("max", "")), _LAST_XLSX_COLUMN)
        except ValueError:
            continue
        if 1 <= first <= last:
            flag = col.get("hidden") in ("1", "true")
            hidden[first : last + 1] = bytes([flag]) * (last - first + 1)
    return hidden


def _worksheet_rows(root: ElementTree.Element) -> Iterator[tuple[int, ElementTree.Element]]:
    """Infer row numbers for labels on sparse or unreadable implicit cells."""
    number = 0
    for row in root.iterfind("{*}sheetData/{*}row"):
        label = row.attrib.get("r", "")
        if not label:
            for cell in row:
                if _local_name(cell.tag) == "c" and (address := cell.attrib.get("r")):
                    label = address.lstrip(ascii_letters)
                    break
        number = int(label) if len(label) <= 7 and label.isdecimal() else number + 1
        yield number, row


def _render_row_cells(
    row: ElementTree.Element,
    number: int,
    sheet: _Worksheet,
    hidden_columns: bytearray,
    shared_strings: list[str],
    output: _ExtractionBudget,
    invalid: _Unreadable,
) -> str:
    cells_by_column: dict[int, str] = {}
    outside: list[str] = []
    hidden: list[str] = []
    max_column = 0
    column = 0
    for cell in row:
        if _local_name(cell.tag) != "c":
            continue
        address = cell.attrib.get("r")
        if address:
            explicit = _column_index(address)
            if not explicit:
                continue
            column = explicit
        else:
            column += 1
        value = _cell_text(cell, shared_strings)
        if not address and (value is None or column > _MAX_COLUMNS):
            address = f"{_column_name(column)}{number}"
        if value is None:
            invalid.add(f"{sheet.name}!{address}")
            value = ""
        value = _sheet_field(value)
        if column == 1 and value.startswith(
            ("[hidden ", "[veryHidden ", "[Cell note: ", "[Defined name (")
        ):
            # A literal first cell must not look like a label added by the reader.
            value = "\\" + value
        output.consume(len(value.encode("utf-8")))
        if value and column < len(hidden_columns) and hidden_columns[column]:
            hidden.append(_column_name(column))
        if column > _MAX_COLUMNS:
            # Sparse far-right cells stay addressable without allocating thousands of tabs.
            if value and address:
                address = _sheet_field(address)
                output.consume(len(address.encode("utf-8")) + 2)
                outside.append(f"{address}={value}")
            continue
        cells_by_column[column] = value
        max_column = max(max_column, column)

    output.consume(max(1, max_column))
    fields = [cells_by_column.get(column, "") for column in range(1, max_column + 1)]
    # A search or a page can show just this row, without its sheet header.
    visibility = [f"{sheet.hidden} sheet"] if sheet.hidden else []
    if row.get("hidden") in ("1", "true"):
        visibility.append(f"hidden row {number}")
    if hidden:
        label = "column" if len(hidden) == 1 else "columns"
        visibility.append(f"hidden {label} {', '.join(hidden)}")
    prefix = f"[{'; '.join(visibility)}] " if visibility else ""
    output.consume(len(prefix))
    return prefix + "\t".join([*fields, *outside])


def _cell_text(cell: ElementTree.Element, shared_strings: list[str]) -> str | None:
    cell_type = cell.attrib.get("t")
    value = ""
    inline = ""
    formula = ""
    for node in cell:
        tag = _local_name(node.tag)
        if tag == "v":
            value = node.text or ""
        elif tag == "f":
            formula = node.text or ""
        elif tag == "is":
            inline = _spreadsheet_text(node)

    if not value and formula:
        return "=" + formula
    if cell_type == "s":
        return _indexed_text(value, shared_strings)
    if cell_type == "inlineStr":
        return inline
    return value


def _column_name(column: int) -> str:
    name = ""
    while column:
        column, letter = divmod(column - 1, 26)
        name = chr(ord("A") + letter) + name
    return name


def _column_index(cell_reference: str) -> int:
    """Convert a cell ref like ``B12`` to a 1-based column index (``2``)."""
    index = 0
    for position, character in enumerate(cell_reference):
        if not character.isascii() or not character.isalpha():
            break
        if position >= 3:
            return 0
        index = index * 26 + (ord(character.upper()) - ord("A") + 1)
    return index


__all__ = [
    "DocumentOpenError",
    "ExtractedDocument",
    "ExtractionError",
    "ExtractionLimitExceededError",
    "detect_extractable_document",
    "document_label",
    "extract_document_text",
]
