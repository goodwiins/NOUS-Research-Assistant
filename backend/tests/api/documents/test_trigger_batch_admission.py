"""GOO-986: no Trigger run before document scope and work admission."""

import hashlib
from types import SimpleNamespace
from typing import Iterator
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.documents import processing as processing_mod
from src.core.database import get_db
from src.core.dependencies import (
    get_current_organization,
    get_current_user,
    require_admin,
)
from src.middleware.multi_tenancy import MultiTenancyMiddleware
from src.models.document import ProcessingStatus
from src.models.processing import JobStatus
from src.services.processing.batch_trigger_admission import (
    BatchAdmissionError,
    BatchCapability,
)
from src.services.processing.processing_service import get_processing_service

pytestmark = pytest.mark.unit


@pytest.fixture()
def scenario(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    user_id, org_id, document_id, key = (uuid4() for _ in range(4))
    user = SimpleNamespace(id=user_id, has_permission=lambda _: False)
    org = SimpleNamespace(id=org_id)
    document = SimpleNamespace(
        id=document_id,
        organization_id=org_id,
        uploaded_by_user_id=user_id,
        processing_status=ProcessingStatus.PENDING,
    )
    result = MagicMock()
    result.all.return_value = [document]
    db = SimpleNamespace(
        execute=AsyncMock(return_value=result), scalar=AsyncMock(return_value=None)
    )
    reserve = AsyncMock(return_value=("new", "", "c" * 43))
    complete = AsyncMock(return_value=None)
    claim = AsyncMock()
    bind = AsyncMock()
    lookup = AsyncMock()
    processing_service = SimpleNamespace(process_document=AsyncMock())
    monkeypatch.setattr(processing_mod.batch_trigger_admission, "reserve", reserve)
    monkeypatch.setattr(processing_mod.batch_trigger_admission, "complete", complete)
    monkeypatch.setattr(processing_mod.batch_trigger_admission, "claim_document", claim)
    monkeypatch.setattr(processing_mod.batch_trigger_admission, "bind_job", bind)
    monkeypatch.setattr(processing_mod.batch_trigger_admission, "lookup_job", lookup)
    app = FastAPI()
    app.include_router(processing_mod.router)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_current_organization] = lambda: org
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_processing_service] = lambda: processing_service
    body = {"document_ids": [str(document_id)], "idempotency_key": str(key)}
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client,
            body=body,
            user=user,
            org=org,
            document=document,
            result=result,
            db=db,
            reserve=reserve,
            complete=complete,
            claim=claim,
            bind=bind,
            lookup=lookup,
            processing_service=processing_service,
        )


def test_foreign_or_deleted_document_rejected_before_quota(
    scenario: SimpleNamespace,
) -> None:
    scenario.result.all.return_value = []
    response = scenario.client.post(
        "/processing/trigger-batch-admission", json=scenario.body
    )
    assert response.status_code == 404
    scenario.reserve.assert_not_awaited()


def test_admin_cleanup_accepts_zero_days_without_deleting_live_bindings() -> None:
    """Keep the old cleanup inputs and protect a live capability's job."""
    db = SimpleNamespace(
        execute=AsyncMock(),
        delete=AsyncMock(),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )
    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    db.execute.return_value = result
    app = FastAPI()
    app.include_router(processing_mod.router)
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace()
    app.dependency_overrides[get_current_organization] = lambda: SimpleNamespace(
        id=uuid4()
    )
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as client:
        for days in (0, -1):
            response = client.delete(f"/processing/jobs/cleanup?days={days}")
            assert response.status_code == 200
            assert response.json()["cleaned_count"] == 0
        assert db.execute.await_count == 2
        statement = str(
            db.execute.await_args.args[0].compile(
                compile_kwargs={"literal_binds": True}
            )
        )
        assert "trigger_batch_capability_hash" in statement
        assert "created_at" in statement
        db.delete.assert_not_awaited()
        assert db.commit.await_count == 2


def test_coworker_document_rejected_before_quota(scenario: SimpleNamespace) -> None:
    scenario.document.uploaded_by_user_id = uuid4()
    response = scenario.client.post(
        "/processing/trigger-batch-admission", json=scenario.body
    )
    assert response.status_code == 404
    scenario.reserve.assert_not_awaited()


def test_nonprocessable_document_rejected_before_quota(
    scenario: SimpleNamespace,
) -> None:
    scenario.document.processing_status = ProcessingStatus.COMPLETED
    scenario.reserve.return_value = ("unprocessable", "", None)
    response = scenario.client.post(
        "/processing/trigger-batch-admission", json=scenario.body
    )
    assert response.status_code == 409
    assert scenario.reserve.await_args.kwargs["processable"] is False


