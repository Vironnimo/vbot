"""apply_patch results: change previews, unchanged files and failure diagnostics."""

from __future__ import annotations

import ast
import json
import re

import pytest

from core.providers.adapter import tool_result_text
from core.tools._patch_report import edit_outcome
from core.tools.apply_patch import make_apply_patch_handler
from core.tools.file_state import FileReadState
from tests.core.tools.apply_patch_test_support import (
    apply,
    call,
    context,
    registry,
    text,
    update,
)


def test_long_line_preview_shows_the_change_and_surrounding_lines(tmp_path):
    path = tmp_path / "file.txt"
    old = "x" * 400 + "TARGET=old" + "z" * 100
    new = old.replace("TARGET=old", "TARGET=new")
    path.write_text("header\n" + old + "\nfooter\n", encoding="utf-8")
    # The failed second hunk makes the result show the changed region as it is now.
    result = apply(tmp_path, update(f"@@\n-{old}\n+{new}\n@@\n-missing\n+unused"))
    lines = text(result).splitlines()
    assert lines[1:3] == ["Updated file.txt (line 2):", "1| header"]
    assert lines[4] == "3| footer"
    assert lines[5].startswith("Failed: file.txt, hunk 2: ")
    # The long line is shown around the change, with its starting column in the gutter.
    assert lines[3].startswith("2:") and "TARGET=new" in lines[3] and len(lines[3]) <= 255
    assert path.read_text(encoding="utf-8") == "header\n" + new + "\nfooter\n"


def test_preview_keeps_first_and_last_region_and_reports_omission(tmp_path):
    path = tmp_path / "file.txt"
    gap = "s\n" * 3
    path.write_text(f"a=old\n{gap}b=old\n{gap}c=old\n", encoding="utf-8")
    # A failed last hunk makes the result show the changed regions.
    hunks = [f"@@\n-{key}=old\n+{key}=new" for key in "abc"]
    result = apply(tmp_path, update("\n".join([*hunks, "@@\n-missing\n+unused"])))
    assert (
        "\nUpdated file.txt (lines 1, 5, 9):\n1| a=new\n2| s\n-- (1 more changed place not shown)\n"
        "8| s\n9| c=new\nFailed: file.txt, hunk 4: "
    ) in text(result)


def test_nearby_changes_read_as_one_region(tmp_path):
    path = tmp_path / "file.txt"
    path.write_bytes(b"a=old\nseparator\nb=old\nseparator\nc=old\n")
    # A failed last hunk makes the result show the changed regions.
    hunks = [f"@@\n-{key}=old\n+{key}=new" for key in "abc"]
    result = apply(tmp_path, update("\n".join([*hunks, "@@\n-missing\n+unused"])))
    assert (
        "\nUpdated file.txt (lines 1, 3, 5):\n1| a=new\n2| separator\n3| b=new\n4| separator\n"
        "5| c=new\nFailed: file.txt, hunk 4: "
    ) in text(result)


@pytest.mark.parametrize(
    ("hunks", "result_text"),
    [
        (
            [f"@@\n-l{n}\n+new {n}" for n in range(1, 14, 2)],
            "Updated file.txt (lines 1, 3, 5, 7, 9 and 2 more places).",
        ),
        (["@@\n" + "\n".join(f"-l{n}" for n in range(1, 14))], "Updated file.txt (now empty)."),
        (
            ["@@\n-l2\n-l3\n-l4\n+combined"],
            "Updated file.txt (line 2; replaced lines 2-4):\n1| l1\n2| combined\n3| l5",
        ),
        # Removed lines carry the numbers the Agent read, and the region shows the
        # gap, since no line of the file names a removal.
        (
            ["@@\n l1\n-l2\n l3", "@@\n l4\n-l5\n-l6\n l7"],
            "Updated file.txt (removed lines 2, 5-6):\n1| l1\n2| l3\n3| l4\n4| l7",
        ),
        (
            ["@@\n-l1\n+one", "@@\n l3\n-l4\n l5"],
            "Updated file.txt (line 1; removed line 4):\n1| one\n2| l2\n3| l3\n4| l5",
        ),
    ],
)
def test_a_clean_change_names_its_places_and_shows_only_removals(tmp_path, hunks, result_text):
    (tmp_path / "file.txt").write_text("".join(f"l{n}\n" for n in range(1, 14)), encoding="utf-8")
    result = apply(tmp_path, update("\n".join(hunks)))
    assert text(result) == result_text


@pytest.mark.asyncio
async def test_python_receives_all_changed_places_and_the_failed_step(tmp_path):
    source = tmp_path / "file.txt"
    source.write_bytes("".join(f"line {n}\n" for n in range(1, 15)).encode())
    changes = [f"@@\n-line {n}\n+value {n}" for n in range(1, 14, 2)]
    patch = update("\n".join([*changes, "@@\n-absent\n+unused"]))
    result = await registry().dispatch(context(tmp_path, programmatic=True), {"patch": patch})
    assert result["ok"] and edit_outcome(text(result)) == "partial"
    assert "1, 3, 5, 7, 9, 11, 13" in text(result)
    assert "hunk 8" in text(result)
    assert source.read_text(encoding="utf-8").count("value") == 7


LABEL_OLD = '        "Savings 2 % p.a.": pd.Series('
LABEL_NEW = '        "Savings 2 % p.a. (1 year = 365 days)": pd.Series('
LABELS = f"# Concurrent explanation\n{LABEL_NEW}\n            values,\n        )\n"
FIRST = "@@\n alpha\n-one\n+first\n beta"
SECOND = "@@\n beta\n-two\n+second\n omega"


