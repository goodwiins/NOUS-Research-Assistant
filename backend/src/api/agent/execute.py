"""Agent execution endpoint.

FastAPI route definitions for the agent API. Everything without HTTP
concerns lives in the service layer (audit B1/B5):

- src/services/agent/tools_impl.py    — _tool_* functions, execute_tool, AGENT_TOOLS
- src/services/agent/tool_helpers.py  — _resolve_document_id, _verify_project_ownership, etc.
- src/services/agent/agent_execution_service.py — job store access,
  _run_agent_graph/_resume_agent_graph, thread resolution, message persistence
- src/services/agent/schemas.py       — execute/response wire models (re-exported here)
- streaming.py (sibling)              — SSE event generators for /stream and /stream/confirm
"""

import asyncio
import logging
import time
import uuid as _uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, cast
from uuid import UUID

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Body,
    Depends,
    Header,
    HTTPException,
    Path,
    Query,
    Request,
)
from fastapi.responses import Response, StreamingResponse
from langgraph.errors import GraphInterrupt  # noqa: F401  re-export for backward compat
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.core.database import get_db
from src.core.dependencies import get_current_user, require_admin
from src.core.rate_limit import create_rate_limiter
from src.core.security import TokenData, get_current_user_token
from src.models.chat_message import ChatMessage
from src.models.user import User
from src.schemas.chat import ToolExecutionActivityResponse
from src.services.agent import stream_buffer as _stream_buffer
from src.services.agent._pii_redact import (
    redact_tool_executions,
    tool_executions_for_viewer,
)
from src.services.agent.agent_execution_service import (
    CONFIRM_HISTORY_CHANGED_MESSAGE,
    MAX_JOBS,
    AgentThreadResolutionError,
    _actor_fields,
    _cleanup_jobs,
    _get_job,
    _get_latest_user_content,
    _jobs,
    _jobs_lock,
    _page_context_to_dict,
    _resolve_thread,
    _resume_agent_graph,
    _run_agent_graph,
    _set_job,
    confirmation_checkpoint_is_current,
    recover_confirm_request_payload,
)
from src.services.agent.agent_execution_service import (  # noqa: F401
    stored_request_payload as _stored_request_payload,
)
from src.services.agent.agent_run_service import (
    claim_awaiting_run_for_confirmation,
    get_active_run_for_thread,
    get_latest_run_for_thread,
    get_run,
    release_confirmation_claim,
)
from src.services.agent.agent_submission_service import (
    abandon_awaiting_submission,
    commit_cancellation,
    request_run_cancellation,
)
from src.services.agent.job_store import set_job as _set_job_async

# Wire models moved to the service layer (audit B5) so the graph runner can
# build them without importing src.api. Re-exported here so every existing
# `from src.api.agent.execute import <schema>` keeps resolving.
from src.services.agent.schemas import (  # noqa: F401
    SUPPORTED_MODELS,
    AgentExecuteRequest,
    AgentExecuteResponse,
    AgentMessage,
    PageContextRequest,
    RetrievedContextResponse,
    StrictUUIDString,
    ToolExecutionResponse,
)
from src.services.agent.tool_helpers import (  # noqa: F401
    _resolve_document_id,
    _resolve_project_id,
    _sanitize_metadata,
    _verify_project_ownership,
)

# Re-export from the canonical service modules so existing imports keep
# working. Every `from src.api.agent.execute import <name>` must resolve.
from src.services.agent.tools_impl import (  # noqa: F401
    AGENT_TOOLS,
    _tool_add_document_to_project,
    _tool_compare_documents,
    _tool_create_draft,
    _tool_create_project,
    _tool_create_project_note,
    _tool_do_kb_retrieve,
    _tool_execute_code,
    _tool_explore_entity_neighborhood,
    _tool_export_bibliography,
    _tool_extract_entities,
    _tool_find_entity_paths,
    _tool_get_graph_stats,
    _tool_ingest_arxiv,
    _tool_list_external_databases,
    _tool_list_project_documents,
    _tool_list_projects,
    _tool_revise_draft,
    _tool_search_arxiv,
    _tool_search_documents,
    _tool_search_external_database,
    _tool_search_knowledge_graph,
    _tool_summarize_document,
    execute_tool,
)
from src.services.threads import branch_reads, thread_service, workspace_access
from src.services.threads.message_branches import BranchAccessError
from src.shared.enums import AgentStreamEvent, JobStatus

from .streaming import (  # noqa: F401
    _SSE_HEADERS,
    format_stream_envelope_frame,
    replay_buffered_stream,
    stream_confirm_event_generator,
    stream_event_generator,
)

# Per-user rate limiter for agent execute/stream endpoints.
# 30 requests per minute — adjust MAX_AGENT_RPM / AGENT_RATE_WINDOW_MINUTES via
# env/config if operational needs change.  Uses Redis when available, falls back
# to InMemoryRateLimiter (not suitable for multi-worker prod without Redis).
# NOTE: this is a minimal in-process guard; a proper solution should wire into
# the AnalyticsRateLimitMiddleware or a dedicated Redis-backed dependency that
# survives worker restarts and load-balanced deployments.
_AGENT_RATE_LIMIT_RPM = 30
_AGENT_RATE_WINDOW_MINUTES = 1
_agent_rate_limiter = create_rate_limiter(
    max_attempts=_AGENT_RATE_LIMIT_RPM,
    window_minutes=_AGENT_RATE_WINDOW_MINUTES,
)
# Trigger runs cost scheduler/worker capacity before /execute reaches the turn
# gate. Reserve a separate, atomic enqueue slot before the Next route triggers
# one; this does not double-charge turns accepted by the backend.
_agent_trigger_enqueue_limiter = create_rate_limiter(
    max_attempts=_AGENT_RATE_LIMIT_RPM,
    window_minutes=_AGENT_RATE_WINDOW_MINUTES,
)
_AGENT_TRIGGER_ENQUEUE_PREFIX = "agent_trigger_enqueue"

# R7-M6: turn creation is ONE per-user budget. /execute, /stream and both
# confirm/resume-a-turn endpoints previously had a bucket each, so a caller
# could start 4x30 turns a minute by rotating endpoints. Reads (job polling,
# SSE resume, cancel) are cheap and poll-heavy, so they get their own, larger
# bucket rather than sharing the turn budget.
_AGENT_TURN_PREFIX = "agent_turn"
_AGENT_READ_PREFIX = "agent_read"
_AGENT_READ_RPM = 120
_agent_read_rate_limiter = create_rate_limiter(
    max_attempts=_AGENT_READ_RPM,
    window_minutes=_AGENT_RATE_WINDOW_MINUTES,
)

logger = logging.getLogger(__name__)


async def _enforce_rate_limit(limiter: Any, user_id: str, prefix: str) -> None:
    """Atomically reserve a quota slot, or return the current retry delay."""
    if await limiter.is_allowed(user_id, prefix=prefix):
        return
    # This read is only for the response. It must never grant a second slot.
    _, retry_after = await limiter.check_rate_limit(user_id, prefix=prefix)
    raise HTTPException(
        status_code=429,
        detail=f"Rate limit exceeded. Retry after {max(1, retry_after)}s.",
    )


router = APIRouter(prefix="/api/v1/agent", tags=["agent"])


def _validate_confirmable_job(job: dict, current_user: User) -> None:
    """Raise the public API error for jobs the caller cannot confirm."""
    job_user_id = job.get("user_id")
    if not job_user_id or job_user_id != str(current_user.id):
        raise HTTPException(status_code=404, detail="Job not found")
    if job.get("status") != JobStatus.AWAITING_CONFIRMATION:
        raise HTTPException(status_code=409, detail="Job is not awaiting confirmation")


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------
#
# AgentMessage / PageContextRequest / SUPPORTED_MODELS / AgentExecuteRequest /
# RetrievedContextResponse / ToolExecutionResponse / AgentExecuteResponse
# moved to src/services/agent/schemas.py (re-exported above). Only the
# router-local schemas remain here.


class JobStartResponse(BaseModel):
    job_id: str


class JobStatusResponse(BaseModel):
    # Typed wire contract (audit C7): every status the backend can return is a
    # JobStatus member; the legacy "error" alias is normalized to FAILED
    # before this model is built (see get_job_status).
    status: JobStatus
    result: Optional[dict] = None
    tool_executions: Optional[List[dict]] = None
    error: Optional[str] = None
    confirmation: Optional[dict] = None
    thread_id: Optional[str] = None


class HTTPErrorResponse(BaseModel):
    detail: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

