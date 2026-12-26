"""Canonical searchable Session content, shared by storage and Recall.

Sessions owns the persisted roles, derived-result exclusions and Content Block
projection. Recall chooses ranking/windowing and never changes this source text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cached_property
from typing import Any

from core.chat.content_blocks import FileBlock, FileMentionBlock, MediaBlock, TextBlock

# Roles indexed by the Sessions-owned canonical search projection.
SESSION_RECALL_CONVERSATION_ROLES = (
    "user",
    "assistant",
    "tool",
    "error",
    "compaction_checkpoint",
)
# Ordinary recall searches conversation content and labeled summaries.
# Tool Results and operational errors require explicit lower-level diagnostic reads.
SESSION_RECALL_DEFAULT_ROLES = (
    "user",
    "assistant",
    "compaction_checkpoint",
)
# Names of the built-in recall tools whose results are persisted into sessions
# as ``role="tool"`` messages. Indexing or returning those results creates a
# feedback loop where every search matches its own prior output, so they are
# excluded from recall (the canonical scan and semantic
# index). Keep the retired ``session_read`` name for historical results too.
# Sessions owns this stored-history policy without importing Recall or the Tool layer.
RECALL_TOOL_RESULT_NAMES = frozenset({"session_search", "session_read"})

# Older writers marked imported Tool activity and source records searchable
# under their carrier role. Check provenance on reads too, before paging.
RECALL_SOURCE_SQL = (
    "NOT EXISTS (SELECT 1 FROM entry_text AS t WHERE t.entry_key = e.entry_key "
    "AND t.external_history_json IS NOT NULL AND ("
    "json_extract(t.external_history_json, '$.kind') IS NOT 'message' OR "
    "json_extract(t.external_history_json, '$.role') IS NOT e.role))"
)


def compact_text(text: str) -> str:
    """Collapse Unicode whitespace without changing the text's spelling."""
    return " ".join(text.split())


def inside_word(text: str, offset: int) -> bool:
    """Does the cut split a word under the folded short-term boundary rule?"""
    return (
        0 < offset < len(text)
        and text[offset - 1].casefold()[-1].isalnum()
        and text[offset].casefold()[0].isalnum()
    )


_NON_ASCII_SEPARATORS = re.compile(r"[^\w\x00-\x7f]+")
_NON_ASCII_RUN = re.compile(r"[^\x00-\x7f]+")


def _token_index_text(folded: str) -> str:
    """Give the FTS5 ascii tokenizer exactly the source matcher's word boundaries.

    It splits ASCII punctuation (including underscores) and keeps every non-ASCII
    character in a word. Split the rest here, using Python's Unicode version for
    both postings and queries. SQLite's unicode61 can join words across newer emoji.
    """
    return folded if folded.isascii() else _NON_ASCII_SEPARATORS.sub(" ", folded)


def index_spellings(text: str) -> tuple[str, str]:
    """Return the trigram and token spellings, letting SQLite fold ASCII."""
    if not text.isascii() and any(
        (part := match.group()).casefold() != part for match in _NON_ASCII_RUN.finditer(text)
    ):
        text = text.casefold()
    return text, _token_index_text(text)


