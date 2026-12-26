"""apply_patch matching: which lines a hunk or old_string changes, and when it refuses."""

from __future__ import annotations

import re
from difflib import SequenceMatcher

import pytest

from core.tools._patch_report import edit_outcome
from core.tools.file_state import FileReadState
from tests.core.tools.apply_patch_test_support import apply, call, registry, text, update

GUTTER_NOTE = "Note: Removed read-output line-number prefixes"


@pytest.mark.parametrize(
    ("before", "hunk", "after"),
    [
        (
            "  anchor\n    old\n  tail\n",
            "@@\n anchor\n-  old\n+  new\n tail",
            "  anchor\n    new\n  tail\n",
        ),
        (
            "label = “quoted”\nold\ntail\n",
            '@@\n label = "quoted"\n-old\n+new\n tail',
            "label = “quoted”\nnew\ntail\n",
        ),
        (
            "alpha\t = 1\nold\ntail\n",
            "@@\n alpha  = 1\n-old\n+new\n tail",
            "alpha\t = 1\nnew\ntail\n",
        ),
        ("keep\nremove\ntail\n", "@@\n-remove", "keep\ntail\n"),
        ("keep\nremove", "@@\n-remove", "keep\n"),
        ("keep\r\nremove\n", "@@\n keep\n-remove", "keep\r\n"),
        # The last line a hunk writes is eligible for the next hunk at CRLF EOF.
        (
            "foo\r\n@dec\r\n",
            "@@\n @dec\n+def f():\n+foo\n@@\n-foo\n+seen",
            "foo\r\n@dec\r\ndef f():\r\nseen\r\n",
        ),
        ("keep", "@@\n keep\n+added", "keep\nadded"),
        ("keep\n", "@@\n+added", "keep\nadded\n"),
        ("same\n", "@@\n+same", "same\nsame\n"),
        ("", "@@\n+added", "added\n"),
        ("first\nlast\n", "@@ first\n+middle", "first\nmiddle\nlast\n"),
        ("start\nlast\n", "@@\n+above\n last", "start\nabove\nlast\n"),
        ("same\nfirst\nsame\n", "@@\n-same\n+new\n*** End of File", "same\nfirst\nnew\n"),
        ("old\n", "@@\n-old\n+new\n\\ No newline at end of file", "new"),
        # Only the final line break changes, even when the copied line lacks indentation.
        (
            "first\r\n  old\r\n",
            "@@ first\n-old\n+old\n\\ No newline at end of file",
            "first\r\n  old",
        ),
        ("a\n\nb\n", "@@\n a\n\n-b\n+c", "a\n\nc\n"),
        ("foobar\nfoo\n", "@@\n-foo\n+new", "foobar\nnew\n"),
        ('pattern = r"\\n"\n', '@@\n-pattern = r"\\n"\n+pattern = r"\\t"', 'pattern = r"\\t"\n'),
        ("alpha\n\nomega\n", "@@\n-", "alpha\nomega\n"),
        ("alpha\n\nomega\n", "@@\n-\n+middle", "alpha\nmiddle\nomega\n"),
        # A blank last unchanged line past the final line break keeps it.
        ("last\r\n", "@@\n last\n \n+added\n+more", "last\r\n\r\nadded\r\nmore\r\n"),
        ("alpha\n\nomega\n", "@@\n alpha\n \n+middle\n omega", "alpha\n\nmiddle\nomega\n"),
        ("alpha\nold\nomega\n", "@@\n \n alpha\n-old\n+new\n omega\n ", "alpha\nnew\nomega\n"),
        # Empty lines between + lines past the unchanged lines belong to the added
        # block; the file's blank lines after those unchanged lines stay in place.
        (
            "def a():\n    return 1\n\n\ndef c():\n    pass\n",
            '@@\n     return 1\n+\n+\n+def b():\n+    """Doc.\n\n+    More."""\n\n+    pass',
            'def a():\n    return 1\n\n\ndef b():\n    """Doc.\n\n    More."""\n\n    pass'
            "\n\n\ndef c():\n    pass\n",
        ),
        # Between unchanged lines, an empty line is the file's blank line.
        ("alpha\n\nomega\n", "@@\n alpha\n+one\n\n+two\n omega", "alpha\none\n\ntwo\nomega\n"),
        ("alpha\r\nold\nomega\r", "@@\n alpha\n-old\n+new\n omega", "alpha\r\nnew\r\nomega\r"),
        ("old\n", "@@\n-old\n+1| first\n+3| third", "1| first\n3| third\n"),
        (
            "    def greet():\n        return 1\n",
            "@@\n def greet():\n-return 1\n+return 2",
            "    def greet():\n        return 2\n",
        ),
        (
            "    def greet():\n        return 1\n",
            "@@\n def greet():\n-return 1\n+if ready:\n+    return 2",
            "    def greet():\n        if ready:\n            return 2\n",
        ),
        (
            "class Box:\n    def greet(self, flag):\n        if flag:\n            return 1\n",
            "@@\n def greet(self, flag):\n-if flag:\n-return 1\n"
            "+if ready:\n+    return 2\n+return 3",
            "class Box:\n    def greet(self, flag):\n"
            "        if ready:\n            return 2\n        return 3\n",
        ),
        # Gutter-shaped file content matches literally; indented gutters keep indentation.
        (
            "1| alpha\n2| old\n3| omega\n",
            "@@\n 1| alpha\n-2| old\n+2| new\n 3| omega",
            "1| alpha\n2| new\n3| omega\n",
        ),
        ("    old\n    tail\n", "@@\n-1|    old\n+1|    new\n 2|    tail", "    new\n    tail\n"),
        (
            "    old\n    tail\n",
            "@@\n-1|     old\n+1|     new\n 2|     tail",
            "    new\n    tail\n",
        ),
        ("old\n", "@@\n-old\n+1| first\n+2| second", "1| first\n2| second\n"),
    ],
)
def test_update_changes_exactly_the_matched_lines(tmp_path, before, hunk, after):
    path = tmp_path / "file.txt"
    path.write_bytes(before.encode())
    result = apply(tmp_path, update(hunk))
    assert result["ok"], result
    assert path.read_bytes() == after.encode()