@pytest.mark.parametrize(
    ("before", "earlier", "patch", "content"),
    [
        # Add with the file's own content needs no read.
        (
            b"same\n",
            [],
            "*** Add File: file.txt\n+same",
            "file.txt already has this content. No file was changed.",
        ),
        *(
            (
                LABELS.replace("\n", ending).encode(),
                [],
                f"*** Update File: file.txt\n@@\n-{LABEL_OLD}\n+{LABEL_NEW}",
                "file.txt already contains this change. No file was changed.",
            )
            for ending in ("\n", "\r\n")
        ),
        (
            b"old\n",
            [],
            update("@@\n-old\n+new\n@@\n-new\n+old"),
            "The changes to file.txt cancel each other out, so it is the same as before.",
        ),
        (
            b"hi\n",
            [],
            "*** Move File: file.txt -> file.txt",
            "file.txt already has that name. No file was changed.",
        ),
        (
            b"hi\n",
            [],
            "*** Move File: file.txt -> temp.txt\n*** Move File: temp.txt -> file.txt",
            "The changes to file.txt cancel each other out, so it is the same as before.",
        ),
        # Retried hunks are not applied twice.
        (
            b"alpha\none\nbeta\ntwo\nomega\n",
            [update(FIRST), update(FIRST + "\n@@\n beta\n" + SECOND)],
            update(FIRST + "\n" + SECOND),
            None,
        ),
    ],
)
def test_changes_already_made_leave_the_file_untouched(tmp_path, before, earlier, patch, content):
    path = tmp_path / "file.txt"
    path.write_bytes(before)
    for applied in earlier:
        assert apply(tmp_path, applied)["ok"]
    current = path.read_bytes(), path.stat().st_mtime_ns

    result = apply(tmp_path, patch)

    assert result["ok"] and edit_outcome(text(result)) == "unchanged", result
    if content is not None:
        assert text(result) == content
    assert path.read_bytes() == current[0]
    # Changes that cancel each other out are written one after the other.
    if "cancel each other out" not in text(result):
        assert path.stat().st_mtime_ns == current[1]
    assert [entry.name for entry in tmp_path.iterdir()] == ["file.txt"]


@pytest.mark.parametrize(
    ("before", "patch", "reports"),
    [
        (
            ["a", "b"],
            "*** Move File: b -> c\n*** Move File: a -> b",
            ["Moved b to c.", "Moved a to b."],
        ),
        (
            ["a"],
            "*** Move File: a -> b\n*** Move File: b -> c\n*** Add File: b\n+new",
            ["Moved a to c.", "Created b (1 line)."],
        ),
        (
            ["a"],
            "*** Move File: a -> b\n*** Add File: a\n+new\n*** Move File: a -> c",
            ["Moved a to b.", "Created c (1 line)."],
        ),
        (
            ["a", "b"],
            "*** Delete File: b\n*** Move File: a -> b\n*** Move File: b -> c",
            ["Deleted b.", "Moved a to c."],
        ),
        (
            [],
            "*** Add File: a\n+new\n*** Move File: a -> b\n*** Delete File: b",
            ["The changes to a cancel each other out, so it is the same as before."],
        ),
    ],
)
def test_moves_report_each_original_file_once_when_names_are_reused(
    tmp_path, before, patch, reports
):
    for name in before:
        (tmp_path / name).write_bytes(f"{name}\n".encode())

    result = apply(tmp_path, patch)

    assert result["ok"], result
    assert sorted(text(result).splitlines()) == sorted(reports)


MATCH = "The unchanged lines match file.txt line 2:\n1| start();\n2| summary();\n"
UNPREFIXED = (
    "The patch line 'final();' is not in file.txt. That patch line has no + prefix, so it "
    "must already be in the file; if it is new, start it with +.\n"
)


@pytest.mark.parametrize(
    ("locator", "tail"),
    [
        (" summary();", MATCH),
        ("summary();", MATCH),
        ("@@ summary();", None),
        # A new line written without its +.
        (" summary();\nfinal();", UNPREFIXED),
    ],
)
def test_context_only_patch_changes_nothing_and_shows_where_it_matches(tmp_path, locator, tail):
    path = tmp_path / "file.txt"
    path.write_bytes(b"start();\rsummary();\r")

    result = apply(tmp_path, f"*** Update File: file.txt\n@@\n{locator}\n*** End Patch")

    assert result["error"]["code"] == "no_changes"
    assert path.read_bytes() == b"start();\rsummary();\r"
    if tail is not None:
        assert text(result).startswith(
            "No file was changed.\nThe patch changes nothing: it has no - or + line"
        )
        assert text(result).endswith(tail.removesuffix("\n"))


@pytest.mark.asyncio
async def test_context_only_patch_shows_the_lines_around_each_occurrence(tmp_path):
    lines = [f"line {number}" for number in range(1, 13)]
    lines[2] = lines[9] = "    return total"
    (tmp_path / "file.txt").write_text("\n".join(lines) + "\n")

    arguments = {"patch": update("@@\n     return total")}
    result = await call(tmp_path, arguments)

    assert result["error"]["code"] == "no_changes"
    assert (
        "The unchanged lines occur 2 times in file.txt:\n"
        "1| line 1\n2| line 2\n3|     return total\n4| line 4\n5| line 5\n"
        "--\n"
        "8| line 8\n9| line 9\n10|     return total\n11| line 11\n12| line 12\n"
    ) in text(result)
    assert text(result).startswith("No file was changed.\n")

    # Show the first three excerpts but still count every occurrence.
    (tmp_path / "file.txt").write_text("\n".join(lines * 2) + "\n")
    repeated = await call(tmp_path, arguments)
    assert repeated["error"]["code"] == "no_changes"
    assert "4" in text(repeated).split("1|", 1)[0]
    assert "15|     return total" in text(repeated)
    assert "22|     return total" not in text(repeated)


