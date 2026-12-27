"""Document content that must survive extraction and filtered reads alike."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from tests.core.tools.read_test_support import content, docx_bytes, make_context, read

pytestmark = pytest.mark.asyncio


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
