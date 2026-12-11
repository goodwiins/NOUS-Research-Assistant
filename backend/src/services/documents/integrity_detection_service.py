"""AI Integrity Detection service using RoBERTa classifier."""

import asyncio
import json
import os
import select
import socket
import struct
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from multiprocessing import get_context
from multiprocessing.process import BaseProcess
from time import monotonic
from typing import Any, Callable, Dict, List

import structlog

logger = structlog.get_logger()


def _record_counter(name: str, reason: str | None = None) -> None:
    """Optional telemetry must never prevent a timed-out child from reaping."""
    try:
        from src.observability.metrics import increment_counter

        attributes = {"reason": reason} if reason else None
        increment_counter(name, attributes=attributes)
    except Exception:
        logger.warning("integrity_classifier_metric_unavailable", metric=name)


def _record_busy(delta: int) -> None:
    try:
        from src.observability.metrics import increment_updown_counter

        increment_updown_counter("integrity_classifier_busy_workers", delta)
    except Exception:
        logger.warning(
            "integrity_classifier_metric_unavailable",
            metric="integrity_classifier_busy_workers",
        )


class IntegrityInputTooLargeError(ValueError):
    """The document exceeds the bounded classifier input."""


class IntegrityCapacityError(RuntimeError):
    """All classifier slots in this worker are occupied."""


class IntegrityTimeBudgetError(RuntimeError):
    """The classifier exceeded its hard wall-clock inference time budget."""


class IntegrityWorkerError(RuntimeError):
    """A classifier process failed before returning a complete result."""


@dataclass(eq=False)
class _Worker:
    process: BaseProcess
    connection: socket.socket


class _StopSignal:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.reason = "cancel"

    def stop(self, reason: str) -> None:
        self.reason = reason
        self.event.set()


def _read_child_message(connection: socket.socket) -> Any:
    """Read one framed JSON message in the disposable child process."""
    header = _read_child_bytes(connection, 4)
    size = struct.unpack("!I", header)[0]
    # JSON control escapes can take six bytes per accepted character.
    if size > IntegrityDetectionService.MAX_TEXT_CHARACTERS * 6 + 2:
        raise ValueError("integrity request frame exceeds limit")
    return json.loads(_read_child_bytes(connection, size))


def _read_child_bytes(connection: socket.socket, size: int) -> bytes:
    chunks = []
    while size:
        part = connection.recv(size)
        if not part:
            raise EOFError
        chunks.append(part)
        size -= len(part)
    return b"".join(chunks)


def _send_child_message(connection: socket.socket, message: Any) -> None:
    payload = json.dumps(message, ensure_ascii=False).encode("utf-8")
    connection.sendall(struct.pack("!I", len(payload)) + payload)


def _integrity_worker_main(connection: socket.socket) -> None:
    """Cache one model in this process; send only complete results to the API."""
    service = IntegrityDetectionService()
    try:
        while True:
            try:
                text = _read_child_message(connection)
            except EOFError:
                return
            if not isinstance(text, str):
                return
            response: tuple[str, Any]
            try:
                result = service._analyze_sync(text)
            except Exception:
                # Never send document text or model exception details over IPC.
                response = ("error", None)
            else:
                response = ("ok", result)
            try:
                _send_child_message(connection, response)
            except (BrokenPipeError, OSError):
                return
    finally:
        connection.close()


