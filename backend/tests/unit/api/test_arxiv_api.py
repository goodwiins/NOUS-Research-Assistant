"""Unit tests for the protected ArXiv API surface."""

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.core.dependencies import get_current_user
from src.core.rate_limit import InMemoryRateLimiter
from src.services.arxiv.arxiv_service import (
    ArxivRateGated,
    ArxivSearchBudgetExceeded,
    ArxivSearchIncomplete,
    IngestionError,
)


def test_arxiv_search_requires_auth_before_spending_upstream_quota(test_client) -> None:
    admit = AsyncMock(return_value=True)
    with (
        patch("src.api.arxiv.core.admit_expensive_work", admit),
        patch("src.api.arxiv.core.ArXivIngestionService") as mock_service_cls,
    ):
        response = test_client.post(
            "/api/v1/arxiv/search",
            json={"query": "transformer interpretability", "max_results": 5},
            headers={"Authorization": ""},
        )

    assert response.status_code == 401
    admit.assert_not_awaited()
    mock_service_cls.assert_not_called()


def test_authenticated_arxiv_search_returns_papers(test_app, test_client) -> None:
    """An authenticated caller can still search arXiv."""
    paper = {
        "id": "1706.03762",
        "title": "Attention Is All You Need",
        "authors": ["Ashish Vaswani"],
        "abstract": "Transformer architecture paper.",
        "published": "2017-06-12T00:00:00Z",
        "updated": "2017-06-12T00:00:00Z",
        "categories": ["cs.CL", "cs.LG"],
        "primary_category": "cs.CL",
        "comment": None,
        "journal_ref": None,
        "links": {
            "pdf": "https://arxiv.org/pdf/1706.03762",
            "doi": None,
        },
    }

    organization_id = uuid.uuid4()
    user_id = uuid.uuid4()
    test_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=user_id, organization_id=organization_id, organization=None
    )
    admit = AsyncMock(return_value=True)
    try:
        with (
            patch("src.api.arxiv.core.admit_expensive_work", admit),
            patch("src.api.arxiv.core.ArXivIngestionService") as mock_service_cls,
        ):
            mock_service = AsyncMock()
            mock_service.search_papers = AsyncMock(return_value=[paper])
            mock_service_cls.return_value.__aenter__.return_value = mock_service
            mock_service_cls.return_value.__aexit__.return_value = None

            response = test_client.post(
                "/api/v1/arxiv/search",
                json={"query": "transformer interpretability", "max_results": 5},
            )
    finally:
        test_app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    assert body[0]["id"] == "1706.03762"
    assert body[0]["title"] == "Attention Is All You Need"
    admit.assert_awaited_once_with(user_id=user_id, organization_id=organization_id)
    mock_service.search_papers.assert_awaited_once()
    assert mock_service.search_papers.await_args.kwargs["max_pages"] == 10
    assert mock_service.search_papers.await_args.kwargs["max_gate_wait_s"] == 5.0


def test_arxiv_search_without_organization_does_not_consume_budget(
    test_app, test_client
) -> None:
    test_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid.uuid4(), organization_id=None, organization=None
    )
    admit = AsyncMock(return_value=True)
    try:
        with (
            patch("src.api.arxiv.core.admit_expensive_work", admit),
            patch("src.api.arxiv.core.ArXivIngestionService") as service_cls,
        ):
            response = test_client.post(
                "/api/v1/arxiv/search", json={"query": "all:AI"}
            )
    finally:
        test_app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 403
    admit.assert_not_awaited()
    service_cls.assert_not_called()


def test_arxiv_search_rejected_before_upstream_fetch(test_app, test_client) -> None:
    test_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid.uuid4(), organization_id=uuid.uuid4(), organization=None
    )
    admit = AsyncMock(return_value=False)
    try:
        with (
            patch("src.api.arxiv.core.admit_expensive_work", admit),
            patch("src.api.arxiv.core.ArXivIngestionService") as service_cls,
        ):
            response = test_client.post(
                "/api/v1/arxiv/search", json={"query": "all:AI"}
            )
    finally:
        test_app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    admit.assert_awaited_once()
    service_cls.assert_not_called()


