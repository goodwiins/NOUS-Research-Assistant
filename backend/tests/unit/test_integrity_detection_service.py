"""Tests for the AI Integrity Detection service."""

import asyncio
import os
import socket
import struct
import threading
import time
from contextlib import nullcontext
from functools import partial
from multiprocessing import get_context
from multiprocessing.synchronize import Event as ProcessEvent
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.services.documents.integrity_detection_service import (
    IntegrityCapacityError,
    IntegrityDetectionService,
    IntegrityInputTooLargeError,
    IntegrityTimeBudgetError,
    IntegrityWorkerError,
    _read_child_message,
    _send_child_message,
)


def test_split_into_segments():
    service = IntegrityDetectionService.__new__(IntegrityDetectionService)
    text = " ".join(["word"] * 1000)
    segments = service._split_into_segments(text, max_words=100)
    assert len(segments) > 1
    for seg in segments:
        assert len(seg.split()) <= 100


def test_split_short_text():
    service = IntegrityDetectionService.__new__(IntegrityDetectionService)
    text = "This is a short text."
    segments = service._split_into_segments(text, max_words=100)
    assert len(segments) == 1


def test_split_exact_boundary():
    service = IntegrityDetectionService.__new__(IntegrityDetectionService)
    text = " ".join(["word"] * 100)
    segments = service._split_into_segments(text, max_words=100)
    assert len(segments) == 1


def test_aggregate_scores():
    service = IntegrityDetectionService.__new__(IntegrityDetectionService)
    segment_scores = [
        {"text_preview": "First...", "ai_probability": 0.8, "length": 100},
        {"text_preview": "Second...", "ai_probability": 0.4, "length": 200},
    ]
    avg = service._aggregate_scores(segment_scores)
    assert abs(avg - 0.5333) < 0.01


def test_aggregate_scores_empty():
    service = IntegrityDetectionService.__new__(IntegrityDetectionService)
    assert service._aggregate_scores([]) == 0.0


def test_aggregate_scores_zero_length_segments():
    service = IntegrityDetectionService.__new__(IntegrityDetectionService)
    scores = [{"text_preview": "...", "ai_probability": 0.9, "length": 0}]
    assert service._aggregate_scores(scores) == 0.0


def test_analyze_uses_fake_class_probability_for_ai_score(monkeypatch):
    """Class 0 (Fake), not class 1 (Real), is the AI-generated score."""

    class Probability:
        def __init__(self, value):
            self.value = value

        def item(self):
            return self.value

    fake_torch = SimpleNamespace(
        no_grad=nullcontext,
        nn=SimpleNamespace(
            functional=SimpleNamespace(
                softmax=lambda logits, dim: [[Probability(0.9), Probability(0.1)]]
            )
        ),
    )
    monkeypatch.setitem(__import__("sys").modules, "torch", fake_torch)

    service = IntegrityDetectionService()
    service._tokenizer = lambda *args, **kwargs: {"input_ids": [1]}
    service._model = lambda **kwargs: SimpleNamespace(logits=object())

    result = service._analyze_sync("generated text")

    assert result["ai_probability"] == 0.9
    assert result["human_probability"] == 0.1


def _synthetic_worker(
    connection: socket.socket, *, started: ProcessEvent | None = None
) -> None:
    """A cached fake model with separate load and forward hang points."""
    loaded = False
    try:
        while True:
            try:
                text = _read_child_message(connection)
            except EOFError:
                return
            if text == "ready":
                _send_child_message(connection, ("ok", {"text": text}))
                continue
            if not loaded:
                if text == "hang-load":
                    if started is not None:
                        started.set()
                    time.sleep(10)
                loaded = True
            if text == "hang-forward":
                if started is not None:
                    started.set()
                time.sleep(10)
            if text == "model-error":
                _send_child_message(connection, ("error", None))
            else:
                _send_child_message(connection, ("ok", {"text": text}))
    finally:
        connection.close()


def _never_read_worker(connection: socket.socket, *, ready: ProcessEvent) -> None:
    ready.set()
    time.sleep(10)
    connection.close()