def test_document_with_active_ingestion_job_is_not_charged_or_enqueued(
    scenario: SimpleNamespace,
) -> None:
    scenario.db.scalar.return_value = uuid4()
    scenario.reserve.return_value = ("unprocessable", "", None)
    response = scenario.client.post(
        "/processing/trigger-batch-admission", json=scenario.body
    )
    assert response.status_code == 409
    assert scenario.reserve.await_args.kwargs["processable"] is False


def test_existing_key_returns_recorded_run_even_with_active_job(
    scenario: SimpleNamespace,
) -> None:
    scenario.db.scalar.return_value = uuid4()
    scenario.reserve.return_value = ("existing", "run_original", None)
    response = scenario.client.post(
        "/processing/trigger-batch-admission", json=scenario.body
    )
    assert response.status_code == 200
    assert response.json()["run_id"] == "run_original"
    assert scenario.reserve.await_args.kwargs["processable"] is False


def test_repeated_key_returns_existing_run_after_document_starts(
    scenario: SimpleNamespace,
) -> None:
    scenario.document.processing_status = ProcessingStatus.PROCESSING
    scenario.reserve.return_value = ("existing", "run_original", None)
    response = scenario.client.post(
        "/processing/trigger-batch-admission", json=scenario.body
    )
    assert response.status_code == 200
    assert response.json() == {
        "state": "existing",
        "run_id": "run_original",
        "capability": None,
    }
    assert scenario.reserve.await_args.kwargs["processable"] is False


def test_invalid_or_duplicate_batch_rejected_before_quota(
    scenario: SimpleNamespace,
) -> None:
    body = {**scenario.body, "document_ids": scenario.body["document_ids"] * 2}
    assert (
        scenario.client.post(
            "/processing/trigger-batch-admission", json=body
        ).status_code
        == 400
    )
    body["document_ids"] = [str(uuid4()) for _ in range(26)]
    assert (
        scenario.client.post(
            "/processing/trigger-batch-admission", json=body
        ).status_code
        == 422
    )
    scenario.reserve.assert_not_awaited()


def test_limited_user_cannot_enqueue(scenario: SimpleNamespace) -> None:
    scenario.reserve.return_value = ("limited", "", None)
    response = scenario.client.post(
        "/processing/trigger-batch-admission", json=scenario.body
    )
    assert response.status_code == 429
    scenario.reserve.assert_awaited_once()


def test_repeated_key_returns_existing_run(scenario: SimpleNamespace) -> None:
    scenario.reserve.return_value = ("existing", "run_original", None)
    response = scenario.client.post(
        "/processing/trigger-batch-admission", json=scenario.body
    )
    assert response.status_code == 200
    assert response.json() == {
        "state": "existing",
        "run_id": "run_original",
        "capability": None,
    }


def test_pending_or_conflicting_key_cannot_enqueue(scenario: SimpleNamespace) -> None:
    for state in ("pending", "conflict"):
        scenario.reserve.return_value = (state, "", None)
        assert (
            scenario.client.post(
                "/processing/trigger-batch-admission", json=scenario.body
            ).status_code
            == 409
        )


def test_completion_is_bound_to_authenticated_user(scenario: SimpleNamespace) -> None:
    response = scenario.client.post(
        "/processing/trigger-batch-completion",
        json={**scenario.body, "run_id": "run_abc"},
    )
    assert response.status_code == 204
    assert scenario.complete.await_args.kwargs["user_id"] == scenario.user.id


def test_worker_start_rechecks_active_user_and_binds_job(
    scenario: SimpleNamespace,
) -> None:
    document_id = scenario.document.id
    capability = BatchCapability(
        user_id=scenario.user.id,
        organization_id=scenario.org.id,
        document_ids=frozenset([document_id]),
    )
    scenario.claim.return_value = capability
    scenario.result.scalar_one_or_none.return_value = scenario.user
    job_id = uuid4()
    scenario.processing_service.process_document.return_value = SimpleNamespace(
        id=job_id, status=JobStatus.PENDING
    )
    response = scenario.client.post(
        f"/processing/trigger-batch/documents/{document_id}/process",
        headers={"X-Trigger-Batch-Capability": "c" * 43},
    )
    assert response.status_code == 200
    assert response.json()["job_id"] == str(job_id)
    assert scenario.processing_service.process_document.await_args.kwargs == {
        "document_id": str(document_id),
        "user_id": str(scenario.user.id),
        "organization_id": str(scenario.org.id),
        "is_admin": False,
        "trigger_batch_capability_hash": hashlib.sha256(b"c" * 43).hexdigest(),
    }
    scenario.bind.assert_awaited_once_with("c" * 43, document_id, job_id)