@pytest.mark.parametrize("separator", ["\f", "\u2028"])
def test_unicode_separators_are_line_content_not_line_breaks(tmp_path, separator):
    path = tmp_path / "file.txt"
    path.write_bytes(f"alpha{separator}beta\nomega".encode())

    missing = apply(tmp_path, update("@@\n-beta\n+changed\n omega"))
    appended = apply(tmp_path, update(f"@@\n-alpha{separator}beta\n+changed\n omega"))

    assert missing["error"]["code"] == "text_not_found"
    assert appended["ok"], appended
    assert path.read_bytes() == b"changed\nomega"


@pytest.mark.parametrize(
    ("before", "hunk"),
    [
        (b"x\n}\n}\n}\ny\n", "@@\n }\n+INSERTED\n }"),
        (b"a {\n}\n}\nb {\n  c {\n    }\n}\n}\n", "@@\n }\n+INSERTED\n }"),
        (
            b"def a():\n    return 1\n    return 1\n\ndef b():\n"
            b"    if x:\n        return 1\n    return 1\n    return 1\n",
            "@@\n-    return 1\n     return 1",
        ),
        # A multi-line context anchor can overlap its own other occurrence too.
        (b"x\n}\n}\n}\ny\n", "@@\n }\n }\n@@\n+INSERTED"),
        (b"a\n\nb\n\nc\n", "@@\n-\n+new"),
        # Normalized read gutters do not choose an occurrence by their number.
        (b"old\nseparator\nold\n", "@@\n-3| old\n+new"),
    ],
)
def test_repeated_or_overlapping_occurrences_are_ambiguous_not_first_match(tmp_path, before, hunk):
    path = tmp_path / "file.txt"
    path.write_bytes(before)

    result = apply(tmp_path, update(hunk))

    assert result["error"]["code"] in {"ambiguous_match", "ambiguous_context"}
    assert path.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        # Complete read gutters, spaced and compact.
        {"patch": update("@@\n 1| alpha\n-2| old\n+3| new\n 3| omega")},
        {"patch": update("@@\n 1|alpha\n-2|old\n+3|new\n 3|omega")},
        # Single, mixed and stale gutters, located by the unique current line.
        {"patch": update("@@\n 1| alpha\n-7| old\n+new\n 9| omega")},
        {"patch": update("@@\n alpha\n-2| old\n+new\n omega")},
        {"patch": update("@@\n-2| old\n+2| new")},
        {"patch": update("@@\n-2|old\n+new")},
        # old_string copied from read output covers whole lines.
        {"path": "file.txt", "old_string": "1| alpha\n2| old", "new_string": "1| alpha\n2| new"},
    ],
)
async def test_read_gutters_are_removed_without_corrupting_added_lines(tmp_path, arguments):
    path = tmp_path / "file.txt"
    path.write_bytes(b"alpha\nold\nomega\n")
    result = await call(tmp_path, arguments)
    assert result["ok"], result
    assert path.read_bytes() == b"alpha\nnew\nomega\n"
    assert GUTTER_NOTE in text(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("apply_patch", {"patch": update("@@\n 1:20| alpha\n-2:20| old\n+new\n 3:20| omega")}),
        ("apply_patch", {"patch": update("@@\n alpha\n-2| old\n+2:20| new\n omega")}),
        ("apply_patch", {"patch": update("@@\n-2:20| old\n+new")}),
        # The fragment of line 4 also stands alone on line 2.
        ("edit", {"path": "file.txt", "old_string": "4:8| old", "new_string": "new"}),
        ("apply_patch", {"path": "file.txt", "old_string": "2| old", "new_string": "4:8| new"}),
    ],
)
async def test_damaged_continuation_or_inconsistent_gutters_fail_closed(tmp_path, name, arguments):
    path = tmp_path / "file.txt"
    before = b"alpha\nold\nomega\nprefix old\n"
    path.write_bytes(before)
    result = await call(tmp_path, arguments, name=name)
    assert result["error"]["code"] == "line_numbered_content"
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("patch", "name", "after"),
    [
        (
            "*** Add File: new.txt\n+Rows:\n+10|ann |100.0\n+11|bob | 90.0\n+Done.\n*** End Patch",
            "new.txt",
            b"Rows:\n10|ann |100.0\n11|bob | 90.0\nDone.\n",
        ),
        (
            update("@@\n alpha\n-old\n+Rows:\n+10|ann\n+11|bob\n omega"),
            "file.txt",
            b"alpha\nRows:\n10|ann\n11|bob\nomega\n",
        ),
    ],
)
def test_some_gutter_shaped_added_lines_are_written_as_content(tmp_path, patch, name, after):
    (tmp_path / "file.txt").write_bytes(b"alpha\nold\nomega\n")

    result = apply(tmp_path, patch)
    missing = apply(tmp_path, update("@@\n-absent\n+Rows:\n+10|ann\n+11|bob"))

    assert result["ok"], result
    assert (tmp_path / name).read_bytes() == after
    assert missing["error"]["code"] == "text_not_found"


@pytest.mark.asyncio
async def test_actual_read_output_can_be_used_directly_in_a_patch(tmp_path):
    path = tmp_path / "file.txt"
    path.write_bytes(b"\xef\xbb\xbf  anchor\r\n    old\r\n\r\n  tail\r\n")
    tools = registry(FileReadState(), read=True)
    read_result = await call(tmp_path, {"path": "file.txt"}, tools=tools, name="read")
    lines = read_result["data"]["content"].splitlines()
    patch_lines = [" " + line for line in lines]
    patch_lines[1:2] = ["-" + lines[1], "+" + lines[1].replace("old", "new")]

    result = await call(tmp_path, {"patch": update("@@\n" + "\n".join(patch_lines))}, tools=tools)

    assert result["ok"], result
    assert path.read_bytes() == b"\xef\xbb\xbf  anchor\r\n    new\r\n\r\n  tail\r\n"


