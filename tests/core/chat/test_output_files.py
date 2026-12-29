"""Assistant explicit file-marker recognition tests."""

from dataclasses import replace
from pathlib import Path

import pytest

from core.attachments import AttachmentStore
from core.chat.output_files import (
    AssistantFileReference,
    history_file_references,
    resolve_assistant_file_references,
)
from core.permissions import BoundaryContext, PermissionBoundary, normalize_permission_rules

FULL_ACCESS = PermissionBoundary.UNRESTRICTED


def test_resolves_absolute_relative_and_repeated_markers_anywhere_in_a_line(
    tmp_path: Path,
) -> None:
    absolute = tmp_path / "absolute-image.png"
    relative = tmp_path / "relative.txt"
    report = tmp_path / "report.pdf"
    absolute.write_bytes(b"image")
    relative.write_text("file", encoding="utf-8")
    report.write_bytes(b"%PDF")
    first_line = f"Files: file:{absolute} file:{report}"
    second_line = "Inspect [the source](file:relative.txt#L42) or file:relative.txt#L3."

    assert resolve_assistant_file_references(
        f"{first_line}\n{second_line}", cwd=tmp_path, permissions=FULL_ACCESS
    ) == [
        _reference(first_line, 0, f"file:{absolute}", absolute),
        _reference(first_line, 0, f"file:{report}", report),
        replace(
            _reference(second_line, 1, "[the source](file:relative.txt#L42)", relative),
            label="the source",
            line=42,
        ),
        replace(_reference(second_line, 1, "file:relative.txt#L3", relative), line=3),
    ]


def test_markdown_heading_targets_survive_escaped_openers_and_preserve_literal_files(
    tmp_path: Path,
    deny_access,
) -> None:
    report = tmp_path / "Racing-Ideas.md"
    report.write_text("# What happens on track", encoding="utf-8")
    literal = tmp_path / "Racing-Ideas.md#draft"
    literal.write_text("different file", encoding="utf-8")
    escaped = r"[Racing-Ideas.md]\(file:Racing-Ideas.md#what-happens-on-track)"
    standard = "[Résumé](file:Racing-Ideas.md#r%C3%A9sum%C3%A9)"
    bare = "file:Racing-Ideas.md#draft"
    quoted = '__file:"Racing-Ideas.md"#draft__'
    content = f"See {escaped}. Also {standard}, {bare} or {quoted}."

    assert resolve_assistant_file_references(content, cwd=tmp_path, permissions=FULL_ACCESS) == [
        replace(
            _reference(content, 0, escaped, report),
            label=report.name,
            heading="what-happens-on-track",
        ),
        replace(_reference(content, 0, standard, report), label="Résumé", heading="résumé"),
        _reference(content, 0, bare, literal),
        replace(_reference(content, 0, quoted, report), heading="draft"),
    ]
    deny_access(literal)
    assert resolve_assistant_file_references(bare, cwd=tmp_path, permissions=FULL_ACCESS) == [
        replace(_reference(bare, 0, bare, literal.name), error="unavailable")
    ]


def test_exact_file_grant_covers_markers_with_punctuation_and_fragments(tmp_path: Path) -> None:
    workdir = tmp_path / "work"
    workdir.mkdir()
    report = tmp_path / "ideas.md"
    report.touch()
    (tmp_path / "ideas.md#draft").touch()
    permissions = PermissionBoundary.build(
        normalize_permission_rules({"read": "work_area", "allow": ["Read(../ideas.md)"]}),
        BoundaryContext(workdir=workdir, home=tmp_path / "home", data_dir=tmp_path / "data"),
    )
    bare = "file:../ideas.md"
    line = "file:../ideas.md#L22"
    heading = r"[Draft]\(file:../ideas.md#draft)"
    content = f"See {bare}, then {line}. Also {heading}."
    assert resolve_assistant_file_references(content, cwd=workdir, permissions=permissions) == [
        _reference(content, 0, bare, report),
        replace(_reference(content, 0, line, report), line=22),
        replace(_reference(content, 0, heading, report), label="Draft", heading="draft"),
    ]


def test_escaped_or_broken_destination_does_not_swallow_the_next_image(tmp_path: Path) -> None:
    image = tmp_path / "image(1).png"
    image.touch()
    first = r"![A]\(file:image\(1\).png\)"
    second = "![B](file:image(1).png)"
    third = r"![C]\(file:image\(1\).png)"
    content = (
        rf"\[Literal]\(file:image(1).png\) (see {first}). {second} "
        rf"![Broken]\(file:image\(1\).png {third} "
        f"![Broken](file:missing.png `example {second}`"
    )
    assert resolve_assistant_file_references(content, cwd=tmp_path, permissions=FULL_ACCESS) == [
        replace(_reference(content, 0, first, image), label="A"),
        replace(_reference(content, 0, second, image), label="B"),
        replace(_reference(content, 0, third, image), label="C"),
    ]