def test_arxiv_search_deadline_covers_admission(test_app, test_client) -> None:
    test_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid.uuid4(), organization_id=uuid.uuid4(), organization=None
    )
    admission_cancelled = False

    async def hang_admission(**_kwargs):
        nonlocal admission_cancelled
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            admission_cancelled = True
            raise

    try:
        with (
            patch(
                "src.api.arxiv.core.admit_expensive_work", side_effect=hang_admission
            ),
            patch("src.api.arxiv.core.ARXIV_REST_SEARCH_DEADLINE_SECONDS", 0.2),
            patch("src.api.arxiv.core.ArXivIngestionService") as service_cls,
        ):
            response = test_client.post(
                "/api/v1/arxiv/search", json={"query": "all:AI"}
            )
    finally:
        test_app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 504
    assert admission_cancelled
    service_cls.assert_not_called()


def test_arxiv_search_gate_over_budget_returns_retry(test_app, test_client) -> None:
    test_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid.uuid4(), organization_id=uuid.uuid4(), organization=None
    )
    try:
        with (
            patch(
                "src.api.arxiv.core.admit_expensive_work", AsyncMock(return_value=True)
            ),
            patch("src.api.arxiv.core.ArXivIngestionService") as service_cls,
        ):
            service_cls.return_value.__aenter__.return_value.search_papers = AsyncMock(
                side_effect=ArxivRateGated(5.0)
            )
            response = test_client.post(
                "/api/v1/arxiv/search", json={"query": "all:AI"}
            )
    finally:
        test_app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "5"


def test_arxiv_search_page_cap_returns_narrow_query_error(
    test_app, test_client
) -> None:
    test_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid.uuid4(), organization_id=uuid.uuid4(), organization=None
    )
    try:
        with (
            patch(
                "src.api.arxiv.core.admit_expensive_work", AsyncMock(return_value=True)
            ),
            patch("src.api.arxiv.core.ArXivIngestionService") as service_cls,
        ):
            service_cls.return_value.__aenter__.return_value.search_papers = AsyncMock(
                side_effect=ArxivSearchBudgetExceeded()
            )
            response = test_client.post(
                "/api/v1/arxiv/search", json={"query": "all:AI"}
            )
    finally:
        test_app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 422


def test_arxiv_search_incomplete_feed_returns_retry(test_app, test_client) -> None:
    test_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid.uuid4(), organization_id=uuid.uuid4(), organization=None
    )
    try:
        with (
            patch(
                "src.api.arxiv.core.admit_expensive_work", AsyncMock(return_value=True)
            ),
            patch("src.api.arxiv.core.ArXivIngestionService") as service_cls,
        ):
            service_cls.return_value.__aenter__.return_value.search_papers = AsyncMock(
                side_effect=ArxivSearchIncomplete()
            )
            response = test_client.post(
                "/api/v1/arxiv/search", json={"query": "all:AI"}
            )
    finally:
        test_app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"


def test_arxiv_search_total_deadline_cancels_fetch(test_app, test_client) -> None:
    test_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid.uuid4(), organization_id=uuid.uuid4(), organization=None
    )
    fetch_cancelled = False

    async def hang_search(**_kwargs):
        nonlocal fetch_cancelled
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            fetch_cancelled = True
            raise

    try:
        with (
            patch(
                "src.api.arxiv.core.admit_expensive_work", AsyncMock(return_value=True)
            ),
            patch("src.api.arxiv.core.ARXIV_REST_SEARCH_DEADLINE_SECONDS", 0.2),
            patch("src.api.arxiv.core.ArXivIngestionService") as service_cls,
        ):
            service_cls.return_value.__aenter__.return_value.search_papers = AsyncMock(
                side_effect=hang_search
            )
            response = test_client.post(
                "/api/v1/arxiv/search", json={"query": "all:AI"}
            )
    finally:
        test_app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 504
    assert fetch_cancelled


