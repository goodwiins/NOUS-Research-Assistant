"""Bound local ArXiv PDF expansion through both admitted HTTP routes."""

import asyncio
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import fitz
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.arxiv import arxiv_local as mod
from src.core.dependencies import get_current_user, require_platform_operator
from src.services import expensive_work_admission

pytestmark = pytest.mark.unit


def _pdf(path: Path, pages: int, text: str = "local pdf text") -> None:
    document = fitz.open()
    for _ in range(pages):
        document.new_page().insert_text((72, 72), text)
    document.save(str(path))
    document.close()


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(mod.router)
    operator = SimpleNamespace(id=uuid4(), organization_id=uuid4(), organization=None)
    app.dependency_overrides[get_current_user] = lambda: operator
    app.dependency_overrides[require_platform_operator] = lambda: operator
    return TestClient(app)


def _options() -> dict[str, bool]:
    return {
        "extract_entities": False,
        "extract_topics": False,
        "extract_keyphrases": False,
        "extract_summaries": False,
        "update_knowledge_graph": False,
    }


def _body(path: str) -> dict[str, Any]:
    if path == "/extract-local-features":
        return _options()
    return {"extraction_options": _options()}


@pytest.mark.parametrize("path", ["/extract-local-features", "/process-batch"])
def test_both_routes_skip_over_page_pdf_before_reading_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    _pdf(tmp_path / "2401.00001.pdf", pages=2)
    monkeypatch.setattr(mod, "MAX_PDF_PAGES", 1)
    admit = AsyncMock(return_value=True)
    with (
        patch.object(mod, "ARXIV_DATA_PATH", tmp_path),
        patch.object(expensive_work_admission, "admit_expensive_work", admit),
        _client() as client,
    ):
        response = client.post(path, json=_body(path))

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "partial"
    assert response.json()["results"][0]["extraction_status"] == "skipped"
    assert "page budget" in response.json()["results"][0]["error"]
    admit.assert_awaited_once()


def test_pdf_text_budget_rejects_expansion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "paper.pdf"
    _pdf(path, pages=1, text="A text page that exceeds the configured test limit")
    monkeypatch.setattr(mod, "MAX_PDF_TEXT_CHARS", 5)

    with pytest.raises(mod.ExtractionBudgetExceeded, match="PDF text budget"):
        mod._read_pdf_text_and_metadata(path)


def test_request_page_budget_is_shared_across_http_pdfs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pdf(tmp_path / "2401.00001.pdf", pages=1)
    _pdf(tmp_path / "2401.00002.pdf", pages=1)
    monkeypatch.setattr(mod, "MAX_REQUEST_PAGES", 1)
    admit = AsyncMock(return_value=True)
    with (
        patch.object(mod, "ARXIV_DATA_PATH", tmp_path),
        patch.object(expensive_work_admission, "admit_expensive_work", admit),
        _client() as client,
    ):
        response = client.post("/extract-local-features", json=_options())

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "partial"
    assert payload["processed_count"] == 1
    assert [item["extraction_status"] for item in payload["results"]] == [
        "completed",
        "skipped",
    ]
    assert "Request page budget" in payload["results"][1]["error"]
    admit.assert_awaited_once()


def test_pdf_file_size_budget_rejects_cached_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "paper.pdf"
    _pdf(path, pages=1)
    monkeypatch.setattr(mod, "MAX_PDF_FILE_BYTES", 1)
    with pytest.raises(mod.ExtractionBudgetExceeded, match="PDF file size budget"):
        mod._read_pdf_text_and_metadata(path)


