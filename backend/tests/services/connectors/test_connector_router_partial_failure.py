"""Regression: a failing connector is surfaced, not silently swallowed.

The /connectors/search endpoint ran every connector with
asyncio.gather(return_exceptions=True) and `continue`d past any that raised
with no log and no signal — a failed connector (auth/upstream error) was
indistinguishable from "searched and found nothing". The endpoint now logs each
failure and returns the failed connector names in `failed_connectors`.
"""

import asyncio
import gc
import threading
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, cast
from unittest.mock import AsyncMock, MagicMock
from weakref import ref

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.api.connectors.router import (
    MAX_AGGREGATE_RESULT_BYTES,
    SearchRequest,
    SearchResponse,
    _bounded_result,
    _shared_connector_slots,
    fetch_record,
    router,
    search_connectors,
)
from src.core.dependencies import get_current_user
from src.models.user import User
from src.services.connectors import connector_registry
from src.services.connectors.base import (
    ConnectorCapability,
    ConnectorDomain,
    ConnectorInfo,
    ConnectorResult,
    ExternalDBConnector,
)
from src.services.connectors.bioservices_bridge import BioServicesBridgeConnector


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


_USER = cast(User, SimpleNamespace(id="user", organization_id="org"))


def _request(query: str, connectors: list[str] | None = None) -> SearchRequest:
    """Exercise Pydantic defaults and validation without its MyPy plugin shim."""
    return SearchRequest.model_validate({"query": query, "connectors": connectors})


@pytest.mark.unit
# Mutation verified: replacing WeakKeyDictionary at
# backend/src/api/connectors/router.py:50 with a strong dict makes this test
# fail because the closed loop remains reachable. Restored: passes.
# Run: pytest -q tests/services/connectors/test_connector_router_partial_failure.py::test_shared_slots_do_not_retain_closed_event_loops
def test_shared_slots_do_not_retain_closed_event_loops() -> None:
    """A contended semaphore binds its loop; the pool must not leak that loop."""
    loop_ref = None

    async def contend() -> None:
        nonlocal loop_ref
        loop_ref = ref(asyncio.get_running_loop())
        slots = _shared_connector_slots()
        for _ in range(3):
            await slots.acquire()
        waiter = asyncio.create_task(slots.acquire())
        await asyncio.sleep(0)
        assert not waiter.done()
        slots.release()
        await waiter
        for _ in range(3):
            slots.release()

    asyncio.run(contend())
    gc.collect()
    assert loop_ref is not None
    assert loop_ref() is None