@pytest.mark.parametrize(
    ("before", "body"),
    [
        # A similar block with exact boundaries must not delete another call.
        (
            "def process(data):\n    validate(data)\n    save_to_database(data)\n    return True\n",
            " def process(data):\n-    validate(data)\n-    log(data)\n"
            "+    validate(data, strict=True)\n     return True",
        ),
        # A similar line must not stand in for a different removed value.
        (
            "TIMEOUT = 30\nRETRIES = 5\nMAX_SIZE = 1024\n",
            " TIMEOUT = 30\n-RETRIES = 3\n+RETRIES = 4\n MAX_SIZE = 1024",
        ),
        ("start\nvalue = 100\nend\n", " start\n-value = 101\n+value = 200\n end"),
        # An approximate match cannot introduce doubled escapes.
        (
            'anchor\nvalue = "original"\ntail\n',
            ' anchor\n-value = \\"originaL\\"\n+value = \\"changed\\"\n tail',
        ),
        (
            "anchor\nvalue = 'original'\ntail\n",
            " anchor\n-value = \\'originaL\\'\n+value = \\'changed\\'\n tail",
        ),
        (
            "anchor\nvalue = C:\\original\ntail\n",
            " anchor\n-value = C:\\\\originaL\n+value = C:\\\\changed\n tail",
        ),
    ],
)
def test_similarity_never_replaces_a_different_removed_line(tmp_path, before, body):
    path = tmp_path / "file.txt"
    path.write_bytes(before.encode())

    result = apply(tmp_path, update("@@\n" + body))

    assert result["error"]["code"] == "text_not_found"
    assert "The closest text in the file, lines 1-" in text(result)
    assert path.read_bytes() == before.encode()


LOAD_HUNK = (
    " def load(order):\n-    return order.receipt_total\n"
    "+    return order.receipt_total + order.tax"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"patch": update(f"@@\n{LOAD_HUNK}", "a.py")},
        {"patch": update(f"@@ import os\n{LOAD_HUNK}", "a.py")},
        {
            "file_path": "a.py",
            "old_string": "def load(order):\n    return order.receipt_total",
            "new_string": "def load(order):\n    return order.receipt_total + order.tax",
        },
    ],
)
async def test_text_copied_with_a_misspelling_is_applied_and_named(tmp_path, arguments):
    path = tmp_path / "a.py"
    path.write_bytes(b"import os\n\ndef load(order):\n    return order.reciept_total\n")

    result = await call(tmp_path, arguments)

    assert result["ok"], result
    assert path.read_bytes() == (
        b"import os\n\ndef load(order):\n    return order.reciept_total + order.tax\n"
    )
    # The written line is not the call's copy, so the result shows it as it now reads.
    assert text(result).startswith(
        "Updated a.py (line 4):\n3| def load(order):\n"
        "4|     return order.reciept_total + order.tax\nNote: "
    )
    assert (
        "Line 4 did not match your old text exactly and was edited anyway; it read:     "
        "return order.reciept_total" in text(result)
    )
    assert 'Your new text uses the file\'s spelling: "reciept_total" for "receipt_total".' in (
        text(result)
    )


@pytest.mark.asyncio
async def test_old_string_copied_with_errors_resembling_several_places_is_refused(tmp_path):
    line = "total = reciept_total + shipping_cost + handling_fee"
    path = tmp_path / "a.py"
    path.write_bytes(f"{line}\n{line}\n".encode())
    result = await call(
        tmp_path,
        {"file_path": "a.py", "old_string": line.replace("reciept", "receipt"), "new_string": "x"},
    )
    assert "resembles 2 places (lines 1, 2)" in text(result)
    assert path.read_bytes() == f"{line}\n{line}\n".encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["edit", "apply_patch"])
@pytest.mark.parametrize(("copied_indent", "file_indent"), [("    ", "    "), ("  ", "\t")])
@pytest.mark.parametrize("indent_only", [False, True])
async def test_a_copied_rewrite_keeps_its_explicit_indentation(
    tmp_path, tool_name, copied_indent, file_indent, indent_only
):
    before = (
        "def receive():\n"
        "    try:\n"
        "        output = load_value()\n"
        "    except ValueError:\n"
        "        # report the failure through normal handling\n"
        "        output = None\n"
        "    return output\n"
    )
    after = (
        "def receive():\n"
        "    output = None\n"
        "    for attempt in range(3):\n"
        "        try:\n"
        "            output = load_value()\n"
        "            break\n"
        "        except ValueError:\n"
        "            output = None\n"
        "    return output\n"
    )
    if indent_only:
        before = (
            "def receive(enabled):\n"
            "    output = 0\n"
            "    if enabled:\n"
            "        output = 0\n"
            "        # report the failure through normal handling\n"
            "        output += 1\n"
            "    return output\n"
        )
        after = before.replace("        output += 1", "    output += 1")
    old = before.replace("the failure", "the transient failure").replace("    ", copied_indent)
    new = after.replace("    ", copied_indent)
    if indent_only:
        old = before.replace("failure", "faliure").replace("    ", copied_indent)
    if tool_name == "edit":
        arguments = {"path": "a.py", "edits": [{"old_string": old, "new_string": new}]}
    else:
        body = "\n".join(
            [
                " " + old.splitlines()[0],
                *("-" + line for line in old.splitlines()[1:-1]),
                *("+" + line for line in new.splitlines()[1:-1]),
                " " + old.splitlines()[-1],
            ]
        )
        arguments = {"patch": update("@@\n" + body, "a.py")}
    path = tmp_path / "a.py"
    original = before.replace("    ", file_indent).replace("\n", "\r\n").encode()
    path.write_bytes(original)

    result = await call(tmp_path, arguments, name=tool_name)

    assert result["ok"], result
    expected = after.replace("    ", file_indent).replace("\n", "\r\n").encode()
    assert path.read_bytes() == expected
    compile(path.read_bytes(), "a.py", "exec")

    # A second equally plausible copy remains ambiguous; the spacing repair cannot pick it.
    path.write_bytes(original + original)
    refused = await call(tmp_path, arguments, name=tool_name)
    assert not refused["ok"], refused
    assert path.read_bytes() == original + original


_BUFFER = """fn undo(&mut self) -> bool {
    let ok = self.history.undo(&mut self.text, &mut self.cursor);
    if ok {
        if self.track_revision {
            self.revision += 1;
        }
        self.shadow = Some(self.text.clone());
        self.shadow_cursor = self.cursor;
    }
    ok
}

fn redo(&mut self) -> bool {
    let ok = self.history.redo(&mut self.text, &mut self.cursor);
    if ok {
        self.revision += 1;
        self.shadow = Some(self.text.clone());
        self.shadow_cursor = self.cursor;
    }
    ok
}
"""


def _buffer_hunk(operation, *, guard=False):
    revision = (
        "         if self.track_revision {\n             self.revision += 1;\n         }\n"
        if guard
        else "         self.revision += 1;\n"
    )
    return (
        "@@\n"
        f"     let ok = self.history.{operation}(&mut self.text, &mut self.cursor);\n"
        "     if ok {\n" + revision + "-        self.shadow = Some(self.text.clone());\n"
        "+        self.shadow = Some(counted_clone(&self.text));\n"
        "         self.shadow_cursor = self.cursor;\n"
        "     }\n"
        "     ok\n"
    )