def test_missing_live_markers_keep_only_the_attempted_names_and_spans(tmp_path: Path) -> None:
    image = r"![Start]\(file:shots/start.png)"
    bare = "file:missing.png"
    heading = "[Draft](file:notes.md#draft)"
    prose = f"See {bare}, then {heading}."
    content = f"{image}\n{prose}"
    expected = [
        replace(_reference(image, 0, image, "shots/start.png"), label="Start", error="unavailable"),
        replace(_reference(prose, 1, bare, "missing.png"), error="unavailable"),
        replace(
            _reference(prose, 1, heading, "notes.md#draft"), label="Draft", error="unavailable"
        ),
    ]
    assert (
        resolve_assistant_file_references(content, cwd=tmp_path, permissions=FULL_ACCESS)
        == expected
    )
    (tmp_path / "notes.md").touch()
    assert history_file_references(content, []) == expected


@pytest.mark.parametrize("wrapper", ["", "*", "***", "__", "`"])
@pytest.mark.parametrize("punctuation", [",", ".", "..."])
def test_markdown_wrapper_pair_belongs_to_the_marker_but_punctuation_does_not(
    tmp_path: Path,
    wrapper: str,
    punctuation: str,
) -> None:
    image = tmp_path / "image.png"
    image.write_bytes(b"image")
    marker = f"{wrapper}file:{image}{wrapper}"
    line = f"Look at {marker}{punctuation} Then continue."

    assert resolve_assistant_file_references(line, cwd=tmp_path, permissions=FULL_ACCESS) == [
        _reference(line, 0, marker, image)
    ]


@pytest.mark.parametrize(
    ("template", "valid_line_index"),
    [
        ("{path}\n```text\nfile:{path}\n```\n    file:{path}\nReady file:{path}", 5),
        ("~~~~\nfile:{path}\n~~~\nfile:{path}\n~~~~\nReady file:{path}", 5),
        ("```\n```text\nfile:{path}\n```\nReady file:{path}", 4),
    ],
    ids=["unmarked-fenced-and-indented", "shorter-tilde-fence-stays-open", "info-text-stays-open"],
)
def test_ignores_unmarked_paths_and_markers_in_code(
    tmp_path: Path, template: str, valid_line_index: int
) -> None:
    file_path = tmp_path / "report.pdf"
    file_path.write_bytes(b"%PDF")
    valid_line = f"Ready file:{file_path}"

    assert resolve_assistant_file_references(
        template.format(path=file_path), cwd=tmp_path, permissions=FULL_ACCESS
    ) == [_reference(valid_line, valid_line_index, f"file:{file_path}", file_path)]