@pytest.mark.asyncio
async def test_missing_old_string_shows_closest_text_and_existing_new_text(tmp_path):
    (tmp_path / "a.py").write_bytes(b"def f():\n    return 1\n")
    (tmp_path / "b.py").write_bytes(b"x = 3\n")
    (tmp_path / "c.py").write_bytes(b"x = 5\ny = 2\n")
    result = await call(
        tmp_path, {"file_path": "a.py", "old_string": "def f():\n    return 2", "new_string": "x"}
    )
    assert result["error"]["message"] == (
        "No file was changed.\n"
        "a.py: old_string was not found.\nThe closest text in the file, lines 1-2:\n"
        "1| def f():\n2|     return 1\nFirst difference, line 2, character 12: the file has "
        "'    return 1' where old_string has '    return 2'."
    )
    done = await call(tmp_path, {"file_path": "b.py", "old_string": "x = 1", "new_string": "x = 3"})
    assert "The new text already occurs at line 1" in text(done)
    # What remains of a deletion occurs anyway and proves nothing.
    leftover = await call(
        tmp_path, {"file_path": "c.py", "old_string": "x = 1\ny = 2", "new_string": "y = 2"}
    )
    assert "already occurs" not in text(leftover)
    # Swarm run 2026-10-20: new text that is only part of a line proves nothing either,
    # since the edit would have replaced the rest of the line too.
    (tmp_path / "d.ps1").write_bytes(b'log "total;")\n')
    partial = await call(
        tmp_path,
        {"file_path": "d.ps1", "old_string": 'log ("total;")', "new_string": 'log "total;"'},
    )
    assert partial["error"]["code"] == "text_not_found"
    assert "already occurs" not in text(partial)
    # Nor does it keep an old_string copied with errors from being matched.
    (tmp_path / "e.py").write_bytes(b"value = compute(a, b)  # total\n")
    copied = await call(
        tmp_path,
        {
            "file_path": "e.py",
            "old_string": "value = compute(a,b)  # total",
            "new_string": "value = compute(a, b)",
        },
    )
    assert copied["ok"]
    assert (tmp_path / "e.py").read_bytes() == b"value = compute(a, b)\n"


@pytest.mark.parametrize(
    ("body", "lead", "report"),
    [
        (
            "@@\n-gamma delta epsilon zeta eta theta iota kappa lambda\n+changed",
            "the lines to replace were not found.",
            "The patch line 'gamma delta epsilon zeta eta theta iota kappa lambda' is not in the "
            "file. A - line names a line to remove, so it must match a line of the file.",
        ),
        # Session shape: new lines before the first + line were written without +. A block
        # without - lines replaces nothing: what was not found are its context lines.
        (
            "@@\n        'gamma delta epsilon zeta eta theta',\n+    ):\n beta",
            "the context lines around the + lines were not found.",
            "The patch line \"'gamma delta epsilon zeta eta theta',\" is not in the file. "
            "That patch line has no + prefix, so it must already be in the file; if it is new, "
            "start it with +.",
        ),
        # An unchanged line away from + lines is not a new line missing its +.
        (
            "@@\n gamma delta epsilon zeta eta theta iota kappa\n-beta\n+changed",
            "the lines to replace were not found.",
            "The patch line 'gamma delta epsilon zeta eta theta iota kappa' is not in the file. "
            "A line without + or - is unchanged, so it must match a line of the file.",
        ),
    ],
)
def test_missing_hunk_without_close_candidate_names_a_line_the_file_lacks(
    tmp_path, body, lead, report
):
    path = tmp_path / "file.txt"
    path.write_bytes(b"alpha\nbeta\n")
    result = apply(tmp_path, update(body))
    assert result["error"] == {
        "code": "text_not_found",
        "message": f"No file was changed.\nfile.txt: {lead}\n{report} "
        'read(path="file.txt") shows its current content.',
    }
    assert path.read_bytes() == b"alpha\nbeta\n"


def test_closest_candidates_are_raw_reusable_and_never_applied(tmp_path):
    path = tmp_path / "file.txt"
    before = "prefix\ndef deploy():\n    timeout = 30\n    retries = 5\n"
    path.write_text(before, encoding="utf-8")
    result = apply(
        tmp_path,
        "*** Add File: other.txt\n+done\n*** Update File: file.txt\n"
        "@@\n def deploy():\n-    completely unrelated declaration\n"
        "+    timeout = 60\n     retries = 5",
    )
    assert text(result).startswith("1 of 2 changes applied; 1 did not.")
    assert text(result).endswith(
        "\nCreated other.txt (1 line).\n"
        "Failed: file.txt: the lines to replace were not found.\n"
        "The closest text in the file, lines 2-4:\n"
        "2| def deploy():\n3|     timeout = 30\n4|     retries = 5\n"
        "First difference, line 3, character 5: the file has '    timeout = 30' where the patch "
        "has '    completely unrelated declaration'."
    )
    assert path.read_text(encoding="utf-8") == before
    assert (tmp_path / "other.txt").read_bytes() == b"done\n"


