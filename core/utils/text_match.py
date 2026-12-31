"""Comparison keys for human-readable names and search text."""

from unicodedata import normalize


def canonical_casefold(text: str) -> str:
    """Ignore case and canonical spelling, retaining accents and compatibility distinctions.

    Normalize first because folding can turn a combining mark into a base
    character. Normalize again because case folding may decompose characters.
    """
    return normalize("NFC", normalize("NFC", text).casefold())
