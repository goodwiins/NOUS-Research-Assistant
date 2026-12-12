"""Keep a connector slot until its underlying outbound work has stopped."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any, TypeVar

_T = TypeVar("_T")


def _observe_worker(worker: asyncio.Future[Any]) -> None:
    # A timed-out request no longer awaits the worker. Read its eventual
    # outcome so a late provider failure does not surface as an unhandled task.
    try:
        worker.result()
    except BaseException:
        pass


class _OutboundPermit:
    def __init__(self, slots: asyncio.Semaphore) -> None:
        self._slots = slots
        self._transferred = False
        self._released = False

    def hold_until(self, worker: asyncio.Future[Any]) -> None:
        """Transfer the slot to a thread-backed task that outlives its await."""
        if self._transferred:
            raise RuntimeError("Connector slot already transferred")
        self._transferred = True
        worker.add_done_callback(lambda _worker: self.release())

    def finish_request_task(self) -> None:
        if not self._transferred:
            self.release()

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._slots.release()


_current_permit: ContextVar[_OutboundPermit | None] = ContextVar(
    "connector_outbound_permit", default=None
)


def hold_slot_until_worker_finishes(worker: asyncio.Future[Any]) -> None:
    """Bind a non-cancellable thread to the caller's shared connector slot."""
    worker.add_done_callback(_observe_worker)
    permit = _current_permit.get()
    if permit is not None:
        permit.hold_until(worker)


async def run_with_connector_slot(
    slots: asyncio.Semaphore, call: Callable[[], Awaitable[_T]]
) -> _T:
    """A canceled request leaves its slot with still-running outbound work."""
    await slots.acquire()
    permit = _OutboundPermit(slots)

    async def invoke() -> _T:
        token = _current_permit.set(permit)
        try:
            return await call()
        finally:
            _current_permit.reset(token)

    try:
        task = asyncio.create_task(invoke())
    except BaseException:
        permit.release()
        raise

    def finish(task: asyncio.Task[_T]) -> None:
        # A request may have timed out while this task kept running. Retrieve
        # its result so an eventual provider error is not left unobserved.
        try:
            task.result()
        except BaseException:
            pass
        permit.finish_request_task()

    task.add_done_callback(finish)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Stop cancellable HTTP clients promptly. A thread-backed connector
        # shields its worker and transfers the permit until that worker exits.
        task.cancel()
        raise