@pytest.mark.parametrize("bad_index", [0, 6])
def test_failed_hunk_report_shows_the_file_as_it_is_now(tmp_path, bad_index):
    path = tmp_path / "file.txt"
    before = "".join(f"setting_{i}=old\n" for i in range(7))
    path.write_text(before, encoding="utf-8")
    hunks = [
        f"@@\n-setting_{i}=old\n+setting_{i}=new"
        if i != bad_index
        else "@@\n-unrelated missing declaration\n+replacement"
        for i in range(7)
    ]
    result = apply(tmp_path, update("\n".join(hunks)))
    assert result["ok"]
    expected = before
    for i in range(7):
        if i != bad_index:
            expected = expected.replace(f"setting_{i}=old", f"setting_{i}=new")
    assert path.read_text(encoding="utf-8") == expected
    # One region shows the file as it is now, including the unchanged line.
    shown = "\n".join(f"{i + 1}| {line}" for i, line in enumerate(expected.splitlines()))
    assert text(result).startswith("6 of 7 changes applied; 1 did not.")
    places = "lines 2-7" if bad_index == 0 else "lines 1-6"
    assert text(result).endswith(
        f"\nUpdated file.txt ({places}):\n{shown}\n"
        f"Failed: file.txt, hunk {bad_index + 1}: the lines to replace were not found.\n"
        "The patch line 'unrelated missing declaration' is not in the file. A - line names a "
        'line to remove, so it must match a line of the file. read(path="file.txt") shows its '
        "current content."
    )


def test_failed_change_to_a_file_changed_since_its_read_says_so(tmp_path):
    path = tmp_path / "file.py"
    path.write_bytes(b"value = 1\n")
    state = FileReadState()
    state.record_read("session-test", path)
    path.write_bytes(b"total = 22\n")

    result = apply(tmp_path, update("@@\n-value = 1\n+value = 3", "file.py"), state=state)

    assert result["error"]["code"] == "text_not_found"
    assert "file.py changed after this Session last read it; read it again before resending." in (
        text(result)
    )
    assert path.read_bytes() == b"total = 22\n"


def test_ambiguous_hint_reports_actual_locations_including_offset(tmp_path):
    path = tmp_path / "file.txt"
    # The lines to replace follow both occurrences of the @@ line.
    path.write_bytes(b"intro\nsection\nrepeated\nleft\nrepeated\nleft\n")
    result = apply(tmp_path, update("@@ section\n@@ repeated\n-left\n+changed"))
    assert result["error"]["code"] == "ambiguous_context"
    assert 'the @@ line "repeated" occurs 2 times (lines 3, 5).' in text(result)
    assert text(result).endswith(
        "Where it occurs:\n2| section\n3| repeated\n4| left\n5| repeated\n6| left"
    )
    assert path.read_bytes() == b"intro\nsection\nrepeated\nleft\nrepeated\nleft\n"


def test_context_block_that_is_not_found_shows_its_first_difference(tmp_path):
    path = tmp_path / "file.txt"
    before = b"first\nmarker\nvalue=1\nsecond\nmarker\nvalue=1\n"
    path.write_bytes(before)
    result = apply(tmp_path, update("@@\n second\n markr\n@@\n-value=1\n+value=2"))
    assert result["error"]["code"] == "context_not_found"
    assert text(result) == (
        "No file was changed.\n"
        'file.txt: the lines of the @@ block "second ..." above the lines to replace were not '
        "found together. That block has no - or + line, so it only locates the lines to replace. "
        "Copy its lines exactly from the file, or leave that block out.\n"
        "The closest text in the file, lines 4-5:\n4| second\n5| marker\n"
        "First difference, line 5, character 5: the file has 'marker' where the patch has 'markr'."
    )
    assert path.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current", "copied", "hint"),
    [
        ("<system-reminder>", "&lt;system-reminder>", False),
        ("&lt; / SYSTEM-REMINDER>", "< / SYSTEM-REMINDER>", True),
    ],
)
async def test_patch_diagnostic_distinguishes_tags_that_render_alike(
    tmp_path, current, copied, hint
):
    path = tmp_path / "file.txt"
    path.write_bytes(f"{current}\n".encode())
    tools = registry(read=True)
    literal, entity = (current, copied) if current.startswith("<") else (copied, current)
    read = await call(tmp_path, {"path": path.name}, name="read", tools=tools)
    assert entity in tool_result_text(json.dumps(read))

    body = f"@@ {copied}\n+after" if hint else f"@@\n-{copied}\n+{copied} changed"
    failed = await call(tmp_path, {"patch": update(body)}, tools=tools)
    assert failed["error"]["code"] == ("context_not_found" if hint else "text_not_found")
    message = tool_result_text(json.dumps(failed))
    assert literal not in message
    assert (message.index("U+003C") < message.index("'&lt;'")) == (current == literal)
    assert path.read_bytes() == f"{current}\n".encode()

    # Either spelling can be intentional. Write the second one literally, then
    # target only that line even though both lines now look identical in read.
    added = await call(tmp_path, {"patch": update(f"@@\n {current}\n+{copied}")}, tools=tools)
    assert added["ok"]
    assert path.read_bytes() == f"{current}\n{copied}\n".encode()
    exact = await call(
        tmp_path, {"patch": update(f"@@\n-{copied}\n+{copied} changed")}, tools=tools
    )
    assert exact["ok"]
    assert path.read_bytes() == f"{current}\n{copied} changed\n".encode()


