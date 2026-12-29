"""Literal Passage ranking shared by Hybrid and unavailable semantic search."""

from collections.abc import Sequence
from dataclasses import replace

from core.recall._passage_catalog import Candidates, StoredPassage
from core.recall.canonical import RecallScope, first_match_span
from core.recall.passage_index import TRIGRAM_RANKING, LiteralQuery, PassageIndex
from core.recall.recall import RecallSearchHit, RecallSearchPage, RecallSearchRequest

LITERAL_ONLY_REASON = (
    "Only keyword search succeeded; paraphrases may be missing. "
    "Use words likely to appear in the conversation; rephrasing cannot "
    "restore semantic search."
)


class PreparedLiteralSearch:
    """Literal Passage ranking over a catalog refreshed once for one search."""

    def __init__(
        self,
        index: PassageIndex,
        request: RecallSearchRequest,
        scope: RecallScope,
        query: LiteralQuery | None,
    ) -> None:
        self._index = index
        self._request = request
        self._scope = scope
        self._query = query

    async def page(self, offset: int, limit: int) -> RecallSearchPage:
        query = self._query
        if query is None or not self._scope.candidates:
            return RecallSearchPage(
                hits=(),
                result_type="passage",
                ranking=TRIGRAM_RANKING if query is None else query.ranking,
                snapshot_id=self._scope.snapshot_id,
                has_more=False,
                total_candidate_sessions=len(self._scope.candidates),
            )
        request = self._request
        candidates = Candidates.of(request.agent_id, request.project_id, self._scope)
        try:
            matches, revision, missing = await self._index.literal_search(
                request, candidates, query, offset + limit + 1
            )
        except Exception as error:
            await self._index.discard_if_damaged(error)
            raise
        hits = tuple(
            _literal_hit(passage, session_id, candidates.versions[session_id][0], rank)
            for passage, session_id, rank in matches[offset : offset + limit]
        )
        snapshot_id = f"{self._scope.snapshot_id}.{revision}"
        return RecallSearchPage(
            hits=hits,
            result_type="passage",
            ranking=query.ranking,
            snapshot_id=f"{snapshot_id}.{missing}" if missing else snapshot_id,
            has_more=len(matches) > offset + limit,
            total_candidate_sessions=len(self._scope.candidates),
            degraded=bool(missing),
        )


def highlight_literal_hits(
    hits: Sequence[RecallSearchHit], request: RecallSearchRequest
) -> tuple[RecallSearchHit, ...]:
    """Map literal matches to source offsets only for the results sent to the caller."""
    result = []
    for hit in hits:
        if "literal" in hit.sources:
            start, end = first_match_span(
                hit.text,
                request.query,
                request.match_mode,
                whole_short_terms=True,
                word_cuts=hit.word_cuts,
            )
            hit = replace(hit, match_start=start, match_end=end)
        result.append(hit)
    return tuple(result)


def _literal_hit(
    passage: StoredPassage, session_id: str, generation_id: str, rank: float
) -> RecallSearchHit:
    return RecallSearchHit(
        result_type="passage",
        session_id=session_id,
        generation_id=generation_id,
        message_id=passage.start_message_id,
        role=passage.start_role,
        timestamp=passage.start_timestamp,
        text=passage.text,
        score=rank,
        passage_id=passage.passage_id,
        start_message_id=passage.start_message_id,
        end_message_id=passage.end_message_id,
        end_timestamp=passage.end_timestamp,
        sources=("literal",),
        source_start=passage.start_offset,
        source_length=passage.source_length,
        message_index=passage.message_index,
        word_cuts=passage.word_cuts,
    )
