"""GOO-289: every user-reachable expensive arXiv route shares the org budget.

#1661 metered ``/ingest`` and ``/create-dataset``; the sibling routers that
also search arXiv, download/parse PDFs or call the entity-extraction LLM were
still unmetered, so the aggregate budget could be bypassed by switching path.
"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from src.api.arxiv import (
    arxiv_bulk_router,
    arxiv_change_router,
    arxiv_extraction,
    arxiv_extraction_router,
    arxiv_kg_router,
    arxiv_llm_bulk_router,
    arxiv_local,
    arxiv_local_router,
    arxiv_papers_router,
    arxiv_router,
)
from src.api.arxiv import papers as arxiv_papers
from src.core.dependencies import get_current_user, require_platform_operator
from src.models.user import User
from src.services import expensive_work_admission
from src.services.expensive_work_admission import require_expensive_work_admission

USER_ROUTERS = [
    arxiv_router,
    arxiv_kg_router,
    arxiv_change_router,
    arxiv_extraction_router,
    arxiv_papers_router,
]
# Operator-only routers: no tenant user can reach them, so they sit outside the
# shared org budget. arxiv_local reads the ingestion download cache that every
# org writes to (/app/data/arxiv); exposing it to tenants leaked which papers
# other orgs ingested plus server paths (audit 2026-11 F4).
OPERATOR_ROUTERS = [arxiv_bulk_router, arxiv_llm_bulk_router, arxiv_local_router]
EXPENSIVE = {
    "/api/v1/arxiv/search",  # in-handler admission before upstream search
    "/api/v1/arxiv/papers/metadata",  # lazy admission on upstream miss
    "/api/v1/arxiv/papers/pdf",  # lazy admission on upstream miss
    "/api/v1/arxiv/papers/sync",
    "/api/v1/arxiv/papers/recent",
    "/api/v1/arxiv/ingest",  # in-handler admission (#1661)
    "/api/v1/arxiv/create-dataset",  # in-handler admission (#1661)
    "/api/v1/arxiv/download/{paper_id}",  # external PDF download (<=50 MiB)
    "/api/v1/arxiv/statistics",  # arXiv search, max_results=1000
    "/bulk-ingest",
    "/extract-features",
    "/bulk-extract",
    "/track-categories",
    "/track-all",
    "/force-sync",
}
CHEAP = {
    "/api/v1/arxiv/categories",  # static
    "/history",
    "/stats",
    "/cleanup",
    "/extracted-features",
}
LAZY_ADMISSION = {"/api/v1/arxiv/papers/metadata", "/api/v1/arxiv/papers/pdf"}
IN_HANDLER = {
    "/api/v1/arxiv/search",
    "/api/v1/arxiv/ingest",
    "/api/v1/arxiv/create-dataset",
} | LAZY_ADMISSION


def _routes(router: Any) -> list[APIRoute]:
    return [r for r in router.routes if isinstance(r, APIRoute)]


def test_route_inventory_is_exhaustive() -> None:
    """A new user-reachable arXiv route must be classified, not silently free."""
    paths = {r.path for router in USER_ROUTERS for r in _routes(router)}
    assert paths == EXPENSIVE | CHEAP


def test_bulk_routers_are_platform_operator_only() -> None:
    # Exempt from the org budget only because no tenant user can reach them.
    for router in OPERATOR_ROUTERS:
        names = {d.dependency.__name__ for d in router.dependencies}
        assert "require_platform_operator" in names


@pytest.mark.parametrize("path", sorted(EXPENSIVE - IN_HANDLER))
def test_expensive_arxiv_route_requires_shared_admission(path: str) -> None:
    route = next(
        r for router in USER_ROUTERS for r in _routes(router) if r.path == path
    )
    assert getattr(route.endpoint, "expensive_work_admission", False)


@pytest.mark.parametrize("path", sorted(LAZY_ADMISSION))
def test_cached_paper_routes_install_lazy_admission(path: str) -> None:
    route = next(r for r in _routes(arxiv_papers_router) if r.path == path)
    assert any(
        dependency.call is arxiv_papers.paper_admission
        for dependency in route.dependant.dependencies
    )


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(arxiv_change_router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid4(), organization_id=uuid4(), organization=None
    )
    return TestClient(app)


def test_invalid_request_does_not_consume_budget() -> None:
    """Codex P2: validation (422) must run before the budget is debited."""
    admit = AsyncMock(return_value=True)
    with patch.object(expensive_work_admission, "admit_expensive_work", admit):
        response = _client().get("/track-all", params={"days_back": 0})
    assert response.status_code == 422
    admit.assert_not_awaited()


def test_valid_request_is_metered_and_denied_with_429() -> None:
    admit = AsyncMock(return_value=False)
    with patch.object(expensive_work_admission, "admit_expensive_work", admit):
        response = _client().get("/track-all", params={"days_back": 1})
    assert response.status_code == 429
    admit.assert_awaited_once()


@pytest.mark.asyncio
async def test_admission_denied_is_429(monkeypatch: pytest.MonkeyPatch) -> None:
    async def deny(**_: Any) -> bool:
        return False

    monkeypatch.setattr(expensive_work_admission, "admit_expensive_work", deny)
    user = cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))
    with pytest.raises(HTTPException) as exc:
        await require_expensive_work_admission(user)
    assert exc.value.status_code == 429


@pytest.mark.asyncio
async def test_admission_requires_verified_org(monkeypatch: pytest.MonkeyPatch) -> None:
    async def allow(**_: Any) -> bool:
        return True

    monkeypatch.setattr(expensive_work_admission, "admit_expensive_work", allow)
    user = cast(User, SimpleNamespace(id=uuid4(), organization_id=None))
    with pytest.raises(HTTPException) as exc:
        await require_expensive_work_admission(user)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_admission_passes_org_key(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[Any, Any]] = []

    async def allow(*, user_id: Any, organization_id: Any) -> bool:
        seen.append((user_id, organization_id))
        return True

    monkeypatch.setattr(expensive_work_admission, "admit_expensive_work", allow)
    user = cast(User, SimpleNamespace(id=uuid4(), organization_id=uuid4()))
    assert await require_expensive_work_admission(user) is user
    assert seen == [(user.id, user.organization_id)]


def test_bulk_extraction_processes_papers_with_one_admission() -> None:
    """Internal extraction must reuse the outer request's admission."""
    app = FastAPI()
    app.include_router(arxiv_extraction_router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid4(), organization_id=uuid4(), organization=None
    )
    admit = AsyncMock(return_value=True)
    service = AsyncMock()
    service.__aenter__.return_value = service
    service.search_papers.return_value = [{"id": "2401.00001", "abstract": ""}]
    options = {
        "extract_entities": False,
        "extract_topics": False,
        "extract_citations": False,
        "extract_keyphrases": False,
        "extract_summaries": False,
        "update_knowledge_graph": False,
    }
    with (
        patch.object(expensive_work_admission, "admit_expensive_work", admit),
        patch.object(arxiv_extraction, "ArXivIngestionService", return_value=service),
    ):
        response = TestClient(app).post(
            "/bulk-extract", json={"extraction_options": options}
        )
    assert response.status_code == 200, response.text
    assert response.json()["papers_processed"] == 1
    admit.assert_awaited_once()