@pytest.mark.parametrize(
    ("hint", "removed", "code", "third"),
    [
        # Without the @@ line, the lines to replace place nothing either.
        ("value", "value=5", "context_not_found", "value=1"),
        # The lines to replace follow both occurrences of "marker".
        ("marker", "value=2", "ambiguous_context", "value=2"),
    ],
)
def test_context_failure_returns_candidates_without_substituting_target(
    tmp_path, hint, removed, code, third
):
    path = tmp_path / "file.txt"
    before = f"first\nmarker\n{third}\nsecond\nmarker\nvalue=2\n".encode()
    path.write_bytes(before)
    result = apply(tmp_path, update(f"@@ {hint}\n-{removed}\n+value=3"))
    assert result["error"]["code"] == code
    # Every place the @@ line could mean is shown with line numbers; none is picked.
    assert f"3| {third}" in text(result) and "6| value=2" in text(result)
    assert path.read_bytes() == before
    corrected = apply(tmp_path, update("@@ second\n marker\n-value=2\n+value=3"))
    assert text(corrected) == "Updated file.txt (line 6)."
    assert path.read_bytes() == f"first\nmarker\n{third}\nsecond\nmarker\nvalue=3\n".encode()


@pytest.mark.parametrize(
    ("before", "body", "listed"),
    [
        (
            'import os\n\n    g = Greeter("world")  # hi\n    h = Greeter("world")\n',
            '@@\n import os\n-Greeter("world")\n+Greeter("mars")',
            "The patch line 'Greeter(\"world\")' is only part of lines 3, 4. Each patch line is "
            "a whole line, so copy all of the line you mean:\n"
            '3|     g = Greeter("world")  # hi\n4|     h = Greeter("world")\n',
        ),
        # Inside many lines, the closest texts are shown instead.
        (
            "".join(f"{prefix}_x = compute(1)\n" for prefix in "abcde"),
            "@@\n-x = compute(1)\n+y",
            "The closest texts in the file:\n1| a_x = compute(1)\n",
        ),
        # Session shapes: short text inside an unrelated line occurs there by chance.
        (
            "start = 0\nnote = 'a false-pass shape'\n",
            "@@\n start = 0\n-pass\n+return",
            "The patch line 'pass' is not in the file.",
        ),
        (
            "start = 0\nA, B, C = 0, 1, 2\n",
            "@@\n start = 0\n-1,\n+3,",
            "First difference, line 2, character 1: the file has 'A, B, C = 0, 1, 2' where the "
            "patch has '1,'.",
        ),
    ],
)
def test_patch_line_inside_longer_lines_names_those_lines(tmp_path, before, body, listed):
    (tmp_path / "file.txt").write_bytes(before.encode())
    result = apply(tmp_path, update(body))
    assert result["error"]["code"] == "text_not_found"
    # The error ends with the listed lines.
    assert listed in f"{text(result)}\n"
    assert ("is only part of" in text(result)) is ("Greeter" in before)


