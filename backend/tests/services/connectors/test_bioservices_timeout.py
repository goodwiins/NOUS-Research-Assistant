"""Regression: BioServices lookups are time-bounded.

search() ran the blocking bioservices call via asyncio.to_thread with NO
timeout, so a hung upstream pinned a worker in the shared executor and could
exhaust the pool (stalling every other to_thread caller). search() now wraps
the call in asyncio.wait_for and returns [] on timeout.
"""

import asyncio
import gc
import threading
import time

import pytest

from src.services.connectors import bioservices_bridge as bb


@pytest.mark.asyncio
async def test_search_returns_empty_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bb, "_bioservices_available", lambda: True)
    monkeypatch.setattr(bb, "_BIOSERVICES_TIMEOUT_SECONDS", 0.05)

    conn = bb.BioServicesBridgeConnector()

    def _slow(*_args: object, **_kwargs: object) -> list:
        time.sleep(0.5)  # blocks past the 0.05s bound
        return ["should-not-arrive"]

    monkeypatch.setattr(conn, "_sync_search", _slow)

    results = await conn.search("braf", filters={"service": "kegg"})
    assert results == []


@pytest.mark.asyncio
async def test_search_returns_results_within_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bb, "_bioservices_available", lambda: True)
    monkeypatch.setattr(bb, "_BIOSERVICES_TIMEOUT_SECONDS", 5.0)

    conn = bb.BioServicesBridgeConnector()
    sentinel = ["ok"]
    monkeypatch.setattr(conn, "_sync_search", lambda *a, **k: sentinel)

    results = await conn.search("braf", filters={"service": "kegg"})
    assert results == sentinel


@pytest.mark.asyncio
async def test_late_worker_failure_after_timeout_is_observed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bb, "_bioservices_available", lambda: True)
    monkeypatch.setattr(bb, "_BIOSERVICES_TIMEOUT_SECONDS", 0.01)
    conn = bb.BioServicesBridgeConnector()
    worker_done = threading.Event()

    def fail_late(*_args: object) -> list:
        time.sleep(0.05)
        worker_done.set()
        raise RuntimeError("late provider failure")

    monkeypatch.setattr(conn, "_sync_search", fail_late)
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    unobserved: list[dict] = []
    loop.set_exception_handler(lambda _loop, context: unobserved.append(context))
    try:
        assert await conn.search("braf", filters={"service": "kegg"}) == []
        assert await asyncio.to_thread(worker_done.wait, 1)
        await asyncio.sleep(0.02)
        gc.collect()
        await asyncio.sleep(0)
        assert unobserved == []
    finally:
        loop.set_exception_handler(previous_handler)
