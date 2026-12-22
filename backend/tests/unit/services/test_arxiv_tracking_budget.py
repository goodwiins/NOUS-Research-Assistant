"""A category scan must defer excess work without marking it ingested."""

from __future__ import annotations

import copy
import json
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
@pytest.mark.parametrize("update_db", [False, True], ids=["preview", "update"])
@pytest.mark.parametrize(
    ("candidates", "expected_detected", "expected_exhausted"),
    [(9, 9, False), (10, 10, False), (11, 10, True)],
    ids=["9-candidates", "10-candidates", "11-candidates"],
)
async def test_budget_exhausted_only_when_changes_are_deferred(
    tracker: ArXivChangeTracker,
    monkeypatch: pytest.MonkeyPatch,
    update_db: bool,
    candidates: int,
    expected_detected: int,
    expected_exhausted: bool,
) -> None:
    papers = [_paper(f"p{i}") for i in range(candidates)]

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
    monkeypatch.setattr(
        tracker,
        "_fetch_paper_details",
        AsyncMock(side_effect=lambda paper_id: _paper(paper_id)),
    )
    monkeypatch.setattr(tracker, "_ingest_new_paper", AsyncMock())

    result = await tracker.track_category_changes(
        ["cs.AI"], organization_id=ORG, update_db=update_db
    )

    assert result["papers_found"] == candidates
    assert result["changes_detected"] == expected_detected
    assert result["change_budget"] == MAX_APPLIED_CHANGES_PER_SCAN
    assert result["budget_exhausted"] is expected_exhausted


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


@pytest.mark.asyncio
async def test_failed_new_ingests_do_not_starve_later_updates(
    tracker: ArXivChangeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    tracker.detect_changes([_paper("u0"), _paper("u1")], ORG)
    papers = [_paper(f"n{i}") for i in range(10)] + [
        _paper("u0", title="Revised u0"),
        _paper("u1", title="Revised u1"),
    ]
    by_id = {paper["id"]: paper for paper in papers}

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

    update = AsyncMock()
    monkeypatch.setattr(tracker_module, "ArXivIngestionService", FakeArxiv)
    monkeypatch.setattr(tracker_module, "get_async_session", fake_session)
    monkeypatch.setattr(
        tracker, "_fetch_paper_details", AsyncMock(side_effect=by_id.get)
    )
    monkeypatch.setattr(
        tracker,
        "_ingest_new_paper",
        AsyncMock(side_effect=RuntimeError("ingest failed")),
    )
    monkeypatch.setattr(tracker, "_update_existing_paper", update)
    monkeypatch.setattr(tracker, "_update_knowledge_graph", AsyncMock())

    first = await tracker.track_category_changes(
        ["cs.AI"], organization_id=ORG, update_db=True
    )
    assert json.loads(tracker.state_file.read_text())["__scan_cursors__"][ORG] == 10
    second = await tracker.track_category_changes(
        ["cs.AI"], organization_id=ORG, update_db=True
    )

    assert first["summary"]["updated"] == 0
    assert second["summary"]["updated"] == 2
    assert update.await_count == 2


# Mutation check (2026-12-12): disabling the shared-state reload at
# backend/src/services/arxiv/arxiv_change_tracker.py:670-671 failed below
# with cursor 10 instead of 8; restoring that guard passed (source diff empty).
# Focused command (backend venv active):
# pytest -q --tb=short backend/tests/unit/services/test_arxiv_tracking_budget.py::test_failed_apply_preserves_another_workers_scan_cursor
@pytest.mark.asyncio
async def test_failed_apply_preserves_another_workers_scan_cursor(
    tracker: ArXivChangeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared: dict[str, Any] = {}

    def get_shared(_tracker: ArXivChangeTracker) -> dict[str, Any] | None:
        return copy.deepcopy(shared) if shared else None

    def set_shared(active: ArXivChangeTracker) -> None:
        shared.clear()
        shared.update(copy.deepcopy(active.state))

    monkeypatch.setattr(ArXivChangeTracker, "_redis_get_state", get_shared)
    monkeypatch.setattr(ArXivChangeTracker, "_redis_set_state", set_shared)
    other_worker = ArXivChangeTracker()

    first = tracker.detect_changes(
        [_paper(f"a{i}") for i in range(12)],
        ORG,
        max_changes=MAX_APPLIED_CHANGES_PER_SCAN,
        scan_truncated=True,
    )
    assert shared["__scan_cursors__"][ORG] == 10
    other_worker.detect_changes(
        [_paper(f"b{i}") for i in range(12)],
        ORG,
        max_changes=MAX_APPLIED_CHANGES_PER_SCAN,
        scan_truncated=True,
    )
    assert shared["__scan_cursors__"][ORG] == 8

    @asynccontextmanager
    async def fake_session() -> AsyncIterator[MagicMock]:
        yield MagicMock()

    monkeypatch.setattr(tracker_module, "get_async_session", fake_session)
    monkeypatch.setattr(tracker, "_fetch_paper_details", AsyncMock(return_value=None))
    summary = await tracker.apply_changes(first, ORG, update_kg=False)

    assert summary["errors"] == MAX_APPLIED_CHANGES_PER_SCAN
    assert shared["__scan_cursors__"][ORG] == 8
    assert "b10" in shared["__orgs__"][ORG]
    assert "a0" not in shared["__orgs__"][ORG]

    # Manual paper tracking and cleanup must also merge against the latest
    # shared state instead of restoring this worker's older cursor snapshot.
    tracker.state = {}
    tracker.record_paper_state(_paper("manual"), ORG)
    assert shared["__scan_cursors__"][ORG] == 8
    assert "b10" in shared["__orgs__"][ORG]
    shared["__orgs__"][ORG]["manual"]["last_seen"] = (
        datetime.now(timezone.utc) - timedelta(days=100)
    ).isoformat()
    tracker.state = {}
    assert await tracker.cleanup_old_state(ORG, days=90) == 1
    assert shared["__scan_cursors__"][ORG] == 8
    assert "b10" in shared["__orgs__"][ORG]
    assert "manual" not in shared["__orgs__"][ORG]