@dataclass(frozen=True)
class LiteralSearchQuery:
    """Source checks and folded keyword-index expressions for literal Session searches."""

    query: str
    match_mode: str = "all_terms"

    @cached_property
    def compact(self) -> str:
        return compact_text(self.query)

    @cached_property
    def values(self) -> tuple[str, ...]:
        if self.match_mode == "phrase":
            return (self.compact,) if self.compact else ()
        return tuple(self.compact.split())

    @cached_property
    def folded_values(self) -> tuple[str, ...]:
        return tuple(value.casefold() for value in self.values)

    @cached_property
    def short_patterns(self) -> dict[str, re.Pattern[str]]:
        # The token index splits at underscores. Punctuation in e.g. C# still has
        # to occur literally; only the word edges of the term need boundaries.
        word = r"[^\W_]"
        return {
            folded: re.compile(
                (f"(?<!{word})" if re.match(word, folded[0]) else "")
                + re.escape(folded)
                + (f"(?!{word})" if re.match(word, folded[-1]) else "")
            )
            for folded in self.folded_values
            if len(folded) < 3 and self.match_mode != "phrase"
        }

    def find(
        self,
        haystack: str,
        term: str,
        *,
        whole_short_terms: bool,
        word_cuts: tuple[bool, bool] = (False, False),
    ) -> int:
        if whole_short_terms and (pattern := self.short_patterns.get(term)) is not None:
            # A Passage can start or end inside a word. Keep the full
            # haystack for lookarounds even when its first position is invalid.
            left, right = word_cuts
            found = pattern.search(haystack, int(left))
            if found is None or (right and found.end() == len(haystack)):
                return -1
            return found.start()
        return haystack.find(term)

    def matches(
        self,
        text: str,
        *,
        whole_short_terms: bool = False,
        word_cuts: tuple[bool, bool] = (False, False),
    ) -> bool:
        # Only phrases can span whitespace. Keep trimming the ends for
        # short terms whose word boundaries depend on the Passage edges.
        haystack = (compact_text(text) if self.match_mode == "phrase" else text.strip()).casefold()
        if not haystack:
            return False
        matches = (
            self.find(haystack, term, whole_short_terms=whole_short_terms, word_cuts=word_cuts) >= 0
            for term in self.folded_values
        )
        return any(matches) if self.match_mode == "any_term" else all(matches)

    def index_expressions(
        self,
        token_table: str | None,
        trigram_table: str | None,
    ) -> tuple[tuple[str, str], ...]:
        """One MATCH per index, or no arms when candidates require a scan.

        Timeline search uses trigrams only. Diagnostic roles have only
        token postings. A phrase can start and end inside words, so only
        trigrams can anchor it. The source check enforces whitespace and order.
        """
        substrings = []
        tokens = []
        for word in self.compact.casefold().split():
            # FTS5 truncates a MATCH expression at a NUL, even in quotes.
            if "\0" in word:
                if self.match_mode == "any_term" or not trigram_table:
                    return ()
                continue
            if trigram_table and len(word) >= 3:
                substrings.append(word)
            elif token_table and self.match_mode != "phrase" and any(c.isalnum() for c in word):
                # The index can supply candidates for C# but has no token for #.
                tokens.append(_token_index_text(word))
            elif self.match_mode == "any_term" or not trigram_table:
                # No other term is required for OR. Token-only searches have
                # no substring anchors to narrow a scan either.
                return ()
        parts = []
        if substrings and trigram_table:
            parts.append((trigram_table, self._expression(substrings)))
        if tokens and token_table:
            parts.append((token_table, self._expression(tokens)))
        return tuple(parts)

    def _expression(self, values: list[str]) -> str:
        operator = " OR " if self.match_mode == "any_term" else " AND "
        return operator.join('"' + value.casefold().replace('"', '""') + '"' for value in values)


def is_recall_artifact_message(message: Any) -> bool:
    """True for a persisted Session Recall Tool result.

    Such a message is derived recall output, not conversation content. Indexing
    or returning it makes a search match its own prior results, so it is
    excluded from matches, context/bookends, and the semantic index.
    """

    return (
        getattr(message, "role", "") == "tool"
        and getattr(message, "name", None) in RECALL_TOOL_RESULT_NAMES
    )


def message_search_text(message: Any) -> str:
    return content_to_text(message.content)


def content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(content_block_to_text(block) for block in content)
    return ""


def content_block_to_text(block: Any) -> str:
    if isinstance(block, TextBlock):
        return block.text
    if isinstance(block, MediaBlock) and block.transcription is not None:
        return f"{block.filename} {block.media_type}\n{block.transcription}"
    if isinstance(block, (FileBlock, MediaBlock)):
        return f"{block.filename} {block.media_type}"
    if isinstance(block, FileMentionBlock):
        # Index the mentioned path only: the snapshot text is repo content, not
        # conversation content, and would bloat the recall index.
        return block.path
    return ""


def message_is_searchable(message: Any) -> bool:
    """Test canonical eligibility without materializing Content Block text."""
    source = getattr(message, "external_history", None)
    if source is not None and (
        source.get("kind") != "message" or source.get("role") != message.role
    ):
        return False
    return (
        getattr(message, "role", "") in SESSION_RECALL_CONVERSATION_ROLES
        and not getattr(message, "programmatic", False)
        and not is_recall_artifact_message(message)
        and bool(getattr(message, "content", None))
    )
