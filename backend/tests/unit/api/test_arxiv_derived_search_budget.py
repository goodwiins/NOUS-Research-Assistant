"""Bound the search phase of authenticated arXiv statistics and bulk routes."""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from src.api.arxiv import arxiv_extraction, arxiv_knowledge_graph, core, search_budget
from src.core.dependencies import get_current_user
from src.services import expensive_work_admission
from src.services.arxiv.arxiv_service import (
    ArxivRateGated,
    ArxivSearchBudgetExceeded,
    ArxivSearchIncomplete,
)


def _client(router: APIRouter, *, kg: bool = False) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid4(), organization_id=uuid4(), organization=None
    )
    if kg:
        app.dependency_overrides[arxiv_knowledge_graph.get_kg_integration] = (
            lambda: None
        )
    return TestClient(app)


def _service() -> tuple[MagicMock, AsyncMock]:
    service = AsyncMock()
    service_cls = MagicMock(return_value=service)
    service.__aenter__.return_value = service
    service.get_category_statistics = MagicMock(return_value={"total_papers": 0})
    return service_cls, service


def test_statistics_rejects_truncated_population_before_reporting_counts() -> None:
    service_cls, service = _service()
    service.search_papers.return_value = [{"categories": ["cs.AI"]}] * 1001

    with (
        patch.object(
            expensive_work_admission,
            "admit_expensive_work",
            AsyncMock(return_value=True),
        ),
        patch.object(core, "ArXivIngestionService", service_cls),
    ):
        response = _client(core.router).get("/api/v1/arxiv/statistics")

    assert response.status_code == 422
    service.get_category_statistics.assert_not_called()
    assert service.search_papers.await_args.kwargs["max_results"] == 1001
    assert service.search_papers.await_args.kwargs["max_pages"] == 10
    assert service.search_papers.await_args.kwargs["max_gate_wait_s"] == 5.0


def test_statistics_reports_complete_small_population() -> None:
    service_cls, service = _service()
    service.search_papers.return_value = [{"categories": ["cs.AI"]}]
    service.get_category_statistics.return_value = {
        "total_papers": 1,
        "category_distribution": {"cs.AI": 1},
    }

    with (
        patch.object(
            expensive_work_admission,
            "admit_expensive_work",
            AsyncMock(return_value=True),
        ),
        patch.object(core, "ArXivIngestionService", service_cls),
    ):
        response = _client(core.router).get(
            "/api/v1/arxiv/statistics", params={"query": "cat:cs.AI", "days": 7}
        )

    assert response.status_code == 200, response.text
    assert response.json()["total_papers"] == 1
    assert response.json()["category_distribution"] == {"cs.AI": 1}
    assert response.json()["date_range"]["days"] == 7
    service.get_category_statistics.assert_called_once_with(
        service.search_papers.return_value
    )


def test_statistics_rejects_incomplete_upstream_feed() -> None:
    service_cls, service = _service()
    service.search_papers.side_effect = ArxivSearchIncomplete()

    with (
        patch.object(
            expensive_work_admission,
            "admit_expensive_work",
            AsyncMock(return_value=True),
        ),
        patch.object(core, "ArXivIngestionService", service_cls),
    ):
        response = _client(core.router).get("/api/v1/arxiv/statistics")

    assert response.status_code == 503
    service.get_category_statistics.assert_not_called()


def test_statistics_deadline_cancels_upstream_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_cls, service = _service()
    cancelled = False

    async def slow_search(**_: Any) -> None:
        nonlocal cancelled
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            cancelled = True
            raise

    service.search_papers.side_effect = slow_search
    monkeypatch.setattr(search_budget, "ARXIV_REST_SEARCH_DEADLINE_SECONDS", 0.01)
    with (
        patch.object(
            expensive_work_admission,
            "admit_expensive_work",
            AsyncMock(return_value=True),
        ),
        patch.object(core, "ArXivIngestionService", service_cls),
    ):
        response = _client(core.router).get("/api/v1/arxiv/statistics")

    assert response.status_code == 504
    assert cancelled
    service.get_category_statistics.assert_not_called()


def test_kg_bulk_ingest_enters_and_closes_service_for_search() -> None:
    class EnteredService:
        entered = False
        closed = False

        async def __aenter__(self) -> "EnteredService":
            self.entered = True
            return self

        async def __aexit__(self, *_: Any) -> None:
            self.closed = True

        async def search_papers(self, **kwargs: Any) -> list[dict[str, Any]]:
            assert self.entered and not self.closed
            assert kwargs["max_pages"] == 10
            assert kwargs["max_gate_wait_s"] == 5.0
            return []

    service = EnteredService()
    with (
        patch.object(
            expensive_work_admission,
            "admit_expensive_work",
            AsyncMock(return_value=True),
        ),
        patch.object(
            arxiv_knowledge_graph, "ArXivIngestionService", return_value=service
        ),
    ):
        response = _client(arxiv_knowledge_graph.router, kg=True).post(
            "/bulk-ingest", json={"query": "cat:cs.AI"}
        )

    assert response.status_code == 200
    assert response.json()["papers_found"] == 0
    assert service.entered and service.closed