@pytest.mark.parametrize("path", ["/extract-local-features", "/process-batch"])
def test_both_routes_preserve_pdf_capacity_429(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    _pdf(tmp_path / "2401.00001.pdf", pages=1)
    monkeypatch.setattr(mod, "_pdf_slots", threading.BoundedSemaphore(0))
    admit = AsyncMock(return_value=True)
    with (
        patch.object(mod, "ARXIV_DATA_PATH", tmp_path),
        patch.object(expensive_work_admission, "admit_expensive_work", admit),
        _client() as client,
    ):
        response = client.post(path, json=_body(path))

    assert response.status_code == 429
    assert response.json()["detail"] == "Local PDF extraction is busy"
    admit.assert_awaited_once()


def test_request_budget_counts_across_pdfs_and_stops_after_exhaustion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = tmp_path / "a.pdf"
    second = tmp_path / "b.pdf"
    _pdf(first, pages=1)
    _pdf(second, pages=1)
    monkeypatch.setattr(mod, "MAX_REQUEST_PAGES", 1)
    budget = mod.ExtractionBudget()

    mod._read_pdf_text_and_metadata(first, budget)
    with pytest.raises(mod.ExtractionBudgetExceeded, match="Request page budget"):
        mod._read_pdf_text_and_metadata(second, budget)
    assert budget.exhausted
    assert budget.pages == 1


def test_request_text_and_deadline_budgets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "paper.pdf"
    _pdf(path, pages=1)
    monkeypatch.setattr(mod, "MAX_REQUEST_TEXT_CHARS", 5)
    budget = mod.ExtractionBudget()
    with pytest.raises(mod.ExtractionBudgetExceeded, match="Request text budget"):
        mod._read_pdf_text_and_metadata(path, budget)
    assert budget.exhausted

    budget = mod.ExtractionBudget(deadline=time.monotonic() - 1)
    with pytest.raises(mod.ExtractionBudgetExceeded, match="time budget"):
        mod._read_pdf_text_and_metadata(path, budget)
    assert budget.exhausted


def test_pdf_deadline_is_checked_between_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "paper.pdf"
    _pdf(path, pages=1)
    monkeypatch.setattr(mod, "MAX_PDF_SECONDS", 0.0)
    with pytest.raises(
        mod.ExtractionBudgetExceeded, match="PDF extraction time budget"
    ):
        mod._read_pdf_text_and_metadata(path)


async def test_canceled_waiter_keeps_pdf_slot_until_worker_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = threading.Event()
    release = threading.Event()
    original_slots = mod._pdf_slots
    monkeypatch.setattr(mod, "_pdf_slots", threading.BoundedSemaphore(1))

    def paused_read(_path: Path, _budget: mod.ExtractionBudget) -> tuple[str, dict]:
        entered.set()
        release.wait(timeout=3)
        return "text", {}

    monkeypatch.setattr(mod, "_read_pdf_text_and_metadata", paused_read)
    task = asyncio.create_task(
        mod._read_pdf_with_admission(tmp_path / "one.pdf", mod.ExtractionBudget())
    )
    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), timeout=2.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(mod.HTTPException) as exc:
            await mod._read_pdf_with_admission(
                tmp_path / "two.pdf", mod.ExtractionBudget()
            )
        assert exc.value.status_code == 429
    finally:
        release.set()
        assert await asyncio.to_thread(lambda: mod._pdf_slots.acquire(timeout=3))
        mod._pdf_slots.release()
        assert mod._pdf_slots is not original_slots


async def test_pdf_timeout_returns_promptly_without_releasing_running_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(mod, "_pdf_slots", threading.BoundedSemaphore(1))
    monkeypatch.setattr(mod, "MAX_PDF_SECONDS", 1.0)

    def paused_read(_path: Path, _budget: mod.ExtractionBudget) -> tuple[str, dict]:
        entered.set()
        release.wait(timeout=3)
        return "text", {}

    monkeypatch.setattr(mod, "_read_pdf_text_and_metadata", paused_read)
    budget = mod.ExtractionBudget()
    try:
        with pytest.raises(mod.ExtractionBudgetExceeded, match="PDF extraction time"):
            await mod._read_pdf_with_admission(tmp_path / "one.pdf", budget)
        assert entered.is_set()
        assert budget.exhausted
        with pytest.raises(mod.HTTPException) as exc:
            await mod._read_pdf_with_admission(
                tmp_path / "two.pdf", mod.ExtractionBudget()
            )
        assert exc.value.status_code == 429
    finally:
        release.set()
        assert await asyncio.to_thread(lambda: mod._pdf_slots.acquire(timeout=3))
        mod._pdf_slots.release()


async def test_keyphrase_count_stays_linear_for_bounded_pdf_text() -> None:
    # This text fits the PDF character budget. The old implementation rescanned
    # its entire joined text once per bigram on the shared API event loop.
    text = "alpha beta gamma delta " * 7_500
    started = time.perf_counter()

    keyphrases = await mod._extract_keyphrases_from_text(text)

    assert "alpha beta" in keyphrases
    assert "beta gamma" in keyphrases
    assert time.perf_counter() - started < 2.0
