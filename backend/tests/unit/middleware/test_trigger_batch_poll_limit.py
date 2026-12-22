"""Trigger child polling has a verified-capability budget and IP abuse cap."""

import hashlib
import time
from collections import defaultdict
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.middleware import rate_limiting
from src.middleware.multi_tenancy import MultiTenancyMiddleware
from src.middleware.rate_limiting import ApiRateLimitMiddleware
from src.services.processing.batch_trigger_admission import BatchAdmissionError

pytestmark = pytest.mark.unit


class CountingLimiter:
    def __init__(self) -> None:
        self.counts: dict[str, int] = defaultdict(int)
        self.calls: list[tuple[str, int, int]] = []

    async def is_allowed(
        self, *, key: str, limit: int, window: int
    ) -> tuple[bool, dict]:
        self.calls.append((key, limit, window))
        current = self.counts[key]
        allowed = current < limit
        if allowed:
            self.counts[key] += 1
        return allowed, {
            "limit": limit,
            "window": window,
            "current_requests": current,
            "reset_time": time.time() + window,
            "retry_after": 1,
        }


def test_mounted_trigger_poll_budget_distinguishes_verified_cap_from_ip(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    job_id = uuid4()
    path = f"/api/v1/processing/trigger-batch/jobs/{job_id}"
    valid, invalid = "c" * 43, "d" * 43
    lookup = AsyncMock()

    async def verify(token: str, requested_job: object) -> tuple[object, object]:
        assert requested_job == job_id
        if token != valid:
            raise BatchAdmissionError(404, "Batch work not found")
        return object(), object()

    lookup.side_effect = verify
    monkeypatch.setattr(rate_limiting.batch_trigger_admission, "lookup_job", lookup)
    limiter = CountingLimiter()
    app = FastAPI()

    @app.get(path)
    async def poll() -> dict[str, bool]:
        return {"ok": True}

    app.add_middleware(ApiRateLimitMiddleware, limiter=limiter)
    app.add_middleware(MultiTenancyMiddleware)
    cap_key = f"api:trigger_batch_poll:cap:{hashlib.sha256(valid.encode()).hexdigest()}"
    ip_key = "api:trigger_batch_poll_ip:testclient"
    invalid_ip_key = "api:default:testclient"

    with TestClient(app) as client:
        assert (
            client.get(path, headers={"X-Trigger-Batch-Capability": valid}).status_code
            == 200
        )
        assert limiter.calls[-2:] == [(ip_key, 20000, 300), (cap_key, 1800, 300)]
        assert valid not in repr(limiter.calls)

        # A full 25-child batch makes 1,500 polls in five minutes; the next
        # valid poll must still be accepted while 1,800 is a firm cap.
        limiter.counts[cap_key] = 1500
        assert (
            client.get(path, headers={"X-Trigger-Batch-Capability": valid}).status_code
            == 200
        )
        limiter.counts[cap_key] = 1800
        assert (
            client.get(path, headers={"X-Trigger-Batch-Capability": valid}).status_code
            == 429
        )

        # Rotating a random 43-character header never creates another cap key.
        limiter.counts[invalid_ip_key] = 600
        assert (
            client.get(
                path, headers={"X-Trigger-Batch-Capability": invalid}
            ).status_code
            == 429
        )
        assert limiter.calls[-2:] == [(ip_key, 20000, 300), (invalid_ip_key, 600, 300)]
        assert (
            client.get(
                path, headers={"X-Trigger-Batch-Capability": "e" * 43}
            ).status_code
            == 429
        )
        assert limiter.calls[-2:] == [(ip_key, 20000, 300), (invalid_ip_key, 600, 300)]
        assert invalid not in repr(limiter.calls)

        # Even valid capabilities have a shared egress ceiling. It is checked
        # before the Redis capability lookup, so a flood cannot evade it.
        limiter.counts[ip_key] = 20000
        prior_lookups = lookup.await_count
        assert (
            client.get(path, headers={"X-Trigger-Batch-Capability": valid}).status_code
            == 429
        )
        assert lookup.await_count == prior_lookups

        limiter.counts[ip_key] = 0
        lookup.side_effect = BatchAdmissionError(503, "Batch admission unavailable")
        assert (
            client.get(path, headers={"X-Trigger-Batch-Capability": valid}).status_code
            == 503
        )

    assert valid not in caplog.text
    assert invalid not in caplog.text


def test_mounted_trigger_start_budget_uses_verified_cap_and_shared_ip(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    document_id = uuid4()
    path = f"/api/v1/processing/trigger-batch/documents/{document_id}/process"
    alternate_paths = (
        f"/api/v1/processing/trigger-batch/documents/{document_id.hex}/process",
        f"/api/v1/processing/trigger-batch/documents/{{{document_id}}}/process",
        f"/api/v1/processing/trigger-batch/documents/urn:uuid:{document_id}/process",
    )
    valid, invalid = "c" * 43, "d" * 43
    lookup = AsyncMock()

    async def verify(token: str, requested: object) -> object:
        assert requested == document_id
        if token != valid:
            raise BatchAdmissionError(404, "Batch work not found")
        return object()

    lookup.side_effect = verify
    monkeypatch.setattr(
        rate_limiting.batch_trigger_admission, "lookup_document", lookup
    )
    limiter = CountingLimiter()
    app = FastAPI()

    @app.post("/api/v1/processing/trigger-batch/documents/{document_id}/process")
    async def start(document_id: UUID) -> dict[str, bool]:
        return {"ok": True}

    app.add_middleware(ApiRateLimitMiddleware, limiter=limiter)
    app.add_middleware(MultiTenancyMiddleware)
    cap_key = (
        f"api:trigger_batch_start:cap:{hashlib.sha256(valid.encode()).hexdigest()}"
    )
    ip_key = "api:trigger_batch_start_ip:testclient"
    default_key = "api:default:testclient"

    with TestClient(app) as client:
        assert (
            client.post(path, headers={"X-Trigger-Batch-Capability": valid}).status_code
            == 200
        )
        assert limiter.calls[-2:] == [(ip_key, 20000, 300), (cap_key, 100, 300)]
        for alternate_path in alternate_paths:
            assert (
                client.post(
                    alternate_path,
                    headers={"X-Trigger-Batch-Capability": valid},
                ).status_code
                == 200
            )
            assert limiter.calls[-2:] == [(ip_key, 20000, 300), (cap_key, 100, 300)]
        limiter.counts[cap_key] = 100
        for limited_path in (path, *alternate_paths):
            assert (
                client.post(
                    limited_path, headers={"X-Trigger-Batch-Capability": valid}
                ).status_code
                == 429
            )
        limiter.counts[default_key] = 600
        assert (
            client.post(
                path, headers={"X-Trigger-Batch-Capability": invalid}
            ).status_code
            == 429
        )
        assert limiter.calls[-2:] == [(ip_key, 20000, 300), (default_key, 600, 300)]
        limiter.counts[ip_key] = 20000
        before = lookup.await_count
        assert (
            client.post(path, headers={"X-Trigger-Batch-Capability": valid}).status_code
            == 429
        )
        assert lookup.await_count == before

    assert valid not in caplog.text
    assert invalid not in caplog.text