@pytest.mark.parametrize("both", [False, True])
def test_stale_code_context_never_selects_a_similar_function(tmp_path, both):
    target = tmp_path / "buffer.rs"
    target.write_text(_BUFFER, encoding="utf-8")
    patch = "*** Update File: buffer.rs\n" + _buffer_hunk("undo")
    if both:
        patch += _buffer_hunk("redo")

    result = apply(tmp_path, patch)

    expected = _BUFFER
    if both:
        start = expected.index("fn redo")
        expected = expected[:start] + expected[start:].replace(
            "Some(self.text.clone())", "Some(counted_clone(&self.text))"
        )
        assert edit_outcome(result["data"]["content"]) == "partial"
        assert "hunk 1" in result["data"]["content"]
    else:
        assert result["error"]["code"] == "text_not_found"
    assert target.read_text(encoding="utf-8") == expected


@pytest.mark.parametrize("indent", ["    ", "\t"])
def test_actual_code_context_changes_only_its_function(tmp_path, indent):
    target = tmp_path / "buffer.rs"
    original = _BUFFER.replace("    ", indent)
    target.write_text(original, encoding="utf-8")

    result = apply(tmp_path, "*** Update File: buffer.rs\n" + _buffer_hunk("undo", guard=True))

    assert edit_outcome(result["data"]["content"]) == "applied"
    assert target.read_text(encoding="utf-8") == original.replace(
        "Some(self.text.clone())", "Some(counted_clone(&self.text))", 1
    )


TAIL = "    let value = data.current_state();\n    let answer = value + delta;\n"
KEPT_TAIL = "     let value = data.current_state();\n-    let answer = value + delta;\n"


@pytest.mark.parametrize(
    ("original", "body"),
    [
        *(
            (held + "\n" + TAIL, f" {copied}\n{KEPT_TAIL}+    let answer = value + offset;")
            for copied, held in [
                ("let ok = journal.undo(data);", "let ok = journal.redo(data);"),
                ("let ok = undo(data);", "let ok = redo(data);"),
                ("let ok = journal.primary;", "let ok = journal.backup;"),
                ("fn undo(data: State) {", "fn redo(data: State) {"),
                ("let ok = Undo::execute(data);", "let ok = Redo::execute(data);"),
                ("let ok = journal->undo(data);", "let ok = journal->redo(data);"),
            ]
        ),
        # Surrounding anchors do not override a known member name.
        (
            "let previous = journal.primary;\nfn dispatch(data: State) {\n"
            "    let selected = journal.backup;\n    let result = selected + delta;\n"
            "    return result;\n",
            " fn dispatch(data: State) {\n     let selected = journal.primary;\n"
            "-    let result = selected + delta;\n+    let result = selected + offset;\n"
            "     return result;",
        ),
        # A name the file holds nearby is not a typo.
        (
            "let elsewhere = journal.restroe(other);\nlet ok = journal.restore(data);\n"
            "    let answer = value + delta;\n",
            " let ok = journal.restroe(data);\n-    let answer = value + delta;\n"
            "+    let answer = value + offset;",
        ),
    ],
)
def test_code_names_are_not_treated_as_copy_errors(tmp_path, original, body):
    target = tmp_path / "target.txt"
    target.write_text(original, encoding="utf-8")

    result = apply(tmp_path, update("@@\n" + body, "target.txt"))

    assert not result["ok"]
    assert target.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    ("original", "body", "expected"),
    [
        # A unique misspelled call name still recovers.
        (
            "let ok = journal.restore(data);\n    let answer = value + delta;\n",
            " let ok = journal.restroe(data);\n-    let answer = value + delta;\n"
            "+    let answer = value + offset;",
            "let ok = journal.restore(data);\n    let answer = value + offset;\n",
        ),
        # Explicit name changes apply to the named lines.
        (
            "let ok = journal.undo(data);\n    let answer = value + delta;\n",
            "-let ok = journal.undo(data);\n+let ok = journal.redo(data);\n"
            "     let answer = value + delta;",
            "let ok = journal.redo(data);\n    let answer = value + delta;\n",
        ),
    ],
)
def test_code_name_edits_apply_to_their_target(tmp_path, original, body, expected):
    target = tmp_path / "target.txt"
    target.write_text(original, encoding="utf-8")

    result = apply(tmp_path, update("@@\n" + body, "target.txt"))

    assert edit_outcome(result["data"]["content"]) == "applied"
    assert target.read_text(encoding="utf-8") == expected


SIGNATURE = "    def affinity(bound: Any, scope: Scope) -> str | None:"
COPY = "    def affinity(self, bound: Any, scope: Scope) -> str | None:"
DECORATORS = "    @staticmethod\n    @lru_cache(\n        maxsize=2,\n    )\n"
AFFINITY = SIGNATURE + "\n        return None\n"
DERIVED = "    def derived(expr):\n        return 1\n\n"
ADDED = "+    def derived(expr):\n+        return 1\n+\n"
BINDER = "class Binder:\n" + DECORATORS + AFFINITY


