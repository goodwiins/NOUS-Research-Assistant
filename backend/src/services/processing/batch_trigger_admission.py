"""Shared, fail-closed admission for user-submitted Trigger document batches."""

import asyncio
import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

import redis.asyncio as redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import settings
from src.core.redis_url_policy import verified_rediss_url
from src.models.document import Document, ProcessingStatus
from src.models.organization import Organization
from src.models.processing import JobStatus, JobType, ProcessingJob
from src.models.user import User

MAX_BATCH_DOCUMENTS = 25
MAX_USER_DOCUMENTS_PER_MINUTE = 50
MAX_USER_RUNS_PER_MINUTE = 5
IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60
CAPABILITY_TTL_SECONDS = 2 * 60 * 60
MAX_PENDING_REPLAYS = 3


class BatchAdmissionError(Exception):
    """A safe, public admission failure with an HTTP status."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class BatchCapability:
    user_id: UUID
    organization_id: UUID
    document_ids: frozenset[UUID]


def _capability_key(token: str) -> str:
    return "trigger_batch:capability:" + hashlib.sha256(token.encode()).hexdigest()


def _derive_capability(
    user_id: UUID, organization_id: UUID, idempotency_key: UUID, fingerprint: str
) -> str:
    """Recover one scoped bearer token across replicas without storing it.

    Rotating SECRET_KEY invalidates pending replay because Redis stores only
    the old token's digest; an already recorded run ID remains readable.
    """
    message = (
        f"trigger-batch-v1:{user_id}:{organization_id}:{idempotency_key}:{fingerprint}"
    )
    digest = hmac.new(settings.SECRET_KEY.encode(), message.encode(), hashlib.sha256)
    return base64.urlsafe_b64encode(digest.digest()).rstrip(b"=").decode()


def _work_quota_keys(user_id: UUID, organization_id: UUID) -> list[str]:
    """Use GOO-986's quota keys across routes and rolling backend versions.

    User IDs are globally unique and each user has one current organization.
    A move between organizations keeps the stricter prior minute's usage; it
    cannot grant a second window. The caller authorizes the live organization
    before this reservation, so the key never grants document access.
    """
    prefix = f"trigger_batch:{user_id}"
    return [f"{prefix}:documents", f"{prefix}:runs"]


def _decode_capability(value: str) -> BatchCapability:
    try:
        payload = json.loads(value)
        return BatchCapability(
            user_id=UUID(payload["user_id"]),
            organization_id=UUID(payload["organization_id"]),
            document_ids=frozenset(UUID(value) for value in payload["document_ids"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise BatchAdmissionError(503, "Batch capability unavailable") from exc


async def lock_live_processing_actor(
    db: AsyncSession, *, user_id: UUID, organization_id: UUID
) -> User:
    """Reload actor and tenant under shared locks through the next job commit.

    Call before any Document/ProcessingJob update lock to keep the lock order
    consistent with Trigger starts and account revocation.
    """
    actor = cast(
        User | None,
        (
            await db.execute(
                select(User)
                .join(Organization, User.organization_id == Organization.id)
                .where(
                    User.id == user_id,
                    User.organization_id == organization_id,
                    User.is_active.is_(True),
                    User.is_deleted.is_(False),
                    Organization.is_active.is_(True),
                    Organization.is_deleted.is_(False),
                )
                .with_for_update(read=True, of=(User, Organization))
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none(),
    )
    if actor is None:
        raise BatchAdmissionError(404, "Processing actor unavailable")
    return actor


async def authorize_batch_documents(
    db: AsyncSession,
    *,
    document_ids: list[UUID],
    user_id: UUID,
    organization_id: UUID,
    is_admin: bool,
) -> bool:
    """Apply the same org/uploader predicates as process_document.

    Return whether the documents remain processable. A finished keyed run must
    still be readable after its documents move to PROCESSING or COMPLETED.
    The processing endpoint rechecks status under its row lock at execution.
    """
    if len(set(document_ids)) != len(document_ids):
        raise BatchAdmissionError(400, "Duplicate document IDs are not allowed")
    result = await db.execute(
        select(
            Document.id,
            Document.uploaded_by_user_id,
            Document.processing_status,
        ).where(
            Document.id.in_(document_ids),
            Document.organization_id == organization_id,
            Document.is_deleted.is_(False),
        )
    )
    documents = result.all()
    if len(documents) != len(document_ids):
        raise BatchAdmissionError(404, "Document not found")
    if not is_admin and any(
        document.uploaded_by_user_id != user_id for document in documents
    ):
        raise BatchAdmissionError(404, "Document not found")
    processable = all(
        document.processing_status
        in (ProcessingStatus.PENDING, ProcessingStatus.FAILED)
        for document in documents
    )
    if not processable:
        return False
    # A committed ingestion job can still be QUEUED while its document is
    # PENDING. Do not charge and enqueue a new Trigger run for known busy work.
    # process_document keeps its row-locked check for starts racing this read.
    active_job_id = await db.scalar(
        select(ProcessingJob.id)
        .where(
            ProcessingJob.document_id.in_(document_ids),
            ProcessingJob.organization_id == organization_id,
            ProcessingJob.job_type == JobType.DOCUMENT_INGESTION,
            ProcessingJob.is_deleted.is_(False),
            ProcessingJob.status.in_(
                (
                    JobStatus.PENDING,
                    JobStatus.QUEUED,
                    JobStatus.RUNNING,
                    JobStatus.RETRYING,
                )
            ),
        )
        .limit(1)
    )
    return active_job_id is None


def batch_fingerprint(document_ids: list[UUID], priority: str) -> str:
    payload = {
        "document_ids": [str(value) for value in document_ids],
        "priority": priority,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


class BatchTriggerAdmission:
    """Atomic Redis quota and idempotency record shared by backend replicas."""

    _RESERVE = """
    local function now_ms()
        local now = redis.call('TIME')
        return tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000)
    end

    local function charge_window()
        local docs = tonumber(redis.call('GET', KEYS[1]) or '0')
        local runs = tonumber(redis.call('GET', KEYS[2]) or '0')
        if docs + tonumber(ARGV[2]) > tonumber(ARGV[3]) or runs >= tonumber(ARGV[4]) then
            return 'limited'
        end
        if docs == 0 then
            redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[5])
        else
            redis.call('INCRBY', KEYS[1], ARGV[2])
        end
        if runs == 0 then
            redis.call('SET', KEYS[2], 1, 'EX', ARGV[5])
        else
            redis.call('INCR', KEYS[2])
        end
        return 'charged'
    end

    local existing = redis.call('GET', KEYS[3])
    if existing then
        local separator = string.find(existing, '|', 1, true)
        if string.sub(existing, 1, separator - 1) ~= ARGV[1] then
            return {'conflict', ''}
        end
        local second = string.find(existing, '|', separator + 1, true)
        local run_id = second and string.sub(existing, separator + 1, second - 1)
            or string.sub(existing, separator + 1)
        if run_id == '' then
            -- Old random-token reservations and secret rotations cannot be
            -- replayed safely: the original Trigger payload used another cap.
            local third = second and string.find(existing, '|', second + 1, true)
            if not third or string.sub(existing, second + 1, third - 1) ~= ARGV[11] then
                return {'pending', ''}
            end
            -- The reservation retains the original absolute Redis deadline.
            -- A missing capability may be repaired only before that deadline.
            local expires_ms = tonumber(string.sub(existing, third + 1))
            local remaining_ms = expires_ms and expires_ms - now_ms() or 0
            if remaining_ms <= 0 then return {'pending', ''} end
            local attempts = tonumber(redis.call('GET', KEYS[5]) or '0')
            if attempts >= tonumber(ARGV[10]) then return {'pending', ''} end
            -- Trigger may clear a failed run's idempotency key. Every resend
            -- can therefore start another paid run, even in the same minute.
            local charge = charge_window()
            if charge ~= 'charged' then return {charge, ''} end
            if redis.call('EXISTS', KEYS[4]) == 0 then
                redis.call('SET', KEYS[4], ARGV[8], 'PX', remaining_ms)
            end
            if attempts == 0 then
                redis.call('SET', KEYS[5], 1, 'EX', ARGV[6])
            else
                redis.call('INCR', KEYS[5])
            end
            return {'resume', ''}
        end
        return {'existing', run_id}
    end
    if ARGV[7] ~= '1' then return {'unprocessable', ''} end
    local charge = charge_window()
    if charge ~= 'charged' then return {charge, ''} end
    local expires_ms = now_ms() + tonumber(ARGV[9]) * 1000
    redis.call('SET', KEYS[3], ARGV[1] .. '||' .. ARGV[11] .. '|' .. expires_ms, 'EX', ARGV[6])
    redis.call('SET', KEYS[4], ARGV[8], 'EX', ARGV[9])
    return {'new', ''}
    """

    _RESERVE_DIRECT = """
    local docs = tonumber(redis.call('GET', KEYS[1]) or '0')
    local runs = tonumber(redis.call('GET', KEYS[2]) or '0')
    if docs + tonumber(ARGV[1]) > tonumber(ARGV[2]) or runs >= tonumber(ARGV[3]) then
        return 'limited'
    end
    if docs == 0 then
        redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[4])
    else
        redis.call('INCRBY', KEYS[1], ARGV[1])
    end
    if runs == 0 then
        redis.call('SET', KEYS[2], 1, 'EX', ARGV[4])
    else
        redis.call('INCR', KEYS[2])
    end
    return 'new'
    """

    _COMPLETE = """
    local existing = redis.call('GET', KEYS[1])
    if not existing then return 'missing' end
    local separator = string.find(existing, '|', 1, true)
    if not separator or string.sub(existing, 1, separator - 1) ~= ARGV[1] then
        return 'conflict'
    end
    local second = string.find(existing, '|', separator + 1, true)
    local run_id = second and string.sub(existing, separator + 1, second - 1)
        or string.sub(existing, separator + 1)
    if run_id == ARGV[2] then return 'complete' end
    if run_id ~= '' then return 'conflict' end
    local suffix = second and string.sub(existing, second) or ''
    redis.call('SET', KEYS[1], ARGV[1] .. '|' .. ARGV[2] .. suffix, 'KEEPTTL')
    return 'complete'
    """

    _CLAIM_DOCUMENT = """
    local encoded = redis.call('GET', KEYS[1])
    if not encoded then return {'missing', ''} end
    local capability = cjson.decode(encoded)
    local approved = false
    for _, id in ipairs(capability.document_ids) do
        if id == ARGV[1] then approved = true; break end
    end
    if not approved then return {'missing', ''} end
    local ttl = redis.call('TTL', KEYS[1])
    if ttl <= 0 then return {'missing', ''} end
    if not redis.call('SET', KEYS[2], '1', 'NX', 'EX', ttl) then
        return {'claimed', encoded}
    end
    return {'ok', encoded}
    """

    _BIND_JOB = """
    if not redis.call('EXISTS', KEYS[1]) or not redis.call('EXISTS', KEYS[2]) then
        return 'missing'
    end
    local ttl = redis.call('TTL', KEYS[1])
    if ttl <= 0 then return 'missing' end
    redis.call('SET', KEYS[3], ARGV[1], 'EX', ttl)
    return 'ok'
    """

    _LOOKUP_JOB = """
    local encoded = redis.call('GET', KEYS[1])
    local document_id = redis.call('GET', KEYS[2])
    if not encoded or not document_id then return {'missing', '', ''} end
    return {'ok', encoded, document_id}
    """

    _LOOKUP_DOCUMENT = """
    local encoded = redis.call('GET', KEYS[1])
    if not encoded then return {'missing', ''} end
    local capability = cjson.decode(encoded)
    for _, id in ipairs(capability.document_ids) do
        if id == ARGV[1] then return {'ok', encoded} end
    end
    return {'missing', ''}
    """

    def __init__(self, redis_url: str):
        self.redis_url = verified_rediss_url(redis_url)
        self._redis: redis.Redis | None = None

    async def _client(self) -> redis.Redis:
        if self._redis is None:
            self._redis = redis.from_url(
                self.redis_url,
                decode_responses=True,
                socket_connect_timeout=0.25,
                socket_timeout=0.25,
                retry=Retry(NoBackoff(), 0),
            )
        return self._redis

    async def _eval(self, script: str, keys: list[str], args: list[Any]) -> Any:
        try:
            async with asyncio.timeout(0.75):
                # The pinned redis stubs model eval as sync/async and expose
                # the wrong variadic argument shape; redis.asyncio is async.
                client: Any = await self._client()
                return await client.eval(script, len(keys), *keys, *args)
        except Exception as exc:
            raise BatchAdmissionError(503, "Batch admission unavailable") from exc

    async def reserve(
        self,
        *,
        user_id: UUID,
        organization_id: UUID,
        document_ids: list[UUID],
        idempotency_key: UUID,
        fingerprint: str,
        document_count: int,
        processable: bool,
    ) -> tuple[str, str, str | None]:
        """Reserve work only for new, processable batches; reuse known keys."""
        prefix = f"trigger_batch:{user_id}"
        quota_keys = _work_quota_keys(user_id, organization_id)
        token = _derive_capability(
            user_id, organization_id, idempotency_key, fingerprint
        )
        encoded = json.dumps(
            {
                "user_id": str(user_id),
                "organization_id": str(organization_id),
                "document_ids": [str(value) for value in document_ids],
            },
            separators=(",", ":"),
        )
        state, run_id = await self._eval(
            self._RESERVE,
            [
                *quota_keys,
                f"trigger_batch:{user_id}:request:{idempotency_key}",
                _capability_key(token),
                f"{prefix}:request:{idempotency_key}:replays",
            ],
            [
                fingerprint,
                document_count,
                MAX_USER_DOCUMENTS_PER_MINUTE,
                MAX_USER_RUNS_PER_MINUTE,
                60,
                IDEMPOTENCY_TTL_SECONDS,
                "1" if processable else "0",
                encoded,
                CAPABILITY_TTL_SECONDS,
                MAX_PENDING_REPLAYS,
                hashlib.sha256(token.encode()).hexdigest(),
            ],
        )
        return str(state), str(run_id), token if state in ("new", "resume") else None

    async def reserve_direct(
        self, *, user_id: UUID, organization_id: UUID, document_count: int
    ) -> bool:
        """Reserve direct processing work atomically before any job is created.

        A failed job may still consume its short-lived reservation. Refunding
        after a partial batch would let concurrent requests exceed the bound.
        """
        if not 1 <= document_count <= MAX_USER_DOCUMENTS_PER_MINUTE:
            raise ValueError("Direct processing work exceeds the minute budget")
        state = await self._eval(
            self._RESERVE_DIRECT,
            _work_quota_keys(user_id, organization_id),
            [
                document_count,
                MAX_USER_DOCUMENTS_PER_MINUTE,
                MAX_USER_RUNS_PER_MINUTE,
                60,
            ],
        )
        return str(state) == "new"

    async def complete(
        self,
        *,
        user_id: UUID,
        idempotency_key: UUID,
        fingerprint: str,
        run_id: str,
    ) -> None:
        state = await self._eval(
            self._COMPLETE,
            [f"trigger_batch:{user_id}:request:{idempotency_key}"],
            [fingerprint, run_id],
        )
        if state != "complete":
            raise BatchAdmissionError(409, "Batch submission could not be confirmed")

    async def claim_document(self, token: str, document_id: UUID) -> BatchCapability:
        cap_key = _capability_key(token)
        state, encoded = await self._eval(
            self._CLAIM_DOCUMENT,
            [cap_key, f"{cap_key}:claimed:{document_id}"],
            [str(document_id)],
        )
        if state not in ("ok", "claimed"):
            raise BatchAdmissionError(404, "Batch work not found")
        return _decode_capability(encoded)

    async def lookup_document(self, token: str, document_id: UUID) -> BatchCapability:
        state, encoded = await self._eval(
            self._LOOKUP_DOCUMENT, [_capability_key(token)], [str(document_id)]
        )
        if state != "ok":
            raise BatchAdmissionError(404, "Batch work not found")
        return _decode_capability(encoded)

    async def bind_job(self, token: str, document_id: UUID, job_id: UUID) -> None:
        cap_key = _capability_key(token)
        state = await self._eval(
            self._BIND_JOB,
            [cap_key, f"{cap_key}:claimed:{document_id}", f"{cap_key}:job:{job_id}"],
            [str(document_id)],
        )
        if state != "ok":
            raise BatchAdmissionError(404, "Batch work not found")

    async def lookup_job(
        self, token: str, job_id: UUID
    ) -> tuple[BatchCapability, UUID]:
        cap_key = _capability_key(token)
        state, encoded, document_id = await self._eval(
            self._LOOKUP_JOB, [cap_key, f"{cap_key}:job:{job_id}"], []
        )
        if state != "ok":
            raise BatchAdmissionError(404, "Batch work not found")
        capability = _decode_capability(encoded)
        try:
            document = UUID(document_id)
        except ValueError as exc:
            raise BatchAdmissionError(503, "Batch capability unavailable") from exc
        if document not in capability.document_ids:
            raise BatchAdmissionError(404, "Batch work not found")
        return capability, document


batch_trigger_admission = BatchTriggerAdmission(settings.REDIS_URL)
