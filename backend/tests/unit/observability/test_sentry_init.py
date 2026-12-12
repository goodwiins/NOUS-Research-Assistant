"""Sentry: probe traffic is never traced, and Celery reports its own errors.

On 2026-11-08 dev ran SENTRY_TRACES_SAMPLE_RATE=1.0, every kubelet probe became
a transaction, and the quota ran out. Celery never called ``init_sentry``, so
worker and beat failures never reached Sentry at all.

Mutation check: return ``rate`` for ``/health`` paths in ``_make_traces_sampler``,
check ``parent_sampled`` before the probe-path exclusion (GOO-619), or drop the ``celeryd_init`` receiver in ``celery_app.py``, and this file fails.
"""

from __future__ import annotations

import importlib
import logging
from typing import Any
from unittest.mock import MagicMock

import pytest
import sentry_sdk
from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.testclient import TestClient
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration

from src.observability import sentry

pytestmark = pytest.mark.unit


def _asgi(path: str) -> dict[str, Any]:
    return {"asgi_scope": {"type": "http", "path": path}}


def test_trigger_batch_capability_is_scrubbed_before_sentry_send() -> None:
    event = {
        "request": {
            "headers": {
                "X-Trigger-Batch-Capability": "c" * 43,
                "x-trigger-batch-capability": "d" * 43,
                "x-custom": "visible",
            }
        }
    }

    scrubbed = sentry._scrub_sensitive(event, {})

    assert scrubbed["request"]["headers"] == {
        "X-Trigger-Batch-Capability": "[Filtered]",
        "x-trigger-batch-capability": "[Filtered]",
        "x-custom": "visible",
    }
    assert "c" * 43 not in repr(scrubbed)
    assert "d" * 43 not in repr(scrubbed)


@pytest.mark.parametrize(
    "path", ["/health", "/health/readiness", "/health/live", "/metrics"]
)
def test_probe_paths_are_never_traced(path: str) -> None:
    assert sentry._make_traces_sampler(1.0)(_asgi(path)) == 0.0


def test_real_requests_use_the_configured_rate() -> None:
    sampler = sentry._make_traces_sampler(0.1)
    assert sampler(_asgi("/api/v1/agent/execute")) == 0.1
    # Celery task transactions carry no ASGI scope.
    assert sampler({"celery_job": {"task": "x"}}) == 0.1


def test_continued_traces_keep_the_parent_decision() -> None:
    sampler = sentry._make_traces_sampler(0.1)
    assert sampler({**_asgi("/api/v1/x"), "parent_sampled": True}) == 1.0
    assert sampler({**_asgi("/api/v1/x"), "parent_sampled": False}) == 0.0
    # Celery tasks continued from a sampled API trace stay sampled.
    assert sampler({"celery_job": {"task": "x"}, "parent_sampled": True}) == 1.0


@pytest.mark.parametrize(
    "path", ["/health", "/health/readiness", "/metrics", "/favicon.ico"]
)
def test_continued_probe_traces_are_still_never_traced(path: str) -> None:
    # GOO-619: a probe carrying a sampled ``sentry-trace`` header must not
    # inherit the parent's decision; the exclusion wins.
    sampler = sentry._make_traces_sampler(0.1)
    assert sampler({**_asgi(path), "parent_sampled": True}) == 0.0