AGENT_THREAD_MARKER = thread_service.AGENT_THREAD_MARKER


class ConfirmationRequest(BaseModel):
    approval_id: str = Field(..., pattern=r"^[a-f0-9]{64}$")
    confirmed: bool = Field(..., description="Whether the user confirms the action")


class StreamConfirmRequest(BaseModel):
    approval_id: str = Field(..., pattern=r"^[a-f0-9]{64}$")
    thread_id: StrictUUIDString
    confirmed: bool


class StreamCancelRequest(BaseModel):
    expected_run_id: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="The active run the caller intends to stop",
    )


async def _require_editable_agent_thread(
    db: AsyncSession,
    current_user: User,
    thread_id: _uuid.UUID,
) -> Any:
    """Require the canonical workspace/thread edit permission.

    Agent stream actions share the same editable-thread policy as turn
    creation and confirmation. In particular, a workspace editor/admin may
    operate on an editable thread while viewers, revoked members, and threads
    below deleted ancestors receive the same indistinguishable 404.
    AgentRun reads below this gate remain scoped to the caller's organization
    and user, so thread edit access never grants control of another caller's
    run.
    """
    request = AgentExecuteRequest.model_construct(
        messages=[AgentMessage(role="user", content="authorization")],
        thread_id=str(thread_id),
        page_context=PageContextRequest(),
    )
    try:
        thread, _conversation_id = await _resolve_thread(
            db,
            current_user,
            request,
            create_if_missing=False,
        )
    except (AgentThreadResolutionError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="Thread not found") from exc
    if thread is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    return thread


_SSE_RESPONSE = {
    200: {
        "description": "Server-Sent Events stream",
        "content": {"text/event-stream": {"schema": {"type": "string"}}},
    }
}


# ---------------------------------------------------------------------------
# Dispatch backends (audit P1.3, X1 dispatch half)
# ---------------------------------------------------------------------------

_DISPATCH_BACKENDS = frozenset({"background", "celery"})


def _resolve_dispatch_backend() -> str:
    """Read AGENT_DISPATCH_BACKEND per-call (values-flippable, no restart).

    Unknown values degrade to ``"background"`` with a warning instead of
    failing the request — a typo in a values file must not take down /execute.
    """
    from src.core.config import get_settings

    raw = (get_settings().AGENT_DISPATCH_BACKEND or "background").strip().lower()
    if raw not in _DISPATCH_BACKENDS:
        logger.warning(
            "Unknown AGENT_DISPATCH_BACKEND %r — falling back to 'background'", raw
        )
        return "background"
    return raw


def _client_idempotency_key(request: "AgentExecuteRequest", current_user: User):
    """Idempotency key for a dispatch, derived from the newest user turn.

    Scoped by user id so the globally-unique partial index on
    ``agent_runs.idempotency_key`` can never collide across tenants. ``None``
    when the client sent no ``client_message_id`` (legacy clients) — those
    requests dispatch unconditionally, exactly like today.
    """
    last = next((m for m in reversed(request.messages) if m.role == "user"), None)
    cmid = getattr(last, "client_message_id", None) if last is not None else None
    if cmid is None:
        return None
    return _execute_idempotency_key(current_user.id, cmid)


def _execute_idempotency_key(user_id: object, client_message_id: object) -> str:
    """The ``agent_runs.idempotency_key`` an /execute dispatch stores."""
    return f"agent-execute:{user_id}:{client_message_id}"


async def _enforce_ticket_job_run(
    http_request: Optional[Request],
    db: AsyncSession,
    job_id: str,
    current_user: User,
) -> None:
    """Keep a Trigger agent ticket on the one run it was minted for.

    ``get_current_user_token`` sets ``trigger_run_key`` only for an agent
    ticket. Such a caller may poll or confirm only the job that /execute
    dispatched under the ticket's ``client_message_id``; any other job of the
    same user, or a job whose run identity cannot be read, is refused. A
    normal session (no ``trigger_run_key``) is not affected.
    """
    ticket_run_key = getattr(
        getattr(http_request, "state", None), "trigger_run_key", None
    )
    if ticket_run_key is None:
        return
    from src.services.agent import agent_run_service

    if not await agent_run_service.run_has_idempotency_key(
        db,
        job_id,
        _execute_idempotency_key(current_user.id, ticket_run_key),
        organization_id=getattr(current_user, "organization_id", None),
        user_id=current_user.id,
    ):
        raise HTTPException(status_code=403, detail="Not allowed for this run")


async def _celery_dispatch(
    job_id: str,
    job_payload: dict,
    request: "AgentExecuteRequest",
    current_user: User,
) -> tuple[str, str]:
    """Dispatch the turn to the Celery ``agent_runs`` queue.

    Returns ``(outcome, job_id_for_client)`` with outcome one of:

    - ``"dispatched"`` — row committed, job record written, task enqueued.
    - ``"dedup"``     — a run for this idempotency key already exists; the
      existing job_id is returned and NOTHING new is enqueued (retry of the
      same turn resolves to the original run).
    - ``"conflict"``  — another non-terminal run owns the thread.
    - ``"rate_limited"`` — the user's active-run slots are full.
    - ``"unavailable"`` — the writer slot could not be checked for a
      thread-scoped request, so execution fails closed.
    - ``"failed"``    — the enqueue itself failed AFTER the durable writes;
      the job is marked failed in both stores so the poller stops cleanly.
      We deliberately do NOT fall back to in-process execution here: the
      broker exception is ambiguous (the message may have been published),
      and running the turn in-process next to a possibly-delivered task
      would double-execute it.
    Ordering is the whole point (repo orphan-state lesson: flush-before-
    external): the ``agent_runs`` row commits FIRST, then the Redis job
    record, and the broker publish happens strictly last. A crash between
    the commit and the publish leaves a row the sweeper reaps — never a
    running task without a row (which would be unclaimable and unsweepable).
    """
    from src.core.database import AsyncSessionLocal
    from src.services.agent import agent_run_service

    org = getattr(current_user, "organization_id", None)
    idem_key = _client_idempotency_key(request, current_user)

    # 1. Durable agent_runs row (+ idempotency key) FIRST.
    try:
        async with AsyncSessionLocal() as run_db:
            run = await agent_run_service.upsert_run(
                run_db,
                job_id=job_id,
                status=JobStatus.QUEUED,
                organization_id=org,
                user_id=current_user.id,
                thread_id=request.thread_id,
                idempotency_key=idem_key,
            )
            if run is None and idem_key is not None:
                existing = await agent_run_service.get_run_by_idempotency_key(
                    run_db,
                    idem_key,
                    organization_id=org,
                    user_id=current_user.id,
                )
                if existing is not None:
                    logger.info(
                        "celery dispatch: idempotency key already dispatched — "
                        "returning existing job %s (requested %s)",
                        existing.job_id,
                        job_id,
                    )
                    return "dedup", existing.job_id
            if run is None:
                logger.warning(
                    "celery dispatch: agent_runs row not created for job %s; "
                    "refusing dispatch",
                    job_id,
                )
                return "unavailable", job_id
    except agent_run_service.ActiveUserRunLimit:
        return "rate_limited", job_id
    except agent_run_service.ActiveRunConflict:
        return "conflict", job_id
    except Exception:
        logger.warning(
            "celery dispatch: agent_runs row write failed for job %s; "
            "cannot establish the thread writer slot",
            job_id,
            exc_info=True,
        )
        return "unavailable", job_id

    # 2. Job record for pollers (L1 + Redis + projection).
    _set_job(
        job_id,
        {**job_payload, "status": JobStatus.QUEUED},
        project=False,
    )

    # 3. Enqueue LAST — the external call happens only after all state is
    #    durable, so the worker's execution claim always finds its row.
    try:
        from src.tasks.agent_run_tasks import run_agent_job

        # GOO-466: .delay() blocks on the broker round-trip; keep it off the
        # event loop so a slow Redis does not stall every other request.
        await asyncio.to_thread(
            run_agent_job.delay,
            job_id=job_id,
            request_payload=_stored_request_payload(request),
            user_id=str(current_user.id),
        )
    except Exception:
        logger.exception(
            "celery dispatch: enqueue failed for job %s — marking failed", job_id
        )
        error = "Agent dispatch failed (task queue unavailable). Please retry."
        await _set_job_async(
            job_id,
            {
                "status": JobStatus.FAILED,
                "error": error,
                "tool_executions": [],
                "thread_id": str(request.thread_id) if request.thread_id else None,
                **_actor_fields(current_user),
            },
            require_durable_decision=True,
        )
        return "failed", job_id

    return "dispatched", job_id


