"""Real-PostgreSQL proof that the stale-run sweep cannot overwrite a run that
reaches a terminal state while the sweep runs (GOO-1184).

SQLite has no row locks, so ``test_research_run_sweep.py`` can only check the
statement's shape. Here a second session holds the row the way a finishing
stream does: locked, already updated to COMPLETED, not yet committed.

Mutation check (docs/engineering/testing.md). Guard:
``.with_for_update(skip_locked=True)`` in ``sweep_stale_research_runs``
(backend/src/tasks/research_run_tasks.py:50). With that line removed the sweep
reads the row as RUNNING, waits for the other transaction, then writes FAILED
over its COMPLETED, and this test fails with "the sweep overwrote a run that
completed while it ran". Focused command, from the repository root::

    ORCHESTRATION_TEST_DATABASE_URL=postgresql://... pytest -q \
        backend/tests/unit/tasks/test_research_run_sweep_postgres.py

Needs ``ORCHESTRATION_TEST_DATABASE_URL``.
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateTable

import src.models  # noqa: F401 - registers every mapper and foreign-key target
from src.models.research_run import ResearchRun, RunStatus
from src.tasks import research_run_tasks

pytestmark = [pytest.mark.integration, pytest.mark.requires_postgres]

# How long the sweep gets to finish while the other transaction is still open.
# With the guard it returns at once. Without it, it waits on the row lock for
# this long before the test lets the other transaction commit.
SWEEP_WAIT_SECONDS = 3.0


def _dsn() -> str:
    dsn = os.getenv("ORCHESTRATION_TEST_DATABASE_URL") or ""
    if not dsn:
        pytest.skip("ORCHESTRATION_TEST_DATABASE_URL is not configured")
    for prefix in ("postgresql+asyncpg://", "postgresql+psycopg://", "postgresql://"):
        if dsn.startswith(prefix):
            return "postgresql+psycopg2://" + dsn[len(prefix) :]
    raise ValueError("ORCHESTRATION_TEST_DATABASE_URL must be a PostgreSQL URL")


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    """An isolated schema that holds only ``research_runs``."""
    schema = "run_sweep_" + uuid.uuid4().hex
    admin = create_engine(_dsn())
    with admin.begin() as conn:
        conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    engine = create_engine(_dsn(), connect_args={"options": f"-csearch_path={schema}"})
    try:
        with engine.begin() as conn:
            # The blueprint and protocol tables are not needed: leave out the
            # foreign keys that point at them.
            conn.execute(
                CreateTable(
                    ResearchRun.__table__,  # type: ignore[arg-type]
                    include_foreign_key_constraints=[],
                )
            )
        factory = sessionmaker(bind=engine, autoflush=False)
        monkeypatch.setattr(research_run_tasks, "SessionLocal", factory)
        monkeypatch.setattr(
            research_run_tasks,
            "get_settings",
            lambda: SimpleNamespace(SWEEPERS_ENABLED=True),
        )
        yield factory
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin.dispose()


def _seed_stale_running_run(sessions: sessionmaker[Session]) -> uuid.UUID:
    run_id = uuid.uuid4()
    with sessions() as db:
        db.add(
            ResearchRun(
                id=run_id,
                blueprint_id=uuid.uuid4(),
                blueprint_version=1,
                status=RunStatus.RUNNING.value,
                updated_at=datetime.utcnow() - timedelta(hours=3),
            )
        )
        db.commit()
    return run_id


def _status(sessions: sessionmaker[Session], run_id: uuid.UUID) -> str:
    with sessions() as db:
        return str(db.get(ResearchRun, run_id).status)


def test_sweep_does_not_overwrite_a_run_that_completes_meanwhile(
    sessions: sessionmaker[Session],
) -> None:
    run_id = _seed_stale_running_run(sessions)
    outcome: dict[str, Any] = {}

    def sweep() -> None:
        try:
            outcome["result"] = research_run_tasks.sweep_stale_research_runs()
        except Exception as exc:  # reported by the assertions below
            outcome["error"] = exc

    sweeper = threading.Thread(target=sweep, daemon=True)
    with sessions() as finishing:
        run = finishing.scalars(
            select(ResearchRun).where(ResearchRun.id == run_id).with_for_update()
        ).one()
        run.status = RunStatus.COMPLETED.value
        finishing.flush()  # row is locked and updated, not yet committed

        sweeper.start()
        sweeper.join(SWEEP_WAIT_SECONDS)
        finished_before_commit = not sweeper.is_alive()

        finishing.commit()
    sweeper.join(30)

    assert not sweeper.is_alive(), "the sweep never returned"
    assert "error" not in outcome, f"the sweep raised: {outcome.get('error')!r}"
    assert (
        _status(sessions, run_id) == RunStatus.COMPLETED.value
    ), "the sweep overwrote a run that completed while it ran"
    assert outcome["result"] == {"swept": 0}
    assert finished_before_commit, "the sweep waited on a row another writer holds"


def test_sweep_fails_the_stale_run_nobody_holds(
    sessions: sessionmaker[Session],
) -> None:
    """The same statement on PostgreSQL still sweeps an abandoned run."""
    run_id = _seed_stale_running_run(sessions)

    assert research_run_tasks.sweep_stale_research_runs() == {"swept": 1}

    assert _status(sessions, run_id) == RunStatus.FAILED.value