def test_local_batch_processes_papers_with_one_admission(tmp_path: Path) -> None:
    """Exercise the real nested extractor instead of mocking the broken call."""
    (tmp_path / "2401.00001.pdf").write_bytes(b"local fixture")
    app = FastAPI()
    app.include_router(arxiv_local_router)
    operator = SimpleNamespace(id=uuid4(), organization_id=uuid4(), organization=None)
    app.dependency_overrides[get_current_user] = lambda: operator
    app.dependency_overrides[require_platform_operator] = lambda: operator
    admit = AsyncMock(return_value=True)
    options = {
        "extract_entities": False,
        "extract_topics": False,
        "extract_keyphrases": False,
        "extract_summaries": False,
        "process_full_content": False,
        "update_knowledge_graph": False,
    }
    with (
        patch.object(expensive_work_admission, "admit_expensive_work", admit),
        patch.object(arxiv_local, "ARXIV_DATA_PATH", tmp_path),
    ):
        response = TestClient(app).post(
            "/process-batch", json={"extraction_options": options}
        )
    assert response.status_code == 200, response.text
    assert response.json()["processed"] == 1
    admit.assert_awaited_once()


@pytest.mark.parametrize("path", ["/bulk-extract", "/process-batch"])
def test_denied_batch_starts_no_search_or_local_extraction(path: str) -> None:
    app = FastAPI()
    app.include_router(arxiv_extraction_router)
    app.include_router(arxiv_local_router)
    operator = SimpleNamespace(id=uuid4(), organization_id=uuid4(), organization=None)
    app.dependency_overrides[get_current_user] = lambda: operator
    app.dependency_overrides[require_platform_operator] = lambda: operator
    admit = AsyncMock(return_value=False)
    with (
        patch.object(expensive_work_admission, "admit_expensive_work", admit),
        patch.object(arxiv_extraction, "ArXivIngestionService") as service,
        patch.object(arxiv_local, "ARXIV_DATA_PATH") as data_path,
    ):
        response = TestClient(app).post(path, json={})
    assert response.status_code == 429
    admit.assert_awaited_once()
    service.assert_not_called()
    data_path.glob.assert_not_called()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/local-papers"),
        ("get", "/local-stats"),
        ("post", "/extract-local-features"),
        ("post", "/process-batch"),
    ],
)
def test_tenant_user_cannot_reach_local_arxiv_cache(method: str, path: str) -> None:
    """Audit 2026-11 F4: the shared download cache is operator-only."""
    app = FastAPI()
    app.include_router(arxiv_local_router)
    tenant = SimpleNamespace(
        id=uuid4(), organization_id=uuid4(), organization=None, email="t@x.io"
    )
    app.dependency_overrides[get_current_user] = lambda: tenant
    admit = AsyncMock(return_value=True)
    # A random tenant UUID is never in PLATFORM_OPERATOR_USER_IDS.
    with patch.object(expensive_work_admission, "admit_expensive_work", admit):
        response = getattr(TestClient(app), method)(
            path, **({"json": {}} if method == "post" else {})
        )
    assert response.status_code == 403
    admit.assert_not_awaited()