class ExecutionValidationDetail(BaseModel):
    """Sanitized request-validation detail from the application handler."""

    loc: list[str | int]
    msg: str
    type: str


class ExecutionRequestValidationError(BaseModel):
    message: str
    status_code: Literal[422]
    type: Literal["validation_error"]
    details: list[ExecutionValidationDetail]


class ExecutionProviderError(BaseModel):
    message: str
    status_code: Literal[422]
    type: Literal["http_error"]


class ExecutionValidationError(BaseModel):
    """Canonical application envelope for polling request/provider validation."""

    error: ExecutionRequestValidationError | ExecutionProviderError = Field(
        discriminator="type"
    )


@router.post("/trigger-admission", status_code=204)
async def admit_trigger_agent_run(
    request: AgentExecuteRequest,
    current_user: User = Depends(get_current_user),
) -> Response:
    """Validate the agent request and reserve one external enqueue slot."""
    # A caller may have exhausted the shared turn budget through /stream or
    # /execute without using Trigger. Do not enqueue a run already known to be
    # rejected by that backend gate.
    allowed, retry_after = await _agent_rate_limiter.check_rate_limit(
        str(current_user.id), prefix=_AGENT_TURN_PREFIX
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded. Retry after {retry_after}s.",
        )
    if not await _agent_trigger_enqueue_limiter.is_allowed(
        str(current_user.id), prefix=_AGENT_TRIGGER_ENQUEUE_PREFIX
    ):
        raise HTTPException(status_code=429, detail="Agent run rate limit exceeded")
    return Response(status_code=204)


@router.post(
    "/execute",
    response_model=JobStartResponse,
    responses={
        422: {
            "model": ExecutionValidationError,
            "description": "Invalid request or Local Codex selection; Local Codex requires /api/v1/agent/stream.",
        }
    },
)
async def execute_agent(
    request: AgentExecuteRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    http_request: Request = None,  # type: ignore[assignment]
):
    """Execute an agent chat completion via LangGraph.

    Returns a job ID immediately.  Poll ``GET /jobs/{job_id}`` for the result.

    Both dispatch modes commit a durable ``agent_runs`` row before execution.
    ``background`` runs the graph on this pod via FastAPI BackgroundTasks;
    ``celery`` enqueues it to the dedicated agent_runs queue.
    """
    if request.execution_provider == "codex":
        raise HTTPException(
            status_code=422, detail="Local Codex requires /api/v1/agent/stream."
        )
    if request.branch_document_id is not None:
        raise HTTPException(
            status_code=422, detail="Message branches require /api/v1/agent/stream."
        )
    # get_current_user_token records the run a Trigger agent ticket was minted
    # for. Such a ticket starts only that run: the newest user turn must carry
    # the ticket's client_message_id, the key both dispatch modes dedupe on.
    ticket_run_key = getattr(
        getattr(http_request, "state", None), "trigger_run_key", None
    )
    if ticket_run_key is not None:
        last_user = next(
            (m for m in reversed(request.messages) if m.role == "user"), None
        )
        cmid = getattr(last_user, "client_message_id", None)
        if cmid is None or str(cmid).lower() != ticket_run_key:
            raise HTTPException(status_code=403, detail="Not allowed for this run")
    await _enforce_rate_limit(
        _agent_rate_limiter, str(current_user.id), _AGENT_TURN_PREFIX
    )
    logger.info(
        "Agent execute request",
        extra={
            "user_id": str(current_user.id),
            "page_context": request.page_context.type,
            "message_count": len(request.messages),
            "use_rag": request.use_rag,
            "dispatch_backend": _resolve_dispatch_backend(),
        },
    )

    try:
        thread, _conversation_id = await _resolve_thread(db, current_user, request)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid thread ID") from exc
    except AgentThreadResolutionError as exc:
        logger.warning("Agent thread resolution failed", exc_info=True)
        raise HTTPException(status_code=404, detail="Thread not found") from exc
    if thread is not None:
        request.thread_id = str(thread.id) if thread is not None else None

    job_id = str(_uuid.uuid4())
    job_payload = {
        "status": JobStatus.RUNNING,
        "tool_executions": [],
        "thread_id": request.thread_id,
        **_actor_fields(current_user),
        "request": _stored_request_payload(request),
    }

    from src.services.agent import agent_run_service

    if _resolve_dispatch_backend() == "celery":
        outcome, dispatched_job_id = await _celery_dispatch(
            job_id, job_payload, request, current_user
        )
        if outcome == "conflict":
            raise HTTPException(
                status_code=409,
                detail="A response is already in progress for this thread.",
            )
        if outcome == "rate_limited":
            raise HTTPException(
                status_code=429,
                detail=agent_run_service.ActiveUserRunLimit.client_message,
            )
        if outcome == "unavailable":
            raise HTTPException(
                status_code=503,
                detail="Unable to reserve this thread. Please retry.",
            )
        return JobStartResponse(job_id=dispatched_job_id)

    idem_key = _client_idempotency_key(request, current_user)
    persistence_error = (
        "Unable to reserve this thread. Please retry."
        if request.thread_id
        else "Unable to persist this run. Please retry."
    )
    try:
        run = await agent_run_service.upsert_run(
            db,
            job_id=job_id,
            status=JobStatus.QUEUED,
            organization_id=getattr(current_user, "organization_id", None),
            user_id=current_user.id,
            thread_id=request.thread_id,
            idempotency_key=idem_key,
        )
        if run is None and idem_key is not None:
            existing = await agent_run_service.get_run_by_idempotency_key(
                db,
                idem_key,
                organization_id=getattr(current_user, "organization_id", None),
                user_id=current_user.id,
            )
            if existing is not None:
                return JobStartResponse(job_id=existing.job_id)
    except agent_run_service.ActiveUserRunLimit as exc:
        raise HTTPException(
            status_code=429,
            detail=agent_run_service.ActiveUserRunLimit.client_message,
        ) from exc
    except agent_run_service.ActiveRunConflict as exc:
        raise HTTPException(
            status_code=409,
            detail="A response is already in progress for this thread.",
        ) from exc
    except Exception as exc:
        try:
            await db.rollback()
        except Exception:
            logger.warning("Failed to roll back agent run reservation", exc_info=True)
        raise HTTPException(
            status_code=503,
            detail=persistence_error,
        ) from exc
    if run is None:
        raise HTTPException(
            status_code=503,
            detail=persistence_error,
        )

    _set_job(job_id, job_payload)

    background_tasks.add_task(
        _run_agent_graph,
        job_id,
        request,
        current_user,
    )
    return JobStartResponse(job_id=job_id)


def _normalized_job_status(raw: object) -> JobStatus:
    """Coerce a stored job status to the typed wire contract.

    Maps the legacy ``"error"`` alias to FAILED (one-release transition) and
    degrades an unknown/corrupted value to FAILED with a log instead of a
    response-validation 500 — pollers must always be able to stop.
    """
    try:
        return JobStatus(raw)
    except ValueError:
        logger.warning("Unknown job status %r in stored record", raw)
        return JobStatus.FAILED