def _partial_response_worker(
    connection: socket.socket, *, ready: ProcessEvent, started: ProcessEvent
) -> None:
    ready.set()
    try:
        _read_child_message(connection)
        connection.sendall(struct.pack("!I", 128) + b'{"partial":')
        started.set()
        time.sleep(10)
    finally:
        connection.close()


def _crash_worker(connection: socket.socket) -> None:
    _read_child_message(connection)
    os._exit(17)


def _length_worker(connection: socket.socket) -> None:
    text = _read_child_message(connection)
    _send_child_message(connection, ("ok", {"characters": len(text)}))
    try:
        _read_child_message(connection)
    except EOFError:
        pass
    finally:
        connection.close()


async def _wait_for_worker_reap(
    service: IntegrityDetectionService, old_pid: int
) -> None:
    for _ in range(100):
        if all(worker.process.pid != old_pid for worker in service._workers):
            return
        await asyncio.sleep(0.02)
    pytest.fail("classifier process was not reaped")


def test_analyze_rejects_oversized_text_before_spawning_worker():
    service = IntegrityDetectionService()
    try:
        with pytest.raises(IntegrityInputTooLargeError):
            asyncio.run(service.analyze("word " * (service.MAX_SEGMENTS * 380 + 1)))
        with pytest.raises(IntegrityInputTooLargeError):
            asyncio.run(service.analyze("x" * (service.MAX_TEXT_CHARACTERS + 1)))
        assert not service._workers
    finally:
        service.close()


def test_maximum_control_character_input_fits_child_frame():
    service = IntegrityDetectionService(worker_target=_length_worker)
    try:
        result = asyncio.run(service.analyze("\x00" * service.MAX_TEXT_CHARACTERS))
        assert result == {"characters": service.MAX_TEXT_CHARACTERS}
    finally:
        service.close()


@pytest.mark.parametrize("hang_point", ["hang-load", "hang-forward"])
def test_hung_classifier_is_reaped_and_replacement_recovers(hang_point):
    started = get_context("spawn").Event()
    service = IntegrityDetectionService(
        worker_target=partial(_synthetic_worker, started=started)
    )

    async def run():
        # Start the process before shrinking the clock so this test reaches
        # the intended model-load/forward hang even on slow CI hosts.
        assert await service.analyze("ready") == {"text": "ready"}
        if hang_point == "hang-forward":
            assert await service.analyze("warm") == {"text": "warm"}
        normal_budget = service.MAX_ANALYSIS_SECONDS
        service.MAX_ANALYSIS_SECONDS = 2.0
        pending = asyncio.create_task(service.analyze(hang_point))
        for _ in range(100):
            if service._workers:
                break
            await asyncio.sleep(0.01)
        assert service._workers
        old_worker = next(iter(service._workers))
        assert await asyncio.wait_for(asyncio.to_thread(started.wait), 2)
        with pytest.raises(IntegrityTimeBudgetError):
            await pending
        assert old_worker.process.pid is not None
        await _wait_for_worker_reap(service, old_worker.process.pid)
        assert not old_worker.process.is_alive()
        assert old_worker.process.exitcode is not None
        service.MAX_ANALYSIS_SECONDS = normal_budget
        assert await service.analyze("recovered") == {"text": "recovered"}
        assert next(iter(service._workers)).process.pid != old_worker.process.pid

    try:
        asyncio.run(run())
    finally:
        service.close()


def test_classifier_process_reuses_loaded_model_between_requests():
    service = IntegrityDetectionService(worker_target=_synthetic_worker)
    assert service._max_workers == 1

    async def run():
        assert await service.analyze("first") == {"text": "first"}
        first_pid = next(iter(service._workers)).process.pid
        assert await service.analyze("second") == {"text": "second"}
        assert next(iter(service._workers)).process.pid == first_pid
        assert len(service._workers) == 1

    try:
        asyncio.run(run())
    finally:
        service.close()


