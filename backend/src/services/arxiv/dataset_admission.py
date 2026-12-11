"""Cross-worker admission for one active paid ArXiv dataset per organization."""

from uuid import uuid4

import redis.asyncio as redis

from src.core.config import get_settings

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


async def acquire_dataset_lease(organization_id: object) -> str | None:
    """Reserve an organization slot; Redis failures deny the request."""
    token = uuid4().hex
    client = redis.from_url(get_settings().REDIS_URL, decode_responses=True)
    try:
        reserved = await client.set(
            _key(organization_id), token, ex=DATASET_LEASE_SECONDS, nx=True
        )
        return token if reserved else None
    finally:
        await client.aclose()


async def release_dataset_lease(organization_id: object, token: str) -> None:
    """Release only the caller's reservation, even after its TTL expires."""
    client = redis.from_url(get_settings().REDIS_URL, decode_responses=True)
    try:
        await client.eval(_RELEASE_SCRIPT, 1, _key(organization_id), token)
    finally:
        await client.aclose()