async def _authorize_job_poll_thread(
    db: AsyncSession, thread_id: object, user_id: UUID
) -> None:
    """Recheck the current workspace grant for a thread-bound job."""
    if thread_id is None:
        return
    try:
        parsed_thread_id = UUID(str(thread_id))
    except (TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc

    from src.services.threads.workspace_access import get_thread_lean

    if await get_thread_lean(db, parsed_thread_id, user_id) is None:
        raise HTTPException(status_code=404, detail="Job not found")


@router.get("/jobs/{job_id}", response_model=JobStatusResponse)
async def get_job_status(
    job_id: str = Path(pattern=r"^[0-9a-fA-F-]{36}$"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    http_request: Request = None,  # type: ignore[assignment]
):
    """Poll for agent job status — L1 cache, then Redis, then Postgres.

    The Postgres ``agent_runs`` projection is the failover path: when Redis
    lost the record (failover/TTL) the poller previously got a hard 404 and
    the run became untrackable (audit X1/D7). The projection carries only
    status + error — result payloads still require the Redis record.
    """
    await _enforce_rate_limit(
        _agent_read_rate_limiter, str(current_user.id), _AGENT_READ_PREFIX
    )
    await _enforce_ticket_job_run(http_request, db, job_id, current_user)
    # L1 is only trustworthy for terminal records (immutable). A non-terminal
    # L1 entry may be a stale seed while another PROCESS owns the run's writes
    # (Celery dispatch mode, multi-replica API) — without the fresh read the
    # poller would see "running" until the 1h TTL. get_job_fresh degrades to
    # the L1 read when Redis is unavailable, so single-process behavior (and
    # Redis-less tests) are unchanged.
    from src.services.agent.job_store import get_job_for_poll as _get_job_for_poll

    job = await _get_job_for_poll(job_id)
    if job is None or not _normalized_job_status(job.get("status")).is_terminal:
        from src.services.agent.job_store import get_job_fresh as _get_job_fresh

        job = (await _get_job_fresh(job_id)) or job
        # The Redis refresh above yields to a concurrent terminal publisher.
        # Resolve that generation at the final selection boundary so this
        # poll cannot return the reservation while its Redis winner is pending.
        terminal_snapshot = await _get_job_for_poll(job_id)
        if (
            terminal_snapshot is not None
            and _normalized_job_status(terminal_snapshot.get("status")).is_terminal
        ):
            job = terminal_snapshot
    if not job:
        # Redis miss: fall back to the durable projection (tenancy-filtered —
        # org + user must both match; a miss 404s without confirming existence).
        from src.services.agent import agent_run_service

        run = await agent_run_service.get_run_fallback(
            job_id,
            organization_id=getattr(current_user, "organization_id", None),
            user_id=current_user.id,
        )
        # The durable read above yields while a normal terminal publication
        # may register its local reservation. Re-enter the pending-aware
        # selector before returning either the projection or a 404.
        job = await _get_job_for_poll(job_id)
        if job is None and run is None:
            raise HTTPException(status_code=404, detail="Job not found")
        if job is None:
            # The FK thread_id becomes NULL after a hard purge. The separate
            # binding survives it; old NULL rows have unknown provenance and
            # must not be mistaken for explicitly threadless runs.
            if not getattr(run, "poll_binding_known", False):
                raise HTTPException(status_code=404, detail="Job not found")
            run_thread_id = getattr(run, "poll_thread_id", None)
            live_thread_id = getattr(run, "thread_id", None)
            if live_thread_id is not None and str(live_thread_id) != str(run_thread_id):
                raise HTTPException(status_code=404, detail="Job not found")
            await _authorize_job_poll_thread(db, run_thread_id, current_user.id)
            return JobStatusResponse(
                status=_normalized_job_status(run.status),
                error=run.error,
                thread_id=str(run_thread_id) if run_thread_id else None,
            )
    # Fail closed: a job record without an owner must not be readable. Every
    # write path stamps user_id; its absence means a corrupted/legacy record,
    # not a public one.
    if job.get("user_id") != str(current_user.id):
        raise HTTPException(status_code=404, detail="Job not found")
    expected_org = getattr(current_user, "organization_id", None)
    expected_org = str(expected_org) if expected_org else None
    if "organization_id" not in job or job["organization_id"] != expected_org:
        raise HTTPException(status_code=404, detail="Job not found")
    # Every new job explicitly records its thread binding, including None for
    # a threadless run. Status replacements must retain that identity.
    if "thread_id" not in job:
        raise HTTPException(status_code=404, detail="Job not found")
    thread_id = job["thread_id"]
    request = job.get("request")
    if isinstance(request, dict) and request.get("thread_id") != thread_id:
        raise HTTPException(status_code=404, detail="Job not found")
    await _authorize_job_poll_thread(db, thread_id, current_user.id)
    # R8-D7: the job record keeps raw tool args; redact them like every other
    # browser-visible copy (/stream done, confirm done, thread messages).
    result = job.get("result")
    if isinstance(result, dict) and result.get("tool_executions"):
        result = {
            **result,
            "tool_executions": redact_tool_executions(result["tool_executions"]),
        }
    return JobStatusResponse(
        **{
            **job,
            "status": _normalized_job_status(job.get("status")),
            "thread_id": thread_id,
            "result": result,
            "tool_executions": redact_tool_executions(job.get("tool_executions")),
        }
    )


@router.post("/confirm/{job_id}")
async def confirm_agent_action(
    job_id: str,
    request: ConfirmationRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    http_request: Request = None,  # type: ignore[assignment]
):
    """Confirm or deny a pending agent action (human-in-the-loop).

    Works identically in both dispatch modes: the graph re-enters via the
    Postgres checkpointer (keyed by thread_id), which any API pod can reach,
    so the resume itself runs here as a BackgroundTask BY DESIGN even when
    the original turn executed on a Celery worker (see agent_run_tasks).
    """
    await _enforce_rate_limit(
        _agent_rate_limiter, str(current_user.id), _AGENT_TURN_PREFIX
    )
    await _enforce_ticket_job_run(http_request, db, job_id, current_user)
    from src.services.agent.job_store import (
        ConfirmationCoordinationUnavailable,
        compare_and_set_status,
    )
    from src.services.agent.job_store import get_job_fresh as _get_job_fresh
    from src.services.agent.job_store import restore_confirmation_mirror

    async def rollback_confirmation_session(context: str) -> None:
        try:
            await db.rollback()
        except Exception:
            logger.warning(
                "Failed to roll back confirmation %s",
                context,
                exc_info=True,
            )

    # Read the job Redis-first for the friendly 404 + ownership/status check.
    # In Celery dispatch mode the awaiting_confirmation write came from the
    # worker process, so this pod's L1 may still hold the stale "running"
    # dispatch record — trusting it would 409 every legitimate confirm.
    # (The authoritative claim is the guarded PostgreSQL transition below.)
    job = await _get_job_fresh(job_id)
    stored_request_payload = job.get("request") if isinstance(job, dict) else None
    # ``get_job_fresh`` returns None only when BOTH Redis and L1 have nothing —
    # exactly the two stores ``_resume_agent_graph`` reads for the request
    # payload. The projection fallback below can restore status and ownership,
    # never the payload, so this is the fail-closed signal for the guard.
    job_payload_missing = job is None
    job_from_projection = False
    projection_thread_id: Optional[str] = None
    if job is not None:
        # Fail closed before consulting another store: a live record owned by
        # someone else must never become a tenancy oracle through fallback.
        job_user_id = job.get("user_id")
        if not job_user_id or job_user_id != str(current_user.id):
            raise HTTPException(status_code=404, detail="Job not found")

    live_status = _normalized_job_status(job.get("status")) if job is not None else None
    if job is None or live_status != JobStatus.AWAITING_CONFIRMATION:
        from src.services.agent import agent_run_service

        try:
            run = await agent_run_service.get_run(
                db,
                job_id,
                organization_id=getattr(current_user, "organization_id", None),
                user_id=current_user.id,
            )
        except Exception as exc:
            await rollback_confirmation_session("projection read")
            raise HTTPException(
                status_code=503,
                detail="Confirmation is temporarily unavailable; please retry",
            ) from exc
        if run is not None:
            job_from_projection = True
            if getattr(run, "thread_id", None) is not None:
                projection_thread_id = str(run.thread_id)
            job = {
                "status": _normalized_job_status(run.status),
                "user_id": str(run.user_id),
                "request": stored_request_payload,
            }
        elif job is None:
            raise HTTPException(status_code=404, detail="Job not found")
    _validate_confirmable_job(job, current_user)

    # R7-L13: fail closed when the Redis job payload is gone and cannot be
    # rebuilt. The payload carries the original request — and with it the
    # thread_id the resume needs. Without it ``_resume_agent_graph`` used to
    # fall back to thread_id=job_id, read an empty snapshot, skip the
    # ownership and interrupt-consumed guards, and fail the run — after this
    # endpoint had already flipped it awaiting -> running. Refuse BEFORE the
    # claim so the run stays parked and a client that still holds the turn
    # can retry.
    #
    # R2-H3 follow-up: the awaiting window is 24h, so a Redis flush/failover
    # inside it must not strand the run. Rebuild the payload from durable
    # state instead — the thread id from this user's tenant-filtered
    # agent_runs row (never job_id), the rest from the checkpoint, accepted
    # only when its pending interrupt matches this approval receipt. The
    # thread re-check, the PostgreSQL claim and every resume guard below
    # still apply unchanged.
    recovered_request_payload: Optional[Dict[str, Any]] = None
    if job_payload_missing:
        if projection_thread_id is not None:
            recovered_request_payload = await recover_confirm_request_payload(
                job_id=job_id,
                thread_id=projection_thread_id,
                approval_id=request.approval_id,
                current_user=current_user,
            )
        if recovered_request_payload is None:
            logger.warning(
                "Confirm refused for %s: job payload expired (Redis miss)", job_id
            )
            raise HTTPException(
                status_code=409,
                detail=(
                    "This confirmation has expired. Please start the request again."
                ),
            )
        logger.info("Confirm for %s: job payload rebuilt from the checkpoint", job_id)
        stored_request_payload = recovered_request_payload

    verified_confirm_thread_id: Optional[str] = None
    if stored_request_payload:
        try:
            stored_request = AgentExecuteRequest(**stored_request_payload)
            if stored_request.thread_id:
                await _resolve_thread(
                    db,
                    current_user,
                    stored_request,
                    create_if_missing=False,
                )
                verified_confirm_thread_id = stored_request.thread_id
        except (AgentThreadResolutionError, ValueError) as exc:
            raise HTTPException(status_code=404, detail="Thread not found") from exc

    # A saved interrupt must not resume a checkpoint that predates a committed
    # message deletion. Check before either durable or Redis claim so a
    # refused confirmation remains parked and its tool state is untouched.
    if verified_confirm_thread_id is not None:
        try:
            history_current = await confirmation_checkpoint_is_current(
                db, verified_confirm_thread_id, current_user
            )
        except Exception as exc:
            await rollback_confirmation_session("history check")
            raise HTTPException(
                status_code=503,
                detail="Confirmation is temporarily unavailable; please retry",
            ) from exc
        if not history_current:
            raise HTTPException(status_code=409, detail=CONFIRM_HISTORY_CHANGED_MESSAGE)

    # PostgreSQL is the shared Stop/Confirm authority. Claim it before Redis so
    # cancellation and every resume path race on the same guarded transition.
    try:
        durable_claimed = await claim_awaiting_run_for_confirmation(
            db,
            job_id,
            approval_id=request.approval_id,
            organization_id=current_user.organization_id,
            user_id=current_user.id,
        )
    except Exception as exc:
        await rollback_confirmation_session("claim")
        raise HTTPException(
            status_code=503,
            detail="Confirmation is temporarily unavailable; please retry",
        ) from exc
    if not durable_claimed:
        raise HTTPException(status_code=409, detail="Job is not awaiting confirmation")

    async def release_durable_claim() -> None:
        try:
            await release_confirmation_claim(
                db,
                job_id,
                approval_id=request.approval_id,
                organization_id=current_user.organization_id,
                user_id=current_user.id,
            )
        except Exception:
            await rollback_confirmation_session("claim release")
            logger.exception("Failed to release confirmation claim for %s", job_id)

    # Mirror the durable claim into Redis. This remains the cross-worker job
    # payload coordinator, while PostgreSQL above decides Stop versus Confirm.
    try:
        result = await compare_and_set_status(
            job_id,
            JobStatus.AWAITING_CONFIRMATION,
            JobStatus.RUNNING,
            project=False,
        )
        if (
            result == "conflict"
            and job_from_projection
            and live_status in {JobStatus.QUEUED, JobStatus.RUNNING}
        ):
            # The worker may have parked the durable run successfully while
            # its Redis running and/or awaiting-confirmation writes failed.
            # PostgreSQL is now the authoritative winner; claim the exact
            # known-stale live state atomically so a delayed awaiting write or
            # terminal transition still conflicts.
            result = await compare_and_set_status(
                job_id, live_status, JobStatus.RUNNING, project=False
            )
        if result == "missing" and recovered_request_payload is not None:
            # The mirror is gone, which is why the payload was rebuilt. Put
            # the record back (only if still absent) so the resume finds its
            # request and pollers see the run.
            result = await restore_confirmation_mirror(
                job_id,
                {
                    "status": JobStatus.RUNNING,
                    "tool_executions": [],
                    **_actor_fields(current_user),
                    "thread_id": projection_thread_id,
                    "request": recovered_request_payload,
                },
            )
    except ConfirmationCoordinationUnavailable as exc:
        await release_durable_claim()
        raise HTTPException(
            status_code=503,
            detail="Confirmation is temporarily unavailable; please retry",
        ) from exc
    if result == "missing":
        await release_durable_claim()
        if job_from_projection:
            raise HTTPException(
                status_code=503,
                detail="Confirmation is temporarily unavailable; please retry",
            )
        raise HTTPException(status_code=404, detail="Job not found")
    if result == "conflict":
        # PostgreSQL was claimed first, so a Redis conflict is a stale mirror,
        # not another durable winner. Put the run back so a retry can recover.
        await release_durable_claim()
        raise HTTPException(status_code=409, detail="Job is not awaiting confirmation")

    # Winner: keep the local L1 view consistent, then resume.
    with _jobs_lock:
        cached = _jobs.get(job_id)
        if cached is not None:
            cached["status"] = JobStatus.RUNNING

    background_tasks.add_task(
        _resume_agent_graph,
        job_id,
        request.confirmed,
        current_user,
        approval_id=request.approval_id,
    )
    return {"status": JobStatus.RUNNING, "job_id": job_id}


@router.post(
    "/stream",
    response_class=StreamingResponse,
    responses={
        **_SSE_RESPONSE,
        429: {"model": HTTPErrorResponse, "description": "Rate limit exceeded"},
    },
)
async def stream_agent(
    request_body: AgentExecuteRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    token: TokenData = Depends(get_current_user_token),
):
    """Stream agent responses via Server-Sent Events.

    SSE event types are the ``AgentStreamEvent`` wire vocabulary
    (``src/shared/enums.py`` — the single source of truth): token,
    reasoning_delta, tool_start, tool_end, rag_context, plan, reflection,
    trace, usage, heartbeat, status, confirmation, done, error. The terminal
    frames are done, error, or confirmation.
    """
    if request_body.execution_provider == "codex" and (
        token.is_cli or "x-nous-integration-grant" in request.headers
    ):
        raise HTTPException(403, "Interactive browser authentication required")

    # Stamp the accepted-latency SLI clock on handler entry. Rate limiting,
    # body parsing, and StreamingResponse setup all cost the client wall time
    # before the generator builds its emitter, so starting the clock there
    # reports a latency that excludes the overhead the SLI exists to surface.
    request_started_at = time.monotonic()
    await _enforce_rate_limit(
        _agent_rate_limiter, str(current_user.id), _AGENT_TURN_PREFIX
    )
    return StreamingResponse(
        stream_event_generator(
            request_body,
            request,
            current_user,
            background_tasks=background_tasks,
            request_started_at=request_started_at,
        ),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
        background=background_tasks,
    )


@router.post(
    "/stream/confirm",
    response_class=StreamingResponse,
    responses={
        **_SSE_RESPONSE,
        429: {"model": HTTPErrorResponse, "description": "Rate limit exceeded"},
    },
)
async def stream_confirm_agent(
    request_body: StreamConfirmRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
):
    """Resume a graph interrupted by HITL via SSE streaming."""
    await _enforce_rate_limit(
        _agent_rate_limiter, str(current_user.id), _AGENT_TURN_PREFIX
    )
    return StreamingResponse(
        stream_confirm_event_generator(
            request_body,
            request,
            current_user,
            background_tasks=background_tasks,
        ),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.post(
    "/stream/cancel/{thread_id}",
    status_code=204,
    responses={
        404: {"model": HTTPErrorResponse, "description": "Thread not found"},
        409: {
            "model": HTTPErrorResponse,
            "description": "Run is no longer the expected active run",
        },
        503: {
            "model": HTTPErrorResponse,
            "description": "Cancellation temporarily unavailable",
        },
    },
)
async def cancel_stream_confirmation(
    thread_id: _uuid.UUID,
    request: Request,
    cancellation: Optional[StreamCancelRequest] = Body(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Request durable cancellation of a caller-owned stream run.

    An omitted body preserves the parked-confirmation endpoint contract. A
    body identifies a normal running turn; its producer must observe the
    ``stopping`` marker and acknowledge cancellation before the response can
    become terminal.
    """
    await _enforce_rate_limit(
        _agent_read_rate_limiter, str(current_user.id), _AGENT_READ_PREFIX
    )
    await _require_editable_agent_thread(db, current_user, thread_id)

    active = await get_active_run_for_thread(
        db,
        thread_id,
        organization_id=current_user.organization_id,
        user_id=current_user.id,
    )
    if active is None:
        # A body carrying an exact identity is an acknowledged cancellation
        # command, rather than the legacy parked-confirmation probe. Preserve
        # the distinction between a repeated stop of an already-cancelled run
        # (idempotent success) and a late stop after completion (conflict).
        expected_run_id = cancellation.expected_run_id if cancellation else None
        if cancellation is not None and expected_run_id is not None:
            terminal = await get_run(
                db,
                expected_run_id,
                organization_id=current_user.organization_id,
                user_id=current_user.id,
            )
            if terminal is not None and terminal.status != JobStatus.CANCELLED.value:
                raise HTTPException(status_code=409, detail="Run is already complete")
        return Response(status_code=204)
    expected_run_id = cancellation.expected_run_id if cancellation else None
    if expected_run_id is not None and expected_run_id != active.job_id:
        raise HTTPException(status_code=409, detail="Run is no longer active")
    if (
        cancellation is not None
        and active.status != JobStatus.AWAITING_CONFIRMATION.value
    ):
        if expected_run_id is None:
            raise HTTPException(status_code=409, detail="Run identity is required")
        request_id = getattr(getattr(request, "state", None), "request_id", None)
        try:
            requested = await commit_cancellation(
                db,
                request_run_cancellation(
                    db,
                    run_id=expected_run_id,
                    thread_id=thread_id,
                    organization_id=current_user.organization_id,
                    user_id=current_user.id,
                    reason="user_requested",
                    request_id=request_id,
                ),
            )
        except Exception as exc:
            logger.exception("Failed to request cancellation of agent stream")
            raise HTTPException(
                status_code=503,
                detail="Cancellation is temporarily unavailable; please retry",
            ) from exc
        if requested is None:
            # The exact run disappeared between the active lookup and claim;
            # a newer owner must never be cancelled by this stale request.
            raced = await get_active_run_for_thread(
                db,
                thread_id,
                organization_id=current_user.organization_id,
                user_id=current_user.id,
            )
            if raced is not None and raced.job_id != expected_run_id:
                raise HTTPException(status_code=409, detail="Run is no longer active")
            return Response(status_code=204)
        if requested.status == JobStatus.AWAITING_CONFIRMATION:
            raise HTTPException(
                status_code=409, detail="Run is already awaiting confirmation"
            )
        if requested.status.is_terminal:
            if requested.status != JobStatus.CANCELLED:
                raise HTTPException(status_code=409, detail="Run is already complete")
            return Response(status_code=204)
        return Response(status_code=204)
    if active.status != JobStatus.AWAITING_CONFIRMATION.value:
        raise HTTPException(status_code=409, detail="Run is not awaiting confirmation")

    try:
        abandoned = await commit_cancellation(
            db,
            abandon_awaiting_submission(
                db,
                thread_id=thread_id,
                organization_id=current_user.organization_id,
                user_id=current_user.id,
                reason="user_stopped_confirmation",
                expected_run_id=active.job_id,
            ),
        )
    except Exception as exc:
        logger.exception("Failed to cancel pending agent confirmation")
        raise HTTPException(
            status_code=503,
            detail="Cancellation is temporarily unavailable; please retry",
        ) from exc
    if abandoned is None:
        # Confirmation may have won the guarded awaiting->running transition
        # after our first read. Never report a successful Stop while it runs.
        raced = await get_active_run_for_thread(
            db,
            thread_id,
            organization_id=current_user.organization_id,
            user_id=current_user.id,
        )
        if raced is not None:
            raise HTTPException(status_code=409, detail="Run is already executing")
        return Response(status_code=204)

    # Keep the Redis/L1 confirmation gate aligned with the durable winner. If
    # Redis is unavailable the PostgreSQL claim still makes every resume fail
    # closed, so this mirror remains best-effort.
    try:
        from src.services.agent.job_store import compare_and_set_status

        await compare_and_set_status(
            abandoned,
            JobStatus.AWAITING_CONFIRMATION,
            JobStatus.CANCELLED,
            project=False,
        )
    except Exception:
        logger.warning(
            "Cancelled HITL run but could not mirror job-store state for %s",
            abandoned,
            exc_info=True,
        )

    # Do not clear the shared thread checkpoint here. A newer turn may have
    # replaced this parked run between the durable cancellation commit and
    # this point; clearing now could erase that newer producer's checkpoint.
    # The durable cancelled status suppresses stale resume/confirm paths, and
    # the producer/new-turn path owns cleanup after it claims the replacement.
    return Response(status_code=204)


@router.get("/graph/mermaid")
async def get_graph_mermaid(
    current_user: User = Depends(require_admin),
):
    """Get the agent graph structure as a Mermaid diagram. Admin-only."""
    from src.services.agent.visualization import get_graph_mermaid

    diagram = get_graph_mermaid()
    return {"mermaid": diagram}


@router.get("/graph/trace/{thread_id}")
async def get_graph_trace(
    thread_id: str = Path(pattern=r"^[0-9a-fA-F-]{36}$"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get an execution trace for a thread as a Mermaid sequence diagram."""
    try:
        thread_uuid = _uuid.UUID(thread_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid thread_id")

    # IDOR guard through the access funnel (R8-D3): membership-based and
    # re-checks every soft-deleted ancestor, like the workspace routes.
    thread_row = await workspace_access.get_thread(
        db, thread_uuid, current_user.id, include_messages=False
    )
    if thread_row is None:
        raise HTTPException(status_code=404, detail="Trace not found")

    from src.services.agent.visualization import get_execution_trace_mermaid

    diagram = await get_execution_trace_mermaid(thread_id)
    if diagram is None:
        raise HTTPException(status_code=404, detail="Trace not found")
    return {"mermaid": diagram, "thread_id": thread_id}


async def _single_frame(frame: str):
    """One-frame SSE body."""
    yield frame


async def _pending_confirmation_frame(
    thread_id: str,
    current_user: User,
    *,
    after: int = 0,
    db: Optional[AsyncSession] = None,
) -> Optional[str]:
    """SSE ``confirmation`` frame when the graph is parked on a HITL interrupt.

    Reads the checkpoint directly rather than the stream buffer: the buffer's
    active pointer is cleared the moment a stream ends, while the interrupt
    outlives it and is only resolved by ``/confirm`` or discarded by the next
    turn. Detection mirrors ``streaming.py`` — ``aget_state`` plus
    ``snapshot.tasks[*].interrupts`` — because with a checkpointer attached
    ``interrupt()`` returns state rather than raising ``GraphInterrupt``.

    Best-effort: any failure returns None so resume degrades to its previous
    204 instead of failing the request.

    The frame goes through the shared envelope builder, so it carries the same
    schema_version / sequence / event_id / occurred_at / trace_id / thread_id /
    route fields as every live-stream frame and, critically, an ``id:`` line —
    without one the client's Last-Event-ID cursor never advances past this
    frame and a reconnect replays from a stale position.
    """
    active_run = None
    if db is not None:
        # Check durable ownership before opening the graph/checkpointer. A
        # cancelled/completed run can leave its checkpoint parked on the old
        # interrupt; probing that checkpoint first would both waste a cold
        # reload and risk resurrecting an approval after a terminal ACK.
        try:
            active_run = await get_active_run_for_thread(
                db,
                thread_id,
                organization_id=getattr(current_user, "organization_id", None),
                user_id=current_user.id,
            )
            if (
                active_run is not None
                and getattr(active_run, "status", None)
                != JobStatus.AWAITING_CONFIRMATION.value
            ):
                # Only a parked run can take an answer (R8-D6). STOPPING (Stop
                # claimed, terminal ACK pending) and QUEUED/RUNNING (already
                # confirmed via REST /confirm or a live-only confirm stream)
                # leave the checkpoint's interrupt in place until the resumed
                # step commits; re-arming its card there only buys a 409.
                return None
            if active_run is None:
                latest_run = await get_latest_run_for_thread(
                    db,
                    thread_id,
                    organization_id=getattr(current_user, "organization_id", None),
                    user_id=current_user.id,
                )
                if latest_run is not None:
                    return None
        except Exception:
            logger.warning(
                "Failed to resolve parked run id for thread %s",
                thread_id,
                exc_info=True,
            )
            # Without a tenant-scoped durable answer, a checkpoint interrupt
            # cannot be distinguished from a stale terminal run. Fail closed
            # for cold resume rather than rearming an approval that may already
            # have been cancelled or completed.
            return None
    try:
        from src.services.agent.checkpointer import get_checkpointer
        from src.services.agent.graph import compile_agent_graph
        from src.services.agent.memory import get_memory_store

        checkpointer = await get_checkpointer()
        store = await get_memory_store()
        graph = compile_agent_graph(checkpointer=checkpointer, store=store)

        config = {
            "configurable": {
                "thread_id": thread_id,
                "user_id": str(current_user.id),
                "organization_id": str(
                    getattr(current_user, "organization_id", "") or ""
                ),
            }
        }
        snapshot = await graph.aget_state(config)
        if snapshot is None:
            return None
        if db is not None:
            checkpoint_values = getattr(snapshot, "values", None)
            checkpoint_user_id = (
                checkpoint_values.get("user_id")
                if isinstance(checkpoint_values, dict)
                else None
            )
            if checkpoint_user_id is None or str(checkpoint_user_id) != str(
                current_user.id
            ):
                logger.warning(
                    "Suppressing parked confirmation owned by another or unknown "
                    "user for thread %s",
                    thread_id,
                )
                return None

        from src.services.agent.confirmation_service import pending_confirmation

        confirmation = pending_confirmation(
            snapshot,
            thread_id=thread_id,
            run_id=str(active_run.job_id) if active_run is not None else None,
            user_id=current_user.id,
        )
        if confirmation is None:
            return None
        if (
            active_run is not None
            and (active_run.run_metadata or {}).get("approval_id")
            != confirmation["approval_id"]
        ):
            return None

        payload = {"thread_id": thread_id, "confirmation": confirmation}
        if active_run is not None:
            payload["run_id"] = str(active_run.job_id)
        logger.info(
            "Re-delivering pending HITL confirmation on resume for thread %s",
            thread_id,
        )
        # Seq continues from the cursor the client sent (``after``) so echoing
        # this frame's id back as Last-Event-ID can only move the cursor
        # forward — the run this interrupt belongs to is over, so there is no
        # live buffer to stay in lockstep with.
        return format_stream_envelope_frame(
            AgentStreamEvent.CONFIRMATION,
            payload,
            seq=after + 1,
            thread_id=thread_id,
            route="graph",
        )
    except Exception:
        logger.warning(
            "Failed to check for a pending confirmation on resume for thread %s",
            thread_id,
            exc_info=True,
        )
        return None


@router.get("/stream/resume/{thread_id}")
async def resume_stream(
    request: Request,
    thread_id: str = Path(pattern=r"^[0-9a-fA-F-]{36}$"),
    after: int = Query(0, ge=0),
    stream: Optional[str] = Query(
        default=None,
        pattern=r"^[0-9a-fA-F-]{36}$",
        description=(
            "Stream id the cursor belongs to (the envelope's stream_id). "
            "When set, resume refuses to attach the cursor to a different "
            "(newer) run on the same thread."
        ),
    ),
    last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Replay buffered SSE frames (seq > after) for the thread's active run."""
    await _enforce_rate_limit(
        _agent_read_rate_limiter, str(current_user.id), _AGENT_READ_PREFIX
    )
    if last_event_id is not None:
        try:
            after = int(last_event_id)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail="Last-Event-ID must be a non-negative integer sequence",
            ) from exc
        if after < 0:
            raise HTTPException(
                status_code=400,
                detail="Last-Event-ID must be a non-negative integer sequence",
            )
    try:
        thread_uuid = _uuid.UUID(thread_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid thread_id")

    # Reconnect uses the same editable-thread policy as turn creation and
    # confirmation. The durable AgentRun checks below still scope the stream
    # identity to this caller, so an editor cannot replay another member's run.
    await _require_editable_agent_thread(db, current_user, thread_uuid)

    sid = await _stream_buffer.active_stream_id(thread_id)
    # External runs own a PostgreSQL event ledger and keep executing when this
    # browser goes away. Reattach directly to that durable observation path
    # only when there is no native Redis stream to resume.
    latest_run_for_resume = None
    latest_run_checked = False
    if sid is None:
        if stream is not None:
            latest_run_for_resume = await get_latest_run_for_thread(
                db,
                thread_uuid,
                organization_id=getattr(current_user, "organization_id", None),
                user_id=current_user.id,
            )
            latest_run_checked = True
            external_run = (
                latest_run_for_resume
                if latest_run_for_resume is not None
                and getattr(latest_run_for_resume, "execution_provider", "nous")
                == "codex"
                else None
            )
        else:
            active_external = await get_active_run_for_thread(
                db,
                thread_uuid,
                organization_id=getattr(current_user, "organization_id", None),
                user_id=current_user.id,
            )
            external_run = (
                active_external
                if active_external is not None
                and getattr(active_external, "execution_provider", "nous") == "codex"
                else None
            )
            if external_run is None:
                latest_run_for_resume = await get_latest_run_for_thread(
                    db,
                    thread_uuid,
                    organization_id=getattr(current_user, "organization_id", None),
                    user_id=current_user.id,
                )
                latest_run_checked = True
                if (
                    latest_run_for_resume is not None
                    and getattr(latest_run_for_resume, "execution_provider", "nous")
                    == "codex"
                ):
                    from src.services.harness.delivery import has_assistant_projection

                    # Without a stream id the caller is the cold-load probe, or a
                    # resume that never learned the run id (its transport dropped
                    # before the `accepted` frame). A finished Codex run whose
                    # outcome is an assistant row is already in the transcript;
                    # replaying its ledger from seq 0 re-streamed old answers and
                    # re-added "failed to generate" bubbles (BR-2). A finished
                    # run with no such row (dispatch failed, or it was cancelled
                    # before dispatch) still replays: its terminal event is the
                    # turn's only visible outcome. A named stream still replays
                    # a just-finished run in the branch above.
                    finished = JobStatus(latest_run_for_resume.status).is_terminal
                    if not finished or not await has_assistant_projection(
                        db, latest_run_for_resume
                    ):
                        external_run = latest_run_for_resume
        if external_run is not None:
            from src.api.agent.harness_streaming import (
                context_for_accepted_run,
                external_resume_cursor,
                stream_harness_run,
            )

            external_run_id = _uuid.UUID(external_run.job_id)
            external_context = await context_for_accepted_run(
                db, run_id=external_run_id, current_user=current_user
            )
            # R8-D2: the request-scoped session lives until the streamed body
            # ends. Its reads are done; release the connection before streaming.
            await db.rollback()
            return StreamingResponse(
                stream_harness_run(
                    request,
                    external_run_id,
                    external_context,
                    after_seq=external_resume_cursor(after, stream, external_run_id),
                ),
                media_type="text/event-stream",
                headers=_SSE_HEADERS,
            )
    # Run correlation (codex audit CX1): the client's seq cursor is only
    # meaningful against the stream it was read from. If the caller names its
    # stream and a DIFFERENT run now owns the thread's active pointer, replaying
    # the new run's frames against the old cursor would skip or duplicate
    # frames — 204 tells the client its old run is over.
    if stream is not None and sid is not None and stream.lower() != sid.lower():
        return Response(status_code=204)
    if sid is not None:
        active_run = await get_active_run_for_thread(
            db,
            thread_uuid,
            organization_id=getattr(current_user, "organization_id", None),
            user_id=current_user.id,
        )
        if active_run is None:
            # A Redis pointer without a caller-owned durable run is either a
            # legacy stream or another caller's stream. Fail closed without
            # exposing its buffered frames.
            return Response(status_code=204)
        active_stream = await _stream_buffer.stream_id_for_run(str(active_run.job_id))
        if active_stream is None or active_stream.lower() != sid.lower():
            return Response(status_code=204)
    if sid is None and stream is not None:
        # The active pointer is deliberately cleared after the terminal frame,
        # but the per-stream buffer remains for an hour. Verify the immutable
        # stream->thread mapping before replaying that just-finished stream.
        owner_thread_id = await _stream_buffer.thread_id_for_stream(stream)
        if owner_thread_id is None or owner_thread_id.lower() != thread_id.lower():
            return Response(status_code=204)
        latest_run = latest_run_for_resume
        if not latest_run_checked:
            latest_run = await get_latest_run_for_thread(
                db,
                thread_uuid,
                organization_id=getattr(current_user, "organization_id", None),
                user_id=current_user.id,
            )
        if latest_run is None:
            return Response(status_code=204)
        latest_stream = await _stream_buffer.stream_id_for_run(str(latest_run.job_id))
        if latest_stream is None or latest_stream.lower() != stream.lower():
            return Response(status_code=204)
        sid = stream
    if sid is None:
        # No live stream — but the graph may still be parked on a HITL
        # interrupt. The confirmation frame was emitted on a stream that has
        # since ended, so a client that missed it (backgrounded tab, reconnect,
        # dropped frame) had no way to ever get it back: this returned 204
        # forever while the run sat waiting for an answer. The user sees a
        # turn that produced nothing, re-sends, and the pending interrupt is
        # discarded as abandoned. Re-deliver it instead.
        frame = await _pending_confirmation_frame(
            thread_id,
            current_user,
            after=after,
            db=db,
        )
        if frame is not None:
            await db.rollback()  # R8-D2: see the harness branch above.
            return StreamingResponse(
                _single_frame(frame),
                media_type="text/event-stream",
                headers=_SSE_HEADERS,
            )
        return Response(status_code=204)

    # R8-D2: the replay can follow for ~10 minutes; do not hold the
    # request-scoped session's read transaction (and connection) through it.
    await db.rollback()
    return StreamingResponse(
        replay_buffered_stream(
            request,
            thread_id=thread_id,
            stream_id=sid,
            after=after,
        ),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.get("/health")
async def agent_health():
    """Health check for agent service."""
    return {"status": "ok", "service": "agent"}


# ---------------------------------------------------------------------------
# Thread listing & message retrieval schemas
# ---------------------------------------------------------------------------


class ThreadSummary(BaseModel):
    id: str
    title: Optional[str] = None
    created_at: str
    updated_at: str
    message_count: int
    last_message_at: Optional[str] = None
    source_project_id: Optional[str] = None
    status: str = "active"
    conversation_id: str = ""


class ThreadListResponse(BaseModel):
    threads: List[ThreadSummary]
    total: int


class MessageResponse(BaseModel):
    id: str
    role: str
    content: str
    created_at: str
    tool_name: Optional[str] = None
    tool_call_id: Optional[str] = None
    citations: Optional[List[Dict[str, Any]]] = None
    # Same viewer-tiered DTO as the workspace message routes: trace fields
    # (args/result/error) only for the workspace owner/member.
    tool_executions: Optional[List[ToolExecutionActivityResponse]] = None
    # Per-turn agent provenance (assistant rows only; None for legacy rows).
    plan: Optional[List[Dict[str, Any]]] = None
    plan_reasoning: Optional[str] = None
    reasoning_summary: Optional[str] = None
    token_usage: Optional[Dict[str, int]] = None


class ThreadMessagesResponse(BaseModel):
    messages: List[MessageResponse]
    total: int
    has_more: bool = False


# ---------------------------------------------------------------------------
# Thread listing & message retrieval endpoints
# ---------------------------------------------------------------------------


@router.get("/threads", response_model=ThreadListResponse)
async def list_agent_threads(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List agent threads the caller can reach, most recently updated first."""
    threads, total = await thread_service.list_agent_threads(db, current_user.id)

    thread_summaries = []
    for t in threads:
        thread_summaries.append(
            ThreadSummary(
                id=str(t.id),
                title=t.title,
                created_at=t.created_at.isoformat() if t.created_at else "",
                updated_at=t.updated_at.isoformat() if t.updated_at else "",
                message_count=t.message_count or 0,
                last_message_at=(
                    t.last_message_at.isoformat() if t.last_message_at else None
                ),
                source_project_id=(
                    str(t.source_project_id) if t.source_project_id else None
                ),
                status=t.status.value if t.status else "active",
                conversation_id=str(t.conversation_id) if t.conversation_id else "",
            )
        )

    return ThreadListResponse(threads=thread_summaries, total=total)


@router.get("/threads/{thread_id}/messages", response_model=ThreadMessagesResponse)
async def get_thread_messages(
    thread_id: UUID,
    limit: Optional[int] = Query(
        None,
        ge=1,
        le=500,
        description="Max messages to return (most recent first). Omit for full history.",
    ),
    before: Optional[datetime] = Query(
        None,
        description=(
            "Return only messages created strictly before this time (ISO 8601), "
            "for loading older messages."
        ),
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get messages for an agent thread the caller can read through the
    workspace access funnel (owner, member, or public workspace).

    With no query params this returns the full history (ascending) — unchanged.
    Pass ``limit`` to fetch the most recent N (and ``before`` to page older),
    with ``has_more`` signalling whether older messages remain.
    """
    # The branch reader includes the workspace funnel and, for PDF-bound
    # threads, re-checks document authority before exposing only the selected
    # ancestry. Linear threads retain the same lock-free workspace check.
    try:
        thread_read = await branch_reads.read_thread(
            db, thread_id=thread_id, actor_id=cast(UUID, current_user.id)
        )
    except BranchAccessError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    if thread_read is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    thread = thread_read.thread
    branch_path_ids = (
        [message.id for message in thread_read.path]
        if thread_read.path is not None
        else None
    )

    # The funnel also resolves threads below a PUBLIC workspace for anyone
    # (#1820), so decide the tool-trace projection from the access grant:
    # owner/member keep redacted args + result/error; a public-only viewer
    # (or unresolved trust) gets the activity-only projection.
    trusted = workspace_access.thread_viewer_is_trusted(thread, current_user.id)

    # Fetch messages with citations eagerly loaded. Branch reads constrain
    # every query to the authorized selected ancestry, so sibling bodies can
    # never reach response serialization.
    filters = [
        ChatMessage.thread_id == thread_id,
        ChatMessage.is_deleted == False,
        # Edit-and-resend tombstones: a superseded turn (and everything
        # after it) must never render, or a reload shows the answer to a
        # question the user replaced.
        ChatMessage.superseded_by_message_id.is_(None),
    ]
    if branch_path_ids is not None:
        filters.append(ChatMessage.id.in_(branch_path_ids))

    if limit is None and before is None:
        # Default (no params): full history ascending — unchanged behavior.
        messages_stmt = (
            select(ChatMessage)
            .where(*filters)
            .options(selectinload(ChatMessage.citations))
            .order_by(ChatMessage.created_at.asc())
        )
        messages = list((await db.execute(messages_stmt)).scalars().all())
        total = len(messages)
        has_more = False
    else:
        # Opt-in window: the most recent N (optionally older than ``before``),
        # then reversed to chronological order for the client. Backed by the
        # existing ix_chat_messages_thread_created (thread_id, created_at) index.
        eff_limit = limit or 50
        # Built once and reused for both statements below — a count query
        # built from its own copy of these filters silently drifts from the
        # page query the moment one of them changes (M12: the count used to
        # omit ``created_at < before``, so a ``before=`` page reported the
        # full-thread total instead of the filtered one).
        if before is not None:
            filters.append(ChatMessage.created_at < before)
        page_stmt = (
            select(ChatMessage)
            .where(*filters)
            .options(selectinload(ChatMessage.citations))
            .order_by(ChatMessage.created_at.desc())
            .limit(eff_limit + 1)  # +1 sentinel to detect older messages
        )
        rows = (await db.execute(page_stmt)).scalars().all()
        has_more = len(rows) > eff_limit
        messages = list(reversed(rows[:eff_limit]))
        total = (
            await db.execute(select(func.count(ChatMessage.id)).where(*filters))
        ).scalar() or 0

    if branch_path_ids is not None:
        path_position = {
            message_id: position for position, message_id in enumerate(branch_path_ids)
        }
        messages.sort(key=lambda message: path_position[message.id])

    # A workspace reader may belong to another organization. Keep citations
    # only for live documents the viewer can read, as the sibling thread APIs
    # do; selected-branch authorization alone does not authorize every source
    # cited by an otherwise visible answer.
    citation_document_ids = sorted(
        {
            cast(UUID, citation.document_id)
            for message in messages
            for citation in message.citations
            if citation.document_id is not None
        },
        key=str,
    )
    visible_document_ids = frozenset(
        await workspace_access.filter_owned_document_ids(
            db,
            citation_document_ids,
            cast(UUID, current_user.id),
            log_dropped=False,
        )
    )

    message_responses = []
    for msg in messages:
        # Build citations list from the relationship
        citations_data = None
        if msg.citations:
            citations_data = [
                citation.to_frontend_format()
                for citation in msg.citations
                if workspace_access.citation_visible_to_viewer(
                    citation,
                    visible_document_ids,
                )
            ]

        message_responses.append(
            MessageResponse(
                id=str(msg.id),
                role=msg.role.value if msg.role else "user",
                content=msg.content or "",
                created_at=msg.created_at.isoformat() if msg.created_at else "",
                tool_name=msg.tool_name,
                tool_call_id=msg.tool_call_id,
                citations=citations_data,
                # Serve-time projection: rows were persisted with raw args
                # (before and after #1046 redacted the live SSE preview), so
                # redacting here is what covers historical rows on reload.
                tool_executions=tool_executions_for_viewer(
                    msg.tool_executions, trusted=trusted
                ),
                plan=msg.plan,
                plan_reasoning=msg.plan_reasoning,
                reasoning_summary=msg.reasoning_summary,
                token_usage=msg.token_usage,
            )
        )

    return ThreadMessagesResponse(
        messages=message_responses, total=total, has_more=has_more
    )
