"""Shared outbound Channel text splitting."""

from __future__ import annotations

import pytest
from markdown_it import MarkdownIt

from core.channels._message_chunks import split_message


def _utf16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def test_prefers_paragraph_then_line_then_word_boundaries() -> None:
    paragraphs = "First paragraph here.\n\nSecond paragraph that is longer."
    assert split_message(paragraphs, 40) == [
        "First paragraph here.",
        "Second paragraph that is longer.",
    ]
    lines = "alpha beta gamma\ndelta epsilon zeta"
    assert split_message(lines, 25) == ["alpha beta gamma", "delta epsilon zeta"]
    assert split_message("one two three four five", 10) == ["one two", "three four", "five"]
    for space in ("\u00a0", "\u2007", "\u202f"):
        amount = f"12{space}345"
        assert split_message(f"value {amount}", 8) == ["value", amount]


@pytest.mark.parametrize("separator", ["\n", "\n\n", "\t", " "])
def test_code_fence_is_closed_and_reopened_with_its_info_string(separator: str) -> None:
    code = separator.join(f"value_{index}={index}" for index in range(14))
    message = f"Here is the script:\n\n```python\n{code}\n```\n\nDone."

    chunks = split_message(message, 80)

    assert len(chunks) > 2
    assert all(len(chunk) <= 80 for chunk in chunks)
    for chunk in chunks[1:-1]:
        assert chunk.startswith("```python\n")
        assert chunk.endswith("\n```")
    assert chunks[0].endswith("\n```")
    assert chunks[-1].endswith("Done.")
    # Removing just the inserted markers recovers the exact original data.
    for chunk in chunks:
        assert sum(line.startswith("```") for line in chunk.split("\n")) % 2 == 0
    assert (
        "".join(chunk.removeprefix("```python\n").removesuffix("\n```") for chunk in chunks)
        == message
    )


def test_ordered_lists_restart_after_paragraphs_and_do_not_renumber_code() -> None:
    body = "1. one\n1. two\n\nNew list\n\n1. three\n1. four"
    assert split_message(body, 23, ordered_lists=True) == [
        "1. one\n1. two\n\nNew list",
        "1. three\n1. four",
    ]
    code = "```\n" + "1. text\n" * 20 + "```"
    assert split_message(code, 27, ordered_lists=True) == split_message(code, 27)
    first = "5. example\n   ```\n   1. code\n   ```"
    assert split_message(first + "\n1. next", len(first), ordered_lists=True) == [first, "6. next"]
    nested = "99. prior\n1. parent\n   1. first\n   1. second"
    assert split_message(nested, 23, ordered_lists=True) == [
        "99. prior",
        "100. parent\n   1. first",
        "   2. second",
    ]
    # A deeply nested list loses the parent indentation on a fresh post,
    # including later siblings. Quotes and separate code blocks stay intact.
    for quote in ("", "> > "):
        parent = f"{quote}99. parent\n{quote}\n{quote}    9. " + "x" * 100
        rest = f"{quote}    1. next\n{quote}    1. last\n\nDone\n\n    1. code"
        assert split_message(
            parent + "\n" + rest, len(parent), ordered_lists=True, block_quotes=True
        ) == [parent, f"{quote}10. next\n{quote}1. last\n\nDone\n\n    1. code"]
        # A marker on its own line still renumbers. The extra digit changes
        # how much indentation a continuation and an indented code block need.
        for next_item in (f"1.\n{quote}       next", "1. next"):
            rest = (
                f"{quote}    {next_item}\n{quote}\n{quote}           print(7)\n{quote}    1. last"
            )
            chunks = split_message(
                parent + "\n" + rest, len(parent), ordered_lists=True, block_quotes=True
            )
            assert len(chunks) == 2 and len(chunks[1]) <= len(parent)
            rendered = MarkdownIt("commonmark").render(chunks[1])
            assert '<ol start="10">' in rendered and rendered.count("<li>") == 2
            assert "<pre><code>print(7)\n</code></pre>" in rendered
    # With a tiny limit even the corrected ordinal might not fit in the post.
    assert split_message("9. a\n1. b", 1, ordered_lists=True) == ["9", ".", "a", "1", ".", "b"]

    # When a continuation needs its own post, list indentation can turn
    # a reference into code. Real indented code stays literal.
    message = "10. " + "x" * 45 + "\n\n    See [a]\n\n        [a]\n\n[a]: /alpha"
    chunks = split_message(message, 50, ordered_lists=True, reference_links=True)
    rendered = "".join(MarkdownIt("commonmark").render(chunk) for chunk in chunks)
    assert '<a href="/alpha">a</a>' in rendered
    assert "<pre><code>" in rendered and "[a]" in rendered


