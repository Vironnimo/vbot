"""Contracts of the bundled pdf Skill's command-line tool, ``scripts/pdf.py``.

The tool runs in-process: the commands are the Agent-visible interface, and every one prints
its result on the first line and exits non-zero after ``Failed:``.
"""

from __future__ import annotations

import importlib
import json
import random
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType
from typing import Any, BinaryIO

import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SKILL_ROOT = PROJECT_ROOT / "resources" / "skills" / "pdf"
SCRIPTS = SKILL_ROOT / "scripts"
MODULES = ("cli", "common", "create", "edit", "env", "fonts", "forms", "inspection", "markdown")

Run = Callable[..., tuple[int, list[str]]]


def _load_package() -> dict[str, ModuleType]:
    """Import every module up front so no command writes bytecode into the Skill."""
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(SCRIPTS))
    try:
        return {name: importlib.import_module(f"pdf_tools.{name}") for name in MODULES}
    finally:
        sys.path.remove(str(SCRIPTS))
        sys.dont_write_bytecode = previous


PDF_TOOLS = _load_package()


@pytest.fixture
def pdf(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> Run:
    # The commands would otherwise run again inside a private environment of this machine.
    monkeypatch.setenv("VBOT_PDF_TOOLS_REEXEC", "1")
    monkeypatch.setattr(PDF_TOOLS["env"], "environment_root", lambda: tmp_path / "cache" / "env")

    def run(*arguments: object) -> tuple[int, list[str]]:
        monkeypatch.setattr(sys, "argv", ["pdf.py", *map(str, arguments)])
        code = PDF_TOOLS["cli"].main()
        return code, capsys.readouterr().out.splitlines()

    return run


def _blank_pdf(path: Path, widths: list[int]) -> Path:
    writer = PdfWriter()
    for width in widths:
        writer.add_blank_page(width=width, height=842)
    with path.open("wb") as handle:
        writer.write(handle)
    return path


def _watch_lock_contention(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    env = PDF_TOOLS["env"]
    contended = threading.Event()
    try_lock = env._try_cache_lock

    def record_contention(handle: BinaryIO) -> bool:
        acquired: bool = try_lock(handle)
        if not acquired:
            contended.set()
        return acquired

    monkeypatch.setattr(env, "_try_cache_lock", record_contention)
    return contended


@pytest.mark.parametrize("hold_module", ["venv", "playwright"])
def test_setup_serializes_shared_environment_changes(
    hold_module: str, pdf: Run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = PDF_TOOLS["env"]
    root = tmp_path / "env"
    python = root / "python"
    monkeypatch.setattr(env, "environment_root", lambda: root)
    monkeypatch.setattr(env, "environment_python", lambda: python)
    installing = threading.Event()
    contended = _watch_lock_contention(monkeypatch)
    calls: list[tuple[int, str]] = []

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[1] == "-m":
            module = command[2]
            calls.append((threading.get_ident(), module))
            if module == hold_module and not installing.is_set():
                installing.set()
                assert contended.wait(2), "another installer must wait on the environment lock"
            if module == "venv":
                root.mkdir()
                python.touch()
        return subprocess.CompletedProcess(command, 0, "PDF tools ready.\n", "")

    monkeypatch.setattr(env.subprocess, "run", run)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(env.setup, True, True)
        assert installing.wait(2)
        second = workers.submit(env.setup, True, True)
        first.result(timeout=3)
        second.result(timeout=3)

    assert [module for _, module in calls] == [
        "venv",
        "pip",
        "pip",
        "playwright",
        "pip",
        "pip",
        "playwright",
    ]
    assert len({owner for owner, _ in calls[:4]}) == 1
    assert len({owner for owner, _ in calls[4:]}) == 1
    assert calls[0][0] != calls[-1][0]

    def refuse_early_reexec(_script: Path) -> None:
        pytest.fail("setup must acquire its lock before using the private environment")

    monkeypatch.setattr(PDF_TOOLS["cli"], "use_private_environment", refuse_early_reexec)
    flag = "--install" if hold_module == "venv" else "--install-browser"
    code, _lines = pdf("setup", flag)
    assert code == 0


def _widths(path: Path) -> list[int]:
    return [round(float(page.mediabox.width)) for page in PdfReader(path).pages]


def _form_pdf(path: Path) -> Path:
    from reportlab.pdfgen.canvas import Canvas

    canvas = Canvas(str(path))
    form = canvas.acroForm
    form.textfield(name="name", x=100, y=700, width=200, height=20, maxlen=10)
    form.checkbox(name="agree", x=100, y=650, buttonStyle="check")
    form.radio(name="size", value="small", x=100, y=600, selected=True)
    form.radio(name="size", value="large", x=150, y=600)
    form.choice(
        name="colour", options=["red", "green"], value="red", x=100, y=550, width=100, height=20
    )
    canvas.showPage()
    canvas.save()
    return path


def test_page_operations_follow_the_requested_pages(pdf: Run, tmp_path: Path) -> None:
    source = _blank_pdf(tmp_path / "in.pdf", [100, 200, 300, 400])

    code, lines = pdf(
        "select", source, tmp_path / "picked.pdf", "--pages", "3,1", "--rotate", "1:90"
    )
    assert code == 0 and lines[0].startswith("Kept pages")
    picked = PdfReader(tmp_path / "picked.pdf")
    assert _widths(tmp_path / "picked.pdf") == [300, 100]
    assert [page.rotation for page in picked.pages] == [0, 90]

    code, _ = pdf(
        "merge", source, tmp_path / "picked.pdf", "-o", tmp_path / "joined.pdf", "--bookmarks"
    )
    assert code == 0
    joined = PdfReader(tmp_path / "joined.pdf")
    assert _widths(tmp_path / "joined.pdf") == [100, 200, 300, 400, 300, 100]
    assert len(joined.outline) == 2

    code, _ = pdf("split", source, tmp_path / "parts", "--ranges", "1-2,3-")
    assert code == 0
    parts = sorted((tmp_path / "parts").glob("*.pdf"))
    assert [_widths(part) for part in parts] == [[100, 200], [300, 400]]

    code, lines = pdf("select", source, source, "--pages", "1")
    assert code == 1 and lines[0].startswith("Failed:")
    assert _widths(source) == [100, 200, 300, 400]


def test_stamp_puts_text_or_matching_overlay_pages_on_the_pages(pdf: Run, tmp_path: Path) -> None:
    source = _blank_pdf(tmp_path / "in.pdf", [595, 595, 595])

    code, _ = pdf("stamp", source, tmp_path / "draft.pdf", "--text", "ENTWURF", "--pages", "2")
    assert code == 0
    texts = [page.extract_text() for page in PdfReader(tmp_path / "draft.pdf").pages]
    assert ["ENTWURF" in text for text in texts] == [False, True, False]

    code, lines = pdf(
        "stamp",
        source,
        tmp_path / "bad.pdf",
        "--overlay",
        _blank_pdf(tmp_path / "two.pdf", [595, 595]),
    )
    assert code == 1 and lines[0].startswith("Failed:")
    assert not (tmp_path / "bad.pdf").exists()

    code, _ = pdf(
        "stamp", source, tmp_path / "under.pdf", "--overlay", tmp_path / "draft.pdf", "--under"
    )
    assert code == 0
    texts = [page.extract_text() for page in PdfReader(tmp_path / "under.pdf").pages]
    assert ["ENTWURF" in text for text in texts] == [False, True, False]

    overlay = tmp_path / "draft.pdf"
    original = overlay.read_bytes()
    code, _ = pdf("stamp", source, overlay, "--overlay", overlay)
    assert code == 1
    assert overlay.read_bytes() == original


def test_form_fill_validates_everything_before_writing(pdf: Run, tmp_path: Path) -> None:
    form = _form_pdf(tmp_path / "form.pdf")
    template = tmp_path / "values.json"

    code, _ = pdf("fields", form, "--template", template)
    assert code == 0
    assert set(json.loads(template.read_text(encoding="utf-8"))) == {
        "name",
        "agree",
        "size",
        "colour",
    }

    wrong = tmp_path / "wrong.json"
    wrong.write_text(
        json.dumps({"name": "far too long a name", "size": "medium", "nmae": "x"}), encoding="utf-8"
    )
    code, lines = pdf("fill", form, wrong, tmp_path / "wrong.pdf")
    assert code == 1 and lines[0].startswith("Failed:")
    assert not (tmp_path / "wrong.pdf").exists()

    values = tmp_path / "filled.json"
    values.write_text(
        json.dumps({"name": "Anna", "agree": True, "size": "large", "colour": "green"}),
        encoding="utf-8",
    )
    code, lines = pdf("fill", form, values, tmp_path / "filled.pdf")
    assert code == 0 and lines[0].startswith("Filled 4 fields")
    fields = PdfReader(tmp_path / "filled.pdf").get_fields() or {}
    assert fields["name"]["/V"] == "Anna"
    assert fields["agree"]["/V"] != "/Off"
    assert fields["size"]["/V"] == "/large"
    assert fields["colour"]["/V"] == "green"

    code, _ = pdf("fill", form, values, tmp_path / "flat.pdf", "--flatten")
    assert code == 0
    flat = PdfReader(tmp_path / "flat.pdf")
    assert not flat.get_fields()
    assert "Anna" in flat.pages[0].extract_text()


def test_password_protection_round_trip(pdf: Run, tmp_path: Path) -> None:
    source = _blank_pdf(tmp_path / "in.pdf", [595, 595])

    assert pdf("encrypt", source, tmp_path / "locked.pdf", "--password", "geheim")[0] == 0
    assert PdfReader(tmp_path / "locked.pdf").is_encrypted
    code, lines = pdf("inspect", tmp_path / "locked.pdf")
    assert code == 1 and "--password <password>" in lines[0]
    assert (
        pdf("decrypt", tmp_path / "locked.pdf", tmp_path / "wrong.pdf", "--password", "falsch")[0]
        == 1
    )

    assert (
        pdf("decrypt", tmp_path / "locked.pdf", tmp_path / "open.pdf", "--password", "geheim")[0]
        == 0
    )
    opened = PdfReader(tmp_path / "open.pdf")
    assert not opened.is_encrypted and len(opened.pages) == 2


def test_markdown_document_carries_title_language_and_bookmarks(pdf: Run, tmp_path: Path) -> None:
    Image.new("RGB", (400, 200), "#0f4c5c").save(tmp_path / "plan.png")
    source = tmp_path / "umzug.md"
    source.write_text(
        '---\ntitle: Umzug\nlang: de\ntoc: true\naccent: "#0F4C5C"\n---\n\n'
        "## Termine\n\n| Datum | Schritt |\n|:---|---:|\n| 6. November | Kisten |\n\n"
        "> [!NOTE] Hinweis\n> Bitte packen.\n\n- [x] erledigt\n- [ ] offen\n\n"
        "### Anfahrt\n\n![Lageplan](plan.png)\n",
        encoding="utf-8",
    )

    code, lines = pdf("create", source, tmp_path / "umzug.pdf")

    assert code == 0 and lines[0].startswith("Created umzug.pdf")
    assert "No structural problems found." in lines
    reader = PdfReader(tmp_path / "umzug.pdf")
    assert reader.metadata is not None and reader.metadata.title == "Umzug"
    assert reader.root_object["/Lang"] == "de"
    assert len(reader.pages) == 2  # the table of contents takes the first page
    assert "Seite 1 von 2" in reader.pages[0].extract_text()
    assert reader.outline

    code, lines = pdf("create", source, tmp_path / "umzug.pdf")
    assert code == 0 and "page images rendered before show the old version" in lines[-1]


def test_inspect_and_render_report_what_an_agent_must_look_at(pdf: Run, tmp_path: Path) -> None:
    scan = tmp_path / "scan.pdf"
    pages = [Image.new("RGB", (600, 850), colour) for colour in ("#d0d0d0", "#a0a0a0")]
    pages[0].save(scan, "PDF", save_all=True, append_images=pages[1:], resolution=72)

    code, lines = pdf("inspect", scan)
    assert code == 0 and lines[0].startswith("scan.pdf: 2 pages")
    assert "Problems:" in lines  # no text layer: the pages must be read as images

    code, lines = pdf("render", scan, tmp_path / "pages", "--size", "400", "--grid")
    assert code == 0 and lines[0].startswith("Rendered 2 pages")
    rendered = sorted(path.name for path in (tmp_path / "pages").iterdir())
    assert rendered == ["scan-overview-1.png", "scan-page-001.png", "scan-page-002.png"]
    assert max(Image.open(tmp_path / "pages" / "scan-page-001.png").size) == 400

    pdf("render", scan, tmp_path / "pages", "--pages", "2", "--no-overview")
    assert sorted(path.name for path in (tmp_path / "pages").iterdir()) == ["scan-page-002.png"]

    # 600 x 850 pt page: the area is 50.8 x 25.4 mm, rendered at 1600 px on its long edge.
    code, lines = pdf(
        "render", scan, tmp_path / "part", "--pages", "1", "--area", "10,10,50.8,25.4"
    )
    assert code == 0 and "area from 10,10 mm to 60.8,35.4 mm" in lines[2]
    assert Image.open(tmp_path / "part" / "scan-page-001.png").size == (1600, 800)


def test_render_replaces_only_complete_numbered_outputs(
    pdf: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _blank_pdf(tmp_path / "Scan[1].pdf", [600, 600])
    folder = tmp_path / "pages"
    folder.mkdir()
    keep = {
        "Scan1-page-notes.png",
        "Scan1-page-001.png",
        "Scan[1]-page-notes.png",
        "Scan[1]-page-000.png",
        "Scan[1]-page-1.png",
        "Scan[1]-page-0123.png",
        "Scan[1]-overview-0.png",
        "Scan[1]-overview-01.png",
    }
    previous = keep | {"Scan[1]-page-001.png", "Scan[1]-page-1000.png", "Scan[1]-overview-1.png"}
    for name in previous:
        (folder / name).write_bytes(b"old")
    save = Image.Image.save

    def fail_overview(image: Image.Image, path: Path, **options: Any) -> None:
        if path.name == "Scan[1]-overview-1.png":
            raise OSError("sheet failed")
        save(image, path, **options)

    with monkeypatch.context() as patch:
        patch.setattr(Image.Image, "save", fail_overview)
        code, lines = pdf("render", source, folder, "--size", "40")
    assert code == 1 and "sheet failed" in lines[0]
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == dict.fromkeys(
        previous, b"old"
    )

    code, _ = pdf("render", source, folder, "--size", "40", "--pages", "1,1", "--no-overview")
    assert code == 0
    assert {path.name for path in folder.iterdir()} == keep | {"Scan[1]-page-001.png"}
    with Image.open(folder / "Scan[1]-page-001.png") as page:
        assert max(page.size) == 40


def test_concurrent_renders_publish_and_prune_one_complete_selection_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _blank_pdf(tmp_path / "scan.pdf", [600, 600])
    folder = tmp_path / "pages"
    env = PDF_TOOLS["env"]
    monkeypatch.setattr(env, "environment_root", lambda: tmp_path / "cache" / "env")
    published = threading.Event()
    contended = _watch_lock_contention(monkeypatch)
    iterdir = Path.iterdir

    def before_cleanup(path: Path) -> Iterator[Path]:
        if path == folder and not published.is_set():
            assert (folder / "scan-page-001.png").is_file()
            published.set()
            assert contended.wait(2), "the second render must wait until cleanup finishes"
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", before_cleanup)
    render = PDF_TOOLS["inspection"].render
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(render, str(source), str(folder), "1", 40, None, False, None)
        assert published.wait(2)
        second = workers.submit(render, str(source), str(folder), "2", 40, None, False, None)
        first.result(timeout=3)
        second.result(timeout=3)
    assert [path.name for path in folder.iterdir()] == ["scan-page-002.png"]


def test_compress_reencodes_large_images(pdf: Run, tmp_path: Path) -> None:
    noise = random.Random(7).randbytes(900 * 600 * 3)
    source = tmp_path / "photo.pdf"
    Image.frombytes("RGB", (900, 600), noise).save(source, "PDF", quality=95)

    code, lines = pdf(
        "compress", source, tmp_path / "small.pdf", "--quality", "40", "--max-pixels", "600"
    )

    assert code == 0 and lines[0].startswith("Compressed photo.pdf")
    assert (tmp_path / "small.pdf").stat().st_size < source.stat().st_size / 2
    image = PdfReader(tmp_path / "small.pdf").pages[0].images[0].image
    assert image is not None and max(image.size) == 600


def test_html_document_is_printed_and_checked(
    pdf: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The only test that starts a browser (about 2 s): it guards the main creation engine."""
    browser = PDF_TOOLS["env"].find_browser(None).path
    if browser is None:
        pytest.skip("no Chromium-based browser on this host")
    tmp_path = tmp_path / "Editor's proofs"
    tmp_path.mkdir()
    # A desktop browser can exit successfully without printing. Automatic
    # selection tries another browser; an explicit selection stays authoritative.
    silent_browser = tmp_path / "silent-browser.exe"
    silent_browser.touch()
    monkeypatch.setattr(
        PDF_TOOLS["env"], "_browser_candidates", lambda: [str(silent_browser), browser]
    )
    run_browser: Callable[[list[str], float], subprocess.CompletedProcess[str]] = PDF_TOOLS[
        "create"
    ]._run
    attempted: list[str] = []

    def run(arguments: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        attempted.append(arguments[0])
        if arguments[0] == str(silent_browser):
            return subprocess.CompletedProcess(arguments, 0, "", "")
        return run_browser(arguments, timeout)

    monkeypatch.setattr(PDF_TOOLS["create"], "_run", run)
    source = tmp_path / "letter.html"
    source.write_text(
        '<!DOCTYPE html><html lang="de"><head><meta charset="utf-8"><title>Brief</title>'
        "<style>@page { size: A5; margin: 15mm; }</style></head>"
        "<body><h1>Hallo {{Name}}</h1><p>Text \U0010fffd</p></body></html>",
        encoding="utf-8",
    )

    code, lines = pdf("create", source, tmp_path / "letter.pdf")

    assert code == 0 and lines[0].startswith("Created letter.pdf: 1 page, A5 portrait"), lines
    assert list(dict.fromkeys(attempted)) == [str(silent_browser), browser]
    reader = PdfReader(tmp_path / "letter.pdf")
    assert reader.metadata is not None and reader.metadata.title == "Brief"
    problems = lines[lines.index("Problems:") + 1 :]
    assert any("{{Name}}" in line for line in problems)
    assert any(line.startswith("- Page 1: 1 character") for line in problems)

    original = (tmp_path / "letter.pdf").read_bytes()
    attempted.clear()
    code, lines = pdf("create", source, tmp_path / "letter.pdf", "--browser", silent_browser)
    assert code == 1 and lines[0].startswith("Failed:"), lines
    assert set(attempted) == {str(silent_browser)}
    assert (tmp_path / "letter.pdf").read_bytes() == original
