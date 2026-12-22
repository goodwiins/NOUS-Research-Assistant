"""Tests for the integrity-check upsert and score readback (R4-L5).

Covers the on_conflict_do_update statement builder directly: calling it twice
for the same document_id+method must target one row and carry the updated
values, without racing a select-then-update/insert (which could raise
MultipleResultsFound or IntegrityError under concurrency).

Also covers the GET /integrity-score reader: once the upsert conflicts on
(document_id, method) rather than document_id alone, a document can end up
with more than one IntegrityScore row (one per method). The reader must pick
the most recent one (order_by + limit(1)), not scalar_one_or_none() on
document_id alone -- the latter 500s with MultipleResultsFound the moment a
second method's row exists, the exact class of failure R4-L5 was filed for.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from src.api.documents import integrity as integrity_mod
from src.api.documents.integrity import build_integrity_upsert_stmt

pytestmark = pytest.mark.unit


def _result(ai_probability: float) -> dict[str, Any]:
    return {
        "ai_probability": ai_probability,
        "human_probability": 1.0 - ai_probability,
        "method": "roberta-base-openai-detector",
        "segment_scores": [{"text_preview": "hi", "ai_probability": ai_probability}],
    }


def _compiled_sql(stmt: Any) -> str:
    return str(stmt.compile(dialect=postgresql.dialect())).upper()


def test_upsert_is_single_statement_conflicting_on_document_and_method() -> None:
    document_id = uuid4()
    stmt = build_integrity_upsert_stmt(
        document_id, _result(0.3), datetime.now(timezone.utc)
    )
    sql = _compiled_sql(stmt)

    assert "INSERT INTO INTEGRITY_SCORES" in sql
    assert "ON CONFLICT (DOCUMENT_ID, METHOD) DO UPDATE" in sql


def test_upsert_set_clause_updates_mutable_fields_not_the_conflict_key() -> None:
    document_id = uuid4()
    stmt = build_integrity_upsert_stmt(
        document_id, _result(0.7), datetime.now(timezone.utc)
    )
    sql = _compiled_sql(stmt)

    for field in (
        "AI_PROBABILITY",
        "HUMAN_PROBABILITY",
        "ANALYZED_AT",
        "SEGMENT_SCORES",
    ):
        assert f"{field} = EXCLUDED.{field}" in sql
    # document_id/method are the conflict target: never rewritten by the SET clause.
    assert "SET DOCUMENT_ID" not in sql
    assert "SET METHOD" not in sql


def test_upsert_set_clause_refreshes_updated_at() -> None:
    """BaseModel's onupdate=... never fires for a raw ON CONFLICT DO UPDATE
    (no ORM UPDATE runs), so updated_at must be set explicitly or it freezes
    at row-creation time forever."""
    document_id = uuid4()
    stmt = build_integrity_upsert_stmt(
        document_id, _result(0.5), datetime.now(timezone.utc)
    )
    sql = _compiled_sql(stmt)
    # Set to a bound literal (the route's own datetime.now(timezone.utc)),
    # not EXCLUDED.updated_at -- IntegrityScore has no updated_at input column.
    assert "UPDATED_AT = " in sql
    assert "UPDATED_AT = EXCLUDED.UPDATED_AT" not in sql


def test_integrity_check_projects_bounded_text_before_inference() -> None:
    """A large stored document must not be loaded in full before the service cap."""
    from src.core.rate_limit import InMemoryRateLimiter

    document_id = uuid4()
    current_user = MagicMock(id=uuid4())
    organization = MagicMock(id=uuid4())
    initial_result = MagicMock()
    initial_result.one_or_none.return_value = ("x" * 32_001, "title")
    db = MagicMock()
    db.execute = AsyncMock(return_value=initial_result)
    db.rollback = AsyncMock()

    with (
        patch.object(
            integrity_mod,
            "_integrity_rate_limiter",
            InMemoryRateLimiter(max_attempts=5, window_minutes=1),
        ),
        patch.object(integrity_mod._service, "analyze", AsyncMock()) as inference,
    ):
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                integrity_mod.trigger_integrity_check(
                    document_id=document_id,
                    current_user=current_user,
                    organization=organization,
                    db=db,
                )
            )

    assert exc_info.value.status_code == 413
    inference.assert_not_awaited()
    stmt = db.execute.await_args_list[0].args[0]
    sql = _compiled_sql(stmt)
    assert "SUBSTR(DOCUMENTS.CONTENT_TEXT" in sql
    assert "DOCUMENTS.TITLE" in sql
    assert "DOCUMENTS.FILENAME" not in sql
    assert (
        integrity_mod._service.MAX_TEXT_CHARACTERS + 1 in stmt.compile().params.values()
    )


@pytest.mark.parametrize(
    ("content_text", "expected_text"),
    [
        (None, "title fallback"),
        ("", "title fallback"),
        ("x" * 32_000, "x" * 32_000),
    ],
)
def test_integrity_bounded_projection_preserves_title_and_limit_boundary(
    content_text: str | None, expected_text: str
) -> None:
    from src.core.rate_limit import InMemoryRateLimiter

    document_id = uuid4()
    initial_result = MagicMock()
    initial_result.one_or_none.return_value = (content_text, "title fallback")
    live_result = MagicMock()
    live_result.scalar_one_or_none.return_value = document_id
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[initial_result, live_result, MagicMock()])
    db.rollback = AsyncMock()
    db.commit = AsyncMock()

    with (
        patch.object(
            integrity_mod,
            "_integrity_rate_limiter",
            InMemoryRateLimiter(max_attempts=5, window_minutes=1),
        ),
        patch.object(
            integrity_mod._service,
            "analyze",
            AsyncMock(return_value=_result(0.2)),
        ) as inference,
    ):
        result = asyncio.run(
            integrity_mod.trigger_integrity_check(
                document_id=document_id,
                current_user=MagicMock(id=uuid4()),
                organization=MagicMock(id=uuid4()),
                db=db,
            )
        )

    assert result["status"] == "accepted"
    inference.assert_awaited_once_with(expected_text)


def test_repeated_upsert_for_same_document_targets_one_row() -> None:
    """Two builds for the same document_id (e.g. a re-run integrity check) must
    both resolve to an upsert keyed on that document+method, so the second
    execution updates the first row in place instead of racing an insert."""
    document_id = uuid4()
    analyzed_at = datetime.now(timezone.utc)

    stmt1 = build_integrity_upsert_stmt(document_id, _result(0.2), analyzed_at)
    stmt2 = build_integrity_upsert_stmt(document_id, _result(0.9), analyzed_at)

    for stmt in (stmt1, stmt2):
        sql = _compiled_sql(stmt)
        assert "ON CONFLICT (DOCUMENT_ID, METHOD) DO UPDATE" in sql

    # Different result payloads still bind to the same document_id parameter.
    assert (
        stmt1.compile().params["document_id"]
        == stmt2.compile().params["document_id"]
        == document_id
    )


def test_get_integrity_score_query_orders_by_recency_and_limits_to_one() -> None:
    """The GET reader must pick the newest row via ORDER BY analyzed_at DESC
    LIMIT 1 -- not scalar_one_or_none() over document_id alone, which raises
    MultipleResultsFound once a document has scores under two methods."""
    document_id = uuid.uuid4()

    document = MagicMock()
    doc_result = MagicMock()
    doc_result.scalar_one_or_none.return_value = document

    score = MagicMock()
    score.document_id = document_id
    score.ai_probability = 0.42
    score.human_probability = 0.58
    score.method = "roberta-base-openai-detector"
    score.analyzed_at = datetime.now(timezone.utc)
    score.segment_scores = []
    score_result = MagicMock()
    score_result.scalars.return_value.first.return_value = score

    db = MagicMock()
    db.execute = AsyncMock(side_effect=[doc_result, score_result])

    current_user = MagicMock()
    organization = MagicMock()

    asyncio.run(
        integrity_mod.get_integrity_score(
            document_id=document_id,
            current_user=current_user,
            organization=organization,
            db=db,
        )
    )

    score_stmt = db.execute.await_args_list[1].args[0]
    sql = str(score_stmt.compile(dialect=postgresql.dialect())).upper()
    assert "ORDER BY INTEGRITY_SCORES.ANALYZED_AT DESC" in sql
    assert "LIMIT" in sql


def test_sixth_integrity_check_within_a_minute_is_rate_limited() -> None:
    """5/min per user (R4-L5). Drives the route function directly with a
    mocked service + db, same user each call. Swaps in a fresh
    InMemoryRateLimiter for the duration of the test so the assertion is
    deterministic regardless of whether this environment's REDIS_URL points
    at a reachable Redis (create_rate_limiter prefers Redis when configured,
    and RedisRateLimiter deliberately fails open when unreachable -- R4-L11)."""
    from src.core.rate_limit import InMemoryRateLimiter

    document_id = uuid4()
    current_user = MagicMock()
    current_user.id = "rate-limit-test-user"
    organization = MagicMock()

    doc_result = MagicMock()
    doc_result.one_or_none.return_value = ("some text to analyze", "title")
    doc_result.scalar_one_or_none.return_value = document_id

    db = MagicMock()
    db.execute = AsyncMock(return_value=doc_result)
    db.commit = AsyncMock()
    db.rollback = AsyncMock()

    async def _call() -> Any:
        with patch.object(
            integrity_mod._service,
            "analyze",
            AsyncMock(return_value=_result(0.1)),
        ):
            return await integrity_mod.trigger_integrity_check(
                document_id=document_id,
                current_user=current_user,
                organization=organization,
                db=db,
            )

    async def _run() -> None:
        for _ in range(5):
            await _call()
        with pytest.raises(HTTPException) as exc_info:
            await _call()
        assert exc_info.value.status_code == 429

    with patch.object(
        integrity_mod,
        "_integrity_rate_limiter",
        InMemoryRateLimiter(
            max_attempts=integrity_mod._INTEGRITY_RATE_LIMIT_RPM, window_minutes=1
        ),
    ):
        asyncio.run(_run())

    assert db.rollback.await_count == 5


@pytest.mark.parametrize(
    ("service_error", "expected_status"),
    [
        (integrity_mod.IntegrityInputTooLargeError(), 413),
        (integrity_mod.IntegrityCapacityError(), 503),
        (integrity_mod.IntegrityTimeBudgetError(), 503),
        (integrity_mod.IntegrityWorkerError(), 503),
    ],
)
def test_integrity_resource_limits_return_safe_http_errors(
    service_error: Exception, expected_status: int
) -> None:
    from src.core.rate_limit import InMemoryRateLimiter

    document_id = uuid4()
    current_user = MagicMock(id=uuid4())
    organization = MagicMock()
    doc_result = MagicMock()
    doc_result.one_or_none.return_value = ("analyzable text", "title")
    db = MagicMock()
    db.execute = AsyncMock(return_value=doc_result)
    db.rollback = AsyncMock()

    with (
        patch.object(
            integrity_mod,
            "_integrity_rate_limiter",
            InMemoryRateLimiter(max_attempts=5, window_minutes=1),
        ),
        patch.object(
            integrity_mod._service,
            "analyze",
            AsyncMock(side_effect=service_error),
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                integrity_mod.trigger_integrity_check(
                    document_id=document_id,
                    current_user=current_user,
                    organization=organization,
                    db=db,
                )
            )

    assert exc_info.value.status_code == expected_status
    assert "analy" in exc_info.value.detail.lower()
    db.rollback.assert_awaited_once()
    db.execute.assert_awaited_once()
    db.commit.assert_not_called()


def test_deleted_document_during_inference_cannot_receive_a_score() -> None:
    from src.core.rate_limit import InMemoryRateLimiter

    document_id = uuid4()
    current_user = MagicMock(id=uuid4())
    organization = MagicMock()
    initial_result = MagicMock()
    initial_result.one_or_none.return_value = ("analyzable text", "title")
    revoked_result = MagicMock()
    revoked_result.scalar_one_or_none.return_value = None
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[initial_result, revoked_result])
    db.rollback = AsyncMock()
    db.commit = AsyncMock()

    with (
        patch.object(
            integrity_mod,
            "_integrity_rate_limiter",
            InMemoryRateLimiter(max_attempts=5, window_minutes=1),
        ),
        patch.object(
            integrity_mod._service,
            "analyze",
            AsyncMock(return_value=_result(0.1)),
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                integrity_mod.trigger_integrity_check(
                    document_id=document_id,
                    current_user=current_user,
                    organization=organization,
                    db=db,
                )
            )

    assert exc_info.value.status_code == 404
    assert db.execute.await_count == 2
    guarded_stmt = db.execute.await_args_list[1].args[0]
    sql = _compiled_sql(guarded_stmt)
    assert "FOR UPDATE" in sql
    assert "DOCUMENTS.IS_DELETED = FALSE" in sql
    assert "DOCUMENTS.ORGANIZATION_ID" in sql
    db.commit.assert_not_awaited()


def test_recheck_uses_org_id_captured_before_rollback() -> None:
    from src.core.rate_limit import InMemoryRateLimiter

    class ExpiringOrganization:
        def __init__(self) -> None:
            self._id = uuid4()
            self.expired = False

        @property
        def id(self) -> uuid.UUID:
            if self.expired:
                raise RuntimeError("ORM attribute accessed after rollback")
            return self._id

    document_id = uuid4()
    organization = ExpiringOrganization()
    initial_result = MagicMock()
    initial_result.one_or_none.return_value = ("analyzable text", "title")
    live_result = MagicMock()
    live_result.scalar_one_or_none.return_value = document_id
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[initial_result, live_result, MagicMock()])
    db.rollback = AsyncMock(side_effect=lambda: setattr(organization, "expired", True))
    db.commit = AsyncMock()

    with (
        patch.object(
            integrity_mod,
            "_integrity_rate_limiter",
            InMemoryRateLimiter(max_attempts=5, window_minutes=1),
        ),
        patch.object(
            integrity_mod._service,
            "analyze",
            AsyncMock(return_value=_result(0.1)),
        ),
    ):
        result = asyncio.run(
            integrity_mod.trigger_integrity_check(
                document_id=document_id,
                current_user=MagicMock(id=uuid4()),
                organization=organization,
                db=db,
            )
        )

    assert result["status"] == "accepted"
    db.rollback.assert_awaited_once()
    db.commit.assert_awaited_once()