WRAPPED_CALL = "def f(a, b):\n    result = compute(a,\n                     b)\n    return result\n"
LOGGED = (
    '    log(\'Total " + str(total) + " is more than the configured limit allows; check the rows.")'
)
FIRST_DIFFERENCE_CASES = {
    # An unprefixed line between additions that the file lacks there names the prefix.
    "unprefixed": (
        "def total(values):\n    result = 0\n    for value in values:\n"
        "        result += value\n    return result\n\n\ndef other():\n    pass\n",
        "@@\n     result = 0\n+    if not values:\n+        raise ValueError(\n"
        '            "values must not be empty")\n+    checked = True\n'
        "     for value in values:\n         result += value\n     return result_value",
        "First difference, line 3, character 5: the file has '    for value in values:' where "
        "the patch has '           \"values must not be empty\")'.\n"
        "That patch line has no + prefix, so it must already be in the file there; "
        "if it is new, start it with +.\n",
    ),
    # Session shape: the last line, right after the + lines, was written without +.
    # A line written without + before a block's first + line is read as unchanged.
    "leading": (
        "def f():\n    return 1\n\n\ndef g():\n    pass\n",
        "@@\n def f():\n     return 1\n \n# first note line\n+# second note line\n \n def g():",
        "First difference, line 4, character 1: the file has '' where the patch has "
        "'# first note line'.\n"
        "That patch line has no + prefix, so it must already be in the file there; "
        "if it is new, start it with +.\n",
    ),
    # New lines without a prefix shift the copy; the difference is still found.
    "shifted": (
        "".join(f"line_{index:02d} = {index}\n" for index in range(1, 12))
        + "\nPATTERNS = {\n    'a': 1,\n    'b': 2,\n}\n\n\ndef check(rows):\n    return rows\n",
        "@@\n PATTERNS = {\n     'a': 1,\n"
        "+    # a long explanatory comment about the new pattern entry\n"
        "     # and its continuation line that the Agent forgot to mark as added text\n"
        "+    'c': 3,\n     'b': 2,\n }\n \n \n-def check(rows):\n+def check(rowz):\n"
        "     return rowz",
        # Both lines share the quotes, so a ' in one is not read as a difference.
        "First difference, file line 15, character 5; copied line 3, character 5",
    ),
    # Reworded lines are compared with their counterpart, not a quote line.
    "reworded": (
        "".join(f"value_{index:02d} = compute({index})\n" for index in range(1, 21))
        + '\n\ndef describe():\n    """Describe the table.\n\n'
        "    Each row lists the owner and the date it was last checked.\n"
        "    Rows without an owner are skipped.\n    The order follows the file.\n"
        '    """\n    return rows\n',
        "@@ def describe():\n"
        "     Each record names its owner and the time of the last review.\n"
        '     Records that have no owner are left out.\n     """\n+    rows = load()',
        "First difference, file line 26, character 11; copied line 1, character 11",
    ),
    # Joined lines are compared from the first of them.
    "joined": (
        "".join(f"value_{index:02d} = compute({index})\n" for index in range(1, 21))
        + "\n\ndef owners(table, owner):\n"
        "    query = select(table.c.name, table.c.owner,\n"
        "                   from_=table, limit=100)\n"
        "    rows = run(query)\n    return [row.name for row in rows]\n",
        "@@ def owners(table, owner):\n"
        "     query = select(table.c.title, from_=table, limit=100)\n"
        "     rows = execute(query)\n-    return [row.title for row in rows]\n"
        "+    return sorted(row.title for row in rows)",
        "First difference, file line 24, character 28; copied line 1, character 28",
    ),
    # Long new lines without a prefix do not hide the copied ones.
    "hidden": (
        "".join(f"value_{index:02d} = compute({index})\n" for index in range(1, 40))
        + "\n\ndef parse(tokens):\n    head = tokens[0]\n    rest = tokens[1:]\n"
        + "    return head, rest\n"
        + "".join(f"other_{index:02d} = compute({index})\n" for index in range(1, 40)),
        "@@\n def parse(tokens):\n     head = tokens[0]\n"
        "+    # Validate the token stream before splitting it into head and rest parts.\n"
        "     # An empty stream has no head, so it is rejected here with a clear message\n"
        "     # instead of failing later with an IndexError deep inside the parser code.\n"
        "+    if not tokens:\n+        raise ValueError('empty')\n"
        "     rest = tokens[1:]\n     return head, rst",
        "The closest text in the file, lines 42-47:\n42| def parse(tokens):\n",
    ),
    # An old_string that starts inside its first line, or ends inside its last, matches
    # only with the file's whitespace at its line breaks: the line that lost its
    # indentation differs, not the first line.
    "starts-inside": (
        WRAPPED_CALL,
        {"old_string": "compute(a,\nb)\n    return result", "new_string": "x"},
        "First difference, line 3, character 1: the file has '                     b)' where "
        "old_string has 'b)'; only the whitespace at the start of the line differs.\n",
    ),
    "ends-inside": (
        WRAPPED_CALL,
        {
            "old_string": "    result = compute(a,\n                     b)\nretur",
            "new_string": "x",
        },
        "First difference, line 4, character 1: the file has '    return result' where "
        "old_string has 'retur'; only the whitespace at the start of the line differs.\n",
    ),
    "starts-inside-and-differs": (
        WRAPPED_CALL,
        {"old_string": "compute(a,\n                     c)\n    return result", "new_string": "x"},
        "First difference, line 3, character 22: the file has '                     b)' where "
        "old_string has '                     c)'.\n",
    ),
    # Whole lines match with other indentation: the line that really differs is named.
    "whole-lines": (
        WRAPPED_CALL,
        {"old_string": "    result = compute(a,\nb)\n    return total", "new_string": "x"},
        "First difference, line 4, character 12: the file has '    return result' where "
        "old_string has '    return total'.\n",
    ),
    # Swarm run 2026-10-20: a whole 120-character line hid that only its last quote
    # differed. A long line shows from shortly before its difference on.
    "long-line": (
        f"def check(total):\n{LOGGED}\n    return total\n",
        {"old_string": f"{LOGGED[:-2]}')\n    return totals_by_owner", "new_string": "x"},
        "First difference, file line 2, character 92; copied line 1, character 92 "
        "(excerpts truncated):",
    ),
    # Session 2026-10-21: a sentence copied from inside a long line, with one word
    # changed, compares from where it starts there, not from the line's start.
    "inside-a-long-line": (
        f"def check(total):\n{LOGGED}\n    return total\n",
        {"old_string": "is more than the configured limit permits; check", "new_string": "x"},
        "First difference, file line 2, character 69; copied line 1, character 35 "
        "(excerpts truncated):",
    ),
}


@pytest.mark.parametrize("case", FIRST_DIFFERENCE_CASES)
def test_first_difference_is_aligned_with_the_copied_lines(tmp_path, case):
    before, body, expected = FIRST_DIFFERENCE_CASES[case]
    path = tmp_path / "file.py"
    path.write_bytes(before.encode())
    if isinstance(body, dict):
        result = make_apply_patch_handler(FileReadState())(
            context(tmp_path), {"path": "file.py", **body}
        )
    else:
        result = apply(tmp_path, update(body, "file.py"))
    assert result["error"]["code"] == "text_not_found"
    # The error ends with the excerpt.
    assert expected in f"{text(result)}\n"
    assert path.read_bytes() == before.encode()
    if case == "unprefixed":
        marked = body.replace('\n            "values', '\n+            "values')
        assert "no + prefix" not in text(apply(tmp_path, update(marked, "file.py")))
    if case in {"shifted", "hidden"}:
        assert "no + prefix" in text(result)
    if case == "hidden":
        assert "No similar text" not in text(result)
        assert "First difference, file line 44, character 5; copied line 3" in text(result)
        assert "File characters 1-21: '    rest = tokens[1:]'" in text(result)
    if case == "long-line":
        assert """At the mismatch: '"' in the file, "'" in old_string.""" in text(result)