def _edit(old: str, new: str) -> dict:
    return {"path": "a.py", "edits": [{"old_string": old, "new_string": new}]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("before", "name", "arguments", "expected", "note"),
    [
        # Code added before a decorated definition goes above its decorators.
        (
            BINDER,
            "edit",
            _edit(SIGNATURE, DERIVED + SIGNATURE),
            "class Binder:\n" + DERIVED + DECORATORS + AFFINITY,
            ["5", "8", "9"],
        ),
        (
            BINDER,
            "apply_patch",
            {"patch": update("@@\n" + ADDED + " " + SIGNATURE, "a.py")},
            "class Binder:\n" + DERIVED + DECORATORS + AFFINITY,
            ["5", "8", "9"],
        ),
        # Also from a copy of the definition's line that differs from it.
        (
            BINDER,
            "edit",
            _edit(COPY, DERIVED + COPY),
            "class Binder:\n" + DERIVED + DECORATORS + AFFINITY,
            ["5", "8", "9"],
        ),
        # Decorators the added lines end with stay directly on the definition.
        (
            BINDER,
            "edit",
            _edit(SIGNATURE, DERIVED + "    @traced\n" + SIGNATURE),
            "class Binder:\n" + DERIVED + DECORATORS + "    @traced\n" + AFFINITY,
            ["5", "8", "10"],
        ),
        # Lines that only add a decorator stay where they were written.
        (
            BINDER,
            "edit",
            _edit(SIGNATURE, "    @traced\n" + SIGNATURE),
            "class Binder:\n" + DECORATORS + "    @traced\n" + AFFINITY,
            None,
        ),
        # A trailing CRLF ends the decorator's line; there is no next line yet.
        (
            "@dec\r\n",
            "apply_patch",
            {"patch": update("@@\n @dec\n+def f():\n+    pass", "a.py")},
            "@dec\r\ndef f():\r\n    pass\r\n",
            None,
        ),
        (
            "@dec\r\ndef f(): pass\r\n",
            "apply_patch",
            {"patch": update("@@\n+def g(): pass\n def f(): pass", "a.py")},
            "def g(): pass\r\n@dec\r\ndef f(): pass\r\n",
            ["2", "3"],
        ),
    ],
)
async def test_lines_added_before_a_decorated_definition_keep_its_decorators(
    tmp_path, before, name, arguments, expected, note
):
    path = tmp_path / "a.py"
    path.write_bytes(before.encode())

    result = await call(tmp_path, arguments, name=name)

    assert result["ok"], result
    assert path.read_bytes() == expected.encode()
    notes = [line for line in text(result).split("\n") if line.startswith("Note:")]
    # The last note names where the decorators and their definition are now.
    assert (re.findall(r"\d+", notes[-1]) if note else notes) == (note or [])


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["apply_patch", "edit", "apply_patch_replacement"])
@pytest.mark.parametrize(
    ("before", "old", "new", "expected"),
    [
        ("score = −1", "score = -1", "score = -2", "score = −2"),
        # A glyph the new text writes itself is kept, even where the file has another.
        ("score = −1", "score = -1", "score = –2", "score = –2"),
        ("“old” — value…", '"old" -- value...', '"new" -- value...', "“new” — value…"),
        ("name\u2009= old", "name = old", "name = new", "name\u2009= new"),
        ("    title—old", "  title--old", "  title--new", "    title—new"),
        ("    —", "--", "new", "    new"),
        ("title—old", "title--old", "title: new", "title: new"),
        ("title—old", "title—old", "title--new", "title--new"),
        ("msg = “hello”\nrun", 'msg = "hello"\nrun', "", ""),
        (
            "Er sagte: „gut“ – und ging.",
            'Er sagte: "gut" - und ging.',
            'Er sagte: "gut" - und blieb.',
            "Er sagte: „gut“ – und blieb.",
        ),
        (
            "«Salut» et ‹ami›: ‚oui‘",
            "\"Salut\" et 'ami': 'oui'",
            "\"Salut\" et 'amie': 'oui'",
            "«Salut» et ‹amie›: ‚oui‘",
        ),
        ("pages 1‐2 et 3‑4", "pages 1-2 et 3-4", "pages 1-2 et 3-5", "pages 1‐2 et 3‑5"),
        (
            "# pages 1–2\nrun",
            "# pages 1-2\nrun",
            "# pages 1-2\nrun --fast -x",
            "# pages 1–2\nrun --fast -x",
        ),
        (
            "msg = “hello”\nrun",
            "msg = “hello”\nrun",
            'msg = "hello"\nrun --fast',
            'msg = "hello"\nrun --fast',
        ),
        (
            "msg = “hello”\nrun",
            'msg = "hello"\nrun',
            'added = "new"\nmsg = "hello"\nrun --fast',
            'added = "new"\nmsg = “hello”\nrun --fast',
        ),
    ],
)
async def test_normalized_changed_lines_preserve_only_unchanged_typography(
    tmp_path, tool, before, old, new, expected
):
    path = tmp_path / "file.txt"
    path.write_bytes((before.replace("\n", "\r\n") + "\r\n").encode())
    if tool == "apply_patch":
        old_lines, new_lines = old.split("\n"), new.split("\n")
        lines = []
        for tag, a, b, c, d in SequenceMatcher(None, old_lines, new_lines).get_opcodes():
            if tag == "equal":
                lines.extend(" " + line for line in old_lines[a:b])
            else:
                lines.extend("-" + line for line in old_lines[a:b])
                lines.extend("+" + line for line in new_lines[c:d])
        arguments = {"patch": update("@@\n" + "\n".join(lines))}
    else:
        arguments = {"path": "file.txt", "old_string": old, "new_string": new}
    result = await call(tmp_path, arguments, name="edit" if tool == "edit" else "apply_patch")
    assert result["ok"], result
    assert path.read_bytes() == (expected.replace("\n", "\r\n") + "\r\n").encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["edit", "apply_patch"])
@pytest.mark.parametrize(
    ("before", "old", "new", "work_limit"),
    [
        ("left “hello” tail\n", 'left "hello" tail', 'right "goodbye" end', 4),
        (
            "msg = “hello”\nrun\n",
            'msg = "hello"\nrun',
            'msg = "hello!"\nrun --fast\nnext',
            1_000_000,
        ),
    ],
)
async def test_typography_projection_refuses_incomplete_alignment_before_writing(
    tmp_path, monkeypatch, tool, before, old, new, work_limit
):
    import core.tools._fuzzy_text as typography

    monkeypatch.setattr(typography, "_TYPOGRAPHY_WORK", work_limit)
    path = tmp_path / "file.txt"
    path.write_bytes(before.encode())
    arguments = {
        "path": "file.txt",
        "old_string": old,
        "new_string": new,
    }
    refused = await call(tmp_path, arguments, name=tool)
    assert not refused["ok"]
    assert refused["error"]["code"] == "typography_mismatch"
    assert path.read_bytes() == before.encode()
    # Copying exact glyphs removes the need to project typography, regardless
    # of the size of the requested rewrite.
    arguments["old_string"] = before.rstrip("\n")
    retried = await call(tmp_path, arguments, name=tool)
    assert retried["ok"], retried
    assert path.read_bytes() == (new + "\n").encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["edit", "apply_patch"])
