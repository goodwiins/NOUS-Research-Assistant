"""The chat ``search_arxiv`` call asks OpenAlex first, with arXiv alongside.

arXiv is a fake service (or a fake ``_tool_search_arxiv``) and OpenAlex an
``httpx.MockTransport``: no network, no Redis. Timing is proven with events and
ordering; ``wait_for`` only stops a hung test.
"""

from __future__ import annotations

import asyncio
import copy
import logging
from datetime import date, timedelta
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union, cast

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from src.core.config import Settings, settings
from src.services.agent import _tools_paper_search as ps
from src.services.agent import tools_impl as ti
from src.services.agent.error_recovery import classify_error_from_payload
from src.services.arxiv import arxiv_service as svc

pytestmark = pytest.mark.unit

Json = Dict[str, Any]
Handler = Callable[[httpx.Request], Union[httpx.Response, Awaitable[httpx.Response]]]
KEY = "test-openalex-key"
# The window is cut from "today", and a paper is held to it by the month in
# its arXiv id. A pinned day keeps the fixture ids inside their windows.
TODAY = date(2026, 12, 23)
HANG_GUARD = 5


def _work(arxiv_id: Optional[str], title: Optional[str] = None, **extra: Any) -> Json:
    ids = {"arxiv": f"https://arxiv.org/abs/{arxiv_id}"} if arxiv_id else {}
    return {
        "ids": ids,
        "display_name": title or f"Paper {arxiv_id}",
        "publication_date": "2026-06-01",
        "authorships": [{"author": {"display_name": n}} for n in "ABCD"],
        "abstract_inverted_index": {"world": [1], "Hello": [0]},
        "locations": [],
        "relevance_score": 134.6,
        **extra,
    }


def _arxiv_paper(arxiv_id: str, published: str = "2026-06-02T00:00:00Z") -> Json:
    return {
        "id": arxiv_id,
        "title": f"arXiv {arxiv_id}",
        "authors": ["X"],
        "abstract": "From arXiv.",
        "published": published,
        "categories": ["cs.LG"],
        "pdf_url": f"https://arxiv.org/pdf/{arxiv_id}",
    }


def _arxiv_result(*ids: str, **extra: Any) -> Json:
    papers = [_arxiv_paper(i) for i in ids]
    return {"papers": papers, "total": len(papers), "query": "all:rag", **extra}


ARXIV_ERROR: Json = {
    "error": "arXiv search did not answer within 8 seconds.",
    "error_type": "transient",
    "suggestion": "Do not retry arXiv this turn.",
    "query": "all:rag",
}


class _OpenAlex:
    """Records every request sent to OpenAlex and answers with ``handler``."""

    def __init__(self) -> None:
        self.requests: List[httpx.Request] = []
        self.handler: Handler = lambda _request: self.page()

    @staticmethod
    def page(*works: Json) -> httpx.Response:
        return httpx.Response(200, json={"meta": {}, "results": list(works)})

    def returns(self, *works: Json) -> None:
        self.handler = lambda _request: self.page(*works)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.handler(request)
        return answer if isinstance(answer, httpx.Response) else await answer

    @property
    def params(self) -> httpx.QueryParams:
        assert len(self.requests) == 1
        return self.requests[0].url.params


@pytest.fixture(autouse=True)
def openalex(monkeypatch: pytest.MonkeyPatch) -> _OpenAlex:
    fake = _OpenAlex()
    monkeypatch.setattr(
        ps,
        "_openalex_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake)),
    )
    monkeypatch.setattr(ps, "_today", lambda: TODAY)
    monkeypatch.setattr(ps, "_openalex_paused_until", 0.0)
    monkeypatch.setattr(settings, "OPENALEX_CHAT_SEARCH_ENABLED", True)
    monkeypatch.setattr(settings, "OPENALEX_API_KEY", None)
    return fake


class _FakeArxiv:
    """Stands in for ``_tool_search_arxiv``; records calls and cancellation."""

    def __init__(self) -> None:
        self.calls: List[tuple[Json, Json]] = []
        self.cancelled = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.result: Json = _arxiv_result()
        self.error: Optional[Exception] = None

    async def __call__(self, args: Json, **options: Any) -> Json:
        self.calls.append((args, options))
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        if self.error is not None:
            raise self.error
        return self.result

    def hang(self) -> None:
        self.release.clear()


@pytest.fixture
def arxiv(monkeypatch: pytest.MonkeyPatch) -> _FakeArxiv:
    fake = _FakeArxiv()
    monkeypatch.setattr(ti, "_tool_search_arxiv", fake)
    return fake


async def _chat(**args: Any) -> Json:
    call = ti._dispatch_tool("search_arxiv", {"query": "rag", **args})
    return cast(Json, await asyncio.wait_for(call, timeout=HANG_GUARD))


def _ids(result: Json) -> List[str]:
    return [paper["id"] for paper in result["papers"]]


# --- request building ------------------------------------------------------


