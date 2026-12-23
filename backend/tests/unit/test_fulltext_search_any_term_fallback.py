"""Full-text search retries with any-term match when the all-term match is empty.

``plainto_tsquery`` ANDs every lexeme, so a natural-language question needed
every stem in one document and usually returned nothing. This is the only live
retrieval backend on the AWS dev lane, so the agent read that as "no documents".

Mutation check: drop the retry in ``_search_response`` (or build the retry with
``match_any=False``) and ``test_multi_term_zero_hit_retries_with_any_term_match``
fails.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from src.models.search_schemas import SearchQuery, SearchSortOrder, SearchType
from src.services.search.fulltext_search_service import FullTextSearchService

pytestmark = pytest.mark.unit

ANY_TERM_TSQUERY = (
    "replace(plainto_tsquery('english', :query)::text, ' & ', ' | ')::tsquery"
)


def _request(query: str) -> SearchQuery:
    return SearchQuery(
        query=query,
        search_type=SearchType.FULLTEXT,
        sort_order=SearchSortOrder.RELEVANCE,
        filters=None,
    )


def _db(counts: List[int]) -> MagicMock:
    """Session whose result queries return no rows and whose counts follow ``counts``."""
    db = MagicMock()
    results: List[Any] = []
    for count in counts:
        rows = MagicMock()
        rows.fetchall.return_value = []
        total = MagicMock()
        total.scalar.return_value = count
        results.extend([rows, total])
    # Trailing calls (the suggestions lookup) get an empty result.
    tail = MagicMock()
    tail.fetchall.return_value = []
    tail.scalar.return_value = 0
    results.extend([tail] * 4)
    db.execute.side_effect = results
    return db


def _sql(db: MagicMock, call_index: int) -> str:
    return str(db.execute.call_args_list[call_index].args[0])


def _match_calls(db: MagicMock) -> int:
    """Result and count queries only; the suggestions lookup is not a match query."""
    return sum(
        "search_vector @@" in str(call.args[0]) for call in db.execute.call_args_list
    )


def test_multi_term_zero_hit_retries_with_any_term_match() -> None:
    db = _db([0, 3])

    response = FullTextSearchService().search(
        search_request=_request("how do transformers handle long context"),
        user_id="u-1",
        organization_id=str(uuid4()),
        db=db,
    )

    assert _match_calls(db) == 4
    for strict_call in (0, 1):
        assert ANY_TERM_TSQUERY not in _sql(db, strict_call)
    for retry_call in (2, 3):
        assert ANY_TERM_TSQUERY in _sql(db, retry_call)
        assert "@@ plainto_tsquery('english', :query)" not in _sql(db, retry_call)
    # The count comes from the same mode as the results, so pagination agrees.
    assert response.total_results == 3


def test_retry_keeps_the_organization_predicate() -> None:
    org = str(uuid4())
    db = _db([0, 0])

    FullTextSearchService().search(
        search_request=_request("attention mechanism"),
        user_id="u-1",
        organization_id=org,
        db=db,
    )

    for retry_call in (2, 3):
        assert "AND d.organization_id = :organization_id" in _sql(db, retry_call)
        assert db.execute.call_args_list[retry_call].args[1]["organization_id"] == org


def test_strict_hit_does_not_retry() -> None:
    db = _db([2])

    response = FullTextSearchService().search(
        search_request=_request("attention mechanism"),
        user_id="u-1",
        organization_id=str(uuid4()),
        db=db,
    )

    assert _match_calls(db) == 2
    assert response.total_results == 2


def test_single_term_zero_hit_does_not_retry() -> None:
    db = _db([0])

    FullTextSearchService().search(
        search_request=_request("transformers"),
        user_id="u-1",
        organization_id=str(uuid4()),
        db=db,
    )

    assert _match_calls(db) == 2


@pytest.mark.parametrize("builder", ["_build_search_query", "_build_count_query"])
def test_builders_default_to_all_term_match(builder: str) -> None:
    sql, _ = getattr(FullTextSearchService(), builder)(
        _request("attention mechanism"), "u-1", str(uuid4())
    )
    assert ANY_TERM_TSQUERY not in sql


# --- coverage floor on the any-term retry (opt-in) ---------------------------
#
# A seven-term query matched an unrelated document on one stem ("generations").
#
# Mutation check: drop the fragment from ``_build_count_query`` only and
# ``test_coverage_floor_applies_to_both_any_term_queries_only`` fails (the total
# would count documents the result query filtered out).

ORG = str(uuid4())
SEVEN_TERMS = (
    "retrieval augmented generation hallucination detection mitigation evaluation"
)


def _calls(
    query: str, coverage: Optional[float], **search_options: Any
) -> List[Tuple[str, Dict[str, Any]]]:
    """(sql, params) of the strict and any-term result and count queries."""
    db = _db([0, 0])
    if coverage is not None:
        search_options["min_any_term_coverage"] = coverage
    FullTextSearchService().search(
        search_request=_request(query),
        user_id="u-1",
        organization_id=ORG,
        db=db,
        **search_options,
    )
    assert _match_calls(db) == 4
    return [(str(c.args[0]), c.args[1]) for c in db.execute.call_args_list[:4]]


def _coverage_params(params: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in params.items() if "cov" in k}


def test_no_coverage_option_leaves_sql_and_params_unchanged() -> None:
    default = _calls(SEVEN_TERMS, None)
    explicit_none = _calls(SEVEN_TERMS, None, min_any_term_coverage=None)

    assert explicit_none == default
    for (sql, params), tsquery in zip(
        default,
        ["plainto_tsquery('english', :query)"] * 2 + [ANY_TERM_TSQUERY] * 2,
        strict=True,
    ):
        assert "numnode" not in sql
        assert set(params) - {"limit", "offset"} == {
            "query",
            "completed_status",
            "noise_pattern_1",
            "noise_pattern_2",
            "noise_pattern_3",
            "organization_id",
        }
        if sql.startswith("SELECT COUNT"):
            # The whole statement, as it was before the option existed.
            assert sql == "\n".join(
                [
                    "SELECT COUNT(*) as total_count",
                    "FROM documents d",
                    "WHERE",
                    "    d.is_deleted = false",
                    "    AND d.processing_status = :completed_status",
                    f"    AND search_vector @@ {tsquery}",
                    "    AND NOT (",
                    "        coalesce(d.content_text, '') ILIKE :noise_pattern_1",
                    "        OR coalesce(d.content_text, '') ILIKE :noise_pattern_2",
                    "        OR coalesce(d.content_text, '') ILIKE :noise_pattern_3",
                    "    )",
                    "    AND d.organization_id = :organization_id",
                ]
            )


def test_coverage_floor_applies_to_both_any_term_queries_only() -> None:
    plain = _calls(SEVEN_TERMS, None)
    floored = _calls(SEVEN_TERMS, 0.5)

    assert floored[:2] == plain[:2]  # the strict pass never gets the floor

    fragments = []
    for (plain_sql, plain_params), (sql, params) in zip(
        plain[2:], floored[2:], strict=True
    ):
        added = [line for line in sql.split("\n") if line not in plain_sql.split("\n")]
        fragments.append("\n".join(added))
        assert _coverage_params(params) == {
            **{f"cov_term_{i}": t for i, t in enumerate(SEVEN_TERMS.split())},
            "min_any_term_coverage": 0.5,
        }
        assert {k: v for k, v in params.items() if "cov" not in k} == plain_params
        # Values are bound, never written into the SQL.
        assert "hallucination" not in sql
        assert "0.5" not in sql

    assert fragments[0] == fragments[1]
    fragment = fragments[0]
    assert ">= CEIL(" in fragment
    for i in range(7):
        term = f"plainto_tsquery('english', :cov_term_{i})"
        # Stop-words (empty tsquery) count on neither side.
        assert fragment.count(f"numnode({term}) > 0") == 2
        assert fragment.count(f"search_vector @@ {term}") == 1
    assert ":cov_term_7" not in fragment


def test_coverage_terms_are_deduplicated_in_order() -> None:
    _, params = _calls("Attention, attention mechanism ATTENTION", 0.5)[2]

    assert _coverage_params(params) == {
        "cov_term_0": "attention",
        "cov_term_1": "mechanism",
        "min_any_term_coverage": 0.5,
    }


def test_coverage_terms_are_capped() -> None:
    query = " ".join(f"term{i}" for i in range(40))
    for sql, params in _calls(query, 0.5)[2:]:
        terms = [k for k in params if k.startswith("cov_term_")]
        assert terms == [f"cov_term_{i}" for i in range(24)]
        assert ":cov_term_23" in sql
        assert ":cov_term_24" not in sql


def test_stop_words_do_not_use_up_the_coverage_term_cap() -> None:
    # A long question starts with filler. If those words took the 24 slots,
    # the topic words at the end would not count and a document matching all
    # of them would be rejected.
    filler = (
        "can you tell me what is in the document and how it can be used for "
        "our work if we are not sure about"
    )
    topic = [f"topic{i}" for i in range(20)]
    _, params = _calls(f"{filler} {' '.join(topic)}", 0.5)[2]

    terms = [v for k, v in params.items() if k.startswith("cov_term_")]
    assert len(terms) == 24
    assert terms[:4] == ["tell", "document", "used", "work"]
    assert terms[-1] == "topic18"
    assert not {"can", "you", "me", "what", "is", "in", "the", "and"} & set(terms)


def test_a_query_of_only_stop_words_adds_no_coverage_clause() -> None:
    sql, params = _calls("what is the", 0.5)[2]

    assert "cov_term_" not in sql
    assert not [k for k in params if k.startswith("cov_term_")]


@pytest.mark.parametrize("coverage", [0, -0.1, 1.01, float("nan"), float("inf")])
def test_invalid_coverage_is_rejected_before_any_query(coverage: float) -> None:
    db = _db([0])

    with pytest.raises(ValueError):
        FullTextSearchService().search(
            search_request=_request("attention mechanism"),
            user_id="u-1",
            organization_id=ORG,
            db=db,
            min_any_term_coverage=coverage,
        )

    db.execute.assert_not_called()


def test_full_coverage_is_accepted() -> None:
    assert _calls("attention mechanism", 1.0)[2][1]["min_any_term_coverage"] == 1.0


async def test_agent_library_fallback_asks_for_half_the_terms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.services.agent import tools_impl
    from src.services.search import fulltext_search_service as module

    search = MagicMock(return_value=SimpleNamespace(results=[]))
    monkeypatch.setattr(module.fulltext_search_service, "search", search)
    user: Any = SimpleNamespace(id=uuid4(), organization_id=uuid4())

    chunks = await tools_impl._local_fulltext_chunks(
        query=SEVEN_TERMS, current_user=user, top_k=5
    )

    assert chunks == []
    assert search.call_args.kwargs["min_any_term_coverage"] == 0.5
    assert search.call_args.kwargs["organization_id"] == str(user.organization_id)


@pytest.mark.asyncio
async def test_named_document_fallback_keeps_any_term_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A document the user named is searched without the floor.

    The floor keeps unrelated library documents out of a topical search. A
    named document is already the right one, so a passage that shares one
    term with the question ("contributions" for "key contributions and
    limitations") is still evidence.
    """
    from src.services.agent import tools_impl
    from src.services.search import fulltext_search_service as module

    search = MagicMock(return_value=SimpleNamespace(results=[]))
    monkeypatch.setattr(module.fulltext_search_service, "search", search)
    user: Any = SimpleNamespace(id=uuid4(), organization_id=uuid4())
    document_id = uuid4()

    payload = await tools_impl._local_scoped_fulltext_retrieve(
        query="key contributions and limitations",
        document_ids=[document_id],
        current_user=user,
        top_k=5,
    )

    assert payload["reason"] == "no_scoped_chunks"
    assert search.call_args.kwargs["min_any_term_coverage"] is None
    assert search.call_args.kwargs["organization_id"] == str(user.organization_id)
    request = search.call_args.kwargs["search_request"]
    assert request.filters.document_ids == [str(document_id)]
