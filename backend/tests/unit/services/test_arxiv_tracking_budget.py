"""A category scan must defer excess work without marking it ingested."""

from __future__ import annotations

import copy
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.arxiv import arxiv_change_tracker as tracker_module
from src.services.arxiv.arxiv_change_tracker import (
    MAX_APPLIED_CHANGES_PER_SCAN,
    ArXivChangeTracker,
)

pytestmark = pytest.mark.unit

ORG = "org-1"


def _paper(paper_id: str, *, title: str | None = None) -> dict[str, Any]:
    return {
        "id": paper_id,
        "title": title or f"Title {paper_id}",
        "authors": ["Ada"],
        "abstract": "Research abstract",
        "categories": ["cs.AI"],
        "primary_category": "cs.AI",
        "published": datetime.now(timezone.utc).isoformat(),
    }


@pytest.fixture
def tracker(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> ArXivChangeTracker:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ArXivChangeTracker, "_redis_get_state", lambda self: None)
    monkeypatch.setattr(ArXivChangeTracker, "_redis_set_state", lambda self: None)
    monkeypatch.setattr(
        ArXivChangeTracker, "_state_update_lock", lambda self: nullcontext()
    )
    return ArXivChangeTracker()


def test_update_budget_restores_deferred_hashes(
    tracker: ArXivChangeTracker,
) -> None:
    papers = [_paper(f"p{i}") for i in range(12)]
    tracker.detect_changes(papers, ORG)
    revised = [_paper(f"p{i}", title=f"Revised {i}") for i in range(12)]

    first = tracker.detect_changes(
        revised, ORG, scan_truncated=True, max_changes=MAX_APPLIED_CHANGES_PER_SCAN
    )
    assert len(first) == MAX_APPLIED_CHANGES_PER_SCAN
    assert all(change.change_type == "updated" for change in first)

    second = tracker.detect_changes(
        revised, ORG, scan_truncated=True, max_changes=MAX_APPLIED_CHANGES_PER_SCAN
    )
    assert {change.paper_id for change in second} == {"p10", "p11"}


def test_deletion_budget_restores_deferred_markers(
    tracker: ArXivChangeTracker,
) -> None:
    papers = [_paper(f"p{i}") for i in range(12)]
    tracker.detect_changes(papers, ORG)
    for data in tracker._org_state(ORG).values():
        data["miss_count"] = tracker.DELETION_MISS_THRESHOLD - 1

    window_start = datetime.now(timezone.utc) - timedelta(days=7)
    first = tracker.detect_changes(
        [],
        ORG,
        tracked_categories={"cs.AI"},
        window_start=window_start,
        max_changes=MAX_APPLIED_CHANGES_PER_SCAN,
    )
    assert len(first) == MAX_APPLIED_CHANGES_PER_SCAN
    assert all(change.change_type == "deleted" for change in first)

    second = tracker.detect_changes(
        [],
        ORG,
        tracked_categories={"cs.AI"},
        window_start=window_start,
        max_changes=MAX_APPLIED_CHANGES_PER_SCAN,
    )
    assert len(second) == 2
    assert {change.paper_id for change in first}.isdisjoint(
        {change.paper_id for change in second}
    )


@pytest.mark.asyncio
async def test_scan_applies_only_budgeted_papers_then_drains_deferred_work(
    tracker: ArXivChangeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers = [_paper(f"p{i}") for i in range(12)]

    class FakeArxiv:
        async def __aenter__(self) -> "FakeArxiv":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def search_papers(self, **_kwargs: Any) -> list[dict[str, Any]]:
            return papers

    @asynccontextmanager
    async def fake_session() -> AsyncIterator[MagicMock]:
        yield MagicMock()

    monkeypatch.setattr(tracker_module, "ArXivIngestionService", FakeArxiv)
    monkeypatch.setattr(tracker_module, "get_async_session", fake_session)
    fetch = AsyncMock(side_effect=lambda paper_id: _paper(paper_id))
    ingest = AsyncMock()
    monkeypatch.setattr(tracker, "_fetch_paper_details", fetch)
    monkeypatch.setattr(tracker, "_ingest_new_paper", ingest)

    first = await tracker.track_category_changes(
        ["cs.AI"], organization_id=ORG, update_db=True
    )
    assert first["papers_found"] == 12
    assert first["changes_detected"] == MAX_APPLIED_CHANGES_PER_SCAN
    assert first["budget_exhausted"] is True
    assert fetch.await_count == MAX_APPLIED_CHANGES_PER_SCAN
    assert ingest.await_count == MAX_APPLIED_CHANGES_PER_SCAN
    assert len(tracker._org_state(ORG)) == MAX_APPLIED_CHANGES_PER_SCAN

    second = await tracker.track_category_changes(
        ["cs.AI"], organization_id=ORG, update_db=True
    )
    assert second["changes_detected"] == 2
    assert second["budget_exhausted"] is False
    assert fetch.await_count == 12
    assert ingest.await_count == 12
    assert len(tracker._org_state(ORG)) == 12


@pytest.mark.asyncio
async def test_dry_run_caps_deletion_confirmation_without_changing_state(
    tracker: ArXivChangeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers = [_paper(f"p{i}") for i in range(12)]
    tracker.detect_changes(papers, ORG)
    for data in tracker._org_state(ORG).values():
        data["miss_count"] = tracker.DELETION_MISS_THRESHOLD - 1
    before = copy.deepcopy(tracker._org_state(ORG))

    class EmptyArxiv:
        async def __aenter__(self) -> "EmptyArxiv":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def search_papers(self, **_kwargs: Any) -> list[dict[str, Any]]:
            return []

    fetch = AsyncMock(return_value=None)
    monkeypatch.setattr(tracker_module, "ArXivIngestionService", EmptyArxiv)
    monkeypatch.setattr(tracker, "_fetch_paper_details", fetch)

    result = await tracker.track_category_changes(
        ["cs.AI"], organization_id=ORG, update_db=False
    )

    assert result["change_budget"] == MAX_APPLIED_CHANGES_PER_SCAN
    assert result["budget_exhausted"] is True
    assert fetch.await_count == MAX_APPLIED_CHANGES_PER_SCAN
    assert tracker._org_state(ORG) == before
