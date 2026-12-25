"""Sharing and key collisions when sanitizing JSON-like values."""

from typing import Any

from core.utils.surrogates import without_lone_surrogates


def test_sanitizing_preserves_clean_branches_and_original_key_order() -> None:
    clean = {"content": ["hello", "\U0001f30d"]}
    values = (clean, ["first", "\udc00"], clean)
    lone = "\ud800"
    source: dict[str, Any] = {"keep": values, lone: 1, "next": 2, "\ufffd": 3}

    assert without_lone_surrogates(clean) is clean
    result = without_lone_surrogates(source)

    assert list(result.items()) == [
        ("keep", (clean, ["first", "\ufffd"], clean)),
        ("\ufffd", 3),
        ("next", 2),
    ]
    assert result["keep"][0] is clean and result["keep"][2] is clean
    assert values[1] == ["first", "\udc00"]
