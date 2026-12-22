"""Exercise GOO-986's atomic admission against an isolated Redis process."""

import asyncio
import hashlib
import shutil
import socket
import subprocess
import time
from types import SimpleNamespace
from typing import Any, Iterator, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from src.api.documents import processing as processing_mod
from src.core.config import settings
from src.models.processing import JobType
from src.services.processing import job_retry_service as retry_mod
from src.services.processing.batch_trigger_admission import (
    CAPABILITY_TTL_SECONDS,
    BatchAdmissionError,
    BatchTriggerAdmission,
)

pytestmark = pytest.mark.unit


@pytest.fixture()
def redis_url() -> Iterator[str]:
    executable = shutil.which("redis-server")
    if executable is None:
        pytest.skip("redis-server is unavailable")
    assert executable is not None
    try:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            probe.listen(1)
            port = probe.getsockname()[1]
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                pass
    except OSError as exc:
        pytest.skip(
            "isolated Redis needs loopback TCP on 127.0.0.1, "
            f"unavailable here: {exc}"
        )
    try:
        process = subprocess.Popen(
            [
                executable,
                "--bind",
                "127.0.0.1",
                "--port",
                str(port),
                "--save",
                "",
                "--appendonly",
                "no",
                "--loglevel",
                "warning",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        pytest.skip(f"redis-server could not be started: {exc}")
    try:
        for _ in range(100):
            if process.poll() is not None:
                pytest.fail("isolated Redis process exited early")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.05):
                    break
            except OSError:
                time.sleep(0.02)
        else:
            pytest.fail("isolated Redis process did not become ready")
        yield f"redis://127.0.0.1:{port}"
    finally:
        process.terminate()
        process.wait(timeout=3)


async def _reserve_batch(
    admission: BatchTriggerAdmission,
    user_id: UUID,
    organization_id: UUID,
    key: UUID,
    document_ids: list[UUID],
) -> tuple[str, str, str | None]:
    return await admission.reserve(
        user_id=user_id,
        organization_id=organization_id,
        document_ids=document_ids,
        idempotency_key=key,
        fingerprint="a" * 64,
        document_count=len(document_ids),
        processable=True,
    )


async def _expire_reserved_window(
    admission: BatchTriggerAdmission, user_id: UUID, key: UUID
) -> None:
    """Advance this isolated Redis window without waiting a full minute."""
    client = admission._redis
    assert client is not None
    prefix = f"trigger_batch:{user_id}"
    for redis_key in (
        f"{prefix}:documents",
        f"{prefix}:runs",
    ):
        assert await client.pexpire(redis_key, 100)
    await asyncio.sleep(0.15)


async def _close_admission(admission: BatchTriggerAdmission) -> None:
    """Close the real async client across Redis runtime/stub API versions."""
    client = admission._redis
    if client is not None:
        await getattr(client, "aclose")()


@pytest.mark.asyncio
async def test_pending_replay_in_same_window_respects_full_quota(
    redis_url: str,
) -> None:
    admission = BatchTriggerAdmission(redis_url)
    user_id, organization_id, key = uuid4(), uuid4(), uuid4()
    document_ids = [uuid4() for _ in range(25)]
    try:
        state, _, token = await _reserve_batch(
            admission, user_id, organization_id, key, document_ids
        )
        assert state == "new" and token is not None
        other_ids = [uuid4() for _ in range(25)]
        assert (
            await _reserve_batch(
                admission, user_id, organization_id, uuid4(), other_ids
            )
        )[0] == "new"
        assert await _reserve_batch(
            admission, user_id, organization_id, key, document_ids
        ) == ("limited", "", None)
        client = admission._redis
        assert client is not None
        assert await client.get(f"trigger_batch:{user_id}:documents") == "50"
        assert await client.get(f"trigger_batch:{user_id}:runs") == "2"
        assert (
            await client.get(f"trigger_batch:{user_id}:request:{key}:replays") is None
        )
    finally:
        await _close_admission(admission)


@pytest.mark.asyncio
async def test_pending_replay_in_same_window_debits_another_possible_run(
    redis_url: str,
) -> None:
    """Trigger may clear a failed run's key, so a resend costs one run slot."""
    admission = BatchTriggerAdmission(redis_url)
    user_id, organization_id, key, document_id = (uuid4() for _ in range(4))
    try:
        state, _, token = await _reserve_batch(
            admission, user_id, organization_id, key, [document_id]
        )
        assert state == "new" and token is not None
        assert await _reserve_batch(
            admission, user_id, organization_id, key, [document_id]
        ) == ("resume", "", token)
        client = admission._redis
        assert client is not None
        assert await client.get(f"trigger_batch:{user_id}:documents") == "2"
        assert await client.get(f"trigger_batch:{user_id}:runs") == "2"
    finally:
        await _close_admission(admission)


@pytest.mark.asyncio
async def test_late_pending_replay_charges_new_window_before_resume(
    redis_url: str,
) -> None:
    admission = BatchTriggerAdmission(redis_url)
    user_id, organization_id, key = uuid4(), uuid4(), uuid4()
    document_ids = [uuid4() for _ in range(25)]
    try:
        state, _, token = await _reserve_batch(
            admission, user_id, organization_id, key, document_ids
        )
        assert state == "new" and token is not None
        await _expire_reserved_window(admission, user_id, key)
        assert (
            await _reserve_batch(
                admission, user_id, organization_id, uuid4(), [uuid4()]
            )
        )[0] == "new"
        assert await _reserve_batch(
            admission, user_id, organization_id, key, document_ids
        ) == ("resume", "", token)
        client = admission._redis
        assert client is not None
        assert await client.get(f"trigger_batch:{user_id}:documents") == "26"
        assert await client.get(f"trigger_batch:{user_id}:runs") == "2"
        assert await client.get(f"trigger_batch:{user_id}:request:{key}:replays") == "1"
    finally:
        await _close_admission(admission)


@pytest.mark.parametrize("limit_kind", ["documents", "runs"])
@pytest.mark.asyncio
async def test_late_pending_replay_denied_at_new_window_limit(
    redis_url: str, limit_kind: str
) -> None:
    # Mutation proof: bypass charge_window on replay at
    # backend/src/services/processing/batch_trigger_admission.py; both
    # limits then return resume. Run: PYTHONPATH=backend pytest -q
    # backend/tests/unit/services/test_batch_trigger_admission.py::test_late_pending_replay_denied_at_new_window_limit
    admission = BatchTriggerAdmission(redis_url)
    user_id, organization_id, key = uuid4(), uuid4(), uuid4()
    document_ids = [uuid4() for _ in range(25 if limit_kind == "documents" else 1)]
    try:
        state, _, token = await _reserve_batch(
            admission, user_id, organization_id, key, document_ids
        )
        assert state == "new" and token is not None
        await _expire_reserved_window(admission, user_id, key)
        counts = [25, 25] if limit_kind == "documents" else [1] * 5
        for count in counts:
            assert (
                await _reserve_batch(
                    admission,
                    user_id,
                    organization_id,
                    uuid4(),
                    [uuid4() for _ in range(count)],
                )
            )[0] == "new"
        client = admission._redis
        assert client is not None
        cap_key = (
            "trigger_batch:capability:" + hashlib.sha256(token.encode()).hexdigest()
        )
        await client.delete(cap_key)
        assert await _reserve_batch(
            admission, user_id, organization_id, key, document_ids
        ) == ("limited", "", None)
        assert await client.get(f"trigger_batch:{user_id}:documents") == str(
            sum(counts)
        )
        assert await client.get(f"trigger_batch:{user_id}:runs") == str(len(counts))
        assert await client.get(cap_key) is None
        assert (
            await client.get(f"trigger_batch:{user_id}:request:{key}:replays") is None
        )
    finally:
        await _close_admission(admission)


@pytest.mark.asyncio
async def test_pending_replay_never_restores_expired_capability(
    redis_url: str,
) -> None:
    admission = BatchTriggerAdmission(redis_url)
    user_id, organization_id, key, document_id = (uuid4() for _ in range(4))
    try:
        state, _, token = await _reserve_batch(
            admission, user_id, organization_id, key, [document_id]
        )
        assert state == "new" and token is not None
        client = admission._redis
        assert client is not None
        request_key = f"trigger_batch:{user_id}:request:{key}"
        stored = await client.get(request_key)
        assert stored is not None
        fields = stored.split("|")
        assert len(fields) == 4
        server_time = await client.time()
        expired_ms = server_time[0] * 1000 + server_time[1] // 1000 - 1
        assert await client.set(
            request_key, "|".join([*fields[:3], str(expired_ms)]), keepttl=True
        )
        cap_key = (
            "trigger_batch:capability:" + hashlib.sha256(token.encode()).hexdigest()
        )
        assert await client.delete(cap_key) == 1
        before_documents = await client.get(f"trigger_batch:{user_id}:documents")
        before_runs = await client.get(f"trigger_batch:{user_id}:runs")
        assert await _reserve_batch(
            admission, user_id, organization_id, key, [document_id]
        ) == ("pending", "", None)
        assert await client.get(cap_key) is None
        assert (
            await client.get(f"trigger_batch:{user_id}:documents") == before_documents
        )
        assert await client.get(f"trigger_batch:{user_id}:runs") == before_runs
    finally:
        await _close_admission(admission)


@pytest.mark.asyncio
async def test_same_key_returns_one_run_and_changed_payload_conflicts(
    redis_url: str,
) -> None:
    admission = BatchTriggerAdmission(redis_url)
    user_id, key = uuid4(), uuid4()
    organization_id = uuid4()
    document_ids = [uuid4()]

    async def reserve(fingerprint: str = "a" * 64) -> tuple[str, str, str | None]:
        return await admission.reserve(
            user_id=user_id,
            organization_id=organization_id,
            document_ids=document_ids,
            idempotency_key=key,
            fingerprint=fingerprint,
            document_count=len(document_ids),
            processable=True,
        )

    try:
        state, run_id, token = await reserve()
        assert (state, run_id) == ("new", "")
        assert token is not None
        assert admission._redis is not None
        request_key = f"trigger_batch:{user_id}:request:{key}"
        request_value = await admission._redis.get(request_key)
        assert request_value is not None
        assert token not in request_value
        assert hashlib.sha256(token.encode()).hexdigest() in request_value
        capability_key = (
            "trigger_batch:capability:" + hashlib.sha256(token.encode()).hexdigest()
        )
        await admission._redis.delete(capability_key)
        assert await reserve() == ("resume", "", token)
        assert await admission._redis.get(capability_key) is not None
        # A lost Trigger response reuses the same bearer while each possible
        # paid Trigger resend consumes another run/document quota slot.
        assert await reserve() == ("resume", "", token)
        assert await reserve() == ("resume", "", token)
        assert await reserve() == ("pending", "", None)
        assert await admission._redis.get(f"trigger_batch:{user_id}:documents") == "4"
        assert await admission._redis.get(f"trigger_batch:{user_id}:runs") == "4"
        await admission.complete(
            user_id=user_id,
            idempotency_key=key,
            fingerprint="a" * 64,
            run_id="run_original",
        )
        assert await reserve() == ("existing", "run_original", None)
        assert await reserve("b" * 64) == ("conflict", "", None)
    finally:
        await _close_admission(admission)


@pytest.mark.asyncio
async def test_pending_replay_fails_closed_after_secret_rotation(
    redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    admission = BatchTriggerAdmission(redis_url)
    user_id, organization_id, key, document_id = (uuid4() for _ in range(4))

    async def reserve() -> tuple[str, str, str | None]:
        return await admission.reserve(
            user_id=user_id,
            organization_id=organization_id,
            document_ids=[document_id],
            idempotency_key=key,
            fingerprint="a" * 64,
            document_count=1,
            processable=True,
        )

    try:
        state, _, old_token = await reserve()
        assert state == "new" and old_token
        monkeypatch.setattr(settings, "SECRET_KEY", settings.SECRET_KEY + "rotated")
        assert await reserve() == ("pending", "", None)
        assert admission._redis is not None
        assert (
            await admission._redis.get(
                "trigger_batch:capability:"
                + hashlib.sha256(old_token.encode()).hexdigest()
            )
            is not None
        )
    finally:
        await _close_admission(admission)


@pytest.mark.asyncio
async def test_concurrent_requests_share_document_unit_quota(redis_url: str) -> None:
    # Mutation proof: remove only the document-limit comparison in
    # batch_trigger_admission.py:163 while retaining the run limit. Run
    # PYTHONPATH=backend python -m pytest -q backend/tests/unit/services/test_batch_trigger_admission.py::test_concurrent_requests_share_document_unit_quota
    # It fails with 5 rather than 2 new reservations; restore source byte for
    # byte, rerun, and observe 1 passed (isolated Redis, 2026-12-12).
    admission = BatchTriggerAdmission(redis_url)
    user_id = uuid4()
    organization_id = uuid4()
    document_ids = [uuid4() for _ in range(25)]
    try:
        outcomes = await asyncio.gather(
            *[
                admission.reserve(
                    user_id=user_id,
                    organization_id=organization_id,
                    document_ids=document_ids,
                    idempotency_key=uuid4(),
                    fingerprint="a" * 64,
                    document_count=25,
                    processable=True,
                )
                for _ in range(8)
            ]
        )
        assert [state for state, _, _ in outcomes].count("new") == 2
        assert [state for state, _, _ in outcomes].count("limited") == 6
    finally:
        await _close_admission(admission)


@pytest.mark.asyncio
async def test_concurrent_trigger_and_direct_routes_share_one_atomic_quota(
    redis_url: str,
) -> None:
    """Mutation proof for shared keys at
    backend/src/services/processing/batch_trigger_admission.py:439.

    Replace only reserve_direct's ``_work_quota_keys`` with distinct ``direct:``
    document/run keys, then run
    ``PYTHONPATH=backend pytest -q backend/tests/unit/services/test_batch_trigger_admission.py::test_concurrent_trigger_and_direct_routes_share_one_atomic_quota``.
    Four reservations succeed instead of two; byte-identical restoration passes.
    """
    admission = BatchTriggerAdmission(redis_url)
    user_id, organization_id = uuid4(), uuid4()

    async def trigger() -> bool:
        state, _, _ = await admission.reserve(
            user_id=user_id,
            organization_id=organization_id,
            document_ids=[uuid4() for _ in range(25)],
            idempotency_key=uuid4(),
            fingerprint="a" * 64,
            document_count=25,
            processable=True,
        )
        return state == "new"

    async def direct() -> bool:
        return await admission.reserve_direct(
            user_id=user_id, organization_id=organization_id, document_count=25
        )

    try:
        outcomes = await asyncio.gather(
            *(call() for _ in range(4) for call in (trigger, direct))
        )
        assert outcomes.count(True) == 2
        assert outcomes.count(False) == 6
        # A single route cannot recover a second budget after the other spent it.
        assert await direct() is False
        assert await trigger() is False
    finally:
        await _close_admission(admission)


@pytest.mark.parametrize("first_count", [26, 50])
@pytest.mark.asyncio
async def test_direct_reservation_accepts_26_to_50_and_debits_atomically(
    redis_url: str, first_count: int
) -> None:
    admission = BatchTriggerAdmission(redis_url)
    user_id, organization_id = uuid4(), uuid4()
    try:
        assert await admission.reserve_direct(
            user_id=user_id,
            organization_id=organization_id,
            document_count=first_count,
        )
        if first_count < 50:
            assert await admission.reserve_direct(
                user_id=user_id,
                organization_id=organization_id,
                document_count=50 - first_count,
            )
        assert not await admission.reserve_direct(
            user_id=user_id, organization_id=organization_id, document_count=1
        )
        with pytest.raises(ValueError):
            await admission.reserve_direct(
                user_id=user_id, organization_id=organization_id, document_count=51
            )
        assert admission._redis is not None
        assert await admission._redis.get(f"trigger_batch:{user_id}:documents") == "50"
    finally:
        await _close_admission(admission)


@pytest.mark.asyncio
async def test_single_direct_starts_share_the_trigger_run_limit(redis_url: str) -> None:
    admission = BatchTriggerAdmission(redis_url)
    user_id, organization_id = uuid4(), uuid4()
    try:
        for _ in range(4):
            assert await admission.reserve_direct(
                user_id=user_id, organization_id=organization_id, document_count=1
            )
        state, _, _ = await admission.reserve(
            user_id=user_id,
            organization_id=organization_id,
            document_ids=[uuid4()],
            idempotency_key=uuid4(),
            fingerprint="a" * 64,
            document_count=1,
            processable=True,
        )
        assert state == "new"
        assert not await admission.reserve_direct(
            user_id=user_id, organization_id=organization_id, document_count=1
        )
    finally:
        await _close_admission(admission)


@pytest.mark.asyncio
async def test_retry_route_fails_closed_when_five_shared_runs_are_spent(
    redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    admission = BatchTriggerAdmission(redis_url)
    user_id, organization_id, job_id = uuid4(), uuid4(), uuid4()
    actor = SimpleNamespace(id=user_id, has_permission=lambda _: True)
    selection = MagicMock()
    selection.all.return_value = [(job_id, None, JobType.CLEANUP)]
    db = SimpleNamespace(
        execute=AsyncMock(return_value=selection), rollback=AsyncMock()
    )
    queue = AsyncMock(return_value=True)
    monkeypatch.setattr(
        retry_mod, "lock_live_processing_actor", AsyncMock(return_value=actor)
    )
    monkeypatch.setattr(
        processing_mod.batch_trigger_admission,
        "reserve_direct",
        admission.reserve_direct,
    )
    try:
        for _ in range(5):
            assert await admission.reserve_direct(
                user_id=user_id, organization_id=organization_id, document_count=1
            )
        with pytest.raises(HTTPException) as error:
            await processing_mod.retry_failed_jobs(
                processing_mod.RetryProcessingRequest(
                    job_ids=None, organization_wide=True
                ),
                current_user=cast(Any, actor),
                organization=cast(Any, SimpleNamespace(id=organization_id)),
                processing_service=cast(
                    Any, SimpleNamespace(queue_processing_job=queue)
                ),
                db=cast(Any, db),
            )
        assert error.value.status_code == 429
        queue.assert_not_awaited()
    finally:
        await _close_admission(admission)


@pytest.mark.asyncio
async def test_org_move_cannot_reset_existing_user_quota_keys(redis_url: str) -> None:
    admission = BatchTriggerAdmission(redis_url)
    user_id, original_org, new_org = uuid4(), uuid4(), uuid4()
    try:
        for _ in range(5):
            assert await admission.reserve_direct(
                user_id=user_id, organization_id=original_org, document_count=1
            )
        assert not await admission.reserve_direct(
            user_id=user_id, organization_id=new_org, document_count=1
        )
        assert admission._redis is not None
        assert await admission._redis.get(f"trigger_batch:{user_id}:documents") == "5"
        assert await admission._redis.get(f"trigger_batch:{user_id}:runs") == "5"
    finally:
        await _close_admission(admission)


@pytest.mark.asyncio
async def test_run_count_limits_tiny_batches(redis_url: str) -> None:
    admission = BatchTriggerAdmission(redis_url)
    user_id = uuid4()
    organization_id = uuid4()
    document_id = uuid4()
    try:
        outcomes = [
            await admission.reserve(
                user_id=user_id,
                organization_id=organization_id,
                document_ids=[document_id],
                idempotency_key=uuid4(),
                fingerprint="a" * 64,
                document_count=1,
                processable=True,
            )
            for _ in range(6)
        ]
        assert [state for state, _, _ in outcomes] == ["new"] * 5 + ["limited"]
    finally:
        await _close_admission(admission)


@pytest.mark.asyncio
async def test_redis_outage_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    admission = BatchTriggerAdmission("redis://127.0.0.1:1")

    async def unavailable() -> None:
        raise OSError("unavailable")

    monkeypatch.setattr(admission, "_client", unavailable)
    with pytest.raises(BatchAdmissionError) as exc:
        await admission.reserve(
            user_id=uuid4(),
            organization_id=uuid4(),
            document_ids=[uuid4()],
            idempotency_key=uuid4(),
            fingerprint="a" * 64,
            document_count=1,
            processable=True,
        )
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_unprocessable_new_batch_does_not_debit_quota(redis_url: str) -> None:
    admission = BatchTriggerAdmission(redis_url)
    user_id, key = uuid4(), uuid4()
    organization_id = uuid4()
    document_ids = [uuid4() for _ in range(25)]
    try:
        assert await admission.reserve(
            user_id=user_id,
            organization_id=organization_id,
            document_ids=document_ids,
            idempotency_key=key,
            fingerprint="a" * 64,
            document_count=25,
            processable=False,
        ) == ("unprocessable", "", None)
        state, _, token = await admission.reserve(
            user_id=user_id,
            organization_id=organization_id,
            document_ids=document_ids,
            idempotency_key=key,
            fingerprint="a" * 64,
            document_count=25,
            processable=True,
        )
        assert state == "new" and token is not None
        await admission.complete(
            user_id=user_id,
            idempotency_key=key,
            fingerprint="a" * 64,
            run_id="run_original",
        )
        assert await admission.reserve(
            user_id=user_id,
            organization_id=organization_id,
            document_ids=document_ids,
            idempotency_key=key,
            fingerprint="a" * 64,
            document_count=25,
            processable=False,
        ) == ("existing", "run_original", None)
    finally:
        await _close_admission(admission)


@pytest.mark.asyncio
async def test_capability_only_starts_approved_document_once_and_polls_bound_job(
    redis_url: str,
) -> None:
    admission = BatchTriggerAdmission(redis_url)
    user_id, organization_id, document_id, key, job_id = (uuid4() for _ in range(5))
    try:
        state, _, token = await admission.reserve(
            user_id=user_id,
            organization_id=organization_id,
            document_ids=[document_id],
            idempotency_key=key,
            fingerprint="a" * 64,
            document_count=1,
            processable=True,
        )
        assert state == "new" and token is not None
        cap_key = (
            "trigger_batch:capability:" + hashlib.sha256(token.encode()).hexdigest()
        )
        assert admission._redis is not None
        assert 0 < await admission._redis.ttl(cap_key) <= CAPABILITY_TTL_SECONDS
        stored_capability = await admission._redis.get(cap_key)
        assert stored_capability is not None
        assert token not in stored_capability
        with pytest.raises(BatchAdmissionError) as wrong_document:
            await admission.claim_document(token, uuid4())
        assert wrong_document.value.status_code == 404
        capability = await admission.claim_document(token, document_id)
        assert (capability.user_id, capability.organization_id) == (
            user_id,
            organization_id,
        )
        assert await admission.claim_document(token, document_id) == capability
        assert await admission.lookup_document(token, document_id) == capability
        await admission.bind_job(token, document_id, job_id)
        assert await admission.lookup_job(token, job_id) == (capability, document_id)
        other_state, _, other_token = await admission.reserve(
            user_id=user_id,
            organization_id=organization_id,
            document_ids=[document_id],
            idempotency_key=uuid4(),
            fingerprint="b" * 64,
            document_count=1,
            processable=True,
        )
        assert other_state == "new" and other_token is not None
        for invalid_token, invalid_job in ((token, uuid4()), (other_token, job_id)):
            with pytest.raises(BatchAdmissionError) as wrong_job:
                await admission.lookup_job(invalid_token, invalid_job)
            assert wrong_job.value.status_code == 404
    finally:
        await _close_admission(admission)
