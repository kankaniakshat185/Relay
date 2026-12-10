"""Indexing (embed + tsvector) and hybrid search over `ingested_items`.

`search` runs two independent, index-accelerated retrievals (keyword →
GIN, vector → HNSW) and fuses their *ranks* with Reciprocal Rank Fusion.
The original single-expression blended-score query is kept as
`search_blended`, the baseline `search` is differential-tested against:
`EXPLAIN ANALYZE` showed that blend (`0.4*ts_rank + 0.6*cosine_sim` in one
`ORDER BY`) can't be served by either index, so it scanned every one of the
user's rows. See plan-v2.md Phase 2.2.
"""

import uuid
from typing import Any

from sqlalchemy import ColumnElement, Select, func, select, update
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

from relay_api.engine.indexing.embeddings import embed_texts
from relay_api.engine.ingestion.models import IngestedItem

_KEYWORD_WEIGHT = 0.4
_VECTOR_WEIGHT = 0.6

_RRF_K = 60
"""Reciprocal Rank Fusion's damping constant (`1 / (k + rank)`). 60 is the
value from the original RRF paper and the de-facto default; it keeps a
rank-1 hit from dwarfing a rank-5 hit in the other branch. Not tuned on
this project's data yet — that's what the Phase 2 eval harness is for."""

_CANDIDATES_PER_BRANCH = 50
"""Over-fetch per branch (the final `limit` is usually ≤ 10): fusion and the
optional `min_score` filter both need more candidates than the caller
asked for, or a result that's mid-ranked in both branches is lost."""

_INDEX_CHUNK_SIZE = 50
"""Embed and commit in chunks, not the whole call's `items` at once —
found live: raising GitHub ingestion's per-repo limits produced a
700+-item backlog in one resync, and Gemini's free-tier embedding quota
(100 requests/minute) rejected the request partway through. The old
all-or-nothing version computed `vectors` for the *entire* input in one
`embed_texts` call and only wrote to the DB after that whole call
succeeded — a failure on item 500 discarded the already-computed
embeddings for items 1-499 too, and since the next indexing run
re-fetches the exact same "needs indexing" set (`embedding IS NULL`),
that backlog could never shrink at all, not even slowly. Chunking here
means a mid-run failure still commits every chunk that succeeded before
it, so a backlog larger than one provider quota window drains over
several runs instead of stalling forever. Deliberately smaller than
`embed_texts`'s own internal `_MAX_BATCH_SIZE` (96, sized to fit under a
single provider call's item cap) so each chunk here is exactly one
provider call, not itself split further."""


async def index_items(db: AsyncSession, items: list[IngestedItem]) -> None:
    """Computes and stores embedding + search_vector for each item, in
    chunks of `_INDEX_CHUNK_SIZE` committed independently — see that
    constant's docstring for why. Items are expected to have `embedding
    IS NULL` (see `engine/ingestion/service.get_items_needing_indexing`).
    Raises `EmbeddingUnavailableError` on the first chunk that fails
    (not retried silently — see that exception's docstring); every prior
    chunk in this call is already committed by then."""
    if not items:
        return

    for start in range(0, len(items), _INDEX_CHUNK_SIZE):
        chunk = items[start : start + _INDEX_CHUNK_SIZE]
        texts = [f"{item.title}\n\n{item.body}" for item in chunk]
        vectors = await embed_texts(texts)

        for item, text, vector in zip(chunk, texts, vectors, strict=True):
            await db.execute(
                update(IngestedItem)
                .where(IngestedItem.id == item.id)
                .values(embedding=vector, search_vector=func.to_tsvector("english", text))
            )
        await db.commit()


def _keyword_candidates_stmt(
    filters: list[ColumnElement[bool]], ts_query: ColumnElement[Any], limit: int
) -> Select[tuple[uuid.UUID]]:
    """Keyword branch: a plain `@@` match ordered by `ts_rank` — the shape
    the GIN index on `search_vector` can serve."""
    return (
        select(IngestedItem.id)
        .where(*filters, IngestedItem.search_vector.op("@@")(ts_query))
        .order_by(func.ts_rank(IngestedItem.search_vector, ts_query).desc())
        .limit(limit)
    )