def test_default_one_worker_has_no_waiting_queue():
    started = get_context("spawn").Event()
    service = IntegrityDetectionService(
        worker_target=partial(_synthetic_worker, started=started)
    )

    async def run():
        assert await service.analyze("ready") == {"text": "ready"}
        pending = asyncio.create_task(service.analyze("hang-forward"))
        try:
            assert await asyncio.wait_for(asyncio.to_thread(started.wait), 2)
            with pytest.raises(IntegrityCapacityError):
                await service.analyze("second")
        finally:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending

    try:
        asyncio.run(run())
    finally:
        service.close()


def test_close_cancels_active_worker_and_reaps_it():
    started = get_context("spawn").Event()
    service = IntegrityDetectionService(
        worker_target=partial(_synthetic_worker, started=started)
    )

    async def run():
        assert await service.analyze("ready") == {"text": "ready"}
        worker = next(iter(service._workers))
        pending = asyncio.create_task(service.analyze("hang-forward"))
        assert await asyncio.wait_for(asyncio.to_thread(started.wait), 2)
        service.close()
        with pytest.raises(IntegrityWorkerError):
            await pending
        assert worker.process.pid is not None
        await _wait_for_worker_reap(service, worker.process.pid)
        assert worker.process.exitcode is not None
        with pytest.raises(IntegrityWorkerError):
            await service.analyze("after close")

    try:
        asyncio.run(run())
    finally:
        service.close()


def test_close_retries_a_previously_unreaped_child(monkeypatch):
    service = IntegrityDetectionService(worker_target=_synthetic_worker)
    original_reap = service._stop_and_reap
    attempts = 0

    def fail_first_reap(worker):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return False
        return original_reap(worker)

    monkeypatch.setattr(service, "_stop_and_reap", fail_first_reap)

    async def run():
        assert await service.analyze("ready") == {"text": "ready"}
        service.MAX_ANALYSIS_SECONDS = 1.0
        worker = next(iter(service._workers))
        with pytest.raises(IntegrityTimeBudgetError):
            await service.analyze("hang-forward")
        for _ in range(100):
            if worker not in service._busy_workers:
                break
            await asyncio.sleep(0.02)
        assert worker in service._workers
        assert worker.process.is_alive()
        service.close()
        assert attempts == 2
        assert worker.process.exitcode is not None

    try:
        asyncio.run(run())
    finally:
        service.close()


@pytest.mark.parametrize("failure", ["never-read", "partial-response"])
def test_ipc_stall_is_reaped_before_capacity_recovers(failure, monkeypatch):
    ready = get_context("spawn").Event()
    started = get_context("spawn").Event()
    target = (
        partial(_never_read_worker, ready=ready)
        if failure == "never-read"
        else partial(_partial_response_worker, ready=ready, started=started)
    )
    service = IntegrityDetectionService(worker_target=target)

    async def run():
        # Keep process creation outside the short budget. The never-read case
        # sends the largest accepted Unicode input, larger than socket capacity.
        old_worker = service._spawn_worker()
        service._workers.add(old_worker)
        service._idle_workers.append(old_worker)
        assert await asyncio.wait_for(asyncio.to_thread(ready.wait), 5)
        read_started = threading.Event()
        if failure == "never-read":
            old_worker.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            original_read = service._read_response

            def track_read(*args, **kwargs):
                read_started.set()
                return original_read(*args, **kwargs)

            monkeypatch.setattr(service, "_read_response", track_read)
        normal_budget = service.MAX_ANALYSIS_SECONDS
        service.MAX_ANALYSIS_SECONDS = 1.0
        text = (
            "😀" * service.MAX_TEXT_CHARACTERS
            if failure == "never-read"
            else "document"
        )
        pending = asyncio.create_task(service.analyze(text))
        if failure == "partial-response":
            assert await asyncio.wait_for(asyncio.to_thread(started.wait), 1)
        with pytest.raises(IntegrityTimeBudgetError):
            await pending
        if failure == "never-read":
            assert not read_started.is_set(), "send completed despite unread input"
        assert old_worker.process.pid is not None
        await _wait_for_worker_reap(service, old_worker.process.pid)
        assert old_worker.process.exitcode is not None
        assert not old_worker.process.is_alive()
        service._worker_target = _synthetic_worker
        service.MAX_ANALYSIS_SECONDS = normal_budget
        assert await service.analyze("recovered") == {"text": "recovered"}
        assert next(iter(service._workers)).process.pid != old_worker.process.pid

    try:
        asyncio.run(run())
    finally:
        service.close()


