"""GOO-1087: the retry service owns rollback; the router only maps errors.

Pins the split behaviour of ``POST /processing/retry`` after the move into
``services/processing/job_retry_service.py``: a refusal before any write
(non-admin actor, over-limit batch, spent quota) leaves the session alone, as
the old inline ``HTTPException`` path did, while an admission error or an
unexpected failure rolls the shared session back in the service before the
router maps it to the same status and safe detail as before. If that
rollback itself fails, its database error reaches the app's handler, as before.
"""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import OperationalError

from src.api.documents import processing as processing_mod
from src.models.processing import JobType
from src.services.processing import job_retry_service as retry_mod
from src.services.processing.batch_trigger_admission import BatchAdmissionError

pytestmark = pytest.mark.unit


def _cleanup_selection(count: int) -> MagicMock:
    selection = MagicMock()
    selection.all.return_value = [
        (uuid4(), None, JobType.CLEANUP) for _ in range(count)
    ]
    return selection


async def _retry(
    db: Any, actor: Any, organization: Any, queue: AsyncMock
) -> dict[str, Any]:
    return cast(
        dict[str, Any],
        await processing_mod.retry_failed_jobs(
            processing_mod.RetryProcessingRequest(job_ids=None, organization_wide=True),
            current_user=cast(Any, actor),
            organization=cast(Any, organization),
            processing_service=cast(Any, SimpleNamespace(queue_processing_job=queue)),
            db=cast(Any, db),
        ),
    )


@pytest.fixture()
def actor() -> SimpleNamespace:
    return SimpleNamespace(id=uuid4(), has_permission=lambda _: True)


@pytest.mark.asyncio
async def test_non_admin_actor_maps_to_403_without_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    demoted = SimpleNamespace(id=uuid4(), has_permission=lambda _: False)
    db = SimpleNamespace(execute=AsyncMock(), rollback=AsyncMock())
    monkeypatch.setattr(
        retry_mod, "lock_live_processing_actor", AsyncMock(return_value=demoted)
    )

    with pytest.raises(HTTPException) as error:
        await _retry(db, demoted, SimpleNamespace(id=uuid4()), AsyncMock())

    assert (error.value.status_code, error.value.detail) == (
        403,
        "Admin access required",
    )
    db.execute.assert_not_awaited()
    db.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_spent_quota_maps_to_429_without_rollback(
    monkeypatch: pytest.MonkeyPatch, actor: SimpleNamespace
) -> None:
    db = SimpleNamespace(
        execute=AsyncMock(return_value=_cleanup_selection(1)), rollback=AsyncMock()
    )
    queue = AsyncMock()
    monkeypatch.setattr(
        retry_mod, "lock_live_processing_actor", AsyncMock(return_value=actor)
    )
    monkeypatch.setattr(
        retry_mod.batch_trigger_admission,
        "reserve_direct",
        AsyncMock(return_value=False),
    )

    with pytest.raises(HTTPException) as error:
        await _retry(db, actor, SimpleNamespace(id=uuid4()), queue)

    assert (error.value.status_code, error.value.detail) == (
        429,
        "Processing work limit exceeded",
    )
    db.rollback.assert_not_awaited()
    queue.assert_not_awaited()


@pytest.mark.asyncio
async def test_admission_error_rolls_back_in_service_and_keeps_its_status(
    monkeypatch: pytest.MonkeyPatch, actor: SimpleNamespace
) -> None:
    db = SimpleNamespace(
        execute=AsyncMock(return_value=_cleanup_selection(1)), rollback=AsyncMock()
    )
    monkeypatch.setattr(
        retry_mod, "lock_live_processing_actor", AsyncMock(return_value=actor)
    )
    monkeypatch.setattr(
        retry_mod.batch_trigger_admission,
        "reserve_direct",
        AsyncMock(side_effect=BatchAdmissionError(503, "Processing unavailable")),
    )

    with pytest.raises(BatchAdmissionError):
        await retry_mod.retry_failed_processing_jobs(
            cast(Any, db),
            processing_service=cast(Any, SimpleNamespace()),
            actor_id=actor.id,
            organization_id=uuid4(),
            job_ids=None,
            organization_wide=True,
        )
    db.rollback.assert_awaited_once()

    db.rollback.reset_mock()
    with pytest.raises(HTTPException) as error:
        await _retry(db, actor, SimpleNamespace(id=uuid4()), AsyncMock())
    assert (error.value.status_code, error.value.detail) == (
        503,
        "Processing unavailable",
    )
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_unexpected_failure_rolls_back_once_and_maps_to_safe_500(
    monkeypatch: pytest.MonkeyPatch, actor: SimpleNamespace
) -> None:
    job = MagicMock(can_retry=True, document_id=None, job_type=JobType.CLEANUP)
    row = MagicMock()
    row.scalar_one_or_none.return_value = job
    db = SimpleNamespace(
        execute=AsyncMock(side_effect=[_cleanup_selection(1), row]),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )
    monkeypatch.setattr(
        retry_mod, "lock_live_processing_actor", AsyncMock(return_value=actor)
    )
    monkeypatch.setattr(
        retry_mod.batch_trigger_admission,
        "reserve_direct",
        AsyncMock(return_value=True),
    )
    queue = AsyncMock(side_effect=RuntimeError("broker password=secret"))

    with pytest.raises(HTTPException) as error:
        await _retry(db, actor, SimpleNamespace(id=uuid4()), queue)

    assert (error.value.status_code, error.value.detail) == (
        500,
        "Failed to retry jobs",
    )
    job.retry_job.assert_called_once_with()
    db.commit.assert_awaited_once()
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_rollback_reaches_the_database_error_handler(
    monkeypatch: pytest.MonkeyPatch, actor: SimpleNamespace
) -> None:
    # Before GOO-1087 a rollback error escaped the route to the app's
    # SQLAlchemyError handler; it must not become "Failed to retry jobs".
    rollback_error = OperationalError("ROLLBACK", {}, Exception("connection lost"))
    db = SimpleNamespace(
        execute=AsyncMock(return_value=_cleanup_selection(1)),
        rollback=AsyncMock(side_effect=rollback_error),
    )
    monkeypatch.setattr(
        retry_mod, "lock_live_processing_actor", AsyncMock(return_value=actor)
    )
    monkeypatch.setattr(
        retry_mod.batch_trigger_admission,
        "reserve_direct",
        AsyncMock(side_effect=BatchAdmissionError(503, "Processing unavailable")),
    )

    with pytest.raises(OperationalError) as error:
        await _retry(db, actor, SimpleNamespace(id=uuid4()), AsyncMock())

    assert error.value is rollback_error
    db.rollback.assert_awaited_once()