@pytest.mark.parametrize(("marker", "limit"), [("> ", 31), ("> > ", 27)])
def test_quotes_continue_across_posts_but_end_at_the_original_boundary(
    marker: str, limit: int
) -> None:
    body = (
        marker
        + "quote " * 10
        + "\nlazy continuation\n\n"
        + marker
        + "x" * 45
        + " A > B " * 12
        + "\n\noutside"
    )
    chunks = split_message(body, limit, block_quotes=True)
    assert all(len(chunk) <= limit for chunk in chunks)
    parser = MarkdownIt("commonmark")
    depth = 0
    for chunk in chunks:
        tokens = parser.parse(chunk)
        assert any(token.type == "inline" for token in tokens)
        for token in tokens:
            if token.type == "blockquote_open":
                depth += 1
            elif token.type == "blockquote_close":
                depth -= 1
            elif token.type == "inline":
                assert depth == (0 if token.content == "outside" else marker.count(">"))
    assert sum(chunk.count("quote") for chunk in chunks) == 10
    assert chunks[-1].endswith("outside")

    # The next post starts with a wider list ordinal, not a continuation
    # of the preceding item's quote. Only the original quote is nested.
    first = "9. " + marker + "word " * 3
    posts = split_message(first + "\n1. outside", len(first), ordered_lists=True, block_quotes=True)
    assert posts == [first, "10. outside"]


def test_tilde_fences_keep_their_marker_length() -> None:
    message = "~~~~ js\n" + "\n".join(f"let v{index} = {index};" for index in range(8)) + "\n~~~~"

    chunks = split_message(message, 50)

    assert all(len(chunk) <= 50 for chunk in chunks)
    assert all(chunk.startswith("~~~~ js\n") for chunk in chunks)
    assert all(chunk.endswith("\n~~~~") for chunk in chunks)


def test_plain_text_mode_never_adds_fence_markers() -> None:
    message = "```\n" + "\n".join(["line of code"] * 10) + "\n```"

    chunks = split_message(message, 40, code_fences=False)

    assert all(len(chunk) <= 40 for chunk in chunks)
    assert sum(chunk.count("```") for chunk in chunks) == 2


def test_long_unbroken_token_is_hard_cut_at_the_limit() -> None:
    token = "x" * 25
    assert split_message(f"short {token}", 10) == ["short", "x" * 10, "x" * 10, "x" * 5]
    fenced = split_message(f"```text\n{token}\n```", 20)
    pieces = [chunk.removeprefix("```text\n").removesuffix("\n```") for chunk in fenced]
    assert all(pieces) and "".join(pieces) == token
    assert all(len(chunk) <= 20 for chunk in fenced)
    assert split_message(f"Intro\n\n```text\n{token}\n```", 20) == ["Intro", *fenced]


@pytest.mark.parametrize(
    ("message", "limit", "expected"),
    [
        (
            "\U0001f468\u200d\U0001f469\u200d\U0001f467" * 2,
            7,
            ["\U0001f468\u200d\U0001f469\u200d\U0001f467"] * 2,
        ),
        (
            "\U0001f1e9\U0001f1ea\U0001f1eb\U0001f1f7",
            3,
            ["\U0001f1e9\U0001f1ea", "\U0001f1eb\U0001f1f7"],
        ),
        ("e\u0301" * 3, 3, ["e\u0301", "e\u0301", "e\u0301"]),
        ("abc\u1100\u1161\u11a8", 4, ["abc", "\u1100\u1161\u11a8"]),
        (
            "\U0001f44d\U0001f3fd" * 3,
            5,
            ["\U0001f44d\U0001f3fd\U0001f44d\U0001f3fd", "\U0001f44d\U0001f3fd"],
        ),
    ],
)
def test_hard_cuts_do_not_split_grapheme_clusters(
    message: str, limit: int, expected: list[str]
) -> None:
    assert split_message(message, limit) == expected


def test_limit_uses_the_supplied_length_measure() -> None:
    message = "\U0001f600" * 8

    chunks = split_message(message, 4, measure=_utf16)

    assert chunks == ["\U0001f600\U0001f600"] * 4
    fenced = "```\n" + "\U0001f600 " * 20 + "\n```"
    assert all(_utf16(chunk) <= 20 for chunk in split_message(fenced, 20, measure=_utf16))


def test_rejects_non_positive_limit_and_skips_empty_input() -> None:
    with pytest.raises(ValueError):
        split_message("hello", 0)
    assert split_message("", 10) == []