@pytest.mark.parametrize(
    ("held", "copied"),
    [
        # Models write composed letters where a file (often from macOS) has them decomposed.
        ("Café noir et crème", "Café noir et crème"),
        ("Café noir et crème", "Café noir et crème"),
    ],
)
async def test_text_in_another_normalization_form_is_edited_in_the_files_form(
    tmp_path, tool, held, copied
):
    path = tmp_path / "file.txt"
    path.write_bytes(f"head\n{held}\n".encode())
    new = copied.replace("noir", "au lait")
    if tool == "edit":
        arguments = {"file_path": "file.txt", "old_string": copied, "new_string": new}
        result = await call(tmp_path, arguments)
    else:
        result = apply(tmp_path, update(f"@@\n head\n-{copied}\n+{new}"))
    assert result["ok"], result
    assert path.read_bytes() == f"head\n{held.replace('noir', 'au lait')}\n".encode()
    assert "Note" not in text(result)


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ("@@ section\n+inserted\n*** End of File", "text_not_found"),
        ("@@ section\n+inserted\n\\ No newline at end of file", "invalid_patch"),
        ("@@\n-section\n+section\n\\ No newline at end of file", "invalid_patch"),
        ("@@\n-section\n+new\n*** End of File", "text_not_found"),
    ],
)
def test_end_of_file_anchors_are_never_ignored(tmp_path, body, code):
    path = tmp_path / "file.txt"
    path.write_bytes(b"section\ntail\n")
    result = apply(tmp_path, update(body))
    assert result["error"]["code"] == code
    if code == "text_not_found":
        # The refusal names the marker that placed the change.
        assert "*** End of File" in text(result).splitlines()[1]
    assert path.read_bytes() == b"section\ntail\n"
    if code == "text_not_found":
        # Without *** End Patch, a final *** End of File anchors the hunk at the end
        # where it can, and else only ends the patch.
        unframed = f"*** Begin Patch\n*** Update File: file.txt\n{body}"
        result = apply(tmp_path, unframed)
        assert result["ok"], result
        assert "\nNote: " in text(result)
        changed = b"section\ninserted\ntail\n" if "inserted" in body else b"new\ntail\n"
        assert path.read_bytes() == changed
        if "inserted" not in body:
            path.write_bytes(b"section\ntail\nsection\n")
            result = apply(tmp_path, unframed)
            assert path.read_bytes() == b"section\ntail\nnew\n"
            assert "\nNote: " not in text(result)


UNMARKED_BEFORE = (
    "def total(values):\n    result = 0\n    for value in values:\n"
    "        result += value\n    return result\n"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "after"),
    [
        # A continuation line written without + between + lines is added as written.
        (
            "@@\n     result = 0\n+    if not values:\n+        raise ValueError(\n"
            '            "values must not be empty")\n+    checked = True\n'
            "     for value in values:",
            UNMARKED_BEFORE.replace(
                "    result = 0\n",
                "    result = 0\n    if not values:\n        raise ValueError(\n"
                '            "values must not be empty")\n    checked = True\n',
            ),
        ),
        # So is a line written without any prefix.
        (
            "@@\n     return result\n+\n+\n# Totals are summed in order.\n+def other():\n+    pass",
            UNMARKED_BEFORE + "\n\n# Totals are summed in order.\ndef other():\n    pass\n",
        ),
        # An empty line between + lines where the file has no blank line is added.
        (
            "@@\n     result = 0\n+    if not values:\n\n+        return 0\n"
            "     for value in values:",
            UNMARKED_BEFORE.replace(
                "    result = 0\n", "    result = 0\n    if not values:\n\n        return 0\n"
            ),
        ),
        # The file has that line elsewhere: it is read as unchanged.
        (
            "@@\n     result = 0\n+    checked = True\n         result += value\n"
            "+    seen = 0\n     for value in values:",
            None,
        ),
        # It resembles the file line it would stand on: a copy with errors, not new.
        ("@@\n     result = 0\n+    checked = True\n     for item in values:\n+    seen = 0", None),
        # After the last + line, it can be a line the patch expects to follow.
        ("@@\n     return result\n+\n+\n class Missing:", None),
        # After an earlier failure in the file, it can be a line that change would add.
        (
            "@@\n-    missing = 1\n+    missing = 2\n@@\n     result = 0\n+    if not values:\n"
            '+        raise ValueError(\n            "values must not be empty")\n'
            "+    checked = True\n     for value in values:",
            None,
        ),
    ],
)
async def test_lines_between_added_lines_without_plus_are_added_when_the_file_lacks_them(
    tmp_path, body, after
):
    path = tmp_path / "file.py"
    path.write_bytes(UNMARKED_BEFORE.encode())

    result = await call(tmp_path, {"patch": update(body, "file.py")})

    if after is None:
        assert not result["ok"]
        assert path.read_bytes() == UNMARKED_BEFORE.encode()
    else:
        assert result["ok"], result
        assert path.read_bytes() == after.encode()
        assert "\nNote: " in text(result)


def test_hint_may_be_repeated_in_context_and_insert_retry_is_anchored(tmp_path):
    path = tmp_path / "file.txt"
    path.write_bytes(b"section\nold\ntail\n")
    assert apply(tmp_path, update("@@ section\n section\n-old\n+new\n tail"))["ok"]
    patch = update("@@ section\n+inserted")
    assert apply(tmp_path, patch)["ok"]
    before = path.read_bytes()
    retried = apply(tmp_path, patch)
    assert text(retried) == "file.txt already contains this change. No file was changed."
    assert path.read_bytes() == before == b"section\ninserted\nnew\ntail\n"


@pytest.mark.parametrize("anchor", [" second", " second\n   details"])
def test_context_block_constrains_later_edit(tmp_path, anchor):
    (tmp_path / "file.txt").write_bytes(b"first\nvalue=1\nsecond\n  details\nvalue=1\n")
    result = apply(tmp_path, update(f"@@\n{anchor}\n@@\n-value=1\n+value=2"))
    assert result["data"] == {"content": "Updated file.txt (line 5)."}
    assert (tmp_path / "file.txt").read_bytes() == b"first\nvalue=1\nsecond\n  details\nvalue=2\n"


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ("@@\n missing\n@@\n-value=1\n+value=2", "context_not_found"),
        ("@@\n marker\n@@\n-value=1\n+value=2", "ambiguous_context"),
        ("@@\n second\n@@\n first\n@@\n-value=1\n+value=2", "context_not_found"),
        # Without an @@ line or an earlier change, nothing orders the occurrences.
        ("@@\n-value=1\n+value=2", "ambiguous_match"),
        # Lines found only with copy errors never choose among occurrences.
        ("@@ first\n alpha beta gama delta\n-value=1\n+value=2", "ambiguous_match"),
    ],
)
def test_context_constraints_cannot_be_ignored_or_choose_ambiguous_target(tmp_path, body, code):
    original = (
        b"first\nmarker\nalpha beta gamma delta\nvalue=1\n"
        b"second\nmarker\nalpha beta gamma delta\nvalue=1\n"
    )
    (tmp_path / "file.txt").write_bytes(original)
    result = apply(tmp_path, update(body))
    assert result["error"]["code"] == code, result
    assert (tmp_path / "file.txt").read_bytes() == original
    if "gama" in body:
        assert text(result).startswith(
            "No file was changed.\n"
            "file.txt: the lines to replace do not match the file exactly and resemble 2 "
            "places (lines 3, 7)."
        )
    elif code == "ambiguous_match":
        assert "the first occurrence after that line is changed." in text(result)


