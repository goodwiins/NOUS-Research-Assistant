"""Round-4 WO-2 regressions for ``documents/processing.py``.

- R4-M2: ``document_id``/``job_id`` path params were typed ``str`` and
  compared directly against UUID columns; a garbage value reached asyncpg
  untouched and 500'd. Typed ``uuid.UUID`` now, so FastAPI 422s it first.
- R4-M3: ``list_processing_jobs``' ``limit``/``offset`` accepted any int,
  including 0/negative/huge, with no upstream guard.
- R4-M4: ``BatchProcessingRequest.document_ids`` had no length cap.
- R4-L1: ``retry_failed_jobs``' ``HTTPException(400)`` (missing
  ``job_ids``/``organization_wide``) was raised *inside* the ``try`` and
  swallowed by the trailing ``except Exception`` -> 500 instead of 400.
- R4-L10: ``start_document_processing`` derived organization from
  ``current_user.organization_id`` directly instead of the
  ``get_current_organization`` dependency, so an orgless user passed the
  literal string ``"None"`` through instead of getting a clean 404.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.api.documents import processing as processing_mod
from src.core.database import get_db
from src.core.dependencies import (
    get_current_organization,
    get_current_user,
    require_admin,
)
from src.models.document import ProcessingStatus
from src.services.processing.processing_service import get_processing_service

pytestmark = pytest.mark.unit


def _user() -> MagicMock:
    u = MagicMock()
    u.id = "user-1"
    u.has_permission.return_value = False
    return u


def _org() -> MagicMock:
    o = MagicMock()
    o.id = uuid.uuid4()
    return o


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(processing_mod.router)

    user = _user()
    org = _org()

    async def live_actor(*_args: object, **_kwargs: object) -> MagicMock:
        return user

    monkeypatch.setattr(processing_mod, "lock_live_processing_actor", live_actor)

    # Async db.execute(...) result stub covering every shape the routes call:
    # scalar_one_or_none() (single-row lookups), scalar_one() (count queries),
    # and scalars().all() (list queries) all resolve to "nothing found".
    execute_result = MagicMock()
    execute_result.scalar_one_or_none.return_value = None
    execute_result.scalar_one.return_value = 0
    execute_result.all.return_value = []
    execute_result.scalars.return_value.all.return_value = []

    async_db = MagicMock()
    async_db.execute = AsyncMock(return_value=execute_result)
    async_db.commit = AsyncMock()
    async_db.rollback = AsyncMock()
    async_db.delete = AsyncMock()

    processing_service = MagicMock()
    processing_service.process_document = AsyncMock(
        side_effect=ValueError("document not found")
    )

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_current_organization] = lambda: org
    app.dependency_overrides[get_db] = lambda: async_db
    app.dependency_overrides[get_processing_service] = lambda: processing_service
    app.dependency_overrides[require_admin] = lambda: user

    with TestClient(app) as c:
        yield c


# --- R4-M2: garbage UUID path params -> 422 -------------------------------


@pytest.mark.parametrize("garbage", ["not-a-uuid", "12345", "'; DROP TABLE x;--"])
def test_start_processing_garbage_document_id_422(
    client: TestClient, garbage: str
) -> None:
    resp = client.post(f"/processing/documents/{garbage}/process")
    assert resp.status_code == 422


@pytest.mark.parametrize("garbage", ["not-a-uuid", "12345"])
def test_processing_status_garbage_document_id_422(
    client: TestClient, garbage: str
) -> None:
    resp = client.get(f"/processing/documents/{garbage}/status")
    assert resp.status_code == 422


@pytest.mark.parametrize("garbage", ["not-a-uuid", "12345"])
def test_job_status_garbage_job_id_422(client: TestClient, garbage: str) -> None:
    resp = client.get(f"/processing/jobs/{garbage}")
    assert resp.status_code == 422


@pytest.mark.parametrize("garbage", ["not-a-uuid", "12345"])
def test_cancel_job_garbage_job_id_422(client: TestClient, garbage: str) -> None:
    resp = client.post(f"/processing/jobs/{garbage}/cancel")
    assert resp.status_code == 422


def test_valid_uuid_document_id_passes_routing(client: TestClient) -> None:
    # process_document raises ValueError -> 400, proving routing accepted the
    # id (never reached type validation) and the handler's own error path ran.
    resp = client.post(f"/processing/documents/{uuid.uuid4()}/process")
    assert resp.status_code == 400


# --- R4-M3: limit/offset bounds --------------------------------------------


@pytest.mark.parametrize("limit", [0, -1, 1_000_000])
def test_list_jobs_invalid_limit_422(client: TestClient, limit: int) -> None:
    resp = client.get("/processing/jobs", params={"limit": limit})
    assert resp.status_code == 422


def test_list_jobs_invalid_offset_422(client: TestClient) -> None:
    resp = client.get("/processing/jobs", params={"offset": -1})
    assert resp.status_code == 422


def test_list_jobs_valid_bounds_ok(client: TestClient) -> None:
    resp = client.get("/processing/jobs", params={"limit": 200, "offset": 0})
    assert resp.status_code == 200


# --- R4-M4: preserve the 100-ID request envelope --------------------------


def test_batch_processing_over_100_ids_422(client: TestClient) -> None:
    ids = [str(uuid.uuid4()) for _ in range(101)]
    resp = client.post("/processing/batch", json={"document_ids": ids})
    assert resp.status_code == 422


@pytest.mark.parametrize("count", [26, 50, 100])
def test_batch_processing_up_to_100_ids_passes_length_validation(
    client: TestClient, count: int
) -> None:
    ids = [str(uuid.uuid4()) for _ in range(count)]
    resp = client.post("/processing/batch", json={"document_ids": ids})
    # Not a 422 from the length constraint (may be 200 with all-missing
    # errors, since the mocked db query returns no documents).
    assert resp.status_code == 200


def test_retry_input_accepts_100_ids_but_rejects_101() -> None:
    ids = [str(uuid.uuid4()) for _ in range(101)]
    assert (
        len(processing_mod.RetryProcessingRequest(job_ids=ids[:100]).job_ids or [])
        == 100
    )
    with pytest.raises(ValidationError):
        processing_mod.RetryProcessingRequest(job_ids=ids)


@pytest.mark.parametrize(
    ("path", "field"),
    [("/processing/batch", "document_ids"), ("/processing/retry", "job_ids")],
)
@pytest.mark.parametrize("bad_id", ["not-a-uuid", "x" * 2048])
def test_direct_id_rejected_before_database_or_quota(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    field: str,
    bad_id: str,
) -> None:
    reserve = AsyncMock()
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission, "reserve_direct", reserve
    )
    db = client.app.dependency_overrides[get_db]()

    response = client.post(path, json={field: [bad_id]})

    assert response.status_code == 422
    db.execute.assert_not_awaited()
    reserve.assert_not_awaited()


def test_batch_normalizes_uppercase_uuid_for_missing_response(
    client: TestClient,
) -> None:
    document_id = str(uuid.uuid4())

    response = client.post(
        "/processing/batch", json={"document_ids": [document_id.upper()]}
    )

    assert response.status_code == 200
    assert response.json()["errors"] == [
        {"document_id": document_id, "error": "Document not found"}
    ]


def test_batch_rejects_duplicate_uuid_case_variants(client: TestClient) -> None:
    document_id = str(uuid.uuid4())

    response = client.post(
        "/processing/batch",
        json={"document_ids": [document_id, document_id.upper()]},
    )

    assert response.status_code == 400


def test_batch_processing_empty_request_keeps_noop_response(client: TestClient) -> None:
    response = client.post("/processing/batch", json={"document_ids": []})
    assert response.status_code == 200
    assert response.json()["successful_count"] == 0


def test_batch_processing_filters_out_coworker_documents() -> None:
    document_id = str(uuid.uuid4())
    user = _user()
    db = MagicMock()
    result = MagicMock()
    result.all.return_value = []
    db.execute = AsyncMock(return_value=result)
    service = MagicMock()
    service.process_document = AsyncMock()

    response = asyncio.run(
        processing_mod.start_batch_processing(
            processing_mod.BatchProcessingRequest(document_ids=[document_id]),
            current_user=user,
            organization=_org(),
            processing_service=service,
            db=db,
        )
    )

    assert "uploaded_by_user_id =" in str(db.execute.call_args.args[0])
    assert response["errors"] == [
        {"document_id": document_id, "error": "Document not found"}
    ]
    service.process_document.assert_not_awaited()


def test_batch_processing_admin_can_select_coworker_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document_id = uuid.uuid4()
    user = _user()
    user.has_permission.return_value = True
    document = MagicMock(id=document_id, processing_status=ProcessingStatus.PENDING)
    db = MagicMock()
    result = MagicMock()
    result.all.return_value = [document]
    db.execute = AsyncMock(return_value=result)
    active = MagicMock()
    active.all.return_value = []
    db.scalars = AsyncMock(return_value=active)
    service = MagicMock()
    service.process_document = AsyncMock(return_value=MagicMock(id=uuid.uuid4()))
    reserve_direct = AsyncMock(return_value=True)
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission, "reserve_direct", reserve_direct
    )
    monkeypatch.setattr(
        processing_mod,
        "lock_live_processing_actor",
        AsyncMock(return_value=user),
    )

    response = asyncio.run(
        processing_mod.start_batch_processing(
            processing_mod.BatchProcessingRequest(document_ids=[str(document_id)]),
            current_user=user,
            organization=_org(),
            processing_service=service,
            db=db,
        )
    )

    assert "uploaded_by_user_id =" not in str(db.execute.call_args.args[0])
    assert response["successful_count"] == 1
    assert service.process_document.await_args.kwargs["is_admin"] is True
    reserve_direct.assert_awaited_once()


# --- R4-L1: HTTPException(400) inside try must not become 500 -------------


def test_retry_missing_target_returns_400_not_500(client: TestClient) -> None:
    resp = client.post("/processing/retry", json={})
    assert resp.status_code == 400
    assert "job_ids or organization_wide" in resp.json()["detail"]


def test_retry_http_exception_direct_call_preserves_status() -> None:
    """Unit-level confirmation the fix is the ``except HTTPException: raise``
    guard, not an incidental status change elsewhere."""
    request = MagicMock(organization_wide=False, job_ids=None)
    processing_service = MagicMock()
    org = _org()

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            processing_mod.retry_failed_jobs(
                request,
                current_user=_user(),
                organization=org,
                processing_service=processing_service,
            )
        )
    assert exc_info.value.status_code == 400


# --- async service: status route must await get_processing_status ----------


def test_status_route_awaits_async_service() -> None:
    """get_processing_status became async (ProcessingPipeline now runs on the
    AsyncSession that get_db actually injects); the route must await it."""
    doc_result = MagicMock()
    doc_result.scalar_one_or_none.return_value = MagicMock()
    db = MagicMock()
    db.execute = AsyncMock(return_value=doc_result)

    payload = {
        "document_id": "d1",
        "processing_status": "completed",
        "is_embedded": True,
        "is_indexed": True,
        "processing_error": None,
        "jobs": [],
    }
    service = MagicMock()
    service.get_processing_status = AsyncMock(return_value=payload)

    resp = asyncio.run(
        processing_mod.get_document_processing_status(
            document_id=uuid.uuid4(),
            current_user=_user(),
            organization=_org(),
            processing_service=service,
            db=db,
        )
    )
    service.get_processing_status.assert_awaited_once()
    assert resp.processing_status == "completed"


# --- R4-L10: orgless user gets 404, not "None" passed downstream ----------


def test_start_processing_orgless_user_returns_404() -> None:
    """``get_current_organization`` 404s when the user has no organization;
    wiring it as a route dependency means process_document is never called
    with the string ``"None"``."""
    from src.core.dependencies import get_current_organization as real_dep

    user_without_org = MagicMock()
    user_without_org.organization = None

    with pytest.raises(HTTPException) as exc_info:
        real_dep(current_user=user_without_org)
    assert exc_info.value.status_code == 404


def test_start_processing_uses_dependency_organization_not_raw_user_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for the literal bug: process_document must be called with
    the organization resolved via the dependency, not
    ``current_user.organization_id`` directly (which is ``"None"`` string for
    an orgless user rather than raising)."""
    org = _org()
    processing_service = MagicMock()
    job = MagicMock()
    job.id = uuid.uuid4()
    job.status.value = "queued"
    processing_service.process_document = AsyncMock(return_value=job)

    user = _user()
    # Deliberately mismatched from `org` to prove the org argument comes from
    # the dependency, not from the user object.
    user.organization_id = "None"
    monkeypatch.setattr(
        processing_mod,
        "lock_live_processing_actor",
        AsyncMock(return_value=user),
    )
    document_id = uuid.uuid4()
    document = MagicMock(
        id=document_id,
        uploaded_by_user_id=user.id,
        processing_status=ProcessingStatus.PENDING,
    )
    db_result = MagicMock()
    db_result.all.return_value = [document]
    db = MagicMock(
        execute=AsyncMock(return_value=db_result),
        scalar=AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission,
        "reserve_direct",
        AsyncMock(return_value=True),
    )

    asyncio.run(
        processing_mod.start_document_processing(
            document_id=document_id,
            current_user=user,
            organization=org,
            processing_service=processing_service,
            db=db,
        )
    )

    _, kwargs = processing_service.process_document.call_args
    assert kwargs["organization_id"] == str(org.id)
    assert kwargs["organization_id"] != "None"
    assert kwargs["is_admin"] is False
