"""Audit logging must never retain a reusable Trigger batch capability."""

from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI

from src.middleware.audit import AuditMiddleware

pytestmark = pytest.mark.unit


def test_trigger_batch_capability_header_is_redacted_case_insensitively() -> None:
    middleware = AuditMiddleware(FastAPI(), audit_service=MagicMock())
    headers = {
        "X-Trigger-Batch-Capability": "c" * 43,
        "x-trigger-batch-capability": "d" * 43,
        "x-custom": "visible",
    }

    masked = middleware._mask_sensitive_headers(headers)

    assert masked == {
        "X-Trigger-Batch-Capability": "[REDACTED]",
        "x-trigger-batch-capability": "[REDACTED]",
        "x-custom": "visible",
    }
    assert "c" * 43 not in repr(masked)
    assert "d" * 43 not in repr(masked)