def test_repeated_context_line_places_lines_that_occur_once_after_it(tmp_path):
    # Session shape: the @@ line names a method that two classes define, and the
    # lines to replace follow only the second one.
    path = tmp_path / "file.py"
    path.write_bytes(
        b"class Reader:\n    def close(self):\n        self.handle.close()\n\n\n"
        b"class Pool:\n    def close(self):\n        self.pool.release()\n"
    )
    result = apply(
        tmp_path,
        update(
            "@@ def close(self):\n-        self.pool.release()\n+        self.pool.stop()",
            "file.py",
        ),
    )
    assert result["ok"], text(result)
    assert path.read_bytes() == (
        b"class Reader:\n    def close(self):\n        self.handle.close()\n\n\n"
        b"class Pool:\n    def close(self):\n        self.pool.stop()\n"
    )
    assert "occur" not in text(result)


@pytest.mark.parametrize(
    ("body", "code", "message"),
    [
        # Session shape: the @@ line paraphrases a line the file lacks.
        (
            "@@ missing\n-value=1\n+value=2",
            "context_not_found",
            'file.txt: the @@ line "missing" was not found.',
        ),
        # Session shape: the @@ line names a line below the lines to replace.
        (
            "@@ second\n-value=1\n+value=2",
            "text_not_found",
            'file.txt: the lines to replace are not after the @@ line "second"; they are at '
            "line 2, above it. After @@, put a line above them, such as the first line of the "
            "enclosing function, or leave @@ empty.\nThe closest text in the file, line 2:\n"
            "2| value=1",
        ),
        (
            "@@\n first\n secnd\n@@\n-value=1\n+value=2",
            "context_not_found",
            'file.txt: the lines of the @@ block "first ..." above the lines to replace were '
            "not found",
        ),
    ],
)
def test_at_at_lines_that_do_not_place_the_lines_refuse_the_hunk(tmp_path, body, code, message):
    path = tmp_path / "file.txt"
    path.write_bytes(b"first\nvalue=1\nsecond\nend\n")
    result = apply(tmp_path, update(body))
    assert result["error"]["code"] == code
    assert text(result).startswith("No file was changed.\n" + message)
    assert path.read_bytes() == b"first\nvalue=1\nsecond\nend\n"


@pytest.mark.parametrize(
    ("body", "expected", "region", "note"),
    [
        # Session shape: a context block names the enclosing function, and the
        # function's last lines occur again in a later function.
        (
            "@@\n def second():\n@@\n     return value\n+\n+\n+def third():\n+    return 3",
            b"def first():\n    return value\n\n\ndef second():\n    return value\n\n\n"
            b"def third():\n    return 3\n\n\ndef last():\n    return value\n",
            "Updated file.py (lines 9-12):\n8| \n9| def third():\n",
            "The lines to replace occur 2 times after 'def second():'; the first, at line 6, "
            "was changed.",
        ),
        # Adding a duplicate just before its twin leaves the original visible prefix
        # intact; the cursor belongs to the second copy a later hunk can change.
        (
            "@@\n def first():\n+    return value\n@@\n-    return value\n+    return 2",
            b"def first():\n    return value\n    return 2\n\n\n"
            b"def second():\n    return value\n\n\ndef last():\n    return value\n",
            "Updated file.py (line 3):\n2|     return value\n",
            "The lines to replace occur 4 times; the first after the previous change in this "
            "file, at line 3, was changed.",
        ),
        # Session shape: identical hunks change successive occurrences in file order.
        (
            "@@\n-def first():\n+def first(value):\n@@\n-    return value\n+    return 1\n"
            "@@\n-    return value\n+    return 2",
            b"def first(value):\n    return 1\n\n\ndef second():\n    return 2\n\n\n"
            b"def last():\n    return value\n",
            "Updated file.py (lines 1-2, 6):\n1| def first(value):\n",
            "The lines to replace occur 2 times; the first after the previous change in this "
            "file, at line 6, was changed.",
        ),
    ],
)
def test_first_occurrence_after_an_at_at_line_or_previous_change_is_changed(
    tmp_path, body, expected, region, note
):
    path = tmp_path / "file.py"
    path.write_bytes(
        b"def first():\n    return value\n\n\ndef second():\n    return value\n\n\n"
        b"def last():\n    return value\n"
    )
    result = apply(tmp_path, update(body, "file.py"))
    assert result["ok"], result
    assert path.read_bytes() == expected
    # The call left the choice open, so the result shows the changed region as it now reads.
    assert text(result).startswith(region)
    assert text(result).endswith(f"Note: {note}")


@pytest.mark.parametrize(
    "body",
    [
        # Every occurrence comes before the previous change.
        "@@\n-end\n+END\n@@\n-x=0\n+x=1",
        # The new indented line isn't one of the two exact matches.
        "@@\n-end\n+    x=0\n@@\n-x=0\n+x=1",
        # A change in an earlier Update of the same file orders nothing.
        "@@\n-start\n+START\n*** Update File: file.txt\n@@\n-x=0\n+x=1",
        # After a failed hunk, the earlier change no longer tells which one is meant.
        "@@\n-start\n+START\n@@\n-missing\n+found\n@@\n-x=0\n+x=1",
    ],
)
def test_previous_change_orders_only_later_occurrences_of_the_same_update(tmp_path, body):
    path = tmp_path / "file.txt"
    path.write_bytes(b"start\nx=0\nx=0\nend\n")
    result = apply(tmp_path, update(body))
    assert edit_outcome(result["data"]["content"]) == "partial"
    assert "the lines to replace occur 2 times (lines 2, 3)" in text(result)
    after = path.read_bytes()
    assert after.splitlines()[1:3] == [b"x=0", b"x=0"]
    assert b"x=1" not in after


