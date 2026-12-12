"""Cross-worker admission for one active paid ArXiv dataset per organization."""

import asyncio
import logging

import redis.asyncio as redis

from src.core.config import get_settings

logger = logging.getLogger(__name__)

# The background task has a five-minute deadline. Expire a crashed worker's
# reservation one minute later; compare-and-delete protects a replacement job.
DATASET_LEASE_SECONDS = 6 * 60
_RELEASE_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


def _key(organization_id: object) -> str:
    return f"arxiv:dataset:active:org:{organization_id}"


async def acquire_dataset_lease(organization_id: object, token: str) -> str | None:
    """Reserve a slot; undo an ambiguous SET or interrupted client close."""
    client = redis.from_url(get_settings().REDIS_URL, decode_responses=True)
    try:
        try:
            reserved = await client.set(
                _key(organization_id), token, ex=DATASET_LEASE_SECONDS, nx=True
            )
        finally:
            await client.aclose()
    except BaseException:
        # A canceled/failed Redis response or client close may follow a
        # committed SET. Compare-and-delete is safe even when SET did not win.
        try:
            await finish_dataset_lease_release(organization_id, token)
        except Exception:
            logger.warning("Could not compensate interrupted dataset admission")
        raise
    return token if reserved else None


async def release_dataset_lease(organization_id: object, token: str) -> None:
    """Release only the caller's reservation, even after its TTL expires."""
    client = redis.from_url(get_settings().REDIS_URL, decode_responses=True)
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
