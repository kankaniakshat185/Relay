"""`engine.indexing.service._rrf_fuse` — pure rank-fusion math, no database."""

import uuid

from relay_api.engine.indexing.service import _RRF_K, _rrf_fuse


def test_a_single_list_scores_by_reciprocal_rank() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    scores = _rrf_fuse([a, b])
    assert scores[a] == 1 / (_RRF_K + 1)
    assert scores[b] == 1 / (_RRF_K + 2)


def test_an_item_in_both_lists_outranks_a_better_ranked_item_in_only_one() -> None:
    shared, top_of_keyword_only = uuid.uuid4(), uuid.uuid4()
    scores = _rrf_fuse([top_of_keyword_only, shared], [shared])
    assert scores[shared] > scores[top_of_keyword_only]


def test_items_unique_to_one_list_are_still_included() -> None:
    only_keyword, only_vector = uuid.uuid4(), uuid.uuid4()
    scores = _rrf_fuse([only_keyword], [only_vector])
    assert set(scores) == {only_keyword, only_vector}


def test_empty_input_fuses_to_nothing() -> None:
    assert _rrf_fuse([], []) == {}
