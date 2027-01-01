"""XLSX rows and their worksheet and workbook metadata for document reads."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from string import ascii_letters
from xml.etree import ElementTree
from zipfile import ZipFile

from core.tools.read_extract import (
    ExtractedDocument,
    ExtractionError,
    ExtractionLimitExceededError,
    _ExtractionBudget,
    _local_name,
    _office_targets,
    _parse_xml,
    _relationship_id,
    _Unreadable,
    _zip_member,
)

# Far-right spreadsheet cells are rendered with their address rather than
# padding up to the last column with tabs.
_MAX_COLUMNS = 256
_LAST_XLSX_COLUMN = 16_384  # XFD, including columns rendered as sparse cells.


@dataclass(frozen=True, slots=True)
class _Worksheet:
    name: str
    member: str
    hidden: str = ""

    def label(self, kind: str, location: str) -> str:
        prefix = f"[{self.hidden} sheet] " if self.hidden else ""
        return f"{prefix}[{kind}: {_sheet_field(self.name)}{location}]"


def extract_workbook(archive: ZipFile, budget: _ExtractionBudget) -> ExtractedDocument:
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
    missing_authors = _Unreadable()
    missing_names = _Unreadable()
    missing_links = _Unreadable()
    expanded_links = _ExtractionBudget()
    partial_validation = _Unreadable()
    partial_print = _Unreadable()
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
        try:
            targets = _office_targets(archive, sheet.member, budget) or {}
        except ExtractionLimitExceededError:
            raise
        except ExtractionError:
            targets = {}
            missing_notes.add(sheet.name)
        links = _cell_links(root, targets, sheet, missing_links, expanded_links)
        hidden_columns = _hidden_columns(root)
        body = "\n".join(
            _render_row_cells(
                row, number, sheet, hidden_columns, shared_strings, output, invalid, links
            )
            for number, row in _worksheet_rows(root)
        )
        header = f"# Sheet: {_sheet_field(sheet.name)}" + (
            f" [{sheet.hidden}]" if sheet.hidden else ""
        )
        output.consume(len(header.encode("utf-8")) + (3 if rendered_sheets else 1))
        notes = _cell_notes(archive, sheet, targets, budget, output, missing_notes, missing_authors)
        extra = [f"{header}\n{body}{notes}"]
        # Links to ranges or empty cells have no single row value to annotate.
        for ref, target in links.items():
            line = sheet.label("Cell link", "!" + _sheet_field(ref)) + " " + _sheet_field(target)
            output.consume(len(line.encode()) + 1)
            extra.append(line)
        for line in _validation_rules(root, sheet, partial_validation):
            output.consume(len(line.encode()) + 1)
            extra.append(line)
        for line in _print_text(root, sheet, partial_print):
            output.consume(len(line.encode()) + 1)
            extra.append(line)
        rendered_sheets.append("\n".join(extra))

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
    if missing_authors.count:
        problems.append(f"unreadable note authors at {missing_authors.summary()}")
    if missing_names.count:
        problems.append(f"unreadable defined names {missing_names.summary()}")
    if missing_links.count:
        problems.append(f"unreadable cell links on {missing_links.summary()}")
    warning = ""
    if problems:
        warning = "Workbook extraction is partial (" + ", ".join(problems) + ")."
        warning += " Use an intact copy to check the missing content."
    if partial_validation.count:
        warning += (
            f" Check unresolved validation rules in the workbook ({partial_validation.summary()})."
        )
    if partial_print.count:
        warning += (
            f" Check dynamic fields and page variants in print preview ({partial_print.summary()})."
        )
    return ExtractedDocument("\n\n".join(rendered_sheets), warning.strip())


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
    targets: dict[tuple[str, str], str],
    budget: _ExtractionBudget,
    output: _ExtractionBudget,
    missing: _Unreadable,
    missing_authors: _Unreadable,
) -> str:
    """Read classic Excel notes independently of values and sparse worksheet rows."""
    try:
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
    authors = [node.text or "" for node in root.iterfind("{*}authors/{*}author")]
    notes = []
    for note in comments.findall("{*}comment"):
        address = note.get("ref")
        text = note.find("{*}text")
        if not address or text is None:
            missing.add(sheet.name)
            continue
        value = _sheet_field(_spreadsheet_text(text))
        location = "!" + _sheet_field(address)
        if authors or "authorId" in note.attrib:
            author = _indexed_text(note.get("authorId", ""), authors)
            if author and author.strip():
                location += ", author: " + json.dumps(author, ensure_ascii=False)
            else:
                location += ", author unavailable"
                missing_authors.add(sheet.name + "!" + address)
        label = sheet.label("Cell note", location)
        line = f"\n{label} {value}"
        output.consume(len(line.encode("utf-8")))
        notes.append(line)
    return "".join(notes)


def _cell_links(
    root: ElementTree.Element,
    targets: dict[tuple[str, str], str],
    sheet: _Worksheet,
    missing: _Unreadable,
    expanded: _ExtractionBudget,
) -> dict[str, str]:
    links: dict[str, str] = {}
    for link in root.iterfind("{*}hyperlinks/{*}hyperlink"):
        ref = link.get("ref", "")
        key = _relationship_id(link.attrib)
        target = targets.get(("hyperlink", key), "") if key else ""
        location = link.get("location", "")
        if not ref or not (target or (location and not key)) or ref in links:
            missing.add(sheet.name)
            continue
        # Many cells can have different locations on the same external target.
        expanded.consume(len(target.encode()) + len(location.encode()))
        links[ref] = target + ("#" + location if location else "")
    return links


def _validation_rules(
    root: ElementTree.Element, sheet: _Worksheet, partial: _Unreadable
) -> Iterator[str]:
    for rule in root.iterfind("{*}dataValidations/{*}dataValidation"):
        address = _sheet_field(rule.get("sqref", ""))
        # An input message can be the entire rule, without a value restriction.
        if rule.get("showInputMessage") in ("true", "1"):
            message = ", ".join(
                f"{field}={json.dumps(value, ensure_ascii=False)}"
                for field, key in (("title", "promptTitle"), ("text", "prompt"))
                if (value := rule.get(key))
            )
            if message and address.strip():
                yield f"{sheet.label('Input message', '!' + address)} {message}"
            elif message:
                partial.add(sheet.name)
        kind = rule.get("type", "none")
        if kind == "none":
            continue
        label = sheet.label("List validation" if kind == "list" else "Validation", "!" + address)
        formula = rule.findtext("{*}formula1") or ""
        if kind == "list" and address and re.fullmatch(r'"(?:[^"]|"")*"', formula):
            yield f"{label} {_sheet_field(formula)}"
        else:
            partial.add(f"{sheet.name}!{address}")
            yield f"{label} {_sheet_field(formula if kind == 'list' else kind)}"


_PRINT_CODE = re.compile(
    r'&(&|"(?:[^"]*)"|K(?:[0-9A-Fa-f]{6}|[0-9A-Fa-f]{2}[+-]\d{3})|\d+|\[[^\]]*\]|.?)'
)


def _print_text(
    root: ElementTree.Element, sheet: _Worksheet, partial: _Unreadable
) -> Iterator[str]:
    """Emit stored, enabled print sections without evaluating date, page or file fields."""
    settings = root.find("{*}headerFooter")
    if settings is None:
        return
    first = settings.get("differentFirst") in ("true", "1")
    even = settings.get("differentOddEven") in ("true", "1")
    variants = {"odd": "odd " if even else ""}
    if first:
        variants["first"] = "first "
    if even:
        variants["even"] = "even "
    uncertain = False
    for key, variant in variants.items():
        for part in ("Header", "Footer"):
            text = settings.findtext("{*}" + key + part)
            if not text:
                continue
            uncertain |= first or even
            positions = {"L": "left", "C": "center", "R": "right"}
            sections: dict[str, list[str]] = {key: [] for key in positions}
            position = "C"
            start = 0
            for m in _PRINT_CODE.finditer(text):
                sections[position].append(text[start : m.start()])
                start = m.end()
                code = m[1]
                if code in positions:
                    position = code
                elif code == "&":
                    sections[position].append("&")
                elif (
                    code.isdecimal()
                    or code.startswith('"')
                    or (code.startswith("K") and len(code) == 7)
                    or code in {"B", "I", "U", "E", "S", "X", "Y", "O", "H"}
                ):
                    continue
                else:
                    uncertain = True
                    sections[position].append(m[0])
            sections[position].append(text[start:])
            for key_name, chunks in sections.items():
                value = "".join(chunks)
                if value.strip():
                    label = sheet.label(
                        f"Print {variant}{part.lower()}", ", " + positions[key_name]
                    )
                    yield f"{label} {_sheet_field(value)}"
    if uncertain:
        partial.add(sheet.name)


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
    links: dict[str, str],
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
        if not address and (value is None or column > _MAX_COLUMNS or links):
            address = f"{_column_name(column)}{number}"
        if value is None:
            invalid.add(f"{sheet.name}!{address}")
            value = ""
        value = _sheet_field(value)
        if column == 1 and value.startswith(
            (
                "# Sheet: ",
                "[hidden ",
                "[veryHidden ",
                "[Cell note: ",
                "[Defined name (",
                "[Print ",
                "[List validation: ",
                "[Validation: ",
                "[Input message: ",
                "[Cell link: ",
            )
        ):
            # A literal first cell must not look like a label added by the reader.
            value = "\\" + value
        if address and (target := links.pop(address, None)):
            label = sheet.label("Cell link", "!" + _sheet_field(address))
            destination = _sheet_field(target)
            if value and value != destination:
                destination = f"{value} → {destination}"
            value = f"{label} {destination}"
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
