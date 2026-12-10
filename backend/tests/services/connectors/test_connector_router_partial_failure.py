"""Regression: a failing connector is surfaced, not silently swallowed.

The /connectors/search endpoint ran every connector with
asyncio.gather(return_exceptions=True) and `continue`d past any that raised
with no log and no signal — a failed connector (auth/upstream error) was
indistinguishable from "searched and found nothing". The endpoint now logs each
failure and returns the failed connector names in `failed_connectors`.
"""

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from src.api.connectors.router import SearchRequest, search_connectors
from src.services.connectors import connector_registry
from src.services.connectors.base import (
    ConnectorCapability,
    ConnectorDomain,
    ConnectorInfo,
    ConnectorResult,
    ExternalDBConnector,
)


def _info(name: str) -> ConnectorInfo:
    return ConnectorInfo(
        name=name,
        display_name=name,
        description="test",
        domains=[ConnectorDomain.GENERAL],
        capabilities=[ConnectorCapability.SEARCH],
        base_url="https://example.com",
    )


class _GoodConn(ExternalDBConnector):
    @property
    def info(self) -> ConnectorInfo:
        return _info("good_conn")

    async def search(
        self,
        query: str,
        max_results: int = 10,
        filters: Optional[Dict[str, Any]] = None,
    ) -> List[ConnectorResult]:
        del filters, max_results
        return [
            ConnectorResult(
                id="g-1", title=query, source="good_conn", url="https://example.com"
            )
        ]


class _BadConn(ExternalDBConnector):
    @property
    def info(self) -> ConnectorInfo:
        return _info("bad_conn")

    async def search(
        self,
        query: str,
        max_results: int = 10,
        filters: Optional[Dict[str, Any]] = None,
    ) -> List[ConnectorResult]:
        raise RuntimeError("upstream 503")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_failed_connector_reported_not_swallowed() -> None:
    connector_registry.register(_GoodConn())
    connector_registry.register(_BadConn())
    try:
        resp = await search_connectors.__wrapped__(
            SearchRequest(query="hello", connectors=["good_conn", "bad_conn"])
        )
    finally:
        connector_registry._connectors.pop("good_conn", None)
        connector_registry._connectors.pop("bad_conn", None)

    # The failure is visible, not hidden as an empty result set.
    assert "bad_conn" in resp.failed_connectors
    assert "good_conn" not in resp.failed_connectors
    # Both were attempted; only the good one contributed results.
    assert {"good_conn", "bad_conn"} <= set(resp.connectors_searched)
    assert resp.total_results == 1
    assert all(r.source != "bad_conn" for r in resp.results)


@pytest.mark.unit
def test_connector_name_list_has_request_bound() -> None:
    with pytest.raises(ValidationError):
        SearchRequest(query="hello", connectors=["pubmed"] * 13)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_implicit_all_selection_has_total_work_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = _GoodConn()
    search = AsyncMock(return_value=[])
    connector.search = search  # type: ignore[method-assign]
    monkeypatch.setattr(connector_registry, "list_available", lambda: [connector] * 13)

    with pytest.raises(HTTPException) as exc:
        await search_connectors.__wrapped__(SearchRequest(query="hello"))

    assert exc.value.status_code == 503
    search.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_duplicate_names_dispatch_once_and_output_is_capped() -> None:
    connector = _GoodConn()
    connector_registry.register(connector)
    calls = 0

    async def search_many(*_args: Any, **_kwargs: Any) -> List[ConnectorResult]:
        nonlocal calls
        calls += 1
        return [
            ConnectorResult(
                id=str(i), title="item", source="good_conn", url="https://example.com"
            )
            for i in range(150)
        ]

    connector.search = search_many  # type: ignore[method-assign]
    try:
        response = await search_connectors.__wrapped__(
            SearchRequest(query="hello", connectors=["good_conn"] * 12)
        )
    finally:
        connector_registry._connectors.pop("good_conn", None)

    assert calls == 1
    assert response.connectors_searched == ["good_conn"]
    assert response.total_results == 100


@pytest.mark.unit
@pytest.mark.asyncio
async def test_implicit_search_limits_concurrent_connectors() -> None:
    active = 0
    peak = 0
    started = asyncio.Event()
    release = asyncio.Event()
    connectors = []

    class NamedConn(_GoodConn):
        def __init__(self, name: str) -> None:
            self.name = name

        @property
        def info(self) -> ConnectorInfo:
            return _info(self.name)

    for index in range(5):
        name = f"budget_conn_{index}"
        connector = NamedConn(name)

        async def search(*_args: Any, **_kwargs: Any) -> List[ConnectorResult]:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == 3:
                started.set()
            try:
                await release.wait()
                return []
            finally:
                active -= 1

        connector.search = search  # type: ignore[method-assign]
        connector_registry.register(connector)
        connectors.append(name)

    try:
        task = asyncio.create_task(
            search_connectors.__wrapped__(
                SearchRequest(query="hello", connectors=connectors)
            )
        )
        await asyncio.wait_for(started.wait(), timeout=1)
        assert peak == 3
        release.set()
        response = await task
    finally:
        release.set()
        for name in connectors:
            connector_registry._connectors.pop(name, None)

    assert response.connectors_searched == connectors
    assert peak == 3


@pytest.mark.unit
@pytest.mark.asyncio
async def test_search_requires_shared_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admission = AsyncMock(side_effect=RuntimeError("denied"))
    monkeypatch.setattr(
        "src.services.expensive_work_admission.require_expensive_work_admission",
        admission,
    )
    with pytest.raises(RuntimeError, match="denied"):
        await search_connectors(
            SearchRequest(query="hello", connectors=["pubmed"]),
            _expensive_work_user=SimpleNamespace(id="user", organization_id="org"),
        )
    admission.assert_awaited_once()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_search_deadline_cancels_outbound_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = _GoodConn()
    canceled = asyncio.Event()

    async def search_slow(*_args: Any, **_kwargs: Any) -> List[ConnectorResult]:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            canceled.set()
            raise
        return []

    connector.search = search_slow  # type: ignore[method-assign]
    connector_registry.register(connector)
    monkeypatch.setattr("src.api.connectors.router.SEARCH_DEADLINE_SECONDS", 0.01)
    try:
        with pytest.raises(HTTPException) as exc:
            await search_connectors.__wrapped__(
                SearchRequest(query="hello", connectors=["good_conn"])
            )
    finally:
        connector_registry._connectors.pop("good_conn", None)

    assert exc.value.status_code == 503
    assert canceled.is_set()