def test_a_rewritten_line_is_compared_with_the_line_of_its_name(tmp_path):
    # The copied EQ_OPS line shares more signs with RANGE_OPS than with its own line.
    before = (
        "".join(f"value_{index:02d} = compute({index})\n" for index in range(1, 21))
        + '\nEQ_OPS = {"=", "=="}\nRANGE_OPS = {">", ">=", "<", "<="}\n\n\n'
        "def check(op):\n    return op in EQ_OPS\n"
    )
    path = tmp_path / "file.py"
    path.write_bytes(before.encode())
    result = apply(
        tmp_path,
        update(
            '@@\n-EQ_OPS = frozenset({"=", "==", "IS"})\n'
            '-RANGE_OPS = frozenset({"<", "<=", ">", ">="})\n'
            '+EQ_OPS = frozenset({"=", "=="})',
            "file.py",
        ),
    )
    message = text(result)
    assert result["error"]["code"] == "text_not_found"
    assert path.read_bytes() == before.encode()
    # The window, then the first differing line: EQ_OPS at line 22, quoted as the file has it.
    assert re.findall(r"\blines? (\d+(?:-\d+)?)", message) == ["22-23", "22"]
    assert repr('EQ_OPS = {"=", "=="}') in message
    assert repr('RANGE_OPS = {">", ">=", "<", "<="}') not in message


def _read_calls(message):
    """Interpret the displayed calls as a caller would, without inventing offsets."""
    calls = []
    for match in re.finditer(r"read\([^\n]*?\)", message):
        node = ast.parse(match[0], mode="eval").body
        assert isinstance(node, ast.Call)
        calls.append({item.arg: ast.literal_eval(item.value) for item in node.keywords})
    return calls


DIFFERENCE = re.compile(
    r"First difference, file line (?P<line>\d+), character (?P<character>\d+); "
    r"copied line (?P<copy_line>\d+), character (?P<copy_character>\d+) \(excerpts truncated\):\n"
    r"File characters (?P<file_start>\d+)-(?P<file_end>\d+): '(?P<file>[^\n]*)'\n"
    r"(?:The patch|old_string) characters (?P<copy_start>\d+)-(?P<copy_end>\d+): "
    r"'(?P<copy>[^\n]*)'\n"
)


def _excerpts(message: str) -> dict[str, object]:
    # The error ends with the excerpts.
    found = DIFFERENCE.search(f"{message}\n")
    assert found, message
    parts: dict[str, object] = {
        key: int(value) for key, value in found.groupdict().items() if value.isdigit()
    }
    parts["file"], parts["copy"] = found["file"], found["copy"]
    return parts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ending", "shape"), [("\n", "patch"), ("\r\n", "old_string"), ("\r", "patch")]
)
async def test_long_mismatch_is_visible_and_read_continuation_recovers(tmp_path, ending, shape):
    name = "café file.txt"
    path = tmp_path / name
    actual = "\t" + "café 🙂 " * 230 + "setting_111" + " suffix" * 60
    wanted = "    " + actual[1:].replace("setting_111", "setting_123")
    before = ending.join(("header", actual, "tail", "")).encode()
    path.write_bytes(before)
    tools = registry(read=True)
    arguments = (
        {"patch": update(f"@@\n-{wanted}\n+changed", name)}
        if shape == "patch"
        else {"path": name, "old_string": wanted, "new_string": "changed"}
    )

    result = await call(tmp_path, arguments, tools=tools)

    assert result["error"]["code"] == "text_not_found"
    assert path.read_bytes() == before
    message = text(result)
    assert len(message) < 2500
    difference = _excerpts(message)
    # Earlier indentation differences must not hide the actual conflicting value.
    assert (difference["line"], difference["copy_line"]) == (2, 1)
    assert difference["character"] == actual.index("111") + 2
    assert difference["copy_character"] == wanted.index("123") + 2
    assert difference["file"] == actual[difference["file_start"] - 1 : difference["file_end"]]
    assert difference["copy"] == wanted[difference["copy_start"] - 1 : difference["copy_end"]]
    assert "setting_111" in difference["file"] and "setting_123" in difference["copy"]
    assert len(difference["file"]) <= 240 and len(difference["copy"]) <= 240
    calls = _read_calls(message)
    assert calls == [{"path": name, "offset": "2:1201", "limit": 1}]
    continued = await call(tmp_path, calls[0], tools=tools, name="read")
    continued_line = continued["data"]["content"].split("\n")[0]
    assert continued_line == "2:1201| " + actual[1200:]
    # The initial raw candidate plus the returned continuation are a reusable locator.
    prefix = next(line.partition("| ")[2] for line in message.split("\n") if line.startswith("2| "))
    recovered = prefix + continued_line.partition("| ")[2]
    assert recovered == actual
    corrected = await call(
        tmp_path, {"patch": update(f"@@\n-{recovered}\n+changed", name)}, tools=tools
    )
    assert text(corrected) == f"Updated {name} (line 2)."
    assert path.read_bytes() == ending.join(("header", "changed", "tail", "")).encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["file", "copy"])
async def test_missing_suffix_keeps_end_of_line_and_extra_text_visible(tmp_path, side):
    shorter = "shared text " * 180
    if side == "file":
        # A shorter old_string inside one line would match that part, so a next line follows.
        content, old = f"header\n{shorter}extra_value\ntail\n", f"{shorter}\ntail"
    else:
        content, old = f"{shorter}\n", f"{shorter}extra_value"
    (tmp_path / "file.txt").write_bytes(content.encode())

    result = await call(tmp_path, {"path": "file.txt", "old_string": old, "new_string": "x"})

    difference = _excerpts(text(result))
    assert difference["character"] == difference["copy_character"] == len(shorter) + 1
    assert difference[side].endswith("extra_value")
    assert difference["copy" if side == "file" else "file"].endswith("shared text ")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("count", "first", "resume"),
    [
        (12, 0, 9),
        # Overlapping closest excerpts merge; one continuation follows all of them.
        (30, 10, 18),
    ],
)
async def test_candidate_cut_between_lines_resumes_at_next_line(tmp_path, count, first, resume):
    lines = [f"section_{index} = value_{index}" for index in range(count)]
    before = "\n".join(lines) + "\n"
    path = tmp_path / "file.txt"
    path.write_bytes(before.encode())
    tools = registry(read=True)
    result = await call(
        tmp_path,
        {
            "path": "file.txt",
            "old_string": "\n".join(lines[first : first + 12]).replace("value_10", "value_99")
            + "\n",
            "new_string": "changed",
            "replace_all": True,
        },
        tools=tools,
    )
    assert result["error"]["code"] == "text_not_found"
    assert path.read_bytes() == before.encode()
    assert "value_10" in text(result) and "value_99" in text(result)
    assert f"\n{resume - 1}| " in text(result) and f"\n{resume}| " not in text(result)
    calls = _read_calls(text(result))
    assert calls == [{"path": "file.txt", "offset": f"{resume}:1", "limit": 4}]
    continued = await call(tmp_path, calls[0], tools=tools, name="read")
    assert continued["data"]["content"].split("\n")[:4] == [
        f"{number}| {lines[number - 1]}" for number in range(resume, resume + 4)
    ]