def test_worker_partial_start_retries_service_after_bind_failure(
    scenario: SimpleNamespace,
) -> None:
    """A failed Redis bind returns 503; retry calls the service and binds its result."""
    document_id = scenario.document.id
    capability = BatchCapability(
        user_id=scenario.user.id,
        organization_id=scenario.org.id,
        document_ids=frozenset([document_id]),
    )
    scenario.claim.return_value = capability
    scenario.result.scalar_one_or_none.return_value = scenario.user
    job_id = uuid4()
    scenario.processing_service.process_document.return_value = SimpleNamespace(
        id=job_id, status=JobStatus.PENDING
    )
    scenario.bind.side_effect = [
        BatchAdmissionError(503, "Batch admission unavailable"),
        None,
    ]
    path = f"/processing/trigger-batch/documents/{document_id}/process"
    headers = {"X-Trigger-Batch-Capability": "c" * 43}

    assert scenario.client.post(path, headers=headers).status_code == 503
    assert scenario.client.post(path, headers=headers).status_code == 200
    assert scenario.processing_service.process_document.await_count == 2
    assert scenario.bind.await_count == 2
    assert (
        scenario.bind.await_args_list[0].args == scenario.bind.await_args_list[1].args
    )


def test_worker_capability_routes_pass_mounted_tenancy_middleware(
    scenario: SimpleNamespace,
) -> None:
    """The deployed JWT gate must defer only these routes to capability auth."""
    document_id, job_id = scenario.document.id, uuid4()
    capability = BatchCapability(
        user_id=scenario.user.id,
        organization_id=scenario.org.id,
        document_ids=frozenset([document_id]),
    )
    scenario.claim.return_value = capability
    scenario.lookup.side_effect = BatchAdmissionError(404, "Batch work not found")
    scenario.result.scalar_one_or_none.return_value = scenario.user
    scenario.processing_service.process_document.return_value = SimpleNamespace(
        id=job_id, status=JobStatus.PENDING
    )
    app = FastAPI()
    app.include_router(processing_mod.router, prefix="/api/v1")
    app.add_middleware(MultiTenancyMiddleware)
    app.dependency_overrides[get_db] = lambda: scenario.db
    app.dependency_overrides[get_processing_service] = (
        lambda: scenario.processing_service
    )
    start_path = f"/api/v1/processing/trigger-batch/documents/{document_id}/process"
    poll_path = f"/api/v1/processing/trigger-batch/jobs/{job_id}"
    headers = {"X-Trigger-Batch-Capability": "c" * 43}

    with TestClient(app) as client:
        assert client.post(start_path, headers=headers).status_code == 200
        assert client.get(poll_path, headers=headers).status_code == 404
        assert client.post(start_path).status_code == 422
        assert client.post(start_path + "X", headers=headers).status_code == 401
        assert client.get(poll_path + "/extra", headers=headers).status_code == 401
    scenario.processing_service.process_document.assert_awaited_once()


def test_worker_wrong_document_capability_never_starts_job(
    scenario: SimpleNamespace,
) -> None:
    scenario.claim.side_effect = BatchAdmissionError(404, "Batch work not found")
    response = scenario.client.post(
        f"/processing/trigger-batch/documents/{uuid4()}/process",
        headers={"X-Trigger-Batch-Capability": "c" * 43},
    )
    assert response.status_code == 404
    scenario.processing_service.process_document.assert_not_awaited()


def test_worker_denies_revoked_user_before_processing(
    scenario: SimpleNamespace,
) -> None:
    scenario.claim.return_value = BatchCapability(
        user_id=scenario.user.id,
        organization_id=scenario.org.id,
        document_ids=frozenset([scenario.document.id]),
    )
    scenario.result.scalar_one_or_none.return_value = None
    response = scenario.client.post(
        f"/processing/trigger-batch/documents/{scenario.document.id}/process",
        headers={"X-Trigger-Batch-Capability": "c" * 43},
    )
    assert response.status_code == 404
    scenario.processing_service.process_document.assert_not_awaited()


def test_worker_cannot_poll_unbound_job(scenario: SimpleNamespace) -> None:
    scenario.lookup.side_effect = BatchAdmissionError(404, "Batch work not found")
    response = scenario.client.get(
        f"/processing/trigger-batch/jobs/{uuid4()}",
        headers={"X-Trigger-Batch-Capability": "c" * 43},
    )
    assert response.status_code == 404
    scenario.db.execute.assert_not_awaited()
