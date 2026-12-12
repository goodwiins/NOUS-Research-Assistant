"""PostgreSQL JSONB preflight and proposed-write bounds use the same measure."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from src.services.research.pipeline_service import (
    MAX_PIPELINE_PREFETCH_BYTES,
    MAX_PIPELINE_STATE_BYTES,
    PipelineStateLimitError,
    _reject_large_stored_state,
    _reject_unreadable_proposed_state,
)
from tests.integration.two_account.conftest import pg_url

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_postgres,
    pytest.mark.asyncio,
]


async def test_prefetch_rejects_legacy_growth_and_write_matches_read_limit() -> None:
    engine = create_async_engine(pg_url("asyncpg"), poolclass=NullPool)
    project_id = uuid4()
    try:
        async with engine.connect() as connection:
            async with connection.begin():
                await connection.exec_driver_sql(
                    """CREATE TEMP TABLE research_pipelines (
                        project_id UUID NOT NULL,
                        is_deleted BOOLEAN NOT NULL,
                        step_data JSONB NOT NULL,
                        completed_steps INTEGER[] NOT NULL,
                        skipped_steps INTEGER[] NOT NULL,
                        invalidated_steps INTEGER[] NOT NULL
                    ) ON COMMIT DROP"""
                )
                await connection.execute(
                    text("""INSERT INTO research_pipelines
                           (project_id, is_deleted, step_data, completed_steps,
                            skipped_steps, invalidated_steps)
                           VALUES (:project_id, false, CAST(:state AS JSONB),
                                   ARRAY[]::integer[], ARRAY[]::integer[],
                                   ARRAY[]::integer[])"""),
                    {
                        "project_id": project_id,
                        "state": '{"0":{"text":"' + "x" * 400_000 + '"}}',
                    },
                )
                async with AsyncSession(bind=connection) as db:
                    with pytest.raises(PipelineStateLimitError):
                        await _reject_large_stored_state(db, project_id)

                    await connection.execute(
                        text("""UPDATE research_pipelines
                               SET step_data = CAST(:state AS JSONB),
                                   completed_steps = ARRAY[0, 1, 2, 3, 4, 0]::integer[]
                               WHERE project_id = :project_id"""),
                        {"project_id": project_id, "state": '{"0":{"ok":true}}'},
                    )
                    with pytest.raises(PipelineStateLimitError):
                        await _reject_large_stored_state(db, project_id)

                    await connection.execute(
                        text("""UPDATE research_pipelines
                               SET completed_steps = ARRAY[]::integer[]
                               WHERE project_id = :project_id"""),
                        {"project_id": project_id},
                    )
                    await _reject_large_stored_state(db, project_id)

                    # Compact application JSON fits 256 KiB, but PostgreSQL
                    # adds enough separators that the read preflight would
                    # reject it. Never persist such a state.
                    compact_but_expanded = {"0": [0] * 110_000}
                    assert (
                        len(
                            json.dumps(
                                compact_but_expanded, separators=(",", ":")
                            ).encode("utf-8")
                        )
                        < MAX_PIPELINE_STATE_BYTES
                    )
                    expanded_bytes = await connection.scalar(
                        text(
                            "SELECT octet_length(CAST(CAST(:state AS JSONB) AS TEXT))"
                        ),
                        {"state": json.dumps(compact_but_expanded)},
                    )
                    assert expanded_bytes is not None
                    assert expanded_bytes > MAX_PIPELINE_PREFETCH_BYTES
                    with pytest.raises(PipelineStateLimitError):
                        await _reject_unreadable_proposed_state(
                            db, compact_but_expanded
                        )

                    readable = {"0": [0] * 90_000}
                    await _reject_unreadable_proposed_state(db, readable)
                    await connection.execute(
                        text("""UPDATE research_pipelines
                               SET step_data = CAST(:state AS JSONB)
                               WHERE project_id = :project_id"""),
                        {"project_id": project_id, "state": json.dumps(readable)},
                    )
                    await _reject_large_stored_state(db, project_id)
    finally:
        await engine.dispose()
