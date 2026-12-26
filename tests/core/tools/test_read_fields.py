"""read calls in other harnesses' shapes, line windows, and search fields."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from core.tools import FileReadState, _read_pattern
from core.tools.file_state import StaleReason
from core.tools.model_names import SHELL_MODEL_NAME
from tests.core.tools.read_test_support import make_context, read_registry

APP = "".join(f"line {number}\n" for number in range(1, 13))


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src/app.txt").write_bytes(APP.encode())
    (tmp_path / "src/code.py").write_bytes(
        b"import os\n\n\nclass Greeter:\n    def greet(self):\n        return 'hi'\n\n\n"
        b"def main():\n    Greeter().greet()\n"
    )
    return tmp_path


async def dispatch(root: Path, arguments: dict, *, file_state: FileReadState | None = None):
    registry = read_registry(file_state=file_state)
    return await registry.dispatch(make_context(root), arguments)


def content(result: dict) -> str:
    assert result["ok"] is True, result
    return str(result["data"]["content"])


def error(result: dict, code: str = "invalid_arguments") -> str:
    assert result["ok"] is False, result
    assert result["error"]["code"] == code
    return str(result["error"]["message"])


async def rejected(root: Path, arguments: dict, **kwargs) -> str:
    """Return the invalid_arguments message for a call that never reaches the handler."""
    with pytest.raises(ValueError) as caught:
        await dispatch(root, arguments, **kwargs)
    return str(caught.value)


def window(first: int, last: int, total: int = 12) -> str:
    lines = "".join(f"{number}| line {number}\n" for number in range(first, last + 1))
    if last < total:
        hint = f"[Showing lines {first}-{last} of {total}. Use offset={last + 1} to continue.]"
        return lines + hint
    return lines


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path_field", ["path", "file_path", "filePath", "filename", "file", "target_file", "FilePath"]
)
async def test_path_spellings_from_other_harnesses_read_the_file(
    project: Path, path_field: str
) -> None:
    result = await dispatch(project, {path_field: "src/app.txt", "limit": 2})

    assert content(result) == window(1, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"offset": 4, "limit": 3},
        {"start_line": 4, "end_line": 6},
        {"line_start": 4, "line_end": 6},
        {"startLine": 4, "endLine": 6},
        {"start_line_one_indexed": 4, "end_line_one_indexed_inclusive": 6},
        {
            "start_line_one_indexed": 4,
            "end_line_one_indexed_inclusive": 6,
            "should_read_entire_file": False,
        },
        {"lines": "4-6"},
        {"lines": "4:6"},
        {"range": "4..6"},
        {"lines": "L4-L6"},
        {"line_range": "4 to 6"},
        {"view_range": [4, 6]},
        {"view_range": ["4", "6"]},
        {"lines": {"start": 4, "end": 6}},
        {"lines": {"start": "4", "from": 4, "last": 6}},
        {"offset": "4-6"},
        {"offset": "4", "limit": "3"},
        {"offset": " 4 ", "limit": "3.0"},
        {"offset": 4.0, "limit": 3.0},
        {"from": 4, "to": 6},
        {"end_line": 6, "offset": 4},
        {"start_line": 4, "num_lines": 3},
    ],
)
async def test_line_window_spellings_read_the_same_lines(project: Path, arguments: dict) -> None:
    result = await dispatch(project, {"path": "src/app.txt", **arguments})

    assert content(result) == window(4, 6)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [{"view_range": [10, -1]}, {"lines": "10-"}, {"lines": "10-end"}, {"start_line": 10}],
)
async def test_open_ended_ranges_read_to_the_end(project: Path, arguments: dict) -> None:
    result = await dispatch(project, {"path": "src/app.txt", **arguments})

    assert content(result) == window(10, 12)


@pytest.mark.asyncio
async def test_end_line_alone_reads_from_the_first_line(project: Path) -> None:
    result = await dispatch(project, {"path": "src/app.txt", "end_line": 2})

    assert content(result) == window(1, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"offset": 0},
        {"offset": 1},
        {"offset": ""},
        {"offset": None, "limit": None},
        {"limit": 0},
        {"limit": -1},
        {"should_read_entire_file": True},
        {"should_read_entire_file": True, "start_line_one_indexed": 4, "end_line": 6},
        {"should_read_entire_file": True, "character": 4},
        {"pages": ""},
    ],
)
async def test_start_and_no_limit_placeholders_read_from_the_top(
    project: Path, arguments: dict
) -> None:
    result = await dispatch(project, {"path": "src/app.txt", **arguments})

    assert content(result) == window(1, 12)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "first"),
    [
        ({"offset": -3}, 10),
        ({"offset": "-3"}, 10),
        ({"tail": 3}, 10),
        ({"last_lines": 3}, 10),
        ({"offset": -100}, 1),
    ],
)
async def test_counting_back_from_the_end_reads_the_last_lines(
    project: Path, arguments: dict, first: int
) -> None:
    result = await dispatch(project, {"path": "src/app.txt", **arguments})

    assert content(result) == window(first, 12)


@pytest.mark.asyncio
@pytest.mark.parametrize("endings", [b"\r\n", b"\r"])
async def test_last_lines_of_a_file_without_a_final_break(
    project: Path, endings: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.tools import _read_text

    # Split the first CRLF across count chunks. Lone CR must count the same.
    monkeypatch.setattr(_read_text, "_COUNT_CHUNK_BYTES", 4)
    (project / "notes.txt").write_bytes(endings.join([b"one", b"two", b"three"]))

    result = await dispatch(project, {"path": "notes.txt", "offset": -2, "limit": 1})

    assert content(result) == "2| two\n[Showing lines 2-2 of 3. Use offset=3 to continue.]"


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [{"offset": "2:4"}, {"offset": -11, "character": 4}])
async def test_continuation_position_from_a_cut_off_read_resumes_mid_line(
    project: Path,
    position: dict,
) -> None:
    result = await dispatch(project, {"path": "src/app.txt", **position, "limit": 2})

    assert content(result).startswith("2:4| e 2\n3| line 3\n")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (
            {"offset": "3:8"},
            '[Line 3 has no character 8, so offset "3:8" was read as offset=3, limit=6.]\n'
            + window(3, 8),
        ),
        (
            {"offset": "3:9", "limit": 2},
            '[Line 3 has no character 9, so offset "3:9" was read as offset=3.]\n' + window(3, 4),
        ),
        (
            {"offset": "9:8"},
            '[Line 9 has no character 8, so offset "9:8" showed nothing. offset takes a line '
            "number: offset=9 reads from line 9.]",
        ),
    ],
)
async def test_line_pair_past_the_line_end_reads_as_a_line_range(
    project: Path, arguments: dict, expected: str
) -> None:
    # Line 3 has 7 characters with its line break, so character 8 can only mean a line.
    result = await dispatch(project, {"path": "src/app.txt", **arguments})

    assert content(result) == expected
    (project / "src/app.txt").write_bytes(APP.replace("\n", "\r\n").encode())
    assert await dispatch(project, {"path": "src/app.txt", **arguments}) == result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            {"offset": 3, "start_line": 5},
            "Conflicting values for offset: offset is 3 and start_line is 5. Send only the "
            "intended one.",
        ),
        (
            {"lines": "4-6", "offset": 2},
            "The requested line windows disagree: offset=2 or offset=4, limit=3. Send one of them.",
        ),
        (
            {"offset": 10, "limit": 5, "end_line": 20},
            "The requested line windows disagree: limit=5 (lines 10-14) or "
            "offset=10, limit=11 (lines 10-20). Send one of them.",
        ),
        (
            {"start_line": 9, "end_line": 4},
            "The line range 9-4 ends before it starts. To read lines 4-9, send offset=4, limit=6.",
        ),
        (
            {"lines": 50},
            "lines=50 could mean the first 50 lines or line 50 alone. Send limit=50 for "
            "the first 50 lines, or offset=50, limit=1 for that line.",
        ),
        (
            {"tail": 3, "offset": 2},
            "The requested line windows disagree: offset=2 or offset=-3 (the last 3 "
            "lines). Send one of them.",
        ),
        (
            {"offset": -5, "end_line": 9},
            "offset=-5 counts from the end, so end_line=9 cannot close it.",
        ),
        ({"lines": "four"}, 'lines="four" is not a line range.'),
        ({"end_line": "\u00b2"}, 'end_line must be a line number counting from 1, not "\u00b2".'),
        (
            {"offset": "max-10"},
            'offset takes a line number, not "max-10": offset=10 starts at line 10, and '
            "offset=-10 shows the last 10 lines.",
        ),
    ],
)
async def test_contradictory_or_unclear_windows_fail_with_the_call_to_send(
    project: Path, arguments: dict, message: str
) -> None:
    assert message in await rejected(project, {"path": "src/app.txt", **arguments})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        # Cursor sends an explanation with every call.
        {
            "target_file": "src/app.txt",
            "start_line_one_indexed": 4,
            "end_line_one_indexed_inclusive": 6,
            "should_read_entire_file": False,
            "explanation": "Check the setup.",
        },
        {"command": "view", "path": "src/app.txt", "view_range": [4, 6]},
        {"AbsolutePath": "src/app.txt", "StartLine": 4, "EndLine": 6},
        {
            "AbsolutePath": "src/app.txt",
            "StartLine": 4,
            "EndLine": 6,
            "IncludeSummaryOfOtherLines": False,
        },
        {"paths": ["src/app.txt"], "offset": 4, "limit": 3},
        {"path": ["src/app.txt"], "lines": "4-6"},
        {"files": [{"path": "src/app.txt", "line_ranges": ["4-6"]}]},
        {"files": [{"path": "src/app.txt", "line_ranges": [[4, 6]]}]},
        {"path": "src/app.txt", "files": [{"path": "src/app.txt"}], "offset": 4, "limit": 3},
    ],
)
async def test_notes_and_one_file_lists_read_that_file(project: Path, arguments: dict) -> None:
    result = await dispatch(project, arguments)

    assert content(result) == window(4, 6)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            {"paths": ["src/app.txt", "src/code.py"]},
            'read shows one file per call. Send one call per file: read(path="src/app.txt"), '
            'read(path="src/code.py").',
        ),
        (
            {
                "files": [
                    {"path": "src/app.txt", "line_ranges": ["4-6"]},
                    {"path": "src/code.py"},
                ]
            },
            'Send one call per file: read(path="src/app.txt", offset=4, limit=3), '
            'read(path="src/code.py").',
        ),
        (
            {"path": "src/app.txt", "line_ranges": ["1-2", "9-12"]},
            'lines=["1-2", "9-12"] names 2 line ranges, and read shows one range per call. '
            "Send one call per range: offset=1, limit=2; offset=9, limit=4.",
        ),
        (
            {"path": "src/code.py", "paths": ["src/app.txt"]},
            'path is "src/code.py" and paths[0] is "src/app.txt"',
        ),
        ({"offset": True, "path": "src/app.txt"}, "offset"),
        ({"tail": 2, "end_line": 2, "path": "src/app.txt"}, "end_line"),
        (
            {
                "paths": ["src/app.txt", "src/code.py"],
                "offset": 4,
                "limit": 3,
                "encoding": "cp1252",
            },
            'read(path="src/code.py", offset=4, limit=3, encoding="cp1252")',
        ),
        (
            {"paths": ["src/app.txt", "src/code.py"], "files": ["src/other.txt"]},
            "Conflicting values for path",
        ),
        # Two different paths are a conflict, not a choice.
        (
            {"path": "src/app.txt", "file_path": "src/code.py"},
            "Conflicting values for path",
        ),
        (
            {"path": "src", "pattern": "greet", "glob": "*.py", "output_mode": "content"},
            "read does not accept glob, output_mode. Pass one file path",
        ),
    ],
)
async def test_several_files_or_other_commands_fail_with_the_calls_to_send(
    project: Path, arguments: dict, message: str
) -> None:
    assert message in await rejected(project, arguments)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("offered", "advice"),
    [
        (None, " To change a file, call apply_patch."),
        (("read", "apply_patch"), " To change a file, call apply_patch."),
        (("read", "edit", "write"), " To change a file, call edit."),
        (("read",), ""),
    ],
)
async def test_a_command_that_changes_a_file_names_the_offered_edit_tool(
    project: Path, offered: tuple[str, ...] | None, advice: str
) -> None:
    registry = read_registry()
    context = replace(make_context(project), offered_tools=offered)
    arguments = {"command": "str_replace", "path": "src/app.txt", "old_str": "a", "new_str": "b"}

    result = await registry.dispatch(context, arguments)

    assert error(result) == (
        'read has no command "str_replace": it shows the file or lists the directory given as '
        f"path.{advice}"
    )


@pytest.mark.asyncio
async def test_pattern_on_a_file_shows_the_matching_lines(project: Path) -> None:
    file_state = FileReadState()

    result = await dispatch(
        project, {"file_path": "src/code.py", "pattern": "greet"}, file_state=file_state
    )

    assert content(result) == (
        '2 lines of src/code.py match "greet":\n5|     def greet(self):\n'
        "--\n10|     Greeter().greet()\n"
    )
    stale = file_state.check_stale("session-1", (project / "src/code.py").resolve())
    assert stale is None

    first = await dispatch(project, {"path": "src/code.py", "pattern": "greet", "limit": 1})
    assert first["data"]["next_offset"] == 10
    last = await dispatch(
        project,
        {"path": "src/code.py", "pattern": "greet", "offset": first["data"]["next_offset"]},
    )
    assert "10|     Greeter().greet()" in content(last)
    assert "next_offset" not in last["data"]

    # Filtering selects the complete line even when its matching word precedes
    # the character continuation. Each suggested offset advances within it.
    long_line = "greet " + "\u00e4" * 4000 + " END"
    (project / "long.txt").write_text(long_line + "\ngreet again\n", encoding="utf-8")
    offset = "1:1"
    for character in (1, 2001, 4001):
        result = await dispatch(project, {"path": "long.txt", "pattern": "greet", "offset": offset})
        page = content(result)
        gutter = "1| " if character == 1 else f"{offset}| "
        assert gutter + long_line[character - 1 : character + 1999] in page
        if character < 4001:
            offset = result["data"]["next_offset"]
            assert offset == f"1:{character + 2000}"
            assert f'offset="{offset}"' in page
            assert "greet again" not in page
        else:
            assert page.endswith(" END\n2| greet again\n")
            assert "next_offset" not in result["data"]


@pytest.mark.asyncio
@pytest.mark.parametrize("window", [{"view_range": [2, 4]}, {"start_line": 2, "end_line": 4}])
async def test_a_filtered_range_limits_the_search_and_its_context(
    project: Path, window: dict
) -> None:
    (project / "hits.txt").write_text("hit1 out\nbefore\nhit3\nafter\nhit5 out\nend\nhit7")
    args = {"path": "hits.txt", **window}
    registry = read_registry()
    for programmatic in (False, True):
        ctx = replace(make_context(project), programmatic=programmatic)
        found = await registry.dispatch(ctx, {**args, "pattern": "hit"})
        assert content(found).endswith("hit3\n")
        assert "hit1" not in content(found) and "next_offset" not in found["data"]
        context = await registry.dispatch(ctx, {**args, "pattern": "hit3", "context": 2})
        assert "before" in content(context) and "after" in content(context)
        assert "hit1" not in content(context) and "hit5" not in content(context)
        outside = await registry.dispatch(ctx, {**args, "pattern": "out", "context": 1})
        assert "before" not in content(outside) and "after" not in content(outside)
        assert "hit1" not in content(outside) and "hit5" not in content(outside)
        if programmatic:
            assert content(outside) == ""
        limited = await registry.dispatch(ctx, {**args, "pattern": "e", "limit": 1})
        assert "before" in content(limited) and limited["data"]["next_offset"] == 4
        paged = await registry.dispatch(ctx, {**args, "pattern": "hit3", "context": 2, "limit": 2})
        next_page = await registry.dispatch(
            ctx,
            {
                "path": "hits.txt",
                "pattern": "hit3",
                "context": 2,
                "view_range": [2, 4],
                "offset": paged["data"]["next_offset"],
            },
        )
        assert content(next_page).endswith("after\n")
        assert "before" not in content(next_page) and "next_offset" not in next_page["data"]


@pytest.mark.asyncio
async def test_a_limited_pattern_search_identifies_the_first_unchecked_line(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = project / "lines.txt"
    arguments = {"path": path.name, "pattern": "^hit$"}
    # Force both CRLF and the overlong physical line to span reads. A prefix of
    # line 2 or a later matching line must never contribute to the count.
    monkeypatch.setattr(_read_pattern, "_TEXT_STREAM_CHUNK_CHARACTERS", 4)
    monkeypatch.setattr(_read_pattern, "_LINE_LIMIT", 6)
    path.write_bytes(b"hit\r\nhit    \rhit")
    page = await dispatch(project, arguments)
    assert page["data"]["search_complete"] is False
    assert "offset=2" in content(page) and "1| hit" in content(page)
    assert "2| " not in content(page) and "3| " not in content(page)
    script = await read_registry().dispatch(
        replace(make_context(project), programmatic=True), arguments
    )
    assert script["data"]["search_complete"] is False
    assert script["data"]["content"] == "hit\n"
    assert script["data"]["note"]

    notebook = project / "notes.ipynb"
    notebook.write_text(json.dumps({"cells": [{"cell_type": "markdown", "source": ["long line"]}]}))
    extracted = await dispatch(project, {**arguments, "path": notebook.name})
    assert extracted["data"]["search_complete"] is False
    assert "Extracted text" in content(extracted)

    # Python word characters include superscript digits and exclude combining marks.
    path.write_text("e\u0301\nx\u00b2\n", encoding="utf-8")
    words = await dispatch(project, {**arguments, "pattern": r"^\w+$"})
    assert "2| x\u00b2" in content(words) and "1| " not in content(words)

    # Exact-size files finish, including lone CR; the next byte triggers an
    # incomplete result, even in an encoding with fewer characters than bytes.
    monkeypatch.setattr(_read_pattern, "_INPUT_LIMIT", 8)
    for value, complete in (("hit\r", True), ("hit\rX", False)):
        path.write_bytes(value.encode("utf-16-le"))
        page = await dispatch(project, {**arguments, "encoding": "utf-16-le"})
        assert page["data"].get("search_complete", True) is complete

    # The decoder's last short read still contains a complete line. A search
    # ending there succeeds, and an open search must not count the cut-off hit.
    monkeypatch.setattr(_read_pattern, "_TEXT_STREAM_CHUNK_CHARACTERS", 16)
    path.write_bytes(b"hit\nhit!\n")
    search = {"path": path.name, "pattern": "hit"}
    bounded = await dispatch(project, {**search, "view_range": [1, 1]})
    assert "search_complete" not in bounded["data"] and "1| hit" in content(bounded)
    page = await dispatch(project, search)
    assert page["data"]["search_complete"] is False
    assert "1| hit" in content(page) and "2| " not in content(page)
    assert "offset=2" in content(page)

    # A real engine deadline and the same deadline for an escaped literal.
    monkeypatch.setattr(_read_pattern, "_MATCH_SECONDS", 0)
    for raw, pattern in [(b"hit\n", "^hit$"), (b"hit.\n", r"hit\.")]:
        path.write_bytes(raw)
        page = await dispatch(project, {**arguments, "pattern": pattern})
        assert page["data"]["search_complete"] is False
        assert "offset=1" in content(page) and "1| hit" not in content(page)


@pytest.mark.asyncio
async def test_pattern_with_case_and_context_fields(project: Path) -> None:
    result = await dispatch(
        project,
        {"path": "src/code.py", "query": "GREETER", "-i": True, "context_lines": 1},
    )

    assert content(result) == (
        '2 lines of src/code.py match "GREETER":\n3| \n4| class Greeter:\n'
        "5|     def greet(self):\n--\n9| def main():\n10|     Greeter().greet()\n"
    )

    (project / "unicode.txt").write_text("ſK-İı\nßK-İı\n", encoding="utf-8")
    result = await dispatch(
        project, {"path": "unicode.txt", "pattern": "sk-ii", "ignore_case": True}
    )
    assert "1| ſK-İı" in content(result) and "2| " not in content(result)


@pytest.mark.asyncio
async def test_pattern_pages_keep_context_after_a_match_on_an_earlier_page(project: Path) -> None:
    args = {"path": "src/app.txt", "pattern": "^line 5$", "context": 2, "limit": 2}
    first = await dispatch(project, args)
    second = await dispatch(project, {**args, "offset": first["data"]["next_offset"]})
    third = await dispatch(project, {**args, "offset": second["data"]["next_offset"]})

    numbered_lines = [
        line
        for page in (first, second, third)
        for line in content(page).splitlines()
        if line.partition("|")[0].isdigit()
    ]
    assert numbered_lines == [f"{n}| line {n}" for n in range(3, 8)]
    assert "next_offset" not in third["data"]
    past_context = await dispatch(project, {**args, "offset": 8})
    assert not any(line.partition("|")[0].isdigit() for line in content(past_context).splitlines())


@pytest.mark.asyncio
async def test_pattern_that_is_not_a_regex_matches_as_text(project: Path) -> None:
    matched = await dispatch(project, {"path": "src/code.py", "pattern": "greet("})
    escaped = await dispatch(project, {"path": "src/code.py", "pattern": r"greet\("})
    missing = await dispatch(project, {"path": "src/code.py", "pattern": "absent"})

    assert content(matched) == (
        '2 lines of src/code.py match "greet(" (as plain text: it is not a valid regex):\n'
        "5|     def greet(self):\n--\n10|     Greeter().greet()\n"
    )
    assert content(missing) == 'No line of src/code.py matches "absent".'
    assert content(escaped).splitlines()[1:] == content(matched).splitlines()[1:]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "offered", "message"),
    [
        (
            {"path": "src", "pattern": "greet", "ignore_case": True},
            ("read", "bash"),
            f"src is a directory. Search the directory with rg in {SHELL_MODEL_NAME}.",
        ),
        (
            {"path": "src", "pattern": "greet"},
            ("read",),
            "src is a directory. Omit pattern to list the directory, "
            "then read a file from the list.",
        ),
        (
            {"path": "src/code.py", "pattern": "greet", "offset": -1},
            ("read",),
            "offset counts back from the end, which pattern cannot use; omit offset or give "
            "the line to start searching at",
        ),
    ],
)
async def test_a_pattern_the_read_cannot_apply_names_the_fix(
    project: Path, arguments: dict, offered: tuple[str, ...], message: str
) -> None:
    context = replace(make_context(project), offered_tools=offered)
    result = await read_registry().dispatch(context, arguments)

    assert error(result) == message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "window",
    [
        {"lines": 5},
        {"offset": True, "tail": 5},
        {"limit": "invalid", "lines": "1-3"},
        {"lines": {"start": 2, "from": 4, "end": 6}},
        {"lines": {"start": 2, "end": 3, "limit": 8}},
        {"offset": "2:1", "character": 4},
    ],
)
async def test_failed_translation_never_marks_the_file_as_read(project: Path, window: dict) -> None:
    file_state = FileReadState()

    await rejected(project, {"path": "src/app.txt", **window}, file_state=file_state)
    stale = file_state.check_stale("session-1", (project / "src/app.txt").resolve())
    assert stale is StaleReason.NEVER_READ
