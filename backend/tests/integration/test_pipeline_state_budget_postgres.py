"""Legacy pipeline state is rejected in PostgreSQL before JSONB ORM loading."""

from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from src.services.research.pipeline_service import (
    PipelineStateLimitError,
    _reject_large_stored_state,
)
from tests.integration.two_account.conftest import pg_url

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_postgres,
    pytest.mark.asyncio,
]


async def test_prefetch_rejects_legacy_jsonb_and_array_growth() -> None:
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
    finally:
        await engine.dispose()
