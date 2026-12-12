"""Exercise GOO-986's atomic admission against an isolated Redis process."""

import asyncio
import hashlib
import shutil
import socket
import subprocess
import time
from typing import Iterator
from uuid import UUID, uuid4

import pytest

from src.core.config import settings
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
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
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
        f"{prefix}:request:{key}:charged-window",
    ):
        assert await client.pexpire(redis_key, 100)
    await asyncio.sleep(0.15)


@pytest.mark.asyncio
async def test_pending_replay_in_same_window_does_not_debit_full_quota(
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
        ) == ("resume", "", token)
        client = admission._redis
        assert client is not None
        assert await client.get(f"trigger_batch:{user_id}:documents") == "50"
        assert await client.get(f"trigger_batch:{user_id}:runs") == "2"
    finally:
        if admission._redis is not None:
            await admission._redis.aclose()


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
        if admission._redis is not None:
            await admission._redis.aclose()


@pytest.mark.parametrize("limit_kind", ["documents", "runs"])
@pytest.mark.asyncio
async def test_late_pending_replay_denied_at_new_window_limit(
    redis_url: str, limit_kind: str
) -> None:
    # Mutation proof: disable the replay marker check at
    # backend/src/services/processing/batch_trigger_admission.py:171; both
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
        if admission._redis is not None:
            await admission._redis.aclose()


@pytest.mark.asyncio
async def test_pending_marker_expires_with_almost_finished_quota_window(
    redis_url: str,
) -> None:
    # Mutation proof: replace PTTL with a fresh 60-second TTL at
    # backend/src/services/processing/batch_trigger_admission.py:148; run
    # PYTHONPATH=backend pytest -q backend/tests/unit/services/test_batch_trigger_admission.py::test_pending_marker_expires_with_almost_finished_quota_window
    admission = BatchTriggerAdmission(redis_url)
    user_id, organization_id, key = uuid4(), uuid4(), uuid4()
    document_ids = [uuid4() for _ in range(25)]
    try:
        assert (
            await _reserve_batch(
                admission, user_id, organization_id, uuid4(), [uuid4()]
            )
        )[0] == "new"
        client = admission._redis
        assert client is not None
        prefix = f"trigger_batch:{user_id}"
        assert await client.pexpire(f"{prefix}:documents", 500)
        assert await client.pexpire(f"{prefix}:runs", 500)
        assert (
            await _reserve_batch(admission, user_id, organization_id, key, document_ids)
        )[0] == "new"
        marker = f"{prefix}:request:{key}:charged-window"
        assert 0 < await client.pttl(marker) <= 500
        await asyncio.sleep(0.65)
        assert await client.exists(marker) == 0
        for _ in range(2):
            assert (
                await _reserve_batch(
                    admission,
                    user_id,
                    organization_id,
                    uuid4(),
                    [uuid4() for _ in range(25)],
                )
            )[0] == "new"
        assert await _reserve_batch(
            admission, user_id, organization_id, key, document_ids
        ) == ("limited", "", None)
    finally:
        if admission._redis is not None:
            await admission._redis.aclose()


@pytest.mark.asyncio
async def test_same_key_returns_one_run_and_changed_payload_conflicts(
    redis_url: str,
) -> None:
    admission = BatchTriggerAdmission(redis_url)
    user_id, key = uuid4(), uuid4()
    organization_id = uuid4()
    document_ids = [uuid4() for _ in range(25)]

    async def reserve(fingerprint: str = "a" * 64) -> tuple[str, str, str | None]:
        return await admission.reserve(
            user_id=user_id,
            organization_id=organization_id,
            document_ids=document_ids,
            idempotency_key=key,
            fingerprint=fingerprint,
            document_count=25,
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
        # A lost Trigger response can be retried with exactly the same scoped
        # bearer without storing that bearer in Redis or debiting quota again.
        assert await reserve() == ("resume", "", token)
        assert await reserve() == ("resume", "", token)
        assert await reserve() == ("pending", "", None)
        await admission.complete(
            user_id=user_id,
            idempotency_key=key,
            fingerprint="a" * 64,
            run_id="run_original",
        )
        assert await reserve() == ("existing", "run_original", None)
        assert await reserve("b" * 64) == ("conflict", "", None)
    finally:
        if admission._redis is not None:
            await admission._redis.aclose()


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
        if admission._redis is not None:
            await admission._redis.aclose()


@pytest.mark.asyncio
async def test_concurrent_requests_share_document_unit_quota(redis_url: str) -> None:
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
        if admission._redis is not None:
            await admission._redis.aclose()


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
        if admission._redis is not None:
            await admission._redis.aclose()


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
        if admission._redis is not None:
            await admission._redis.aclose()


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
        assert token not in await admission._redis.get(cap_key)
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
        if admission._redis is not None:
            await admission._redis.aclose()
