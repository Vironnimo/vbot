# Recall Agent-facing text

Reasons for the backend-specific definitions and search coverage messages that `session_search` shows to the Agent. The Tool's shared definition and result guidance belong to `tools/session_search.md` -> Agent-facing text.

| Text | Reason |
|---|---|
| `SEMANTIC_PARTIAL_REASON`: `Semantic search has not finished indexing the eligible Sessions and continues in the background.` | Agents read a page with missing vectors as complete; the sentence says coverage is partial and still improving. |
| `Results are incomplete: repeat the search later for complete results.` | Names the one action that helps. Searches embed no documents, so narrowing `period` or `session_id` does not speed indexing. |
| `An empty result does not establish that no related conversation exists.` | Prevents an empty partial page from being reported as proof of absence. |
| `LITERAL_ONLY_REASON` in `_literal_search.py`: `Only keyword search succeeded; paraphrases may be missing.` | Vector and Hybrid fallback results must not be presented as complete semantic matches when embeddings fail. |
| `Use words likely to appear in the conversation; rephrasing cannot restore semantic search.` | Gives an actionable query strategy for a degraded page without inviting repeated attempts to restore an unavailable embedding service. |
| SQLite: `Find text from past conversations, ranked by relevance.` | A high-ranked decision can be earlier than a later correction. The Agent needs the ranking rule once. |
| `Use distinctive terms.` | An entire paraphrased question makes a poor literal query. |
| `By default, all must occur in one Message, ignoring case and order.` | Extra words can hide a match. The default leaves room for explicit alternatives joined by `OR` and quoted phrases that require a specific word order. |
| `One- or two-character terms match whole words; longer terms also match inside words.` | For a query like `DB migration` the short identifier must be a word, while a longer stem can also find `migrations`. |
| `Keyword search used a fallback scan in ... order.` | When the keyword index is unavailable, the scan keeps the short-term word boundaries but its time ordering can move an old match below newer ones. |
| Canonical scan: `Find literal text in past conversations, newest first.` | The Agent can search for text and interpret repeated decisions in time order. "Find persisted Sessions" suggested a listing operation. |
| `Distinctive terms from the same Message.` | Avoids queries assembled from words that only occur in separate Messages. |
| `Every term must occur as a case-insensitive substring.` | A paraphrase or an extra qualifier can suppress a match. |
| Vector: `Find past conversations about a topic, closest in meaning first.` | Similarity orders the candidates, so the Agent cannot infer recency from position. |
| `Describe the topic in a short phrase.` | A topic description gives the embedding more signal than an isolated keyword. |
| `Exact occurrences can be missed.` | An empty or weak semantic page cannot establish that no Message contained a particular word. |
| Hybrid: `Find past conversations by keywords and meaning, highest combined relevance first.` | Prevents treating an earlier high-ranked decision as the latest one. |
| `Keywords or a short topic description.` | Supports both distinctive names and natural-language recall. |
| `Any term can match, and semantic search also finds related wording.` | Makes partial keyword matching explicit. The 2026-11-07 production search lost all keyword evidence because one query term was absent under the previous all-terms default. |
