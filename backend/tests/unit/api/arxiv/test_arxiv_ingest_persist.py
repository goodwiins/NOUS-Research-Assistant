"""The mounted REST ingest must use the shared durable persistence path."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.api.arxiv import core
from src.services.arxiv.persistence import ArxivPersistenceResult

pytestmark = pytest.mark.unit


async def test_rest_ingest_batches_normalized_unique_ids_and_keeps_versions(
    monkeypatch,
):
    metadata = [
        {"id": "2401.00001v2"},
        {"id": "math.GT/0309136v1"},
    ]
    source_documents = [MagicMock(), MagicMock()]
    service = MagicMock()
    service.get_papers_by_ids = AsyncMock(return_value=metadata)
    service.search_papers = AsyncMock()
    service.ingest_papers = AsyncMock(return_value=source_documents)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=service)
    context.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(core, "ArXivIngestionService", MagicMock(return_value=context))

    persist = AsyncMock(
        return_value=ArxivPersistenceResult(
            document_ids=["document-1"], reused_document_ids=set()
        )
    )
    monkeypatch.setattr(core, "persist_arxiv_documents", persist)

    await core._process_arxiv_ingestion(
        paper_ids=[
            "arxiv:2401.00001v2",
            "2401.00001v2",
            "2401.00001",
            "2401.00001v1",
            "MATH.gt/0309136V1",
            "math.GT/0309136v1",
        ],
        user_id="user-1",
        organization_id="org-A",
        download_pdfs=True,
        extract_content=True,
        batch_size=1,
    )

    service.get_papers_by_ids.assert_awaited_once_with(
        [
            "2401.00001v2",
            "2401.00001",
            "2401.00001v1",
            "math.GT/0309136v1",
        ]
    )
    service.search_papers.assert_not_awaited()
    service.ingest_papers.assert_awaited_once_with(
        papers=metadata,
        download_pdfs=True,
        extract_content=True,
        batch_size=1,
    )
    persist.assert_awaited_once_with(
        source_documents, user_id="user-1", organization_id="org-A"
    )


async def test_rest_ingest_does_not_persist_when_arxiv_returns_no_papers(monkeypatch):
    service = MagicMock()
    service.get_papers_by_ids = AsyncMock(return_value=[])
    service.search_papers = AsyncMock()
    service.ingest_papers = AsyncMock()
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=service)
    context.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(core, "ArXivIngestionService", MagicMock(return_value=context))
    persist = AsyncMock()
    monkeypatch.setattr(core, "persist_arxiv_documents", persist)

    await core._process_arxiv_ingestion(
        paper_ids=["2401.99999"],
        user_id="user-1",
        organization_id="org-A",
        download_pdfs=True,
        extract_content=True,
        batch_size=1,
    )

    service.get_papers_by_ids.assert_awaited_once_with(["2401.99999"])
    service.search_papers.assert_not_awaited()
    service.ingest_papers.assert_not_awaited()
    persist.assert_not_awaited()