def _vector_candidates_stmt(
    filters: list[ColumnElement[bool]], query_embedding: list[float], limit: int
) -> Select[tuple[uuid.UUID]]:
    """Vector branch: a bare `ORDER BY embedding <=> q LIMIT n` — the shape
    the HNSW index can serve. Must stay a pure distance ordering; wrapping
    the distance in arithmetic is exactly what disabled the index before."""
    return (
        select(IngestedItem.id)
        .where(*filters)
        .order_by(IngestedItem.embedding.cosine_distance(query_embedding))
        .limit(limit)
    )


def _rrf_fuse(*ranked_id_lists: list[uuid.UUID]) -> dict[uuid.UUID, float]:
    """Reciprocal Rank Fusion: `score(d) = Σ 1 / (k + rank_i(d))` over every
    list `d` appears in (rank starting at 1). Fuses *positions*, never raw
    scores — keyword `ts_rank` and cosine similarity aren't on comparable
    scales, which is exactly why blending them in SQL was fragile."""
    scores: dict[uuid.UUID, float] = {}
    for ids in ranked_id_lists:
        for rank, item_id in enumerate(ids, start=1):
            scores[item_id] = scores.get(item_id, 0.0) + 1.0 / (_RRF_K + rank)
    return scores


async def search(
    db: AsyncSession,
    user_id: uuid.UUID,
    query: str,
    *,
    limit: int = 10,
    sources: list[str] | None = None,
    source_types: list[str] | None = None,
    min_score: float | None = None,
) -> list[IngestedItem]:
    """Hybrid keyword + vector search, scoped to one user's ingested items,
    fused with Reciprocal Rank Fusion.

    Two independent candidate queries, each able to use its own index:
      - keyword: `search_vector @@ query ORDER BY ts_rank LIMIT N` (GIN)
      - vector:  `ORDER BY embedding <=> q LIMIT N` (HNSW)
    Their rankings are fused with RRF and the top `limit` returned in fused
    order. Results are always ones that appeared in at least one branch's
    top-N, so a caller never gets a row neither signal ranked highly.

    `sources` filters the `source` column (github/slack/jira/notes);
    `source_types` filters `source_type` (pull_request/commit/message/...)
    — independent filters, both optional, combined with AND when both are
    given. Added for `features/decision_debt` (ADR 0027), which needs to
    search *within* `source="github"` for specifically `source_type=
    "decision_doc"` — `sources` alone can't express that, since every
    other GitHub source_type would match it too.

    `min_score`, if set, drops candidates whose *blended* score
    (`0.4*ts_rank + 0.6*cosine_similarity`, the same absolute scale
    `engine.correlation._MIN_RELEVANCE_SCORE` was calibrated against) is
    below it — RRF scores are rank-based (~0.01-0.03) and can't carry an
    absolute "is this actually relevant" threshold, so the threshold is
    still applied to the blended score, just only over the candidate set.
    Left unset by default (and by `features/context_search`, its original
    caller) — raw retrieval mode is explicitly "show what's retrieved,
    as-is" (ADR 0008). `engine.correlation` sets it: a caller that
    presents a result as "here's what's *related*" is asserting something
    raw retrieval never did, and with a small ingested corpus (found live
    with only 4 Slack messages total) "top N by score" can mean "the only
    N that exist," not "N genuinely related items.\""""
    query_embedding = (await embed_texts([query]))[0]
    ts_query = func.plainto_tsquery("english", query)
    candidate_limit = max(_CANDIDATES_PER_BRANCH, limit * 3)

    filters = [IngestedItem.user_id == user_id, IngestedItem.embedding.is_not(None)]
    if sources:
        filters.append(IngestedItem.source.in_(sources))
    if source_types:
        filters.append(IngestedItem.source_type.in_(source_types))

    await _enable_hnsw_iterative_scan(db)

    keyword_ids = list(
        (await db.execute(_keyword_candidates_stmt(filters, ts_query, candidate_limit)))
        .scalars()
        .all()
    )
    vector_ids = list(
        (await db.execute(_vector_candidates_stmt(filters, query_embedding, candidate_limit)))
        .scalars()
        .all()
    )

    fused = _rrf_fuse(keyword_ids, vector_ids)
    if not fused:
        return []

    # Blended score is computed only over the (<= 2*candidate_limit) fused
    # candidates, by primary key — cheap, and only used for `min_score`.
    keyword_rank = func.ts_rank(IngestedItem.search_vector, ts_query)
    vector_similarity = 1 - IngestedItem.embedding.cosine_distance(query_embedding)
    blended = (_KEYWORD_WEIGHT * keyword_rank) + (_VECTOR_WEIGHT * vector_similarity)

    rows = (
        await db.execute(
            select(IngestedItem, blended.label("blended")).where(IngestedItem.id.in_(fused))
        )
    ).all()

    ranked = sorted(rows, key=lambda row: fused[row[0].id], reverse=True)
    if min_score is not None:
        ranked = [row for row in ranked if row[1] >= min_score]
    return [row[0] for row in ranked[:limit]]