@pytest.mark.parametrize(
    "query, expected",
    [
        ("graph neural networks", "graph neural networks"),
        ('ti:"Attention Is All You Need"', '"Attention Is All You Need"'),
        ("ti:“Attention Is All You Need”", '"Attention Is All You Need"'),
        ("(all:graph AND abs:pruning) OR cat:cs.LG", "graph pruning"),
        ('cat:cs.CL AND all:"in-context learning"', '"in-context learning"'),
        ("co:accepted AND jr:nature AND rag", "accepted nature rag"),
        # Quoted text is a phrase: nothing inside it is arXiv syntax.
        ('"cats AND dogs: all:in"', '"cats AND dogs: all:in"'),
        # Filler and venues dead-end OpenAlex too: it ANDs adjacent words.
        ("recent papers on RAG NeurIPS", "RAG"),
        # OpenAlex answers 400 to a wildcard on its stemmed search.
        ("transform* what?", "transform what"),
        ('unbalanced "quote', "unbalanced quote"),
        # Words that only start like an operator.
        ("NOTCH signaling in cancer", "NOTCH signaling in cancer"),
        ("NOTEARS structure learning", "NOTEARS structure learning"),
        # Category codes are a filter, never search terms.
        ("cat:(cs.LG OR cs.CL) AND rag", "rag"),
        ("(cat:cs.LG OR cs.CL) AND rag", "rag"),
        ("CAT:cond-mat.mtrl-sci AND rag", "rag"),
        # "+" joins terms in a URL-style query.
        ("ti:graph+AND+abs:pruning", "graph pruning"),
        ("C++ verification", "C++ verification"),
        ("TI:graph AND All:pruning", "graph pruning"),
    ],
)
def test_arxiv_query_becomes_plain_text(query: str, expected: str) -> None:
    assert ps._openalex_query_text(query) == expected


@pytest.mark.parametrize(
    "query",
    [
        "au:hinton",
        "all:rag AND (au:lewis)",
        "id:2401.00001",
        "rag AND submittedDate:[202001010000 TO 202012312359]",
        "cat:cs.LG",
        "recent papers",
        "",
        "  ",
        '""',
        "- - -",
        "- the",
        "cat:cs.LG AND -",
        "AU:hinton",
        "rag+AND+au:lewis",
        "rag AND SubmittedDate:[202001010000 TO 202012312359]",
        # OpenAlex is not asked to exclude anything, so a query with an
        # exclusion skips it: its results could hold what arXiv filtered out.
        "diffusion ANDNOT ti:survey",
        'diffusion ANDNOT (all:"a survey" OR review) speech',
        "rag ANDNOT(a OR b)",
        "rag ANDNOT ti: survey",
        'rag ANDNOT ti:"a survey"',
        'ti:"graph pruning"+ANDNOT+all:survey',
        "rag NOT survey",
        "rag AND NOT survey",
        "rag ANDNOT (a OR (b AND c))",
        "x ANDNOT ((all:a) OR all:b)",
        "cat:(cs.LG OR (cs.CL)) AND rag",
    ],
)
async def test_unsupported_or_empty_queries_skip_openalex(
    openalex: _OpenAlex, query: str
) -> None:
    assert await ps.search_openalex_arxiv({"query": query}) == ([], "skipped")
    assert openalex.requests == []


def test_a_colon_word_or_id_inside_a_title_is_not_a_lookup() -> None:
    assert ps._openalex_query_text('"Person au: id:" survey') == (
        '"Person au: id:" survey'
    )


async def test_request_targets_arxiv_works_in_the_default_window(
    openalex: _OpenAlex,
) -> None:
    await ps.search_openalex_arxiv({"query": "rag", "categories": ["cs.CL"]})

    request = openalex.requests[0]
    assert (request.method, request.url.host, request.url.path) == (
        "GET",
        "api.openalex.org",
        "/works",
    )
    params = openalex.params
    assert set(params) == {"search", "filter", "per_page", "select"}
    assert params["search"] == "rag"
    # A window asks for preprints whose primary location is arXiv: those are
    # dated by their arXiv posting, not by a later journal issue.
    assert params["filter"] == (
        "primary_location.source.id:S4306400194,"
        f"from_publication_date:{(TODAY - timedelta(days=365)).isoformat()}"
    )
    assert params["per_page"] == "10"
    assert "relevance_score" not in params["select"]
    assert "authorization" not in request.headers


@pytest.mark.parametrize(
    "args, filters",
    [
        # No window: every work with an arXiv copy, published or not.
        ({"recency_days": 0}, ["locations.source.id:S4306400194"]),
        (
            {"published_after": "2020-01-01", "published_before": "2020-12-31"},
            [
                "primary_location.source.id:S4306400194",
                "from_publication_date:2020-01-01",
                "to_publication_date:2020-12-31",
            ],
        ),
        (
            {"published_before": "2020-12-31", "recency_days": 30},
            [
                "primary_location.source.id:S4306400194",
                "to_publication_date:2020-12-31",
            ],
        ),
        (
            {"published_after": "2020-01-01"},
            [
                "primary_location.source.id:S4306400194",
                "from_publication_date:2020-01-01",
            ],
        ),
    ],
)
async def test_date_windows(
    openalex: _OpenAlex, args: Json, filters: List[str]
) -> None:
    await ps.search_openalex_arxiv({"query": "rag", **args})

    assert openalex.params["filter"].split(",") == filters


@pytest.mark.parametrize("days", [10**9, -5, "junk"])
async def test_out_of_range_recency_does_not_fail(
    openalex: _OpenAlex, days: Any
) -> None:
    _, status = await ps.search_openalex_arxiv({"query": "rag", "recency_days": days})
    assert status == "empty"


async def test_chronological_sorts_newest_first_and_stops_at_today(
    openalex: _OpenAlex,
) -> None:
    # A journal issue can carry a future date, which would top this order.
    await ps.search_openalex_arxiv({"query": "rag", "chronological": True})

    assert openalex.params["sort"] == "publication_date:desc"
    assert ",to_publication_date:" in openalex.params["filter"]


@pytest.mark.parametrize("asked, sent", [(1, "10"), (5, "10"), (50, "10")])
async def test_page_size(openalex: _OpenAlex, asked: int, sent: str) -> None:
    await ps.search_openalex_arxiv({"query": "rag", "max_results": asked})
    assert openalex.params["per_page"] == sent


