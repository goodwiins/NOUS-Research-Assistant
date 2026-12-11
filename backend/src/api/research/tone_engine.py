"""Tone Engine API Router - text rewriting with academic tone adjustment."""

import asyncio
from threading import BoundedSemaphore

from fastapi import APIRouter, Depends, HTTPException, status
from structlog import get_logger

from src.core.dependencies import get_current_user
from src.models.user import User
from src.services.expensive_work_admission import admit_expensive_work
from src.services.research.tone_engine_service import (
    RewriteOutputLimitError,
    ToneEngineService,
)
from src.shared.scispace_schemas import RewriteRequest, RewriteResponse

logger = get_logger()
router = APIRouter(prefix="/api/v1/research", tags=["tone-engine"])

_service = ToneEngineService()
_rewrite_slots = BoundedSemaphore(2)
REWRITE_DEADLINE_SECONDS = 50.0


@router.post("/rewrite", response_model=RewriteResponse)
async def rewrite_text(
    request: RewriteRequest,
    current_user: User = Depends(get_current_user),
):
    """Rewrite text with the specified academic tone."""
    if not _rewrite_slots.acquire(blocking=False):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rewrite capacity is busy; retry shortly",
            headers={"Retry-After": "5"},
        )
    try:
        organization_id = getattr(current_user, "organization_id", None)
        if not organization_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No organization associated with this account",
            )
        async with asyncio.timeout(REWRITE_DEADLINE_SECONDS):
            if not await admit_expensive_work(
                user_id=current_user.id, organization_id=organization_id
            ):
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many expensive research jobs; retry later",
                    headers={"Retry-After": "60"},
                )
            result = await _service.rewrite(
                text=request.text,
                tone=request.tone.value,
                model=request.model,
                preserve_citations=request.preserve_citations,
            )
        return RewriteResponse(**result)
    except HTTPException:
        raise
    except TimeoutError:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Rewrite timed out",
        ) from None
    except RewriteOutputLimitError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Rewrite output was incomplete",
        ) from None
    except ValueError:
        logger.warning("Invalid rewrite request", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid rewrite request",
        )
    except Exception as exc:
        logger.error("rewrite_failed", error_type=type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to rewrite text",
        )
    finally:
        _rewrite_slots.release()