class IntegrityDetectionService:
    MODEL_NAME = "roberta-base-openai-detector"
    MODEL_REPOSITORY = "openai-community/roberta-base-openai-detector"
    MAX_SEGMENTS = 8
    WORDS_PER_SEGMENT = 380
    MAX_TEXT_CHARACTERS = 32_000
    MAX_CONCURRENT_ANALYSES = 2
    MAX_ANALYSIS_SECONDS = 60.0

    def __init__(
        self,
        worker_target: Callable[[socket.socket], None] = _integrity_worker_main,
        *,
        max_workers: int | None = None,
    ) -> None:
        if max_workers is None:
            max_workers = int(os.getenv("INTEGRITY_CLASSIFIER_WORKERS", "1"))
        if not 1 <= max_workers <= self.MAX_CONCURRENT_ANALYSES:
            raise ValueError("integrity classifier workers must be 1 or 2")
        self._max_workers = max_workers
        self._model: Any = None
        self._tokenizer: Any = None
        self._load_lock = threading.Lock()
        # One service instance is shared by all integrity requests in an API
        # worker. A matching permit and dedicated supervisor thread for each
        # child mean no request can enter an unbounded queue.
        self._inference_slots = threading.BoundedSemaphore(self._max_workers)
        self._supervisors = ThreadPoolExecutor(
            max_workers=self._max_workers,
            thread_name_prefix="integrity-supervisor",
        )
        self._context = get_context("spawn")
        self._worker_target = worker_target
        self._pool_lock = threading.Lock()
        self._workers: set[_Worker] = set()
        self._idle_workers: list[_Worker] = []
        self._busy_workers: set[_Worker] = set()
        self._restart_reasons: list[str] = []
        self._active_stops: set[_StopSignal] = set()
        self._closed = False

    def _validate_text(self, text: str) -> None:
        if len(text) > self.MAX_TEXT_CHARACTERS:
            raise IntegrityInputTooLargeError
        if len(text.split()) > self.MAX_SEGMENTS * self.WORDS_PER_SEGMENT:
            raise IntegrityInputTooLargeError

    def _load_model(self) -> None:
        if self._model is not None:
            return
        with self._load_lock:
            if self._model is not None:
                return
            from transformers import AutoModelForSequenceClassification, AutoTokenizer

            logger.info("loading_integrity_model", model=self.MODEL_REPOSITORY)
            self._tokenizer = AutoTokenizer.from_pretrained(self.MODEL_REPOSITORY)
            self._model = AutoModelForSequenceClassification.from_pretrained(
                self.MODEL_REPOSITORY
            )
            self._model.requires_grad_(False)

    def _split_into_segments(self, text: str, max_words: int = 380) -> List[str]:
        """Split text into segments by word count.

        Uses max_words (not tokens) as a conservative approximation
        for the 512-token RoBERTa context window.
        """
        words = text.split()
        if len(words) <= max_words:
            return [text]
        segments = []
        for i in range(0, len(words), max_words):
            segments.append(" ".join(words[i : i + max_words]))
        return segments

    def _aggregate_scores(self, segment_scores: List[Dict[str, Any]]) -> float:
        total_weight = sum(s["length"] for s in segment_scores)
        if total_weight == 0:
            return 0.0
        return float(
            sum(s["ai_probability"] * s["length"] for s in segment_scores)
            / total_weight
        )

    def _analyze_sync(self, text: str) -> Dict[str, Any]:
        """Run synchronous inference in a disposable classifier process."""
        import torch

        deadline = monotonic() + self.MAX_ANALYSIS_SECONDS
        self._load_model()
        segments = self._split_into_segments(text)
        segment_scores = []
        for segment in segments:
            # The parent can kill this process at the hard deadline. Stop
            # between segments too, so a long document does no extra work.
            if monotonic() >= deadline:
                raise IntegrityTimeBudgetError
            inputs = self._tokenizer(
                segment, return_tensors="pt", truncation=True, max_length=512
            )
            with torch.no_grad():
                outputs = self._model(**inputs)
            probs = torch.nn.functional.softmax(outputs.logits, dim=-1)
            if monotonic() >= deadline:
                raise IntegrityTimeBudgetError
            # roberta-base-openai-detector maps class 0 to Fake (AI-generated)
            # and class 1 to Real (human-authored).
            ai_prob = probs[0][0].item()
            segment_scores.append(
                {
                    "text_preview": segment[:200],
                    "ai_probability": round(ai_prob, 4),
                    "length": len(segment.split()),
                }
            )
        ai_probability = self._aggregate_scores(segment_scores)
        return {
            "ai_probability": round(ai_probability, 4),
            "human_probability": round(1.0 - ai_probability, 4),
            "method": self.MODEL_NAME,
            "segment_scores": [
                {
                    "text_preview": s["text_preview"],
                    "ai_probability": s["ai_probability"],
                }
                for s in segment_scores
            ],
        }

    def _spawn_worker(self) -> _Worker:
        parent, child = socket.socketpair()
        parent.setblocking(False)
        process = self._context.Process(
            target=self._worker_target,
            args=(child,),
            name="integrity-classifier",
            daemon=True,
        )
        try:
            process.start()
        except Exception:
            parent.close()
            child.close()
            raise IntegrityWorkerError from None
        child.close()
        return _Worker(process=process, connection=parent)

    @staticmethod
    def _stop_and_reap(worker: _Worker) -> bool:
        """Never make a slot available while its old child may still run."""
        try:
            if worker.process.is_alive():
                try:
                    worker.process.terminate()
                except ProcessLookupError:
                    pass
                worker.process.join(timeout=1)
            if worker.process.is_alive():
                try:
                    worker.process.kill()
                except ProcessLookupError:
                    pass
                worker.process.join(timeout=1)
            else:
                worker.process.join(timeout=0)
            return not worker.process.is_alive()
        finally:
            worker.connection.close()

    def _lease_worker(self) -> _Worker:
        with self._pool_lock:
            if self._closed:
                raise IntegrityWorkerError
            while self._idle_workers:
                worker = self._idle_workers.pop()
                if worker.process.is_alive():
                    self._busy_workers.add(worker)
                    return worker
                if not self._stop_and_reap(worker):
                    raise IntegrityCapacityError
                self._workers.discard(worker)
                self._restart_reasons.append("idle_death")
            if len(self._workers) >= self._max_workers:
                raise IntegrityCapacityError
            worker = self._spawn_worker()
            self._workers.add(worker)
            self._busy_workers.add(worker)
            if self._restart_reasons:
                _record_counter(
                    "integrity_classifier_worker_restarts_total",
                    self._restart_reasons.pop(),
                )
            return worker

    def _retire_worker(self, worker: _Worker, reason: str) -> bool:
        if reason == "timeout":
            _record_counter("integrity_classifier_timeouts_total")
        try:
            reaped = self._stop_and_reap(worker)
        except BaseException:
            with self._pool_lock:
                self._busy_workers.discard(worker)
            raise
        with self._pool_lock:
            self._busy_workers.discard(worker)
            if reaped:
                self._workers.discard(worker)
                if not self._closed:
                    self._restart_reasons.append(reason)
        if not reaped:
            logger.error("integrity_classifier_worker_unreaped", reason=reason)
        return reaped

    def _return_worker(self, worker: _Worker) -> bool:
        with self._pool_lock:
            if not self._closed:
                self._busy_workers.discard(worker)
                self._idle_workers.append(worker)
                return True
        try:
            reaped = self._stop_and_reap(worker)
        except BaseException:
            with self._pool_lock:
                self._busy_workers.discard(worker)
            raise
        with self._pool_lock:
            self._busy_workers.discard(worker)
            if reaped:
                self._workers.discard(worker)
        return reaped

    @staticmethod
    def _wait_for_io(
        worker: _Worker, deadline: float, stop: _StopSignal, *, write: bool
    ) -> None:
        """Check deadline/cancellation around every nonblocking socket step."""
        while True:
            if stop.event.is_set():
                if stop.reason == "timeout":
                    raise IntegrityTimeBudgetError
                raise IntegrityWorkerError
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise IntegrityTimeBudgetError
            read = [] if write else [worker.connection]
            writable = [worker.connection] if write else []
            ready_read, ready_write, _ = select.select(
                read, writable, [], min(remaining, 0.05)
            )
            if ready_read or ready_write:
                return
            if not worker.process.is_alive():
                raise IntegrityWorkerError

    def _send_request(
        self, worker: _Worker, text: str, deadline: float, stop: _StopSignal
    ) -> None:
        payload = json.dumps(text, ensure_ascii=False).encode("utf-8")
        frame = memoryview(struct.pack("!I", len(payload)) + payload)
        while frame:
            self._wait_for_io(worker, deadline, stop, write=True)
            try:
                sent = worker.connection.send(frame)
            except BlockingIOError:
                continue
            if not sent:
                raise IntegrityWorkerError
            frame = frame[sent:]

    def _read_response_bytes(
        self, worker: _Worker, size: int, deadline: float, stop: _StopSignal
    ) -> bytes:
        chunks = []
        while size:
            self._wait_for_io(worker, deadline, stop, write=False)
            try:
                part = worker.connection.recv(size)
            except BlockingIOError:
                continue
            if not part:
                raise IntegrityWorkerError
            chunks.append(part)
            size -= len(part)
        return b"".join(chunks)

    def _read_response(
        self, worker: _Worker, deadline: float, stop: _StopSignal
    ) -> Any:
        header = self._read_response_bytes(worker, 4, deadline, stop)
        size = struct.unpack("!I", header)[0]
        if size > 65_536:
            raise IntegrityWorkerError
        payload = self._read_response_bytes(worker, size, deadline, stop)
        return json.loads(payload)

    def _supervise(
        self,
        text: str,
        deadline: float,
        stop: _StopSignal,
        releasable: threading.Event,
    ) -> Dict[str, Any]:
        worker = None
        healthy = False
        reason = "worker_death"
        try:
            worker = self._lease_worker()
            if monotonic() >= deadline:
                reason = "timeout"
                raise IntegrityTimeBudgetError
            self._send_request(worker, text, deadline, stop)
            response = self._read_response(worker, deadline, stop)
            if monotonic() >= deadline:
                raise IntegrityTimeBudgetError
            if (
                not isinstance(response, list)
                or len(response) != 2
                or response[0] != "ok"
                or not isinstance(response[1], dict)
            ):
                reason = "model_error"
                raise IntegrityWorkerError
            if not worker.process.is_alive():
                raise IntegrityWorkerError
            healthy = True
            return response[1]
        except IntegrityTimeBudgetError:
            reason = "timeout"
            raise
        except (EOFError, OSError, ValueError):
            raise IntegrityWorkerError from None
        finally:
            if worker is None:
                releasable.set()
            elif healthy and not stop.event.is_set() and worker.process.is_alive():
                if self._return_worker(worker):
                    releasable.set()
            elif self._retire_worker(
                worker, stop.reason if stop.event.is_set() else reason
            ):
                releasable.set()

    async def analyze(self, text: str) -> Dict[str, Any]:
        """Run bounded inference with a hard deadline and no waiting queue."""
        self._validate_text(text)
        if not self._inference_slots.acquire(blocking=False):
            _record_counter("integrity_classifier_capacity_rejected_total")
            raise IntegrityCapacityError
        _record_busy(1)

        stop = _StopSignal()
        releasable = threading.Event()
        deadline = monotonic() + self.MAX_ANALYSIS_SECONDS
        with self._pool_lock:
            if self._closed:
                self._inference_slots.release()
                _record_busy(-1)
                raise IntegrityWorkerError
            self._active_stops.add(stop)
        try:
            loop = asyncio.get_running_loop()
            future = self._supervisors.submit(
                self._supervise, text, deadline, stop, releasable
            )
        except BaseException:
            with self._pool_lock:
                self._active_stops.discard(stop)
            self._inference_slots.release()
            _record_busy(-1)
            raise

        def release_when_reaped(done: Future) -> None:
            # Consume an exception when the HTTP waiter was already cancelled.
            try:
                done.exception()
            except BaseException:
                pass
            with self._pool_lock:
                self._active_stops.discard(stop)
            if releasable.is_set():
                self._inference_slots.release()
                _record_busy(-1)
            else:
                logger.error("integrity_classifier_capacity_held_for_unreaped_worker")

        future.add_done_callback(release_when_reaped)
        try:
            return await asyncio.wait_for(
                asyncio.shield(asyncio.wrap_future(future, loop=loop)),
                timeout=max(0, deadline - monotonic()),
            )
        except asyncio.TimeoutError:
            stop.stop("timeout")
            raise IntegrityTimeBudgetError from None
        except asyncio.CancelledError:
            stop.stop("cancel")
            raise

    def close(self) -> None:
        """Cancel active supervisors and reap idle or retained children."""
        with self._pool_lock:
            self._closed = True
            stops = list(self._active_stops)
            # Supervisors own busy children. Retained children are idle or
            # survived an earlier failed reap and can be retried here.
            retained_workers = list(self._workers - self._busy_workers)
            self._idle_workers.clear()
        for stop in stops:
            stop.stop("cancel")
        for worker in retained_workers:
            if self._stop_and_reap(worker):
                with self._pool_lock:
                    self._workers.discard(worker)
        self._supervisors.shutdown(wait=False, cancel_futures=True)
