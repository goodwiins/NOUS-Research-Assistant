"""Tests for the AI Integrity Detection service."""

import asyncio
import threading
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.services.documents.integrity_detection_service import (
    IntegrityCapacityError,
    IntegrityDetectionService,
    IntegrityInputTooLargeError,
    IntegrityTimeBudgetError,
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


def test_analyze_rejects_oversized_text_before_loading_model(monkeypatch):
    service = IntegrityDetectionService()
    inference = Mock()
    monkeypatch.setattr(service, "_analyze_sync", inference)

    with pytest.raises(IntegrityInputTooLargeError):
        asyncio.run(service.analyze("word " * (service.MAX_SEGMENTS * 380 + 1)))
    with pytest.raises(IntegrityInputTooLargeError):
        asyncio.run(service.analyze("x" * (service.MAX_TEXT_CHARACTERS + 1)))

    inference.assert_not_called()


def test_analyze_limits_parallel_inference_even_after_request_cancellation(monkeypatch):
    service = IntegrityDetectionService()
    release = threading.Event()
    both_started = threading.Event()
    started = 0
    lock = threading.Lock()

    def inference(text):
        nonlocal started
        with lock:
            started += 1
            if started == service.MAX_CONCURRENT_ANALYSES:
                both_started.set()
        release.wait(timeout=5)
        return {"text": text}

    monkeypatch.setattr(service, "_analyze_sync", inference)

    async def run():
        first = asyncio.create_task(service.analyze("one"))
        second = asyncio.create_task(service.analyze("two"))
        try:
            assert await asyncio.wait_for(asyncio.to_thread(both_started.wait), 2)
            with pytest.raises(IntegrityCapacityError):
                await service.analyze("three")

            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            # A cancelled HTTP task does not free a slot while its executor
            # thread is still running.
            with pytest.raises(IntegrityCapacityError):
                await service.analyze("four")
        finally:
            release.set()
        assert await second == {"text": "two"}
        # Completion callbacks release the permits after the executor exits.
        await asyncio.sleep(0)
        assert await service.analyze("five") == {"text": "five"}

    asyncio.run(run())


def test_analyze_releases_capacity_after_model_failure(monkeypatch):
    service = IntegrityDetectionService()

    def fail(_text):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(service, "_analyze_sync", fail)
    with pytest.raises(RuntimeError, match="model unavailable"):
        asyncio.run(service.analyze("first"))

    monkeypatch.setattr(service, "_analyze_sync", lambda text: {"text": text})
    assert asyncio.run(service.analyze("second")) == {"text": "second"}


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