def test_analyze_limits_two_processes_and_keeps_cancelled_slot_until_reap(monkeypatch):
    service = IntegrityDetectionService(worker_target=_synthetic_worker, max_workers=2)
    service.MAX_ANALYSIS_SECONDS = 3.0
    reap_started = threading.Event()
    allow_reap = threading.Event()
    original_reap = service._stop_and_reap

    def delayed_reap(worker):
        reap_started.set()
        allow_reap.wait(timeout=2)
        return original_reap(worker)

    monkeypatch.setattr(service, "_stop_and_reap", delayed_reap)

    async def run():
        first = asyncio.create_task(service.analyze("hang-forward"))
        second = asyncio.create_task(service.analyze("hang-forward"))
        try:
            for _ in range(100):
                if len(service._workers) == 2:
                    break
                await asyncio.sleep(0.02)
            assert len(service._workers) == 2
            with pytest.raises(IntegrityCapacityError):
                await service.analyze("third")

            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert await asyncio.wait_for(asyncio.to_thread(reap_started.wait), 1)
            # The cancelled waiter is gone, but its child still occupies the
            # slot until terminate/join has completed.
            with pytest.raises(IntegrityCapacityError):
                await service.analyze("fourth")
        finally:
            allow_reap.set()
            second.cancel()
            try:
                await second
            except asyncio.CancelledError:
                pass
        for _ in range(100):
            try:
                result = await service.analyze("recovered")
            except IntegrityCapacityError:
                await asyncio.sleep(0.02)
            else:
                assert result == {"text": "recovered"}
                break
        else:
            pytest.fail("cancelled classifier slots were not recovered")

    try:
        asyncio.run(run())
    finally:
        allow_reap.set()
        service.close()


def test_analyze_replaces_worker_after_model_failure():
    service = IntegrityDetectionService(worker_target=_synthetic_worker)

    async def run():
        with pytest.raises(IntegrityWorkerError):
            await service.analyze("model-error")
        assert await service.analyze("recovered") == {"text": "recovered"}

    try:
        asyncio.run(run())
    finally:
        service.close()


def test_analyze_reaps_crashed_worker_and_recovers():
    service = IntegrityDetectionService(worker_target=_crash_worker)

    async def run():
        with pytest.raises(IntegrityWorkerError):
            await service.analyze("cause crash")
        service._worker_target = _synthetic_worker
        assert await service.analyze("recovered") == {"text": "recovered"}

    try:
        asyncio.run(run())
    finally:
        service.close()


def test_analyze_stops_before_another_segment_after_time_budget(monkeypatch):
    class Probability:
        def item(self):
            return 0.5

    fake_torch = SimpleNamespace(
        no_grad=nullcontext,
        nn=SimpleNamespace(
            functional=SimpleNamespace(
                softmax=lambda logits, dim: [[Probability(), Probability()]]
            )
        ),
    )
    monkeypatch.setitem(__import__("sys").modules, "torch", fake_torch)

    service = IntegrityDetectionService()
    service._tokenizer = lambda *args, **kwargs: {"input_ids": [1]}
    service._model = Mock(return_value=SimpleNamespace(logits=object()))
    monkeypatch.setattr(service, "_split_into_segments", lambda text: ["one", "two"])

    ticks = iter([0.0, 1.0, 2.0, 61.0])
    with monkeypatch.context() as clock_patch:
        clock_patch.setattr(
            "src.services.documents.integrity_detection_service.monotonic",
            lambda: next(ticks),
        )
        with pytest.raises(IntegrityTimeBudgetError):
            service._analyze_sync("one two")

    service._model.assert_called_once()