def test_context_anchor_does_not_leak_to_next_file_or_edit(tmp_path):
    (tmp_path / "file.txt").write_bytes(b"before=1\nsection\nafter=1\n")
    (tmp_path / "other.txt").write_bytes(b"old\n")
    result = apply(
        tmp_path,
        update(
            "@@\n section\n@@\n-after=1\n+after=2\n@@\n-before=1\n+before=2\n"
            "*** Update File: other.txt\n@@\n-old\n+new"
        ),
    )
    assert result["ok"]
    assert (tmp_path / "file.txt").read_bytes() == b"before=2\nsection\nafter=2\n"
    assert (tmp_path / "other.txt").read_bytes() == b"new\n"


LONG_LINE = "The quick brown fox jumps over the lazy dog, and then keeps running home."


@pytest.mark.parametrize(
    ("before", "body"),
    [
        (f"# Title\n{LONG_LINE}\n", "@@\n-quick brown fox\n+quick red fox"),
        (f"# Title\n{LONG_LINE}\n", "@@\n # Title\n-quick brown fox\n+quick red fox"),
        (f"# Title\n{LONG_LINE}\n", "@@\n-quick brown fox"),
    ],
)
def test_patch_lines_match_whole_lines_only(tmp_path, before, body):
    path = tmp_path / "file.txt"
    path.write_bytes(before.encode())

    result = apply(tmp_path, update(body))

    assert result["error"]["code"] == "text_not_found"
    assert path.read_bytes() == before.encode()


@pytest.mark.parametrize(
    ("current", "patch", "applied"),
    [
        # An existing old line is changed although another line already reads as new.
        (
            '"Series old": pd.Series(\n"Series new": pd.Series(\n',
            '@@\n-"Series old": pd.Series(\n+"Series new": pd.Series(',
            True,
        ),
        # A precise post-state retry wins over a similar other block.
        (
            "alpha\nvalue = 222\nomega\nalpha\nvalue = 111\nomega\n",
            "@@\n alpha\n-value = 123\n+value = 222\n omega",
            False,
        ),
        # The new text without a newline at the end of the file.
        (
            '"Series new": pd.Series(',
            '@@\n-"Series old": pd.Series(\n+"Series new": pd.Series(\n'
            "\\ No newline at end of file",
            False,
        ),
    ],
)
def test_changes_already_in_the_file_are_recognized(tmp_path, current, patch, applied):
    path = tmp_path / "file.txt"
    path.write_bytes(current.encode())
    result = apply(tmp_path, update(patch))
    assert result["ok"], result
    if applied:
        assert text(result) == "Updated file.txt (line 1)."
        assert path.read_bytes() == b'"Series new": pd.Series(\n"Series new": pd.Series(\n'
    else:
        assert text(result) == "file.txt already contains this change. No file was changed."
        assert path.read_bytes() == current.encode()


@pytest.mark.parametrize(
    ("old", "new", "current", "end"),
    [
        ("old_value", "new_value", "new_value\n", ""),
        ("return 1", "return 2", "return 2\n", ""),
        ('label("old");', 'label("new");', 'label("new");\n', ""),
        (
            '"Series old": pd.Series(',
            '"Series new": pd.Series(',
            '"Series new": pd.Series(\n"Series other": pd.Series(\n',
            "",
        ),
        (
            '"Series old": pd.Series(',
            '"Series new": pd.Series(',
            '"Series new": pd.Series(\n"Series new": pd.Series(\n',
            "",
        ),
        (
            '"Series old": pd.Series(',
            '"Series new": pd.Series(',
            '"Series new": pd.Series(\ntrailing\n',
            "\n*** End of File",
        ),
        # The new text is there, but not at the end of the file the patch asks for.
        (
            '"Series old": pd.Series(',
            '"Series new": pd.Series(',
            '"Series new": pd.Series(\n',
            "\n\\ No newline at end of file",
        ),
        (
            '"Series old": pd.Series(',
            '"Series new": pd.Series(',
            '"Series new": pd.Series(\nother',
            "\n\\ No newline at end of file",
        ),
    ],
)
def test_new_text_without_a_unique_target_or_requested_end_is_not_success(
    tmp_path, old, new, current, end
):
    path = tmp_path / "file.txt"
    path.write_bytes(current.encode())
    result = apply(tmp_path, update(f"@@\n-{old}\n+{new}{end}"))
    assert not result["ok"]
    assert path.read_bytes() == current.encode()


def test_after_a_failed_hunk_later_hunks_need_exact_lines(tmp_path):
    path = tmp_path / "file.txt"
    before = "section\nvalue = 111\ntail\nother = old\n"
    path.write_text(before, encoding="utf-8")
    result = apply(
        tmp_path,
        update(
            "@@\n-missing precondition\n+value = 123\n"
            "@@\n section\n-value = 123\n+value = 222\n tail\n"
            "@@\n-other = old\n+other = new"
        ),
    )
    assert text(result).startswith("1 of 3 changes applied; 2 did not.")
    assert "Failed: file.txt, hunk 1: the lines to replace were not found." in text(result)
    # The second hunk may not approximate its way onto the similar line after hunk 1 failed.
    assert (
        "Failed: file.txt, hunk 2: the lines to replace were not found. After an earlier "
        "failure in this file, this change needs lines that match the file exactly"
    ) in text(result)
    assert (
        "First difference, line 2, character 10: the file has 'value = 111' where the patch has "
        "'value = 123'."
    ) in text(result)
    assert path.read_text(encoding="utf-8") == before.replace("other = old", "other = new")


def test_failed_hunk_does_not_block_normalized_independent_match(tmp_path):
    path = tmp_path / "file.txt"
    path.write_bytes(b"    independent = old\r\n")
    result = apply(
        tmp_path,
        update("@@\n-not present anywhere\n+unused\n@@\n-independent = old\n+independent = new"),
    )
    assert text(result).startswith("1 of 2 changes applied; 1 did not.")
    assert "Updated file.txt (line 1):\n1|     independent = new\n" in text(result)
    assert path.read_bytes() == b"    independent = new\r\n"