@pytest.fixture(autouse=True)
def _admission(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    admission = AsyncMock()
    monkeypatch.setattr(
        "src.api.connectors.router.require_expensive_work_admission", admission
    )
    return admission


async def _search(body: SearchRequest) -> SearchResponse:
    return cast(SearchResponse, await search_connectors(body, current_user=_USER))


@pytest.mark.unit
@pytest.mark.asyncio
async def test_failed_connector_reported_not_swallowed() -> None:
    connector_registry.register(_GoodConn())
    connector_registry.register(_BadConn())
    try:
        resp = await _search(
            _request(query="hello", connectors=["good_conn", "bad_conn"])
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
def test_request_model_preserves_public_name_and_domain_shape() -> None:
    long_name = "x" * 65
    assert (
        _request(query="hello", connectors=["pubmed"] * 13).connectors
        == ["pubmed"] * 13
    )
    assert _request(query="hello", connectors=[long_name]).connectors == [long_name]
    assert (
        SearchRequest.model_validate({"query": "hello", "domain": long_name}).domain
        == long_name
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_repeated_names_over_twelve_dispatch_once(
    _admission: AsyncMock,
) -> None:
    connector = _GoodConn()
    search = AsyncMock(return_value=[])
    connector.search = search  # type: ignore[method-assign]
    connector_registry.register(connector)
    try:
        response = await _search(_request(query="hello", connectors=["good_conn"] * 13))
    finally:
        connector_registry._connectors.pop("good_conn", None)

    assert response.connectors_searched == ["good_conn"]
    search.assert_awaited_once()
    _admission.assert_awaited_once_with(_USER)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_thirteen_distinct_names_reject_before_admission(
    _admission: AsyncMock,
) -> None:
    names = [f"bounded_conn_{index}" for index in range(13)]
    searches: list[AsyncMock] = []
    for name in names:
        search = AsyncMock(return_value=[])
        connector_registry.register(
            cast(
                ExternalDBConnector,
                SimpleNamespace(
                    info=_info(name), is_available=lambda: True, search=search
                ),
            )
        )
        searches.append(search)
    try:
        with pytest.raises(HTTPException) as error:
            await _search(_request(query="hello", connectors=names))
    finally:
        for name in names:
            connector_registry._connectors.pop(name, None)

    assert error.value.status_code == 422
    assert error.value.detail == "Too many distinct connectors requested"
    _admission.assert_not_awaited()
    assert all(search.await_count == 0 for search in searches)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_unknown_connector_error_does_not_reflect_name() -> None:
    with pytest.raises(HTTPException) as error:
        await _search(_request(query="hello", connectors=["x" * 65]))
    assert error.value.status_code == 404
    assert error.value.detail == "Connector not found"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_implicit_all_selection_has_total_work_bound(
    monkeypatch: pytest.MonkeyPatch, _admission: AsyncMock
) -> None:
    connector = _GoodConn()
    search = AsyncMock(return_value=[])
    connector.search = search  # type: ignore[method-assign]
    monkeypatch.setattr(connector_registry, "list_available", lambda: [connector] * 13)

    with pytest.raises(HTTPException) as exc:
        await _search(_request(query="hello"))

    assert exc.value.status_code == 503
    search.assert_not_awaited()
    _admission.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_invalid_or_unavailable_search_does_not_debit_shared_quota(
    monkeypatch: pytest.MonkeyPatch, _admission: AsyncMock
) -> None:
    with pytest.raises(HTTPException) as unknown:
        await _search(_request(query="hello", connectors=["missing-connector"]))
    assert unknown.value.status_code == 404
    _admission.assert_not_awaited()

    connector = _GoodConn()
    monkeypatch.setattr(connector, "is_available", lambda: False)
    connector_registry.register(connector)
    try:
        with pytest.raises(HTTPException) as unavailable:
            await _search(_request(query="hello", connectors=["good_conn"]))
    finally:
        connector_registry._connectors.pop("good_conn", None)
    assert unavailable.value.status_code == 503
    _admission.assert_not_awaited()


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
        response = await _search(_request(query="hello", connectors=["good_conn"] * 12))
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
            _search(_request(query="hello", connectors=connectors))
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
# Mutation verified: raising MAX_CONCURRENT_SEARCHES from 3 to 5 at
# backend/src/api/connectors/router.py:33 makes this test fail (peak 5, not 3).
# Restored: passes.
# Run: pytest -q tests/services/connectors/test_connector_router_partial_failure.py::test_connector_slots_are_shared_across_requests
async def test_connector_slots_are_shared_across_requests() -> None:
    active = 0
    peak = 0
    started = asyncio.Event()
    release = asyncio.Event()
    names: list[str] = []

    for index in range(6):
        name = f"shared_conn_{index}"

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

        connector = cast(
            ExternalDBConnector,
            SimpleNamespace(info=_info(name), is_available=lambda: True, search=search),
        )
        connector_registry.register(connector)
        names.append(name)

    try:
        first = asyncio.create_task(
            _search(_request(query="hello", connectors=names[:3]))
        )
        second = asyncio.create_task(
            _search(_request(query="hello", connectors=names[3:]))
        )
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.sleep(0.01)
        assert peak == 3
        release.set()
        await asyncio.gather(first, second)
    finally:
        release.set()
        for name in names:
            connector_registry._connectors.pop(name, None)

    assert peak == 3


@pytest.mark.unit
@pytest.mark.asyncio
# Mutation verified: removing hold_slot_until_worker_finishes at
# backend/src/services/connectors/bioservices_bridge.py:137 makes this test
# fail (six workers start while the first three are still blocked).
# Restored: passes.
# Run: pytest -q tests/services/connectors/test_connector_router_partial_failure.py::test_cancelled_bioservices_workers_keep_shared_slots
async def test_cancelled_bioservices_workers_keep_shared_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation of to_thread awaits must not admit more outbound workers."""
    monkeypatch.setattr(
        "src.services.connectors.bioservices_bridge._bioservices_available",
        lambda: True,
    )
    connector = BioServicesBridgeConnector()
    original_connector = connector_registry.get("bioservices")
    release = threading.Event()
    lock = threading.Lock()
    entered = 0
    active = 0
    peak = 0

    def blocked_sync_search(*_args: Any) -> List[ConnectorResult]:
        nonlocal entered, active, peak
        with lock:
            entered += 1
            active += 1
            peak = max(peak, active)
        try:
            assert release.wait(timeout=3)
            return []
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(connector, "_sync_search", blocked_sync_search)
    connector_registry.register(connector)
    first: list[asyncio.Task[SearchResponse]] = []
    second: list[asyncio.Task[SearchResponse]] = []
    try:
        first = [
            asyncio.create_task(
                _search(_request(query="hello", connectors=["bioservices"]))
            )
            for _ in range(3)
        ]
        async with asyncio.timeout(1):
            while entered < 3:
                await asyncio.sleep(0.001)
        for task in first:
            task.cancel()
        await asyncio.gather(*first, return_exceptions=True)

        second = [
            asyncio.create_task(
                _search(_request(query="hello", connectors=["bioservices"]))
            )
            for _ in range(3)
        ]
        await asyncio.sleep(0.05)
        with lock:
            assert entered == 3
            assert active == 3

        release.set()
        await asyncio.wait_for(asyncio.gather(*second), timeout=2)
        with lock:
            assert entered == 6
            assert peak <= 3
    finally:
        release.set()
        await asyncio.gather(*first, *second, return_exceptions=True)
        if original_connector is None:
            connector_registry._connectors.pop("bioservices", None)
        else:
            connector_registry.register(original_connector)


@pytest.mark.unit
def test_long_record_id_and_url_round_trip_through_http_routes(
    _admission: AsyncMock,
) -> None:
    record_id = "r" * 600
    record_url = "https://example.com/" + "u" * 650
    record = ConnectorResult(
        id=record_id,
        title="Long but valid record",
        source="long_conn",
        url=record_url,
    )
    info = _info("long_conn")
    info.capabilities.append(ConnectorCapability.FETCH)
    search = AsyncMock(return_value=[record])
    fetch = AsyncMock(return_value=record)
    connector_registry.register(
        cast(
            ExternalDBConnector,
            SimpleNamespace(
                info=info,
                is_available=lambda: True,
                search=search,
                fetch_by_id=fetch,
            ),
        )
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: _USER
    try:
        with TestClient(app) as client:
            searched = client.post(
                "/api/v1/connectors/search",
                json={"query": "hello", "connectors": ["long_conn"]},
            )
            assert searched.status_code == 200
            row = searched.json()["results"][0]
            assert row["id"] == record_id
            assert row["url"] == record_url

            fetched = client.get(f"/api/v1/connectors/long_conn/{row['id']}")
            assert fetched.status_code == 200
            assert fetched.json()["id"] == record_id
            assert fetched.json()["url"] == record_url
    finally:
        connector_registry._connectors.pop("long_conn", None)

    search.assert_awaited_once()
    fetch.assert_awaited_once_with(record_id)
    assert _admission.await_count == 2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_search_and_fetch_project_untrusted_provider_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    info = _info("good_conn")
    info.capabilities.append(ConnectorCapability.FETCH)

    class _FetchConn(_GoodConn):
        @property
        def info(self) -> ConnectorInfo:
            return info

    connector = _FetchConn()
    huge = "X" * 1_000_000
    result = ConnectorResult(
        id=huge,
        title=huge,
        source="good_conn",
        url=huge,
        content=huge,
        authors=[huge] * 20,
        metadata={"raw": {"blob": huge}, "useful": "kept", "oversize": huge},
    )
    small = ConnectorResult(
        id="123",
        title="full record",
        source="good_conn",
        url="https://example.com/123",
        content="abstract " * 200,
        metadata={
            "abstract": "abstract " * 200,
            "quote": {"open": "1", "high": "2"},
            "useful": "kept",
            "raw": {"blob": "do not project"},
        },
    )
    monkeypatch.setattr(connector, "search", AsyncMock(return_value=[result, small]))
    monkeypatch.setattr(connector, "fetch_by_id", AsyncMock(return_value=result))
    connector_registry.register(connector)
    try:
        response = await _search(_request(query="hello", connectors=["good_conn"]))
        with pytest.raises(HTTPException) as oversized:
            await fetch_record("good_conn", "123", current_user=_USER)
        monkeypatch.setattr(connector, "fetch_by_id", AsyncMock(return_value=small))
        fetched = await fetch_record("good_conn", "123", current_user=_USER)
    finally:
        connector_registry._connectors.pop("good_conn", None)

    assert response.total_results == 1
    assert response.results[0].id == "123"
    assert response.results[0].metadata["useful"] == "kept"
    assert "raw" not in response.results[0].metadata
    assert len(response.model_dump_json().encode("utf-8")) < 10_000
    assert oversized.value.status_code == 502
    assert len(oversized.value.detail) < 100
    assert fetched["metadata"] == small.metadata
    assert fetched["content"] == small.content


@pytest.mark.unit
@pytest.mark.asyncio
async def test_oversized_id_or_url_is_skipped_before_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = _GoodConn()
    oversized_value = "u" * (MAX_AGGREGATE_RESULT_BYTES + 1)
    results = [
        ConnectorResult(
            id=oversized_value,
            title="oversized id",
            source="good_conn",
            url="https://example.com/oversized-id",
        ),
        ConnectorResult(
            id="oversized-url",
            title="oversized url",
            source="good_conn",
            url=oversized_value,
        ),
        ConnectorResult(
            id="usable",
            title="usable",
            source="good_conn",
            url="https://example.com/usable",
        ),
    ]
    monkeypatch.setattr(connector, "search", AsyncMock(return_value=results))
    projection = MagicMock(wraps=_bounded_result)
    monkeypatch.setattr("src.api.connectors.router._bounded_result", projection)
    connector_registry.register(connector)
    try:
        response = await _search(_request(query="hello", connectors=["good_conn"]))
    finally:
        connector_registry._connectors.pop("good_conn", None)

    assert [item.id for item in response.results] == ["usable"]
    projection.assert_called_once()
    assert projection.call_args.args[0] is results[-1]
    assert len(response.model_dump_json().encode("utf-8")) < MAX_AGGREGATE_RESULT_BYTES


@pytest.mark.unit
@pytest.mark.asyncio
async def test_aggregate_search_response_has_byte_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = _GoodConn()
    results = [
        ConnectorResult(
            id=str(index),
            title="T" * 1000,
            source="good_conn",
            url="https://example.com/" + "u" * 1000,
            content="C" * 1000,
            authors=["A" * 1000] * 8,
            metadata={f"field_{key}": "M" * 1000 for key in range(16)},
        )
        for index in range(100)
    ]
    monkeypatch.setattr(connector, "search", AsyncMock(return_value=results))
    connector_registry.register(connector)
    try:
        response = await _search(_request(query="hello", connectors=["good_conn"]))
    finally:
        connector_registry._connectors.pop("good_conn", None)

    assert 0 < response.total_results < 100
    assert len(response.model_dump_json().encode("utf-8")) < 270_000


@pytest.mark.unit
@pytest.mark.asyncio
async def test_record_fetch_waits_for_search_slots() -> None:
    active = 0
    started = asyncio.Event()
    release = asyncio.Event()
    fetch_started = asyncio.Event()
    names = [f"slot_search_{index}" for index in range(3)]

    async def hold_search(*_args: Any, **_kwargs: Any) -> List[ConnectorResult]:
        nonlocal active
        active += 1
        if active == 3:
            started.set()
        try:
            await release.wait()
        finally:
            active -= 1
        return []

    for name in names:
        connector_registry.register(
            cast(
                ExternalDBConnector,
                SimpleNamespace(
                    info=_info(name), is_available=lambda: True, search=hold_search
                ),
            )
        )

    fetch_info = _info("slot_fetch")
    fetch_info.capabilities.append(ConnectorCapability.FETCH)

    async def fetch(_record_id: str) -> ConnectorResult:
        fetch_started.set()
        return ConnectorResult(
            id="123", title="record", source="slot_fetch", url="https://example.com"
        )

    connector_registry.register(
        cast(
            ExternalDBConnector,
            SimpleNamespace(
                info=fetch_info, is_available=lambda: True, fetch_by_id=fetch
            ),
        )
    )
    search_task = None
    fetch_task = None
    try:
        search_task = asyncio.create_task(
            _search(_request(query="hello", connectors=names))
        )
        await asyncio.wait_for(started.wait(), timeout=1)
        fetch_task = asyncio.create_task(
            fetch_record("slot_fetch", "123", current_user=_USER)
        )
        await asyncio.sleep(0.01)
        assert not fetch_started.is_set()
        release.set()
        await asyncio.gather(search_task, fetch_task)
    finally:
        release.set()
        await asyncio.gather(
            *(task for task in (search_task, fetch_task) if task is not None),
            return_exceptions=True,
        )
        for name in [*names, "slot_fetch"]:
            connector_registry._connectors.pop(name, None)

    assert fetch_started.is_set()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_search_requires_shared_admission(
    _admission: AsyncMock,
) -> None:
    _admission.side_effect = RuntimeError("denied")
    with pytest.raises(RuntimeError, match="denied"):
        await _search(_request(query="hello", connectors=["pubmed"]))
    _admission.assert_awaited_once_with(_USER)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_fetch_requires_shared_admission_before_outbound(
    monkeypatch: pytest.MonkeyPatch, _admission: AsyncMock
) -> None:
    fetch = AsyncMock(
        return_value=ConnectorResult(
            id="123", title="record", source="pubmed", url="https://example.com"
        )
    )
    info = _info("pubmed")
    info.capabilities.append(ConnectorCapability.FETCH)
    connector = SimpleNamespace(info=info, is_available=lambda: True, fetch_by_id=fetch)
    monkeypatch.setattr(connector_registry, "get", lambda _name: connector)
    _admission.side_effect = HTTPException(status_code=429, detail="budget full")

    with pytest.raises(HTTPException) as denied:
        await fetch_record("pubmed", "123", current_user=_USER)
    assert denied.value.status_code == 429
    fetch.assert_not_awaited()

    _admission.side_effect = None
    result = await fetch_record("pubmed", "123", current_user=_USER)
    assert result["id"] == "123"
    fetch.assert_awaited_once_with("123")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_search_only_fetch_does_not_debit_shared_quota(
    monkeypatch: pytest.MonkeyPatch, _admission: AsyncMock
) -> None:
    connector = _GoodConn()
    fetch = AsyncMock(return_value=None)
    monkeypatch.setattr(connector, "fetch_by_id", fetch)
    monkeypatch.setattr(connector_registry, "get", lambda _name: connector)

    with pytest.raises(HTTPException) as error:
        await fetch_record("good_conn", "123", current_user=_USER)
    assert error.value.status_code == 404
    _admission.assert_not_awaited()
    fetch.assert_not_awaited()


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
            await _search(_request(query="hello", connectors=["good_conn"]))
    finally:
        connector_registry._connectors.pop("good_conn", None)

    assert exc.value.status_code == 503
    assert canceled.is_set()