async def _enable_hnsw_iterative_scan(db: AsyncSession) -> None:
    """HNSW applies the `WHERE` filters *after* its graph scan, so with a
    selective filter (one user's rows among many) a plain scan can return
    fewer than N rows — even none. pgvector >= 0.8 can keep scanning until
    enough rows pass the filter (`hnsw.iterative_scan`). Best-effort: older
    pgvector doesn't know the setting, and that must degrade to the plain
    scan rather than fail the search (hence the savepoint)."""
    try:
        async with db.begin_nested():
            await db.execute(sql_text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
    except Exception:  # noqa: BLE001 - any failure here just means "not supported"
        return


async def search_blended(
    db: AsyncSession,
    user_id: uuid.UUID,
    query: str,
    *,
    limit: int = 10,
    sources: list[str] | None = None,
    source_types: list[str] | None = None,
    min_score: float | None = None,
) -> list[IngestedItem]:
    """**Baseline, not used by any feature.** The original single-SQL blended
    score (`0.4*ts_rank + 0.6*cosine_similarity` in one `ORDER BY`), kept so
    `search` can be differential-tested against it and as a fallback. It
    can't use the GIN or HNSW index (the arithmetic blend defeats both), so
    it evaluates every one of the user's rows.

    Hybrid keyword + vector search, scoped to one user's ingested items.

    `sources` filters the `source` column (github/slack/jira/notes);
    `source_types` filters `source_type` (pull_request/commit/message/...)
    — independent filters, both optional, combined with AND when both are
    given. Added for `features/decision_debt` (ADR 0027), which needs to
    search *within* `source="github"` for specifically `source_type=
    "decision_doc"` — `sources` alone can't express that, since every
    other GitHub source_type would match it too.

    `min_score`, if set, drops candidates below that combined score
    instead of always returning up to `limit` results regardless of how
    weak the match is. Left unset by default (and by
    `features/context_search`, its original caller) — raw retrieval mode
    is explicitly "show what's retrieved, as-is" (ADR 0008), so filtering
    there would be a behavior change no one asked for. `engine.correlation`
    sets it (see that module for the actual threshold and why): a caller
    that presents a result as "here's what's *related*" is asserting
    something raw retrieval never did, and with a small ingested corpus
    (found live with only 4 Slack messages total) "top N by score" can
    mean "the only N that exist," not "N genuinely related items.\""""
    query_embedding = (await embed_texts([query]))[0]
    ts_query = func.plainto_tsquery("english", query)

    keyword_rank = func.ts_rank(IngestedItem.search_vector, ts_query)
    vector_similarity = 1 - IngestedItem.embedding.cosine_distance(query_embedding)
    combined_score = (_KEYWORD_WEIGHT * keyword_rank) + (_VECTOR_WEIGHT * vector_similarity)

    stmt = select(IngestedItem).where(
        IngestedItem.user_id == user_id,
        IngestedItem.embedding.is_not(None),
    )
    if sources:
        stmt = stmt.where(IngestedItem.source.in_(sources))
    if source_types:
        stmt = stmt.where(IngestedItem.source_type.in_(source_types))
    if min_score is not None:
        stmt = stmt.where(combined_score >= min_score)

    stmt = stmt.order_by(combined_score.desc()).limit(limit)

    result = await db.execute(stmt)
    return list(result.scalars().all())