@pytest.fixture
def fresh_sentry(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    monkeypatch.setattr(sentry, "_initialized", False)
    init = MagicMock()
    monkeypatch.setattr(sentry.sentry_sdk, "init", init)
    monkeypatch.setattr(sentry.sentry_sdk, "set_tag", MagicMock())
    for name in ("SENTRY_DSN", "SENTRY_ENVIRONMENT", "ENVIRONMENT"):
        monkeypatch.delenv(name, raising=False)
    return init


def test_missing_dsn_warns_in_a_deployed_environment(
    fresh_sentry: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("SENTRY_ENVIRONMENT", "dev")

    with caplog.at_level(logging.INFO, logger=sentry.logger.name):
        assert sentry.init_sentry(service="nous-celery-worker") is False

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings and "nous-celery-worker" in warnings[0].getMessage()
    fresh_sentry.assert_not_called()


def test_missing_dsn_is_quiet_locally(
    fresh_sentry: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger=sentry.logger.name):
        assert sentry.init_sentry() is False

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_init_uses_the_sampler_and_the_celery_integration(
    fresh_sentry: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.setenv("SENTRY_ENVIRONMENT", "dev")
    monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "0.1")

    assert sentry.init_sentry(service="nous-celery-beat") is True

    kwargs = fresh_sentry.call_args.kwargs
    assert "traces_sample_rate" not in kwargs
    assert kwargs["traces_sampler"](_asgi("/health")) == 0.0
    assert kwargs["traces_sampler"](_asgi("/api/v1/x")) == 0.1
    assert any(
        type(integration).__name__ == "CeleryIntegration"
        for integration in kwargs["integrations"]
    )
    assert kwargs["before_send"] is sentry._scrub_sensitive
    assert kwargs["before_send_transaction"] is sentry._scrub_sensitive
    assert kwargs["include_local_variables"] is False
    sentry.sentry_sdk.set_tag.assert_called_with("service", "nous-celery-beat")


def test_sentry_scrubs_frame_locals_if_an_integration_supplies_them() -> None:
    event = {
        "request": {
            "data": {"title": "private-title-marker"},
            "headers": {"X-Filename": "private-filename-marker.txt"},
        },
        "exception": {
            "values": [{"stacktrace": {"frames": [{"vars": {"x_filename": "secret"}}]}}]
        },
        "threads": {
            "values": [{"stacktrace": {"frames": [{"vars": {"title": "secret"}}]}}]
        },
        "stacktrace": {"frames": [{"vars": {"headers": "secret"}}]},
    }

    result = sentry._scrub_sensitive(event, {})

    assert "private-title-marker" not in repr(result)
    assert "private-filename-marker" not in repr(result)
    assert "secret" not in repr(result)


def test_upload_error_telemetry_drops_multipart_data_and_filename_header() -> None:
    """Safe log text must not acquire private upload fields via Sentry context."""
    events: list[dict[str, Any]] = []
    app = FastAPI()

    @app.post("/api/v1/files/upload")
    async def native_upload(
        file: UploadFile = File(...), title: str = Form(...)
    ) -> None:
        logging.getLogger("upload-telemetry-test").error("File upload failed")
        raise HTTPException(status_code=400, detail="File upload failed")

    @app.post("/v1/assistant/upload-file")
    async def compatibility_upload(
        request: Request, x_filename: str = Header(...)
    ) -> None:
        await request.body()
        logging.getLogger("upload-telemetry-test").error(
            "Compatibility file storage failed"
        )
        raise HTTPException(status_code=503, detail="File upload failed")

    with sentry_sdk.init(
        dsn="https://public@example.invalid/1",
        transport=events.append,
        integrations=[
            StarletteIntegration(),
            FastApiIntegration(),
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        ],
        default_integrations=False,
        send_default_pii=False,
        before_send=sentry._scrub_sensitive,
        before_send_transaction=sentry._scrub_sensitive,
    ):
        with TestClient(app) as client:
            native = client.post(
                "/api/v1/files/upload",
                files={"file": ("private-file-marker.txt", b"data")},
                data={"title": "private-title-marker"},
            )
            compatibility = client.post(
                "/v1/assistant/upload-file",
                headers={"X-Filename": "private-filename-marker.txt"},
                content=b"data",
            )
        sentry_sdk.flush(timeout=2)

    assert native.status_code == 400
    assert compatibility.status_code == 503
    upload_events = [event for event in events if event.get("request")]
    assert len(upload_events) >= 2
    assert all(
        event["request"].get("data", "[Filtered]") == "[Filtered]"
        for event in upload_events
    )
    assert all(
        value == "[Filtered]"
        for event in upload_events
        for key, value in event["request"].get("headers", {}).items()
        if key.lower() == "x-filename"
    )
    captured = repr(upload_events)
    assert "private-title-marker" not in captured
    assert "private-file-marker" not in captured
    assert "private-filename-marker" not in captured


@pytest.mark.parametrize(
    ("signal_name", "service"),
    [("celeryd_init", "nous-celery-worker"), ("beat_init", "nous-celery-beat")],
)
def test_celery_processes_initialise_sentry(
    signal_name: str, service: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from celery import signals

    import src.tasks.celery_app  # noqa: F401 - registers the receivers

    calls: list[str] = []
    monkeypatch.setattr(
        sentry, "init_sentry", lambda service="nous-backend": calls.append(service)
    )

    getattr(signals, signal_name).send(sender=None)

    assert calls == [service]


@pytest.mark.parametrize(
    "receiver_name", ["_init_sentry_in_worker", "_init_sentry_in_beat"]
)
def test_celery_init_failure_does_not_stop_the_worker(
    receiver_name: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Call the receiver directly: Celery's Signal.send already swallows
    # receiver exceptions, so sending the signal would pass even without
    # the receiver's own guard.
    # importlib, not ``from src.tasks import celery_app``: the package
    # re-exports the Celery instance under the module's name.
    celery_app = importlib.import_module("src.tasks.celery_app")

    def _boom(service: str = "nous-backend") -> bool:
        raise RuntimeError("bad dsn")

    monkeypatch.setattr(sentry, "init_sentry", _boom)

    with caplog.at_level(logging.WARNING):
        getattr(celery_app, receiver_name)()  # must not raise

    assert any("Sentry init failed" in r.getMessage() for r in caplog.records)