@pytest.mark.asyncio
async def test_ambiguous_long_lines_preserve_each_read_continuation(tmp_path):
    line = "repeated " * 200 + "tail_value"
    before = f"{line}\nseparator\n{line}\n"
    path = tmp_path / "file.txt"
    path.write_bytes(before.encode())
    tools = registry(read=True)
    result = await call(tmp_path, {"patch": update(f"@@\n-{line}\n+changed")}, tools=tools)
    assert result["error"]["code"] == "ambiguous_match"
    assert path.read_bytes() == before.encode()
    calls = _read_calls(text(result))
    assert calls == [
        {"path": "file.txt", "offset": "1:241", "limit": 1},
        {"path": "file.txt", "offset": "3:241", "limit": 1},
    ]
    for read_call in calls:
        continued = await call(tmp_path, read_call, tools=tools, name="read")
        assert continued["data"]["content"].split("\n")[0] == (
            f"{read_call['offset']}| {line[240:]}"
        )


@pytest.mark.asyncio
async def test_ambiguous_places_far_apart_in_one_long_line_each_show_their_text(tmp_path):
    # Swarm run 2026-10-12: old_string occurred several times in a one-line JSON file,
    # and the report showed only the line's first 240 characters, none of the places.
    item = '{"id": "t%d", "notes": "%s", "done": false}'
    line = "[" + ", ".join(item % (n, "word " * (60 + n)) for n in range(4)) + "]"
    (tmp_path / "tasks.json").write_bytes(f"{line}\n".encode())
    old = '"done": false'
    places = [match.start() + 1 for match in re.finditer(re.escape(old), line)]

    result = await call(
        tmp_path,
        {"path": "tasks.json", "old_string": old, "new_string": '"done": true'},
        name="edit",
    )

    assert result["error"]["code"] == "ambiguous_match"
    assert (tmp_path / "tasks.json").read_bytes() == f"{line}\n".encode()
    message = text(result)
    head = message.split("\n")[1]
    assert all(str(place) in head for place in places[:3])
    # Each place shows in an excerpt numbered line:character, as read continues a line.
    excerpts = [
        (int(found["character"] or 1), found["text"])
        for found in re.finditer(r"^1(?::(?P<character>\d+))?\| (?P<text>.*)$", message, re.M)
    ]
    for start, shown in excerpts:
        assert line[start - 1 : start - 1 + len(shown)] == shown
    for place in places[:3]:
        assert any(
            start <= place and place + len(old) <= start + len(shown) for start, shown in excerpts
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("old", "start", "differs"),
    [
        # Part of the line, with the end of its object misremembered.
        pytest.param(
            '{"quote": "boiling point 90.188 k"}',
            '{"quote": "boiling point 90.188 k"',
            ', "source": "s17"}',
            id="part-of-a-line",
        ),
        # The line's text with line breaks, as pretty-printed JSON has them.
        pytest.param(
            '    "status": "not_applicable"\n  },\n  "melting": {',
            '"status": "not_applicable"',
            '}, "melting"',
            id="other-line-breaks",
        ),
    ],
)
async def test_closest_text_inside_a_long_line_shows_its_place_and_first_difference(
    tmp_path, old, start, differs
):
    # Swarm run 2026-10-12: old_string was part of a one-line JSON file or that line
    # pretty-printed, and the report said that no similar text was in the file.
    items = [{"quote": f"reading {n} at room temperature", "source": f"s{n}"} for n in range(30)]
    items[17] = {"quote": "boiling point 90.188 k", "source": "s17"}
    line = json.dumps(
        {"evidence": items, "boiling": {"status": "not_applicable"}, "melting": {"value": 1}}
    )
    (tmp_path / "data.json").write_bytes(f"{line}\n".encode())

    result = await call(
        tmp_path, {"path": "data.json", "old_string": old, "new_string": "x"}, name="edit"
    )

    assert result["error"]["code"] == "text_not_found"
    assert (tmp_path / "data.json").read_bytes() == f"{line}\n".encode()
    message = text(result)
    excerpts = [
        (int(found["character"] or 1), found["text"])
        for found in re.finditer(r"^1(?::(?P<character>\d+))?\| (?P<text>.*)$", message, re.M)
    ]
    for begin, shown in excerpts:
        assert line[begin - 1 : begin - 1 + len(shown)] == shown
    place = line.index(start) + 1
    assert any(
        begin <= place and place + len(start) <= begin + len(shown) for begin, shown in excerpts
    )
    # The first difference names the character where the file goes on otherwise.
    assert re.search(rf"\b{line.index(differs) + 1}\b", message)
