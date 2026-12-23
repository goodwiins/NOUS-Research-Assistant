"""The chat ``search_arxiv`` call has one hard deadline, whatever arXiv does.

Trace 68f23296: one call spent 33.9 s on an overloaded arXiv and then failed.
The chat dispatch passes a deadline shared by the first search and the
"widen once when empty" retry; every other caller passes none and is unchanged.

The arXiv service and both cache layers are fakes: no network, no Redis.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Dict, List, Optional
from unittest.mock import AsyncMock

import pytest

from src.services.agent import tools_impl as ti
from src.services.agent.error_recovery import (
    classify_error,
    classify_error_from_payload,
    tool_error_payload,
)
from src.services.arxiv import arxiv_service as svc

pytestmark = pytest.mark.unit

Papers = List[Dict[str, Any]]
Responder = Callable[..., Awaitable[Papers]]

PAPER: Dict[str, Any] = {
    "id": "2401.00001v1",
    "title": "Group Relative Policy Optimization",
    "authors": ["A"],
    "abstract": "GRPO.",
    "published": "2024-01-02T00:00:00Z",
    "categories": ["cs.LG"],
    "pdf_url": "https://arxiv.org/pdf/2401.00001v1",
}
STALE: Dict[str, Any] = {
    "papers": [{"id": "9", "title": "old"}],
    "total": 1,
    "query": "rag",
}


class _Arxiv:
    """Records every ``search_papers`` call and answers with ``responder``."""

    def __init__(self, responder: Responder) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.closed = 0
        self._responder = responder

    async def __aenter__(self) -> "_Arxiv":
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        self.closed += 1

    async def search_papers(self, **kwargs: Any) -> Papers:
        self.calls.append(kwargs)
        return await self._responder(**kwargs)


class _L2:
    """The shared cache: a stale entry it may hold, and what was written to it."""

    def __init__(self) -> None:
        self.stale: Optional[Dict[str, Any]] = None
        self.writes: List[Dict[str, Any]] = []


@pytest.fixture(autouse=True)
def l2(monkeypatch: pytest.MonkeyPatch) -> _L2:
    ti._ARXIV_SEARCH_CACHE.clear()
    cache = _L2()

    async def fake_get(_key: str, allow_stale: bool) -> Optional[Dict[str, Any]]:
        return cache.stale if allow_stale else None

    async def fake_set(_key: str, payload: Dict[str, Any]) -> None:
        cache.writes.append(payload)

    monkeypatch.setattr(ti, "_arxiv_redis_get", fake_get)
    monkeypatch.setattr(ti, "_arxiv_redis_set", fake_set)
    return cache


def _install(monkeypatch: pytest.MonkeyPatch, responder: Responder) -> _Arxiv:
    service = _Arxiv(responder)
    monkeypatch.setattr(svc, "ArXivIngestionService", lambda: service)
    return service


async def _hang(**_kwargs: Any) -> Papers:
    await asyncio.Event().wait()
    return []


async def _found(**_kwargs: Any) -> Papers:
    return [PAPER]


async def test_deadline_without_cache_returns_a_typed_error_and_caches_nothing(
    monkeypatch: pytest.MonkeyPatch, l2: _L2
) -> None:
    service = _install(monkeypatch, _hang)

    # ``wait_for`` fails the test if the deadline does not end the call.
    result = await asyncio.wait_for(
        ti._tool_search_arxiv({"query": "rag"}, deadline_s=0.05), timeout=5
    )

    assert result["error"] == "arXiv search did not answer within 0.05 seconds."
    assert result["error_type"] == "transient"
    assert "Do not retry arXiv this turn" in result["suggestion"]
    assert "rag" in result["query"]
    assert ti._ARXIV_SEARCH_CACHE == {}
    assert l2.writes == []
    # One request, no widening after a failure, and the service was closed.
    assert len(service.calls) == 1
    assert service.closed == 1


async def test_whole_second_deadline_is_formatted_without_a_decimal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, _hang)

    result = await ti._tool_search_arxiv({"query": "rag"}, deadline_s=1.0)

    assert result["error"] == "arXiv search did not answer within 1 seconds."


async def test_deadline_error_does_not_count_as_a_fatal_tool_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The tool node re-classifies the returned payload from its text. "fatal"
    # would burn the error ceiling; "transient" on a NO_OUTER_RETRY tool also
    # marks the call retry_exhausted, which blocks an identical call this turn.
    _install(monkeypatch, _hang)

    payload = await ti._tool_search_arxiv({"query": "rag"}, deadline_s=0.05)
    error = classify_error_from_payload("search_arxiv", payload)

    assert error.category == "transient"
    assert "Do not retry arXiv this turn" in error.suggestion


async def test_deadline_serves_the_stale_entry(
    monkeypatch: pytest.MonkeyPatch, l2: _L2
) -> None:
    _install(monkeypatch, _hang)
    l2.stale = STALE

    result = await ti._tool_search_arxiv({"query": "rag"}, deadline_s=0.05)

    assert result == {
        **STALE,
        "cached": True,
        "stale": True,
        "warning": "ArXiv did not answer in time; returned cached results.",
    }
    assert l2.writes == []


async def test_a_failed_search_with_an_empty_stale_entry_is_not_widened(
    monkeypatch: pytest.MonkeyPatch, l2: _L2
) -> None:
    # An empty result is cached too. Served after a failure it has no "error"
    # key and no papers, so it looked like a fresh empty result and the widening
    # search sent a second request to an arXiv that had just refused the first.
    async def overloaded(**_kwargs: Any) -> Papers:
        raise svc.IngestionError("ArXiv rate limited (HTTP 429).")

    service = _install(monkeypatch, overloaded)
    l2.stale = {"papers": [], "total": 0, "query": "rag"}

    result = await ti._tool_search_arxiv({"query": "rag"})

    assert len(service.calls) == 1
    assert result["stale"] is True
    assert result["papers"] == []
    assert "recency_widened" not in result


async def test_fast_success_keeps_the_payload_shape_and_is_cached(
    monkeypatch: pytest.MonkeyPatch, l2: _L2
) -> None:
    _install(monkeypatch, _found)
    args = {"query": "rag", "recency_days": 0}
    unbounded = await ti._tool_search_arxiv(args)
    ti._ARXIV_SEARCH_CACHE.clear()
    l2.writes.clear()

    bounded = await ti._tool_search_arxiv(args, deadline_s=5.0)

    assert bounded == unbounded
    assert set(bounded) == {"papers", "total", "query"}
    assert l2.writes == [bounded]
    assert len(ti._ARXIV_SEARCH_CACHE) == 1


@pytest.mark.parametrize("options", [{}, {"deadline_s": 5.0}])
async def test_deadline_never_leaks_into_the_service_call(
    monkeypatch: pytest.MonkeyPatch, options: Dict[str, Any]
) -> None:
    service = _install(monkeypatch, _found)

    await ti._tool_search_arxiv({"query": "rag", "recency_days": 0}, **options)

    assert [set(call) for call in service.calls] == [
        {"query", "max_results", "categories", "sort_by", "sort_order"}
    ]


@pytest.mark.parametrize("deadline_s", [None, 5.0])
async def test_a_timeout_raised_by_the_service_is_not_reported_as_the_deadline(
    monkeypatch: pytest.MonkeyPatch, deadline_s: Optional[float]
) -> None:
    async def socket_timeout(**_kwargs: Any) -> Papers:
        raise TimeoutError("internal detail")

    _install(monkeypatch, socket_timeout)

    result = await ti._tool_search_arxiv({"query": "rag"}, deadline_s=deadline_s)

    expected = tool_error_payload("search_arxiv", TimeoutError("internal detail"))
    assert {k: v for k, v in result.items() if k != "query"} == expected
    assert "internal detail" not in str(result)


async def test_no_widening_when_under_a_second_of_the_deadline_remains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def slow_empty(**_kwargs: Any) -> Papers:
        await asyncio.sleep(0.1)
        return []

    service = _install(monkeypatch, slow_empty)

    result = await ti._tool_search_arxiv({"query": "rag"}, deadline_s=1.05)

    assert len(service.calls) == 1
    assert result["papers"] == []
    assert "error" not in result
    assert "recency_widened" not in result


async def test_widening_gets_only_the_time_that_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deadlines: List[Optional[float]] = []

    async def fake_once(_args: Dict[str, Any], **kwargs: Any) -> Dict[str, Any]:
        deadlines.append(kwargs["deadline_s"])
        await asyncio.sleep(0.1)
        return {"papers": [], "total": 0, "query": "rag"}

    monkeypatch.setattr(ti, "_search_arxiv_once", fake_once)

    await ti._tool_search_arxiv({"query": "rag"}, deadline_s=5.0)

    first, second = deadlines
    assert first == 5.0
    assert second is not None and 1.0 <= second <= 4.95


async def test_a_widening_that_hits_the_deadline_returns_the_first_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def hang_all_time(**kwargs: Any) -> Papers:
        if "submittedDate:" in kwargs["query"]:
            return []
        return await _hang()

    service = _install(monkeypatch, hang_all_time)
    # A small floor, so a loaded runner cannot skip the widening search.
    monkeypatch.setattr(ti, "_ARXIV_MIN_WIDEN_SECONDS", 0.01)

    result = await ti._tool_search_arxiv({"query": "rag"}, deadline_s=0.5)

    assert len(service.calls) == 2
    assert result["papers"] == []
    assert "error" not in result


async def test_chat_dispatch_passes_the_deadline_and_the_gate_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    search = AsyncMock(return_value={"papers": []})
    monkeypatch.setattr(ti, "_tool_search_arxiv", search)

    await ti.execute_tool("search_arxiv", {"query": "rag"})

    assert ti._ARXIV_CHAT_DEADLINE_SECONDS == 8.0
    assert ti._ARXIV_CHAT_GATE_WAIT_SECONDS == 4.0
    assert search.await_args is not None
    assert search.await_args.kwargs == {
        "max_gate_wait_s": 4.0,
        "deadline_s": 8.0,
    }


async def test_a_busy_gate_in_chat_is_transient_and_says_not_to_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The chat path has a gate budget now, so it can see this payload. Without
    # its own type the tool node would classify it as fatal.
    async def gated(**kwargs: Any) -> Papers:
        raise svc.ArxivRateGated(kwargs["max_gate_wait_s"])

    _install(monkeypatch, gated)

    payload = await ti._tool_search_arxiv(
        {"query": "rag"}, max_gate_wait_s=4.0, deadline_s=8.0
    )

    assert payload["error_type"] == "transient"
    assert "Do not retry arXiv this turn" in payload["suggestion"]
    assert classify_error_from_payload("search_arxiv", payload).category == "transient"

    # A caller without a deadline (discover_papers) still gets its own type.
    other = await ti._tool_search_arxiv({"query": "rag"}, max_gate_wait_s=4.0)
    assert set(other) == {"error", "error_type", "query"}
    assert other["error_type"] == "rate_gated"


def test_rate_limit_copy_is_honest_and_stays_transient() -> None:
    error = classify_error(
        "search_arxiv", RuntimeError("ArXiv rate limited (HTTP 429). secret")
    )

    assert error.message == (
        "arXiv's search service is overloaded right now (HTTP 429). "
        "This is on arXiv's side and affects every client."
    )
    assert error.category == "transient"
    assert error.suggestion == (
        "Do not retry arXiv this turn. Use existing sources or another database."
    )
    # The tool node classifies the returned payload again from this text.
    assert classify_error_from_payload("search_arxiv", error.to_payload()) == error