def _download_client() -> TestClient:
    app = FastAPI()
    app.include_router(arxiv_router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid4(), organization_id=uuid4(), organization=None
    )
    return TestClient(app)


@pytest.mark.parametrize(
    "bad_id", ["not-an-id", "2401.00001%3Fx=1", "2401..0001", "1234", "%202401.00001"]
)
def test_download_rejects_malformed_paper_id_before_budget(bad_id: str) -> None:
    """Audit 2026-11 F4b: validate the id before it reaches the shared cache
    path / arxiv.org URL, and (house rule) before the org budget is debited."""
    from src.api.arxiv import core as arxiv_core

    admit = AsyncMock(return_value=True)
    with (
        patch.object(expensive_work_admission, "admit_expensive_work", admit),
        patch.object(arxiv_core, "ArXivIngestionService") as service,
    ):
        response = _download_client().get(f"/api/v1/arxiv/download/{bad_id}")
    assert response.status_code == 422
    admit.assert_not_awaited()
    service.assert_not_called()


@pytest.mark.parametrize("good_id", ["2401.00001", "1706.03762v5", "arXiv:2401.00001"])
def test_download_accepts_valid_paper_id(good_id: str) -> None:
    from src.api.arxiv import core as arxiv_core

    admit = AsyncMock(return_value=True)
    service = AsyncMock()
    service.__aenter__.return_value = service
    service.download_paper_pdf.return_value = None
    with (
        patch.object(expensive_work_admission, "admit_expensive_work", admit),
        patch.object(arxiv_core, "ArXivIngestionService", return_value=service),
    ):
        response = _download_client().get(f"/api/v1/arxiv/download/{good_id}")
    assert response.status_code != 422, response.text
    service.download_paper_pdf.assert_awaited_once_with(good_id)