def test_ignores_directories_urls_escaped_examples_and_embedded_prefix(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_bytes(b"private")
    content = (
        "file:.\nfile:https://example.test/image.png\nprofile:notes.txt\n"
        "https://example.test/a(attach:notes.txt)\n"
        "[Read attach:notes.txt](https://example.test)\n"
        "[link](https://example.test/ attach:notes.txt)\n"
        "`attach:notes.txt` ``[Download](attach:notes.txt)``\n"
        "Example `text\nattach:notes.txt`\n"
        "> ```\n> attach:notes.txt\n> ```\n"
        "    attach:notes.txt\n"
        ">     attach:notes.txt\n"
        " \tattach:notes.txt\n"
        'attach:"notes.txt"suffix\n'
        r"\[Example](attach:notes.txt) \[Example]\(file:notes.txt) "
        r"\[file example]\( file:notes.txt )"
    )

    assert (
        resolve_assistant_file_references(
            content,
            cwd=tmp_path,
            permissions=FULL_ACCESS,
            attachment_store=AttachmentStore(tmp_path / "data"),
        )
        is None
    )


def test_without_workspace_resolves_only_absolute_markers(tmp_path: Path) -> None:
    file_path = tmp_path / "report.txt"
    file_path.write_text("report", encoding="utf-8")
    second_line = f"Absolute file:{file_path}"
    content = f"file:report.txt\n{second_line}"

    assert resolve_assistant_file_references(content, cwd=None, permissions=FULL_ACCESS) == [
        AssistantFileReference(0, "report.txt", 0, len("file:report.txt"), error="unavailable"),
        _reference(second_line, 1, f"file:{file_path}", file_path),
    ]


def test_paths_with_whitespace_are_not_implicitly_guessed(tmp_path: Path) -> None:
    file_path = tmp_path / "report final.pdf"
    file_path.write_bytes(b"%PDF")

    content = f"file:{file_path.name}"
    assert resolve_assistant_file_references(content, cwd=tmp_path, permissions=FULL_ACCESS) == [
        replace(_reference(content, 0, "file:report", "report"), error="unavailable")
    ]
    marker = f'file:"{file_path}"#L10'
    assert resolve_assistant_file_references(marker, cwd=None, permissions=FULL_ACCESS) == [
        replace(_reference(marker, 0, marker, file_path), line=10)
    ]


def test_attach_preserves_the_named_bytes_and_spans_after_the_source_changes(
    tmp_path: Path,
) -> None:
    source = tmp_path / "report (final).zip"
    source.write_bytes(b"binary\x00")
    store = AttachmentStore(tmp_path / "data", max_size_bytes=7)
    link = rf"[My report]\(attach:{source.name})"
    quoted = f'attach:"{source}"'
    content = f"Here {link} or {quoted}."
    references = resolve_assistant_file_references(
        content, cwd=tmp_path, permissions=FULL_ACCESS, attachment_store=store
    )
    source.write_bytes(b"changed")

    assert references and len(references) == 2
    assert references[0].attachment_id == references[1].attachment_id
    for ref, marker, label in zip(references, [link, quoted], ["My report", None], strict=True):
        assert ref.attachment_id
        assert ref == replace(
            _reference(content, 0, marker, source), label=label, attachment_id=ref.attachment_id
        )
        assert AssistantFileReference.from_dict(ref.to_dict()) == ref
        saved = store.get(ref.attachment_id)
        assert saved.filename == source.name
        assert Path(saved.file_path).read_bytes() == b"binary\x00"


def test_attach_checks_file_read_permission_and_size_without_granting_a_site(
    tmp_path: Path,
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_bytes(b"html")
    (site / "large.html").write_bytes(b"large")
    (site / "private.txt").write_bytes(b"hide")
    (site / "report(2)").write_bytes(b"large")
    store = AttachmentStore(tmp_path / "data", max_size_bytes=4)
    permissions = PermissionBoundary.build(
        normalize_permission_rules({"deny": ["Read({workdir}/private.txt)"]}),
        BoundaryContext(workdir=site, home=tmp_path / "home", data_dir=tmp_path / "data"),
    )
    content = (
        "file:index.html attach:index.html attach:report(2), attach:large.html "
        "attach:private.txt [Missing](attach:none)"
    )
    references = resolve_assistant_file_references(
        content,
        cwd=site,
        permissions=permissions,
        attachment_store=store,
    )
    assert references
    refused, saved, live, *failed = references
    assert refused.path == "index.html" and refused.error == "unavailable"
    assert saved.attachment_id and saved.path == str((site / "index.html").resolve())
    assert live == _reference(content, 0, "attach:report(2)", site / "report(2)")
    assert [(ref.path, ref.error, ref.label) for ref in failed] == [
        (str((site / "large.html").resolve()), "too_large", None),
        ("private.txt", "unavailable", None),
        ("none", "unavailable", "Missing"),
    ]
    assert all(ref.attachment_id is None for ref in failed)

    # A storage failure after resolution keeps the authorized path without granting a link.
    blocked = tmp_path / "blocked"
    blocked.touch()
    marker = "[Copy](attach:report(2))"
    references = resolve_assistant_file_references(
        marker, cwd=site, permissions=permissions, attachment_store=AttachmentStore(blocked)
    )
    assert references == [
        replace(
            _reference(marker, 0, marker, site / "report(2)"), label="Copy", error="unavailable"
        )
    ]


@pytest.mark.parametrize(
    ("name", "deny", "kept"),
    [
        pytest.param("notes.txt", "Read({workdir}/notes.txt)", False, id="refused-file"),
        pytest.param(
            "notes.md#draft",
            "Read({workdir}/notes.md#draft)",
            False,
            id="refused-literal-before-heading",
        ),
        pytest.param("notes.txt", "Read({workdir}/drafts/**)", True, id="permitted-file"),
        # An HTML preview serves its whole folder, so a refused name below keeps it text ...
        pytest.param("index.html", "Read({workdir}/drafts/**)", False, id="html-refused-below"),
        # ... unless the preview never serves that name anyway.
        pytest.param("index.html", "Read(**/.env)", True, id="html-dot-name-refused"),
    ],
)
def test_references_the_rules_refuse_retain_no_authority(
    tmp_path: Path, name: str, deny: str, kept: bool
) -> None:
    site = tmp_path / "site"
    (site / "drafts").mkdir(parents=True)
    (site / "notes.md").touch()
    file_path = site / name
    file_path.write_text("content", encoding="utf-8")
    permissions = PermissionBoundary.build(
        normalize_permission_rules({"deny": [deny]}),
        BoundaryContext(workdir=site, home=tmp_path / "home", data_dir=tmp_path / "data"),
    )

    references = resolve_assistant_file_references(
        f"See file:{name}", cwd=site, permissions=permissions
    )

    expected = _reference(f"See file:{name}", 0, f"file:{name}", file_path)
    assert references == [expected if kept else replace(expected, path=name, error="unavailable")]


def _reference(
    line: str,
    line_index: int,
    marker: str,
    path: Path | str,
) -> AssistantFileReference:
    start_index = line.index(marker)
    return AssistantFileReference(
        line_index=line_index,
        path=str(path.resolve()) if isinstance(path, Path) else path,
        start_index=start_index,
        end_index=start_index + len(marker),
    )
