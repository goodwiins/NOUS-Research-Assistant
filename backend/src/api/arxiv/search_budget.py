"""Search-phase limits shared by user-facing arXiv routes.

Only the upstream discovery search is timed here. Ingestion, persistence, and
feature extraction run after a complete search and retain their own contracts.
"""

import asyncio
from typing import Any, Dict, List

from fastapi import HTTPException

from src.services.arxiv.arxiv_service import (
    ArXivIngestionService,
    ArxivRateGated,
    ArxivSearchBudgetExceeded,
    ArxivSearchIncomplete,
    IngestionError,
)

ARXIV_REST_SEARCH_MAX_PAGES = 10
ARXIV_REST_SEARCH_MAX_GATE_WAIT_SECONDS = 5.0
ARXIV_REST_SEARCH_DEADLINE_SECONDS = 45.0


async def bounded_arxiv_search(
    service: ArXivIngestionService, **search_options: Any
) -> List[Dict[str, Any]]:
    """Fetch a complete requested window or return a stable retry/error status."""
    try:
        async with asyncio.timeout(ARXIV_REST_SEARCH_DEADLINE_SECONDS):
            return await service.search_papers(
                **search_options,
                max_gate_wait_s=ARXIV_REST_SEARCH_MAX_GATE_WAIT_SECONDS,
                max_pages=ARXIV_REST_SEARCH_MAX_PAGES,
            )
    except ArxivRateGated:
        raise HTTPException(
            status_code=429,
            detail="ArXiv search is busy; retry shortly",
            headers={"Retry-After": "5"},
        ) from None
    except ArxivSearchBudgetExceeded:
        raise HTTPException(
            status_code=422,
            detail="ArXiv search exceeds the request work budget; narrow the query",
        ) from None
    except ArxivSearchIncomplete:
        raise HTTPException(
            status_code=503,
            detail="ArXiv returned incomplete search results; retry later",
            headers={"Retry-After": "5"},
        ) from None
    except IngestionError:
        raise HTTPException(
            status_code=503,
            detail="ArXiv search temporarily unavailable",
            headers={"Retry-After": "5"},
        ) from None
    except TimeoutError:
        raise HTTPException(status_code=504, detail="ArXiv search timed out") from None
