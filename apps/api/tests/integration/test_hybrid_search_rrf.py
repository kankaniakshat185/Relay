"""`engine.indexing.service.search` (RRF over two index-accelerated
branches) against a real Postgres — behaviour, agreement with the blended
baseline, and that each branch's SQL can actually use its index (the
original defect: the single blended `ORDER BY` used neither)."""

import uuid
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from relay_api.auth.models import User
from relay_api.core.db import engine
from relay_api.engine.indexing import service as indexing_service
from relay_api.engine.ingestion import service as ingestion_service
from relay_api.engine.ingestion.models import EMBEDDING_DIMENSIONS, IngestedItem
from relay_api.engine.ingestion.schemas import NormalizedItem


def _one_hot(dim: int) -> list[float]:
    v = [0.0] * EMBEDDING_DIMENSIONS
    v[dim] = 1.0
    return v


_QUERY_VECTOR = _one_hot(0)


def _item(external_id: str, title: str, body: str = "") -> NormalizedItem:
    return NormalizedItem(
        source="slack",
        source_type="message",
        external_id=external_id,
        title=title,
        body=body or title,
        url=f"https://acme.slack.com/archives/C1/{external_id}",
        author="alice",
        occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


async def _index(db: AsyncSession, user: User, vectors: dict[str, list[float]]) -> None:
    """Embeds each ingested item with the vector given for its title."""
    await ingestion_service.upsert_items(db, user.id, [_item(k, k) for k in vectors])
    to_index = await ingestion_service.get_items_needing_indexing(db, user.id)

    async def _fake_embed(texts: list[str]) -> list[list[float]]:
        return [vectors[t.split("\n\n")[0]] for t in texts]

    with patch.object(indexing_service, "embed_texts", new=_fake_embed):
        await indexing_service.index_items(db, to_index)


async def _search(db: AsyncSession, user: User, query: str, **kwargs):  # type: ignore[no-untyped-def]
    async def _fake_query_embed(texts: list[str]) -> list[list[float]]:
        return [_QUERY_VECTOR for _ in texts]

    with patch.object(indexing_service, "embed_texts", new=_fake_query_embed):
        return await indexing_service.search(db, user.id, query, **kwargs)


async def test_a_keyword_only_hit_and_a_vector_only_hit_both_surface(
    db: AsyncSession, test_user: User
) -> None:
    await _index(
        db,
        test_user,
        {
            "kubernetes rollout": _one_hot(1),  # keyword match, vector far
            "unrelated words": _QUERY_VECTOR,  # no keyword match, vector exact
            "other filler": _one_hot(2),
        },
    )
    results = await _search(db, test_user, "kubernetes", limit=5)
    titles = {r.title for r in results}
    assert "kubernetes rollout" in titles
    assert "unrelated words" in titles


async def test_an_item_strong_in_both_branches_ranks_first(
    db: AsyncSession, test_user: User
) -> None:
    await _index(
        db,
        test_user,
        {
            "kubernetes rollout": _QUERY_VECTOR,  # both signals
            "kubernetes notes": _one_hot(1),  # keyword only
            "vector neighbour": _one_hot(0),  # (same vector as query) vector only
        },
    )
    results = await _search(db, test_user, "kubernetes", limit=5)
    assert results[0].title == "kubernetes rollout"


async def test_search_is_scoped_to_the_user(db: AsyncSession, test_user: User) -> None:
    await _index(db, test_user, {"kubernetes rollout": _QUERY_VECTOR})
    other = User(id=uuid.uuid4(), email=f"{uuid.uuid4()}@example.com", display_name="O")
    db.add(other)
    await db.commit()
    assert await _search(db, other, "kubernetes", limit=5) == []


async def test_min_score_still_filters_on_the_blended_scale(
    db: AsyncSession, test_user: User
) -> None:
    await _index(
        db,
        test_user,
        {"kubernetes rollout": _QUERY_VECTOR, "kubernetes notes": _one_hot(1)},
    )
    # Exact vector + keyword clears a high bar; keyword-only (orthogonal
    # vector) can't.
    strong = await _search(db, test_user, "kubernetes", limit=5, min_score=0.6)
    assert [r.title for r in strong] == ["kubernetes rollout"]


async def test_rrf_top_result_agrees_with_the_blended_baseline(
    db: AsyncSession, test_user: User
) -> None:
    await _index(
        db,
        test_user,
        {
            "kubernetes rollout": _QUERY_VECTOR,
            "kubernetes notes": _one_hot(1),
            "unrelated words": _one_hot(2),
        },
    )

    async def _fake_query_embed(texts: list[str]) -> list[list[float]]:
        return [_QUERY_VECTOR for _ in texts]

    with patch.object(indexing_service, "embed_texts", new=_fake_query_embed):
        rrf = await indexing_service.search(db, test_user.id, "kubernetes", limit=3)
        baseline = await indexing_service.search_blended(db, test_user.id, "kubernetes", limit=3)
    assert rrf[0].id == baseline[0].id


@pytest.fixture
async def index_only_planning(db: AsyncSession, test_user: User) -> None:
    """Puts the planner in "which indexes *can* serve this query?" mode.

    Whether Postgres *chooses* HNSW/GIN is a cost-based call that legitimately
    depends on table size and how selective `user_id` is (a tiny table, or one
    user owning a small slice of a big one, is rightly served by the `user_id`
    btree). So asserting on the planner's natural choice would be flaky. What
    we can assert deterministically, and what the old blended query got wrong,
    is *eligibility*: with sequential scans off and every btree that leads
    with `user_id` dropped (transactional DDL, rolled back after the test),
    the only index left that could serve each branch is the one meant for
    it. The blended `ORDER BY` has no eligible index at all and falls back
    to a scan."""
    await db.execute(
        text(
            """
            INSERT INTO ingested_items
              (id, user_id, source, source_type, external_id, title, body, url,
               occurred_at, extra, embedding, search_vector)
            SELECT gen_random_uuid(), :uid, 'slack', 'message', 'plan-' || g,
                   'title ' || g, 'body ' || g, 'u', now(), '{}',
                   (SELECT ('[' || string_agg((random() - 0.5)::text, ',') || ']')::vector
                      FROM generate_series(1, :dims)),
                   to_tsvector('english', 'kubernetes rollout')
            FROM generate_series(1, 200) g
            """
        ),
        {"uid": test_user.id, "dims": EMBEDDING_DIMENSIONS},
    )
    await db.execute(text("ANALYZE ingested_items"))
    await db.execute(text("DROP INDEX ix_ingested_items_user_id"))
    # The identity unique constraint also leads with `user_id`, so it can
    # serve the user filter too.
    await db.execute(text("ALTER TABLE ingested_items DROP CONSTRAINT uq_ingested_item_identity"))
    await db.execute(text("SET LOCAL enable_seqscan = off"))


async def _explain(db: AsyncSession, stmt) -> str:  # type: ignore[no-untyped-def]
    """The plan Postgres picks for `stmt`. `EXPLAIN` is prepended at the
    cursor layer, so the exact statement the app would run (with real bound
    parameters) is what gets planned."""

    def _prefix(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        return "EXPLAIN " + statement, parameters

    event.listen(engine.sync_engine, "before_cursor_execute", _prefix, retval=True)
    try:
        rows = (await db.execute(stmt)).all()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _prefix)
    return "\n".join(str(r[0]) for r in rows)


def _filters(user: User):  # type: ignore[no-untyped-def]
    return [IngestedItem.user_id == user.id, IngestedItem.embedding.is_not(None)]


async def test_vector_branch_is_servable_by_the_hnsw_index(
    db: AsyncSession, test_user: User, index_only_planning: None
) -> None:
    stmt = indexing_service._vector_candidates_stmt(_filters(test_user), _QUERY_VECTOR, 50)
    plan = await _explain(db, stmt)
    assert "ix_ingested_items_embedding" in plan, plan[:400]


async def test_keyword_branch_is_servable_by_the_gin_index(
    db: AsyncSession, test_user: User, index_only_planning: None
) -> None:
    ts_query = func.plainto_tsquery("english", "kubernetes")
    stmt = indexing_service._keyword_candidates_stmt(_filters(test_user), ts_query, 50)
    plan = await _explain(db, stmt)
    assert "ix_ingested_items_search_vector" in plan, plan[:400]


async def test_the_blended_baseline_is_servable_by_neither_index(
    db: AsyncSession, test_user: User, index_only_planning: None
) -> None:
    """Documents the original defect so a regression back to a single blended
    `ORDER BY` is visible: same conditions as the two branch tests
    above (sequential scans off, the `user_id` btrees gone), yet the blended
    expression can't be served by either index."""
    ts_query = func.plainto_tsquery("english", "kubernetes")
    blended = 0.4 * func.ts_rank(IngestedItem.search_vector, ts_query) + 0.6 * (
        1 - IngestedItem.embedding.cosine_distance(_QUERY_VECTOR)
    )
    stmt = select(IngestedItem.id).where(*_filters(test_user)).order_by(blended.desc()).limit(50)
    plan = await _explain(db, stmt)
    assert "ix_ingested_items_embedding" not in plan, plan[:400]
    assert "ix_ingested_items_search_vector" not in plan, plan[:400]
