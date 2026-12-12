"""Cross-worker admission for one active paid ArXiv dataset per organization."""

import asyncio
import logging
from typing import Protocol, cast

import redis.asyncio as redis

from src.core.config import get_settings

logger = logging.getLogger(__name__)

# The background task has a five-minute deadline. Expire a crashed worker's
# reservation one minute later; compare-and-delete protects a replacement job.
DATASET_LEASE_SECONDS = 6 * 60
DATASET_REDIS_IO_TIMEOUT_SECONDS = 5
_RELEASE_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


class _AsyncDatasetRedis(Protocol):
    """The async Redis calls used here; redis-py's stubs include sync unions."""

    async def set(self, key: str, token: str, *, ex: int, nx: bool) -> bool: ...

    async def eval(self, script: str, numkeys: int, key: str, token: str) -> int: ...

    async def aclose(self) -> None: ...


def _key(organization_id: object) -> str:
    return f"arxiv:dataset:active:org:{organization_id}"


def _redis_client() -> _AsyncDatasetRedis:
    return cast(
        _AsyncDatasetRedis,
        redis.from_url(
            get_settings().REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=DATASET_REDIS_IO_TIMEOUT_SECONDS,
            socket_timeout=DATASET_REDIS_IO_TIMEOUT_SECONDS,
        ),
    )


async def acquire_dataset_lease(organization_id: object, token: str) -> str | None:
    """Reserve a slot; undo an ambiguous SET or interrupted client close."""
    client = _redis_client()
    try:
        try:
            set_task = asyncio.create_task(
                client.set(
                    _key(organization_id), token, ex=DATASET_LEASE_SECONDS, nx=True
                )
            )
            interrupted = False
            # A canceled request must not compare-delete on another connection
            # before this SET has reached a result. Repeat cancellation only
            # interrupts the waiter, never the in-flight Redis command.
            while not set_task.done():
                try:
                    await asyncio.shield(set_task)
                except asyncio.CancelledError:
                    interrupted = True
                except Exception:
                    break
            reserved = set_task.result()
            if interrupted:
                raise asyncio.CancelledError
        finally:
            await client.aclose()
    except BaseException:
        # A Redis socket timeout after sending is still ambiguous: the server
        # may apply SET after this cleanup. The six-minute TTL bounds that case.
        try:
            await finish_dataset_lease_release(organization_id, token)
        except Exception:
            logger.warning("Could not compensate interrupted dataset admission")
        raise
    return token if reserved else None


async def release_dataset_lease(organization_id: object, token: str) -> None:
    """Release only the caller's reservation, even after its TTL expires."""
    client = _redis_client()
    try:
        await client.eval(_RELEASE_SCRIPT, 1, _key(organization_id), token)
    finally:
        await client.aclose()


async def finish_dataset_lease_release(organization_id: object, token: str) -> None:
    """Finish compare-and-delete even if the caller is canceled mid-release."""
    task = asyncio.create_task(release_dataset_lease(organization_id, token))
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
    # Surface Redis failures to the caller after the release task finishes.
    task.result()
    if interrupted:
        raise asyncio.CancelledError