async def test_the_api_key_is_a_bearer_header_and_never_logged(
    monkeypatch: pytest.MonkeyPatch,
    openalex: _OpenAlex,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(settings, "OPENALEX_API_KEY", KEY)

    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed with {request.headers}{KEY}")

    openalex.handler = fail
    with caplog.at_level(logging.DEBUG):
        result = await ps.search_openalex_arxiv({"query": "rag"})

    request = openalex.requests[0]
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert KEY not in str(request.url) and "mailto" not in str(request.url)
    assert result == ([], "unavailable")
    logged = [str(vars(record)) for record in caplog.records]
    assert any("ConnectError" in entry for entry in logged)
    assert not any(KEY in entry for entry in logged)


# --- mapping ---------------------------------------------------------------


async def test_a_work_is_mapped_to_the_arxiv_paper_shape(openalex: _OpenAlex) -> None:
    words = {f"w{i}": [i] for i in range(200)}
    openalex.returns(_work("2601.02993v2", "T", abstract_inverted_index=words))

    papers, status = await ps.search_openalex_arxiv({"query": "rag"})

    assert status == "ok"
    assert papers == [
        {
            "id": "2601.02993",
            "title": "T",
            "authors": ["A", "B", "C"],
            "authors_total": 4,
            # The 250-character cut falls after w64 and its trailing space.
            "abstract": " ".join(f"w{i}" for i in range(65)),
            "abstract_truncated": True,
            "published": "2026-06-01",
            "categories": [],
            "pdf_url": "https://arxiv.org/pdf/2601.02993",
        }
    ]


async def test_an_unclipped_work_has_no_clipping_signals(openalex: _OpenAlex) -> None:
    openalex.returns(
        _work(
            "2601.00001",
            authorships=[{"author": {"display_name": n}} for n in "ABC"],
            abstract_inverted_index={"Short": [0], "abstract.": [1]},
        )
    )

    papers, _ = await ps.search_openalex_arxiv({"query": "rag"})

    assert papers[0]["authors"] == ["A", "B", "C"]
    assert papers[0]["abstract"] == "Short abstract."
    assert not {"authors_total", "abstract_truncated"} & papers[0].keys()


async def test_only_real_author_names_are_kept(openalex: _OpenAlex) -> None:
    names = [5, " ", ["x"], "A", "B"]
    openalex.returns(
        _work(
            "2601.00001", authorships=[{"author": {"display_name": n}} for n in names]
        )
    )

    papers, _ = await ps.search_openalex_arxiv({"query": "rag"})

    assert papers[0]["authors"] == ["A", "B"]


async def test_article_type_comes_from_the_whole_abstract(openalex: _OpenAlex) -> None:
    text = ["pad"] * 100 + "This paper presents a comprehensive survey of RAG".split()
    index: Dict[str, List[int]] = {}
    for position, word in enumerate(text):
        index.setdefault(word, []).append(position)
    openalex.returns(_work("2601.00001", abstract_inverted_index=index))

    papers, _ = await ps.search_openalex_arxiv({"query": "rag"})

    assert papers[0]["article_type"] == "survey"


@pytest.mark.parametrize(
    "work, expected",
    [
        (_work("hep-th/9901001"), "hep-th/9901001"),
        (_work("math.gt/0309136"), "math.GT/0309136"),
        (
            _work(
                None,
                locations=[
                    None,
                    {"landing_page_url": "https://journal.example/1", "pdf_url": None},
                    {"landing_page_url": "https://arxiv.org/abs/2601.00002"},
                ],
            ),
            "2601.00002",
        ),
        (
            _work(None, locations=[{"pdf_url": "https://arxiv.org/pdf/2601.00003v4"}]),
            "2601.00003",
        ),
        (_work(None, doi="https://doi.org/10.48550/arxiv.2601.00004"), "2601.00004"),
        # Published in a journal, grouped with its arXiv copy.
        (
            _work(
                "2601.00005",
                doi="https://doi.org/10.1000/journal.1",
                primary_location={"landing_page_url": "https://journal.example/2"},
            ),
            "2601.00005",
        ),
        (_work(None), None),
        (_work("../../robots.txt"), None),
        (_work("2601.00006", display_name=None), None),
        (_work("2601.00006", display_name=7), None),
        (_work("2601.00007", authorships=["junk"]), None),
        (cast(Json, "junk"), None),
    ],
)
async def test_arxiv_id_extraction(
    openalex: _OpenAlex, work: Json, expected: Optional[str]
) -> None:
    openalex.returns(work)

    # No window: old-style ids are decades outside the default one.
    papers, status = await ps.search_openalex_arxiv({"query": "rag", "recency_days": 0})

    assert [p["id"] for p in papers] == ([expected] if expected else [])
    assert status == ("ok" if expected else "empty")


# --- OpenAlex unavailable --------------------------------------------------


async def _never(_request: httpx.Request) -> httpx.Response:
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


def _read_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("secret detail", request=request)


@pytest.mark.parametrize(
    "handler",
    [
        _never,
        _read_timeout,
        lambda _r: httpx.Response(429, json={"reason": "daily_budget"}),
        lambda _r: httpx.Response(500, text="secret detail"),
        lambda _r: httpx.Response(302, headers={"location": "https://x.example"}),
        lambda _r: httpx.Response(200, text="<html>secret detail"),
        lambda _r: httpx.Response(200, json={"meta": {}}),
        lambda _r: httpx.Response(200, json=["results"]),
        lambda _r: httpx.Response(200, json={"results": {"a": 1}}),
    ],
)
async def test_openalex_failure_leaves_arxivs_result(
    monkeypatch: pytest.MonkeyPatch,
    openalex: _OpenAlex,
    arxiv: _FakeArxiv,
    caplog: pytest.LogCaptureFixture,
    handler: Handler,
) -> None:
    monkeypatch.setattr(ps, "_OPENALEX_TIMEOUT_SECONDS", 0.05)
    openalex.handler = handler
    arxiv.result = _arxiv_result("2601.00001v1")

    result = await _chat()

    assert result == {
        "papers": [{**_arxiv_paper("2601.00001v1"), "source": "arxiv"}],
        "total": 1,
        "query": "all:rag",
        "sources": {"arxiv": "ok", "openalex": "unavailable"},
    }
    assert len(openalex.requests) == 1
    assert "secret detail" not in caplog.text


# --- orchestration ---------------------------------------------------------


async def test_both_answers_are_fused_deduplicated_and_capped(
    openalex: _OpenAlex, arxiv: _FakeArxiv
) -> None:
    openalex.returns(*(_work(f"2601.0000{i}") for i in (3, 1, 4, 5)))
    arxiv.result = _arxiv_result("2601.00001v2", "2601.00002v1")

    result = await _chat(max_results=4)

    # 1 is in both lists; 3 and nothing else shares rank 1; then 2 (rank 2).
    assert _ids(result) == ["2601.00001v2", "2601.00003", "2601.00002v1", "2601.00004"]
    assert [p["source"] for p in result["papers"]] == [
        "arxiv",
        "openalex",
        "arxiv",
        "openalex",
    ]
    assert result["papers"][0]["categories"] == ["cs.LG"]
    assert result["total"] == 4
    assert result["sources"] == {"arxiv": "ok", "openalex": "ok"}
    assert "warning" not in result and "error" not in result
    assert "134.6" not in str(result)
    assert not any("score" in key for paper in result["papers"] for key in paper)


async def test_a_rank_tie_goes_to_arxiv(openalex: _OpenAlex, arxiv: _FakeArxiv) -> None:
    openalex.returns(_work("2601.00001"))
    arxiv.result = _arxiv_result("2601.00002v1")

    assert _ids(await _chat()) == ["2601.00002v1", "2601.00001"]


async def test_a_chronological_merge_stays_newest_first(
    openalex: _OpenAlex, arxiv: _FakeArxiv
) -> None:
    openalex.returns(
        _work("2606.00001", publication_date="2026-06-03"),
        # On arXiv since April; only its journal issue is newer than the others.
        _work("2604.00002", publication_date="2026-06-04"),
        # Submitted on the last day of May, announced (and numbered) in June.
        _work("2606.00004", publication_date="2026-05-31"),
    )
    arxiv.result = {
        "papers": [_arxiv_paper("2606.00003v1", "2026-06-02T10:00:00Z")],
        "total": 1,
        "query": "q",
    }

    result = await _chat(chronological=True)

    assert _ids(result) == [
        "2606.00001",
        "2606.00003v1",
        "2606.00004",
        "2604.00002",
    ]


@pytest.mark.parametrize(
    "args, kept",
    [
        # OpenAlex dates a grouped work by its journal issue, so its date filter
        # lets through a paper that reached arXiv years earlier.
        (
            {"published_after": "2026-02-10", "published_before": "2026-04-20"},
            # 2605 is the announcement month of a submission on 30 April.
            ["2602.00001", "2604.00003", "2605.00004"],
        ),
        ({"published_before": "1999-12-31"}, ["hep-th/9901001"]),
        ({"published_before": "1998-12-31"}, ["hep-th/9901001"]),
        ({"published_before": "1998-11-30"}, []),
        ({"published_after": "2026-06-01", "published_before": "9999-12-31"}, []),
        # No window at all: nothing to hold a paper to.
        (
            {"recency_days": 0},
            ["2202.07082", "2602.00001", "2604.00003", "2605.00004", "hep-th/9901001"],
        ),
    ],
)
async def test_a_date_request_drops_papers_submitted_outside_the_window(
    openalex: _OpenAlex, args: Json, kept: List[str]
) -> None:
    openalex.returns(
        *(
            _work(paper_id, publication_date="2026-04-02")
            for paper_id in (
                "2202.07082",
                "2602.00001",
                "2604.00003",
                "2605.00004",
                "hep-th/9901001",
            )
        )
    )

    papers, _ = await ps.search_openalex_arxiv({"query": "rag", **args})

    assert [paper["id"] for paper in papers] == kept


async def test_a_full_openalex_page_ends_a_hanging_arxiv_after_the_grace(
    monkeypatch: pytest.MonkeyPatch, openalex: _OpenAlex, arxiv: _FakeArxiv
) -> None:
    monkeypatch.setattr(ps, "_PAPER_SEARCH_ARXIV_GRACE_SECONDS", 0.05)
    openalex.returns(_work("2601.00001"), _work("2601.00002"))
    arxiv.hang()

    result = await _chat(max_results=1)

    assert _ids(result) == ["2601.00001"]
    assert result["sources"] == {"arxiv": "slow", "openalex": "ok"}
    assert result["warning"] == ps._ARXIV_SILENT_WARNING
    assert result["query"] == "rag"
    assert arxiv.cancelled == 1
    # Nothing is left running.
    assert asyncio.all_tasks() == {asyncio.current_task()}


async def test_arxiv_within_the_grace_is_merged(
    openalex: _OpenAlex, arxiv: _FakeArxiv
) -> None:
    openalex.returns(_work("2601.00001"))
    arxiv.hang()
    arxiv.result = _arxiv_result("2601.00002v1")
    call = asyncio.create_task(_chat(max_results=1))
    await asyncio.wait_for(arxiv.started.wait(), timeout=HANG_GUARD)
    arxiv.release.set()

    result = await call

    assert result["sources"]["arxiv"] == "ok"
    assert arxiv.cancelled == 0


@pytest.mark.parametrize(
    "works, args",
    [
        ([], {}),
        ([_work("2601.00001")], {"max_results": 2}),
        ([_work("2601.00001")], {"query": "au:lewis", "max_results": 1}),
        # Freshness: OpenAlex lags the newest submissions.
        ([_work("2601.00001")], {"max_results": 1, "chronological": True}),
        (
            [_work("2612.00001")],
            {"max_results": 1, "recency_days": 30},
        ),
        ([_work("2601.00001")], {"max_results": 1, "published_after": "2026-01-01"}),
        ([_work("2601.00001")], {"max_results": 1, "published_before": "2026-01-01"}),
        # An exact title: loose OpenAlex matches must not end arXiv's lookup.
        (
            [_work("2601.00001")],
            {"query": 'ti:"A Title"', "max_results": 1, "recency_days": 0},
        ),
        ([_work("2601.00001")], {"query": "x+AND+TI:y", "max_results": 1}),
        # OpenAlex cannot filter arXiv categories.
        ([_work("2601.00001")], {"max_results": 1, "categories": ["cs.LG"]}),
        ([_work("2601.00001")], {"query": "cat:cs.LG AND rag", "max_results": 1}),
    ],
)
async def test_arxiv_gets_its_whole_deadline_when_openalex_is_not_enough(
    monkeypatch: pytest.MonkeyPatch,
    openalex: _OpenAlex,
    arxiv: _FakeArxiv,
    works: List[Json],
    args: Json,
) -> None:
    monkeypatch.setattr(ps, "_PAPER_SEARCH_ARXIV_GRACE_SECONDS", 0.0)
    openalex.returns(*works)
    arxiv.hang()
    arxiv.result = _arxiv_result("2601.00009v1")
    call = asyncio.create_task(_chat(**args))
    await asyncio.wait_for(arxiv.started.wait(), timeout=HANG_GUARD)
    # Far past the (zero) grace: the call must still be waiting for arXiv.
    await asyncio.sleep(0.1)
    assert not call.done()
    arxiv.release.set()

    result = await call

    assert "2601.00009v1" in _ids(result)
    assert result["sources"]["arxiv"] == "ok"
    assert arxiv.cancelled == 0


async def test_the_default_window_drops_a_paper_submitted_years_ago(
    openalex: _OpenAlex,
) -> None:
    # The default one-year window exists so "recent papers" are recent. A 2022
    # preprint with a journal issue dated this year passed OpenAlex's date
    # filter (9 of 10 live results for a mature topic).
    openalex.returns(
        _work("2202.07082", publication_date="2026-04-02"),
        _work("2610.00001"),
    )

    papers, status = await ps.search_openalex_arxiv({"query": "rag"})

    assert [paper["id"] for paper in papers] == ["2610.00001"]
    assert status == "ok"


@pytest.mark.parametrize(
    "args", [{"recency_days": 0}, {"recency_days": 31}, {"recency_days": "junk"}]
)
async def test_a_wide_window_is_not_freshness_sensitive(
    monkeypatch: pytest.MonkeyPatch, openalex: _OpenAlex, arxiv: _FakeArxiv, args: Json
) -> None:
    monkeypatch.setattr(ps, "_PAPER_SEARCH_ARXIV_GRACE_SECONDS", 0.0)
    openalex.returns(_work("2612.00001"))
    arxiv.hang()

    result = await _chat(max_results=1, **args)

    assert result["sources"]["arxiv"] == "slow"


@pytest.mark.parametrize(
    "args", [{"categories": ["cs.LG"]}, {"query": "cat:cs.LG AND rag"}]
)
async def test_category_requests_use_openalex_only_without_arxiv_papers(
    openalex: _OpenAlex, arxiv: _FakeArxiv, args: Json
) -> None:
    openalex.returns(_work("2601.00001"))
    arxiv.result = _arxiv_result("2601.00002v1")
    result = await _chat(**args)
    assert _ids(result) == ["2601.00002v1"]
    assert "warning" not in result

    unfiltered = " The arXiv category filter was not applied to these papers."
    arxiv.result = dict(ARXIV_ERROR)
    result = await _chat(**args)
    assert _ids(result) == ["2601.00001"]
    assert result["warning"] == ps._ARXIV_SILENT_WARNING + unfiltered

    arxiv.result = _arxiv_result()
    result = await _chat(**args)
    assert result["warning"] == ps._ARXIV_EMPTY_WARNING + unfiltered


@pytest.mark.parametrize(
    "args",
    [
        {"published_after": "2026-01-01"},
        {"published_before": "2026-12-31"},
        {"published_after": "2026-01-01", "published_before": "2026-12-31"},
    ],
)
async def test_an_explicit_window_uses_openalex_only_without_arxiv_papers(
    openalex: _OpenAlex, arxiv: _FakeArxiv, args: Json
) -> None:
    # arXiv checks the window by submission day. For an OpenAlex paper only the
    # month is known, so it is never mixed into arXiv's verified results.
    openalex.returns(_work("2601.00001"))
    arxiv.result = _arxiv_result("2601.00002v1")
    result = await _chat(**args)
    assert _ids(result) == ["2601.00002v1"]
    assert "warning" not in result

    by_month = " Their dates were checked against the requested window by month only."
    arxiv.result = dict(ARXIV_ERROR)
    result = await _chat(**args)
    assert _ids(result) == ["2601.00001"]
    assert result["warning"] == ps._ARXIV_SILENT_WARNING + by_month

    arxiv.result = _arxiv_result()
    result = await _chat(**args)
    assert result["warning"] == ps._ARXIV_EMPTY_WARNING + by_month


async def test_category_and_window_warnings_are_both_given(
    openalex: _OpenAlex, arxiv: _FakeArxiv
) -> None:
    openalex.returns(_work("2601.00001"))
    arxiv.result = dict(ARXIV_ERROR)

    result = await _chat(categories=["cs.LG"], published_after="2026-01-01")

    assert result["warning"] == (
        ps._ARXIV_SILENT_WARNING + ps._CATEGORY_WARNING + ps._WINDOW_WARNING
    )


@pytest.mark.parametrize("args", [{}, {"recency_days": 90}, {"recency_days": 31}])
async def test_a_lookback_longer_than_a_month_is_still_merged(
    openalex: _OpenAlex, arxiv: _FakeArxiv, args: Json
) -> None:
    # The default is a one-year lookback. A month's doubt about one OpenAlex
    # date is small against it, so both sources are merged.
    openalex.returns(_work("2612.00001"))
    arxiv.result = _arxiv_result("2612.00002v1")

    result = await _chat(**args)

    assert sorted(_ids(result)) == ["2612.00001", "2612.00002v1"]


@pytest.mark.parametrize("days", [1, 7, 30])
async def test_a_short_lookback_uses_openalex_only_without_arxiv_papers(
    openalex: _OpenAlex, arxiv: _FakeArxiv, days: int
) -> None:
    # "The last week" is a cutoff by submission day, which only arXiv checks.
    # OpenAlex holds a paper to it by month, as long as the lookback itself, so
    # its papers are never mixed into arXiv's verified ones.
    openalex.returns(_work("2612.00001"))
    arxiv.result = _arxiv_result("2612.00002v1")
    result = await _chat(recency_days=days)
    assert _ids(result) == ["2612.00002v1"]
    assert "warning" not in result

    arxiv.result = dict(ARXIV_ERROR)
    result = await _chat(recency_days=days)
    assert _ids(result) == ["2612.00001"]
    assert result["warning"] == ps._ARXIV_SILENT_WARNING + ps._WINDOW_WARNING

    arxiv.result = _arxiv_result()
    result = await _chat(recency_days=days)
    assert result["warning"] == ps._ARXIV_EMPTY_WARNING + ps._WINDOW_WARNING


async def test_a_title_lookup_keeps_every_arxiv_paper(
    openalex: _OpenAlex, arxiv: _FakeArxiv
) -> None:
    # Rank fusion interleaves the two lists and the page is cut to max_results.
    # That dropped arXiv's lower rows, and the exact title can be one of them:
    # the title answer then reported that it could not verify the paper.
    arxiv_ids = [f"2601.0000{n}v1" for n in range(1, 6)]
    openalex.returns(*[_work(f"2601.1000{n}") for n in range(1, 6)])
    arxiv.result = _arxiv_result(*arxiv_ids)

    result = await _chat(query='ti:"A Title"', max_results=5, recency_days=0)

    assert _ids(result) == arxiv_ids
    assert "warning" not in result


# --- OpenAlex refusals --------------------------------------------------------


async def test_a_429_pauses_openalex_for_later_chat_searches(
    monkeypatch: pytest.MonkeyPatch, openalex: _OpenAlex, arxiv: _FakeArxiv
) -> None:
    # The research connectors share OpenAlex's allowance with chat. Once it
    # refuses, chat stops spending requests until the pause is over.
    clock = [1000.0]
    monkeypatch.setattr(ps, "_monotonic", lambda: clock[0])
    openalex.handler = lambda _r: httpx.Response(429, json={"error": "limit"})
    arxiv.result = _arxiv_result("2601.00002v1")

    first = await _chat()
    second = await _chat()

    assert len(openalex.requests) == 1
    assert (
        first["sources"]["openalex"] == second["sources"]["openalex"] == "unavailable"
    )
    assert _ids(second) == ["2601.00002v1"]

    clock[0] += ps._OPENALEX_REFUSAL_PAUSE_SECONDS
    openalex.returns(_work("2601.00001"))
    third = await _chat()

    assert len(openalex.requests) == 2
    assert third["sources"]["openalex"] == "ok"


async def test_other_openalex_failures_do_not_pause_it(
    openalex: _OpenAlex, arxiv: _FakeArxiv
) -> None:
    openalex.handler = lambda _r: httpx.Response(500)
    arxiv.result = _arxiv_result("2601.00002v1")

    await _chat()
    await _chat()

    assert len(openalex.requests) == 2


async def test_a_title_lookup_still_falls_back_to_openalex(
    openalex: _OpenAlex, arxiv: _FakeArxiv
) -> None:
    openalex.returns(_work("2601.00001"))
    arxiv.result = dict(ARXIV_ERROR)

    result = await _chat(query='ti:"A Title"', recency_days=0)

    assert _ids(result) == ["2601.00001"]


@pytest.mark.parametrize(
    "args", [{"max_results": 1}, {"max_results": 5, "categories": ["cs.LG"]}]
)
async def test_a_finished_arxiv_does_not_wait_for_a_hung_openalex(
    monkeypatch: pytest.MonkeyPatch,
    openalex: _OpenAlex,
    arxiv: _FakeArxiv,
    args: Json,
) -> None:
    # OpenAlex's own timeout is past the hang guard, so only the grace ends it.
    monkeypatch.setattr(ps, "_OPENALEX_TIMEOUT_SECONDS", 60.0)
    monkeypatch.setattr(ps, "_PAPER_SEARCH_OPENALEX_GRACE_SECONDS", 0.05)
    cancelled = asyncio.Event()

    async def hang(request: httpx.Request) -> httpx.Response:
        try:
            return await _never(request)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    openalex.handler = hang
    arxiv.result = _arxiv_result("2601.00001v1", cached=True)

    result = await _chat(**args)

    assert _ids(result) == ["2601.00001v1"]
    assert result["sources"] == {"arxiv": "cached", "openalex": "slow"}
    assert "warning" not in result
    assert cancelled.is_set()
    assert asyncio.all_tasks() == {asyncio.current_task()}


@pytest.mark.parametrize(
    "answer", [_arxiv_result("2601.00001v1"), _arxiv_result(), ARXIV_ERROR]
)
async def test_openalex_keeps_its_timeout_when_arxiv_did_not_fill_the_page(
    monkeypatch: pytest.MonkeyPatch,
    openalex: _OpenAlex,
    arxiv: _FakeArxiv,
    answer: Json,
) -> None:
    monkeypatch.setattr(ps, "_PAPER_SEARCH_OPENALEX_GRACE_SECONDS", 0.0)
    release = asyncio.Event()

    async def late(_request: httpx.Request) -> httpx.Response:
        await release.wait()
        return openalex.page(_work("2601.00002"))

    openalex.handler = late
    arxiv.result = dict(answer)
    call = asyncio.create_task(_chat(max_results=2))
    await asyncio.wait_for(arxiv.started.wait(), timeout=HANG_GUARD)
    await asyncio.sleep(0.1)
    assert not call.done()
    release.set()

    result = await call

    assert "2601.00002" in _ids(result)
    assert result["sources"]["openalex"] == "ok"


async def test_openalex_within_its_grace_is_merged(
    openalex: _OpenAlex, arxiv: _FakeArxiv
) -> None:
    async def soon(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.02)
        return openalex.page(_work("2601.00001"))

    openalex.handler = soon
    arxiv.result = _arxiv_result("2601.00001v2", "2601.00002v1")

    result = await _chat(max_results=2)

    assert result["sources"] == {"arxiv": "ok", "openalex": "ok"}


@pytest.mark.parametrize("first", ["arxiv", "openalex"])
async def test_outer_cancellation_while_waiting_for_the_second_search(
    openalex: _OpenAlex, arxiv: _FakeArxiv, first: str
) -> None:
    if first == "arxiv":
        openalex.handler = _never
    else:
        arxiv.hang()
    call = asyncio.create_task(ti._dispatch_tool("search_arxiv", {"query": "rag"}))
    await asyncio.wait_for(arxiv.started.wait(), timeout=HANG_GUARD)
    await asyncio.sleep(0.05)
    assert not call.done()
    call.cancel()

    with pytest.raises(asyncio.CancelledError):
        await call

    assert asyncio.all_tasks() == {asyncio.current_task()}


@pytest.mark.parametrize("query", ["rag", "au:lewis"])
@pytest.mark.parametrize("status_code", [200, 500])
async def test_no_papers_and_a_failed_arxiv_is_todays_error_unchanged(
    openalex: _OpenAlex, arxiv: _FakeArxiv, query: str, status_code: int
) -> None:
    # 200 here is an EMPTY OpenAlex page: reporting "no papers" would let the
    # model claim a complete search although arXiv never answered.
    openalex.handler = lambda _r: httpx.Response(status_code, json={"results": []})
    arxiv.result = dict(ARXIV_ERROR)

    result = await _chat(query=query)

    assert result == ARXIV_ERROR
    assert classify_error_from_payload("search_arxiv", result).category == "transient"


async def test_a_failed_arxiv_with_openalex_papers_is_a_partial_success(
    openalex: _OpenAlex, arxiv: _FakeArxiv
) -> None:
    openalex.returns(_work("2601.00001"))
    arxiv.result = dict(ARXIV_ERROR)

    result = await _chat()

    assert set(result) == {"papers", "total", "query", "sources", "warning"}
    assert result["sources"] == {"arxiv": "unavailable", "openalex": "ok"}
    assert result["warning"] == (
        "arXiv's own search did not answer; these papers come from OpenAlex's "
        "index of arXiv, which can miss submissions from the last few days."
    )


async def test_an_unexpected_arxiv_exception(
    openalex: _OpenAlex, arxiv: _FakeArxiv
) -> None:
    arxiv.error = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        await _chat()

    openalex.returns(_work("2601.00001"))
    result = await _chat()
    assert result["sources"] == {"arxiv": "unavailable", "openalex": "ok"}
    assert "boom" not in str(result)


async def test_a_genuinely_empty_arxiv_does_not_claim_a_failure(
    openalex: _OpenAlex, arxiv: _FakeArxiv
) -> None:
    arxiv.result = _arxiv_result(warning="No arXiv papers matched.")
    both_empty = await _chat()
    assert both_empty == {
        **arxiv.result,
        "sources": {"arxiv": "empty", "openalex": "empty"},
    }

    openalex.returns(_work("2601.00001"))
    result = await _chat()
    assert result["sources"] == {"arxiv": "empty", "openalex": "ok"}
    assert result["warning"] == ps._ARXIV_EMPTY_WARNING
    assert "did not answer" not in result["warning"]


@pytest.mark.parametrize(
    "extra, status",
    [
        ({"cached": True}, "cached"),
        ({"cached": True, "stale": True, "warning": "ArXiv is busy; cached."}, "stale"),
        ({"recency_widened": True, "warning": "all time"}, "ok"),
    ],
)
async def test_arxivs_own_labels_are_kept_when_its_papers_are_used(
    openalex: _OpenAlex, arxiv: _FakeArxiv, extra: Json, status: str
) -> None:
    openalex.returns(_work("2601.00001"))
    arxiv.result = _arxiv_result("2601.00002v1", **extra)

    result = await _chat()

    assert _ids(result) == ["2601.00002v1", "2601.00001"]
    assert result["sources"] == {"arxiv": status, "openalex": "ok"}
    assert {k: result[k] for k in extra} == extra


async def test_an_empty_stale_arxiv_entry_is_a_failure_to_answer(
    openalex: _OpenAlex, arxiv: _FakeArxiv
) -> None:
    openalex.returns(_work("2601.00001"))
    arxiv.result = _arxiv_result(cached=True, stale=True, warning="old")

    result = await _chat()

    assert result["sources"]["arxiv"] == "stale"
    assert result["warning"] == ps._ARXIV_SILENT_WARNING
    assert "stale" not in result and "cached" not in result


async def test_outer_cancellation_cancels_both_searches(
    openalex: _OpenAlex, arxiv: _FakeArxiv
) -> None:
    openalex_started = asyncio.Event()
    openalex_cancelled = asyncio.Event()

    async def hang(_request: httpx.Request) -> httpx.Response:
        openalex_started.set()
        try:
            return await _never(_request)
        except asyncio.CancelledError:
            openalex_cancelled.set()
            raise

    openalex.handler = hang
    arxiv.hang()
    call = asyncio.create_task(ti._dispatch_tool("search_arxiv", {"query": "rag"}))
    await asyncio.wait_for(openalex_started.wait(), timeout=HANG_GUARD)
    await asyncio.wait_for(arxiv.started.wait(), timeout=HANG_GUARD)
    call.cancel()

    with pytest.raises(asyncio.CancelledError):
        await call

    assert arxiv.cancelled == 1
    assert openalex_cancelled.is_set()
    assert asyncio.all_tasks() == {asyncio.current_task()}


async def test_chat_calls_arxiv_with_the_chat_budgets(arxiv: _FakeArxiv) -> None:
    await _chat(max_results=3)

    assert arxiv.calls == [
        (
            {"query": "rag", "max_results": 3},
            {"max_gate_wait_s": 4.0, "deadline_s": 8.0},
        )
    ]
    assert ps._PAPER_SEARCH_ARXIV_GRACE_SECONDS == 3.0
    assert ps._OPENALEX_TIMEOUT_SECONDS == 4.0
    assert ps._PAPER_SEARCH_OPENALEX_GRACE_SECONDS == 1.0


async def test_the_kill_switch_restores_the_arxiv_only_call(
    monkeypatch: pytest.MonkeyPatch, openalex: _OpenAlex, arxiv: _FakeArxiv
) -> None:
    monkeypatch.setattr(settings, "OPENALEX_CHAT_SEARCH_ENABLED", False)
    arxiv.result = _arxiv_result("2601.00001v1")

    result = await _chat()

    assert result is arxiv.result
    assert arxiv.calls == [
        ({"query": "rag"}, {"max_gate_wait_s": 4.0, "deadline_s": 8.0})
    ]
    assert openalex.requests == []


def test_openalex_chat_search_is_on_by_default() -> None:
    assert Settings.model_fields["OPENALEX_CHAT_SEARCH_ENABLED"].default is True


async def test_openalex_data_never_reaches_the_arxiv_caches(
    monkeypatch: pytest.MonkeyPatch, openalex: _OpenAlex
) -> None:
    ti._ARXIV_SEARCH_CACHE.clear()
    writes: List[Json] = []

    async def no_entry(_key: str, allow_stale: bool) -> None:
        return None

    async def record(_key: str, payload: Json) -> None:
        writes.append(copy.deepcopy(payload))

    class _Service:
        async def __aenter__(self) -> "_Service":
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def search_papers(self, **_kwargs: Any) -> List[Json]:
            return [_arxiv_paper("2601.00001v1")]

    monkeypatch.setattr(ti, "_arxiv_redis_get", no_entry)
    monkeypatch.setattr(ti, "_arxiv_redis_set", record)
    monkeypatch.setattr(svc, "ArXivIngestionService", _Service)
    openalex.returns(_work("2601.00002"))

    result = await _chat()

    assert _ids(result) == ["2601.00001v1", "2601.00002"]
    cached = [payload for _, payload in ti._ARXIV_SEARCH_CACHE.values()]
    ti._ARXIV_SEARCH_CACHE.clear()
    assert len(writes) == 1 and cached == writes
    assert writes[0]["papers"] == [_arxiv_paper("2601.00001v1")]
    assert "sources" not in writes[0]


# --- a consumer that states the date itself --------------------------------


@pytest.mark.parametrize(
    "source, label",
    [
        ("arxiv", "Original submission date: 2017-06-12"),
        (
            "openalex",
            "Publication date (from OpenAlex): 2017-06-12\n\n"
            "This record comes from OpenAlex's index of arXiv; "
            "arXiv's own search did not return it.",
        ),
    ],
)
def test_the_exact_title_answer_does_not_call_openalexs_date_a_submission(
    source: str, label: str
) -> None:
    import json

    from src.services.agent.arxiv_citations import exact_title_answer

    call_id = "direct_search_arxiv_1"
    title = "Attention Is All You Need"
    paper = {
        "id": "1706.03762",
        "title": title,
        "published": "2017-06-12",
        "source": source,
    }
    answer = exact_title_answer(
        [
            HumanMessage(content=f'Find the arXiv paper titled "{title}"'),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": call_id,
                        "name": "search_arxiv",
                        "args": {"query": f'ti:"{title}"'},
                    }
                ],
            ),
            ToolMessage(content=json.dumps({"papers": [paper]}), tool_call_id=call_id),
        ]
    )

    assert answer is not None
    assert str(answer.content).endswith(label)


def test_the_tool_description_explains_ids_and_warnings() -> None:
    from src.services.agent.tools import TOOL_REGISTRY

    descriptor = TOOL_REGISTRY.descriptor("search_arxiv")
    assert descriptor is not None
    text = " ".join(str(descriptor.tool.description).split())
    assert "OpenAlex's index of arXiv" in text
    assert "ids are always arXiv ids" in text
    assert "pass it on to the user in one line" in text
    assert "published can be the journal's date" in text
    assert "can be the month after submission" in text