def test_kg_bulk_ingest_keeps_service_open_through_persistence() -> None:
    class EnteredService:
        entered = False
        closed = False

        async def __aenter__(self) -> "EnteredService":
            self.entered = True
            return self

        async def __aexit__(self, *_: Any) -> None:
            self.closed = True

        async def search_papers(self, **_: Any) -> list[dict[str, Any]]:
            assert self.entered and not self.closed
            return [{"id": "2401.00001", "abstract": "Summary"}]

        async def ingest_papers(self, **_: Any) -> list[object]:
            assert self.entered and not self.closed
            return [object()]

    service = EnteredService()
    persist = AsyncMock(
        return_value=SimpleNamespace(document_ids=["document-1"], failed_papers=[])
    )
    with (
        patch.object(
            expensive_work_admission,
            "admit_expensive_work",
            AsyncMock(return_value=True),
        ),
        patch.object(
            arxiv_knowledge_graph, "ArXivIngestionService", return_value=service
        ),
        patch.object(arxiv_knowledge_graph, "persist_arxiv_documents", persist),
    ):
        response = _client(arxiv_knowledge_graph.router, kg=True).post(
            "/bulk-ingest", json={"query": "cat:cs.AI"}
        )

    assert response.status_code == 200, response.text
    assert response.json()["papers_ingested"] == 1
    assert service.closed
    persist.assert_awaited_once()


@pytest.mark.parametrize(
    ("error", "status"),
    [(ArxivSearchBudgetExceeded(), 422), (ArxivSearchIncomplete(), 503)],
)
def test_kg_bulk_ingest_rejects_partial_search_before_persistence(
    error: Exception, status: int
) -> None:
    service_cls, service = _service()
    service.search_papers.side_effect = error
    with (
        patch.object(
            expensive_work_admission,
            "admit_expensive_work",
            AsyncMock(return_value=True),
        ),
        patch.object(arxiv_knowledge_graph, "ArXivIngestionService", service_cls),
        patch.object(arxiv_knowledge_graph, "persist_arxiv_documents") as persist,
    ):
        response = _client(arxiv_knowledge_graph.router, kg=True).post(
            "/bulk-ingest", json={"query": "cat:cs.AI"}
        )

    assert response.status_code == status
    service.ingest_papers.assert_not_awaited()
    persist.assert_not_called()
    service.__aexit__.assert_awaited_once()


def _extraction_options() -> dict[str, bool]:
    return {
        "extract_entities": False,
        "extract_topics": False,
        "extract_citations": False,
        "extract_keyphrases": False,
        "extract_summaries": False,
        "update_knowledge_graph": False,
    }


def test_bulk_extract_reuses_discovered_metadata_without_per_id_search() -> None:
    service_cls, service = _service()
    service.search_papers.return_value = [
        {"id": "2401.00001", "title": "A", "abstract": "Summary"},
        {"id": "2401.00002", "title": "B", "abstract": "Summary"},
    ]
    with (
        patch.object(
            expensive_work_admission,
            "admit_expensive_work",
            AsyncMock(return_value=True),
        ) as admit,
        patch.object(arxiv_extraction, "ArXivIngestionService", service_cls),
    ):
        response = _client(arxiv_extraction.router).post(
            "/bulk-extract", json={"extraction_options": _extraction_options()}
        )

    assert response.status_code == 200, response.text
    assert response.json()["papers_processed"] == 2
    service.search_papers.assert_awaited_once()
    assert service.search_papers.await_args.kwargs["max_pages"] == 10
    assert service.search_papers.await_args.kwargs["max_gate_wait_s"] == 5.0
    admit.assert_awaited_once()


@pytest.mark.parametrize(
    ("error", "status"),
    [(ArxivRateGated(5.0), 429), (ArxivSearchIncomplete(), 503)],
)
def test_bulk_extract_rejects_search_failure_before_extraction(
    error: Exception, status: int
) -> None:
    service_cls, service = _service()
    service.search_papers.side_effect = error
    with (
        patch.object(
            expensive_work_admission,
            "admit_expensive_work",
            AsyncMock(return_value=True),
        ),
        patch.object(arxiv_extraction, "ArXivIngestionService", service_cls),
    ):
        response = _client(arxiv_extraction.router).post(
            "/bulk-extract", json={"extraction_options": _extraction_options()}
        )

    assert response.status_code == status
    service.search_papers.assert_awaited_once()