def test_tracking_surfaces_upstream_rate_limits_as_service_unavailable(
    test_app, test_client
) -> None:
    """Category scans should return a controlled error when arXiv rate limits us."""
    # get_current_user returns a User object with an organization; tracking now
    # resolves the org from it (and 403s if absent), so the override must carry
    # an organization_id — not a bare dict.
    test_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id="user-1", organization_id=str(uuid.uuid4()), organization=None
    )

    try:
        # GOO-289: an admitted scan also consumes the shared organization slot.
        with (
            patch(
                "src.services.expensive_work_admission.admit_expensive_work",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "src.api.arxiv.arxiv_change_tracking.change_tracker.track_category_changes",
                new=AsyncMock(
                    side_effect=IngestionError("ArXiv rate limit reached after retries")
                ),
            ),
        ):
            response = test_client.post(
                "/api/v1/arxiv/tracking/track-categories",
                json={
                    "categories": ["cs.AI", "cs.LG"],
                    "days_back": 1,
                    "update_database": True,
                },
            )
    finally:
        test_app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 503
    assert (
        response.json()["error"]["message"]
        == "ArXiv is temporarily rate limiting category scans. Retry in about a minute or scan fewer categories."
    )


def test_tracking_user_budget_rejects_before_upstream_work(
    test_app, test_client
) -> None:
    test_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id="tracking-budget-user", organization_id=str(uuid.uuid4()), organization=None
    )
    try:
        with (
            patch(
                "src.services.expensive_work_admission.admit_expensive_work",
                new=AsyncMock(return_value=True),
            ) as shared_admission,
            patch(
                "src.api.arxiv.arxiv_change_tracking._tracking_user_limiter",
                new=InMemoryRateLimiter(max_attempts=2, window_minutes=1),
            ),
            patch(
                "src.api.arxiv.arxiv_change_tracking.track_arxiv_changes",
                new=AsyncMock(return_value={}),
            ) as track_all,
            patch(
                "src.api.arxiv.arxiv_change_tracking.change_tracker.track_category_changes",
                new=AsyncMock(return_value={}),
            ) as track_categories,
        ):
            first = test_client.get("/api/v1/arxiv/tracking/track-all")
            second = test_client.post(
                "/api/v1/arxiv/tracking/track-categories",
                json={"categories": ["cs.AI"]},
            )
            denied = test_client.post(
                "/api/v1/arxiv/tracking/track-categories",
                json={"categories": ["cs.AI"]},
            )
    finally:
        test_app.dependency_overrides.pop(get_current_user, None)

    assert [first.status_code, second.status_code, denied.status_code] == [
        200,
        200,
        429,
    ]
    track_all.assert_awaited_once()
    track_categories.assert_awaited_once()
    assert shared_admission.await_count == 2


def test_invalid_tracking_request_consumes_neither_budget(
    test_app, test_client
) -> None:
    test_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id="invalid-tracking-user",
        organization_id=str(uuid.uuid4()),
        organization=None,
    )
    user_limiter = MagicMock(is_allowed=AsyncMock(return_value=True))
    shared_admission = AsyncMock(return_value=True)
    try:
        with (
            patch(
                "src.api.arxiv.arxiv_change_tracking._tracking_user_limiter",
                user_limiter,
            ),
            patch(
                "src.services.expensive_work_admission.admit_expensive_work",
                shared_admission,
            ),
        ):
            response = test_client.post(
                "/api/v1/arxiv/tracking/track-categories",
                json={"categories": []},
            )
    finally:
        test_app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 422
    user_limiter.is_allowed.assert_not_awaited()
    shared_admission.assert_not_awaited()
